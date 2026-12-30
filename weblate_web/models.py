#
# Copyright © Michal Čihař <michal@weblate.org>
#
# This file is part of Weblate <https://weblate.org/>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from io import BytesIO
from math import ceil
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import html2text
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.core.validators import FileExtensionValidator
from django.db import models, transaction
from django.db.models import IntegerChoices, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import get_random_string
from django.utils.functional import cached_property
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, override, pgettext_lazy
from PIL import Image as PILImage

from weblate_web.categories import ServiceCategory
from weblate_web.const import DEFAULT_UPCOMING_PAYMENT_NOTIFICATION_DAYS
from weblate_web.invoices.models import (
    CURRENCY_MAP_FROM_PAYMENT,
    Currency,
    Invoice,
    InvoiceKind,
    round_decimal,
    round_money,
)
from weblate_web.payments.models import Customer, CustomerFollowUp, Payment
from weblate_web.payments.utils import send_notification
from weblate_web.zammad import create_dedicated_hosting_ticket

from .exchange_rates import ExchangeRates
from .hetzner import create_storage_folder, create_storage_subaccount, generate_ssh_url
from .markup import render_markdown
from .packages import (
    DEDICATED_LIMIT,
    DEDICATED_PREFIX,
    HOSTED_PREFIX,
    LEGACY_HOSTED_PACKAGES,
    MONTHLY_SUFFIX,
    PACKAGE_NAMES,
    PACKAGE_UPGRADES,
    PACKAGES,
    SUPPORT_PACKAGES,
    hosted_plan_to_package,
)
from .url_utils import normalize_site_url, normalize_site_url_for_lock
from .utils import HOSTED_ORIGIN

if TYPE_CHECKING:
    from collections.abc import Collection, Generator
    from datetime import date


ServiceSuggestion = tuple[str, str, str, str, str, str, int | None]

SERVICE_LIMIT_FIELDS = (
    "hosted_words",
    "hosted_strings",
    "source_strings",
    "projects",
    "languages",
)

DEDICATED_CONTRACT_GRACE_PERIOD = timedelta(days=60)


ALLOWED_IMAGES = {"image/jpeg", "image/png"}
PILLOW_VALIDATION_ERRORS = (
    OSError,
    SyntaxError,
    ValueError,
    PILImage.DecompressionBombError,
)
MINIMUM_UPGRADE_PAYMENT = Decimal(5)


class HostedIdentity(models.Model):
    provider = models.CharField(max_length=255)
    external_id = models.CharField(max_length=255)
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="hosted_identities"
    )
    last_seen = models.DateTimeField(default=timezone.now)
    raw_attrs = models.JSONField(default=dict, blank=True, encoder=DjangoJSONEncoder)

    class Meta:
        verbose_name = gettext_lazy("Hosted identity")
        verbose_name_plural = gettext_lazy("Hosted identities")
        constraints = [
            models.UniqueConstraint(
                fields=("provider", "external_id"),
                name="weblate_web_hosted_identity_unique",
            ),
            models.UniqueConstraint(
                fields=("provider", "user"),
                name="weblate_web_hosted_identity_user_unique",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.provider}:{self.external_id}"


class ExternalSyncState(models.Model):
    key = models.CharField(max_length=100, unique=True)
    cursor = models.CharField(max_length=255, blank=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "External sync state"
        verbose_name_plural = "External sync states"

    def __str__(self) -> str:
        return self.key


REWARDS = (
    (0, gettext_lazy("No reward")),
    (1, gettext_lazy("Name in the list of supporters")),
    (2, gettext_lazy("Link in the list of supporters")),
    (3, gettext_lazy("Logo and link on the Weblate website")),
)
REWARD_LEVELS = {
    0: 0,
    1: 100,
    2: 400,
    3: 800,
}
DONATION_REWARD_PACKAGE_NAMES = {
    0: "donation",
    1: "donation-name",
    2: "donation-link",
    3: "donation-logo",
}
DONATION_PACKAGE_REWARDS = {
    package_name: reward
    for reward, package_name in DONATION_REWARD_PACKAGE_NAMES.items()
}

TOPICS = (
    ("release", gettext_lazy("Release")),
    ("feature", gettext_lazy("Features")),
    ("announce", gettext_lazy("Announcement")),
    ("conferences", gettext_lazy("Conferences")),
    ("hosting", gettext_lazy("Hosted Weblate")),
    ("development", gettext_lazy("Development")),
    ("localization", gettext_lazy("Localization")),
)

TOPIC_DICT = dict(TOPICS)


class UnprocessablePaymentError(Exception):
    pass


def get_period_delta(period):
    if period == "y":
        return relativedelta(years=1)
    if period == "b":
        return relativedelta(months=6)
    if period == "q":
        return relativedelta(months=3)
    if period == "m":
        return relativedelta(months=1)
    raise ValueError(f"Invalid payment period {period!r}!")


def validate_bitmap(value) -> None:
    """
    Validate a bitmap.

    Based on django.forms.fields.ImageField and
    weblate.utils.validators.validate_bitmap.

    Raises
    ------
        ValidationError: If image is not valid to be used.

    """
    if value is None:
        return

    # Ensure we have image object and content type
    # Pretty much copy from django.forms.fields.ImageField:

    # We need to get a file object for Pillow. We might have a path or we
    # might have to read the data into memory.
    if hasattr(value, "temporary_file_path"):
        content = value.temporary_file_path()
    elif hasattr(value, "read"):
        content = BytesIO(value.read())
    else:
        content = BytesIO(value["content"])

    try:
        # load() could spot a truncated JPEG, but it loads the entire
        # image in memory, which is a DoS vector. See #3848 and #18520.
        image = PILImage.open(content)
    except PILLOW_VALIDATION_ERRORS as error:
        # Pillow doesn't recognize it as a valid image.
        raise ValidationError(_("Invalid image!"), code="invalid_image") from error

    with image:
        try:
            # verify() must be called immediately after the constructor.
            image.verify()
        except PILLOW_VALIDATION_ERRORS as error:
            # Pillow doesn't recognize it as a valid image.
            raise ValidationError(_("Invalid image!"), code="invalid_image") from error

        # Pillow doesn't detect the MIME type of all formats. In those
        # cases, content_type will be None.
        value.file.content_type = PILImage.MIME.get(
            image.format  # type: ignore[arg-type]
        )

        if hasattr(value.file, "seek") and callable(value.file.seek):
            value.file.seek(0)

        # Check image type
        if value.file.content_type not in ALLOWED_IMAGES:
            raise ValidationError(
                _("Unsupported image type: %s") % value.file.content_type
            )

        # Check dimensions
        if image.size != (570, 260):
            raise ValidationError(
                _("Please upload an image with a resolution of 570 x 260 pixels.")
            )


class MySQLSearchLookup(models.Lookup):  # pylint: disable=abstract-method
    lookup_name = "search"

    def as_sql(self, compiler, connection):
        lhs, lhs_params = self.process_lhs(compiler, connection)
        rhs, rhs_params = self.process_rhs(compiler, connection)
        params = lhs_params + rhs_params  # type: ignore[operator]
        return f"MATCH ({lhs}) AGAINST ({rhs} IN NATURAL LANGUAGE MODE)", params


models.CharField.register_lookup(MySQLSearchLookup)


def get_donation_reward_package_name(reward: int) -> str:
    return DONATION_REWARD_PACKAGE_NAMES[int(reward)]


def get_donation_reward_package_names() -> tuple[str, ...]:
    return tuple(
        package_name
        for reward, package_name in DONATION_REWARD_PACKAGE_NAMES.items()
        if reward
    )


def get_donation_reward_from_package_name(package_name: str) -> int:
    return DONATION_PACKAGE_REWARDS.get(package_name, 0)


def get_donation_reward_display(reward: int) -> str:
    return str(dict(REWARDS)[int(reward)])


def get_donation_package_verbose(reward: int) -> str:
    reward = int(reward)
    if reward:
        return f"Weblate donation: {get_donation_reward_display(reward)}"
    return "Weblate donation"


def get_donation_package(reward: int = 0) -> Package:
    reward = int(reward)
    name = get_donation_reward_package_name(reward)
    package, _created = Package.objects.get_or_create(
        name=name,
        defaults={
            "category": ServiceCategory.DONATE,
            "verbose": get_donation_package_verbose(reward),
            "price": REWARD_LEVELS[reward],
        },
    )
    return package


def get_donation_service(payment: Payment) -> Service:
    if donation_service := payment.extra.get("donation_service"):
        return Service.objects.donations().get(
            pk=donation_service,
            customer=payment.customer,
        )
    return Service.objects.donations().get(
        donation_legacy_id=payment.extra["donation"],
        customer=payment.customer,
    )


def process_donation(payment: Payment) -> Service:
    """Apply a donation while the caller holds the payment row lock."""
    if payment.state != Payment.ACCEPTED:
        raise ValueError("Cannot process non-accepted payment")
    if payment.repeat:
        # Update existing
        subscription = Subscription.objects.donations().get(
            payment=payment.repeat,
        )
        payment.start = subscription.expires
        subscription.expires += get_period_delta(
            payment.repeat.recurring_period_for_settlement
        )
        payment.end = subscription.expires
        subscription.enabled = True
        subscription.save()
        donation = subscription.service
    elif "donation_service" in payment.extra or "donation" in payment.extra:
        donation = get_donation_service(payment)
        donation_subscription = donation.donation_subscription
        if donation_subscription is None:
            raise ValueError("Donation service is missing a subscription")
        if donation_subscription.payment:
            add_subscription_past_payments(
                donation_subscription, donation_subscription.payment
            )
        payment.start = donation_subscription.expires
        donation_subscription.expires += get_period_delta(payment.recurring or "y")
        payment.end = donation_subscription.expires
        donation_subscription.payment = payment
        donation_subscription.enabled = True
        donation_subscription.save()
    else:
        reward = int(payment.extra.get("reward", 0) or 0)
        # Calculate expiry
        expires = timezone.now()
        if payment.recurring:
            payment.start = expires
            expires += get_period_delta(payment.recurring)
            payment.end = expires
        elif reward:
            payment.start = expires
            expires += get_period_delta("y")
            payment.end = expires
        # Create new
        donation = Service.objects.create(
            customer=payment.customer,
            kind=ServiceKind.DONATION,
        )
        Subscription.objects.create(
            service=donation,
            payment=payment,
            package=get_donation_package(reward),
            expires=expires,
        )
    # Flag payment as processed
    payment.state = Payment.PROCESSED
    payment.save()
    return donation


def get_service(payment: Payment, customer: Customer):
    if payment.extra.get("service") is None:
        service = customer.service_set.create()
        service.was_created = True
        service.skip_intro = payment.extra.get("skip_intro", False)
        return service
    return Service.objects.get(pk=payment.extra["service"], customer=customer)


def get_subscription_start(
    subscription: Subscription, payment: Payment | None = None
) -> datetime:
    """Chain paid periods unless the subscription was explicitly disabled."""
    if payment and payment.extra.get("hosted_checkout") is True:
        return datetime.fromisoformat(payment.extra["start_date"])
    if subscription.enabled:
        return subscription.expires
    if (
        payment
        and (payment.draft_invoice_id or payment.paid_invoice_id)
        and (start_date := payment.extra.get("start_date"))
    ):
        return datetime.fromisoformat(start_date)
    return timezone.now()


def get_subscription_invoice_start(subscription: Subscription) -> datetime:
    start = get_subscription_start(subscription)
    return start + timedelta(days=1) if subscription.enabled else start


def process_repeated_payment(payment: Payment, repeated: Payment) -> Subscription:
    subscription = Subscription.operational.select_for_update().get(payment=repeated)
    start = get_subscription_start(subscription, payment)
    payment.start = start
    subscription.expires = start + get_period_delta(
        repeated.recurring_period_for_settlement
    )
    payment.end = subscription.expires
    subscription.enabled = True
    subscription.save(deferred_until=start)
    return subscription


def get_renewal_package(subscription: Subscription, payment: Payment) -> Package:
    package = None
    if payment.paid_invoice:
        package = payment.paid_invoice.get_package()
    elif payment.draft_invoice:
        package = payment.draft_invoice.get_package()
    if package is None or package.pk == subscription.package_id:
        return subscription.package
    if (
        payment.extra.get("hosted_checkout") is True
        or subscription.yearly_package == package
    ):
        return package
    raise UnprocessablePaymentError


def process_renewal_payment(payment: Payment) -> Subscription:
    subscription = Subscription.operational.select_for_update().get(
        pk=payment.extra["subscription"], service__customer=payment.customer
    )
    package = get_renewal_package(subscription, payment)
    if subscription.payment:
        add_subscription_past_payments(subscription, subscription.payment)
    start = get_subscription_start(subscription, payment)
    payment.start = start
    previous_end = subscription.expires
    subscription.expires = start + get_period_delta(package.get_repeat())
    payment.end = subscription.expires
    subscription.package = package
    subscription.payment = payment
    subscription.enabled = True
    update_fields = ["package", "payment", "expires", "enabled"]
    if payment.extra.get("hosted_checkout") is True and start > previous_end:
        subscription.hosted_starts_at = start
        update_fields.append("hosted_starts_at")
    subscription.save(update_fields=update_fields, deferred_until=start)
    return subscription


def process_upgrade_payment(payment: Payment) -> Subscription:
    try:
        subscription = Subscription.operational.select_for_update().get(
            pk=payment.extra["subscription_upgrade"],
            service__customer=payment.customer,
        )
        package = Package.objects.get(name=payment.extra["package"])
    except (KeyError, Package.DoesNotExist, Subscription.DoesNotExist) as error:
        raise UnprocessablePaymentError from error
    if not subscription.can_upgrade_to(package):
        raise UnprocessablePaymentError
    invoice = payment.paid_invoice or payment.draft_invoice
    if invoice is not None:
        item = invoice.invoiceitem_set.first()
        if (
            item is None
            or item.package_id != package.pk
            or item.end_date != timezone.localdate(subscription.expires)
        ):
            raise UnprocessablePaymentError

    payment.start = timezone.localdate()
    payment.end = timezone.localdate(subscription.expires)
    subscription.package = package
    if subscription.payment:
        add_subscription_past_payments(subscription, subscription.payment)
    subscription.payment = payment
    subscription.save(update_fields=["package", "payment"])
    return subscription


def lock_shared_subscription(service: Service) -> Subscription | None:
    # MariaDB can lock every row scanned to sort by expiry, even with LIMIT 1.
    # Select the ID without a lock, then read the current values under lock.
    existing = service.shared_subscriptions
    ids = existing.values_list("pk", flat=True)
    pk = ids.first()
    if pk is None:
        # Serialize first purchases and recheck after a competing settlement.
        Service.objects.select_for_update().get(
            pk=service.pk, customer_id=service.customer_id
        )
        pk = ids.first()
        if pk is None:
            return None
    try:
        return existing.select_for_update().get(pk=pk)
    except Subscription.DoesNotExist as error:
        # The selected subscription was removed or reassigned during checkout.
        raise UnprocessablePaymentError from error


@transaction.atomic
def process_new_payment(payment: Payment) -> Subscription:
    service = get_service(payment, payment.customer)
    if payment.paid_invoice and (paid_package := payment.paid_invoice.get_package()):
        package = paid_package
    elif payment.draft_invoice and (
        draft_package := payment.draft_invoice.get_package()
    ):
        package = draft_package
    else:
        package = Package.objects.get(name=payment.extra["subscription"])
    repeat = package.get_repeat()
    subscription = None
    if package.category == ServiceCategory.DEDICATED:
        subscription = service.hosted_subscriptions.first()
    elif package.category == ServiceCategory.SHARED:
        subscription = lock_shared_subscription(service)
    if subscription is not None:
        # Package upgrade / downgrade
        if not subscription.allows_new_package(package):
            raise UnprocessablePaymentError
        if subscription.payment:
            add_subscription_past_payments(subscription, subscription.payment)
        start = get_subscription_start(subscription, payment)
        payment.start = start
        subscription.package = package
        subscription.expires = start + get_period_delta(repeat)
        payment.end = subscription.expires
        subscription.payment = payment
        subscription.enabled = True
        subscription.save(deferred_until=start)
    else:
        if start_date := payment.extra.get("start_date"):
            expires = datetime.fromisoformat(start_date)
        else:
            expires = timezone.now()
        # Calculate expiry
        if repeat:
            payment.start = expires
            expires += get_period_delta(repeat)
            payment.end = expires
        # Create new
        subscription = Subscription.objects.create(
            service=service,
            payment=payment,
            package=package,
            expires=expires,
            hosted_starts_at=payment.start
            if package.category == ServiceCategory.SHARED
            else None,
        )
    with override("en"):
        send_notification(
            "new_subscription",
            settings.NOTIFY_SUBSCRIPTION,
            subscription=subscription,
            service=subscription.service,
        )
    if service.was_created and not service.skip_intro:
        if service.needs_token:
            subscription.send_notification("subscription_intro")

        if subscription.package.category == ServiceCategory.DEDICATED:
            create_dedicated_hosting_ticket(subscription)
    return subscription


@transaction.atomic
def process_subscription(payment: Payment) -> Subscription:
    """Apply a subscription while the caller holds the payment row lock."""
    if payment.state != Payment.ACCEPTED:
        raise ValueError("Can not process not accepted payment")
    from .hosted_checkout import marked, targets_activation, valid_payment  # ruff:ignore[import-outside-top-level]

    if marked(payment):
        if not valid_payment(payment, settling=True):
            raise UnprocessablePaymentError
        payment.details.pop("hosted_checkout_retry", None)
    elif "billing" in payment.extra or targets_activation(payment):
        raise UnprocessablePaymentError
    if "subscription_upgrade" in payment.extra:
        subscription = process_upgrade_payment(payment)
    elif payment.repeat and not marked(payment):
        # Update existing
        subscription = process_repeated_payment(payment, payment.repeat)
    elif isinstance(payment.extra["subscription"], int):
        # Payment for current subscription
        subscription = process_renewal_payment(payment)
    else:
        subscription = process_new_payment(payment)

    # Flag payment as processed
    payment.state = Payment.PROCESSED
    payment.save()
    if marked(payment):
        from .hosted_recurring import purchase_settled  # ruff: ignore[import-outside-top-level]

        purchase_settled(subscription, payment)
    return subscription


def is_subscription_payment(payment: Payment) -> bool:
    return (
        "subscription_upgrade" in payment.extra
        or "subscription" in payment.extra
        or bool(payment.paid_invoice and payment.paid_invoice.get_package())
        or bool(payment.draft_invoice and payment.draft_invoice.get_package())
    )


def process_development_payment(payment: Payment) -> bool:
    """Mark a settled development invoice payment while its row is locked."""
    if payment.state != Payment.ACCEPTED or (
        payment.paid_invoice is None
        or payment.paid_invoice.category != ServiceCategory.DEVEL
    ):
        return False
    payment.state = Payment.PROCESSED
    payment.save(update_fields=["state"])
    return True


@transaction.atomic
def process_payment(payment: Payment) -> None:
    payment = Payment.objects.filter(pk=payment.pk).select_for_update()[0]
    if payment.state == Payment.PROCESSED:
        return
    from .hosted_checkout import PendingEntitlement, marked  # ruff:ignore[import-outside-top-level]

    if marked(payment):
        if payment.details.get("hosted_checkout_review"):
            return
        try:
            process_subscription(payment)
        except PendingEntitlement:
            from .hosted_entitlements import queue_service  # ruff:ignore[import-outside-top-level]

            payment.details["hosted_checkout_retry"] = "entitlement_sync"
            payment.save(update_fields=["details"])
            queue_service(payment.extra["service"])
        except UnprocessablePaymentError:
            payment.details.pop("hosted_checkout_retry", None)
            payment.details["hosted_checkout_review"] = "inconsistent_checkout"
            payment.save(update_fields=["details"])
        return
    if process_development_payment(payment):
        return
    if not payment.extra or set(payment.extra.keys()) == {"exclude_backends"}:
        raise UnprocessablePaymentError
    if payment.extra.get("hosted_renewal") is True:
        raise UnprocessablePaymentError
    if is_subscription_payment(payment):
        process_subscription(payment)
    elif "billing" in payment.extra:
        # Hosted subscription, currently not handled here
        raise UnprocessablePaymentError
    else:
        # donation or reward should be in extra here
        process_donation(payment)


class Image(models.Model):
    name = models.CharField(max_length=100, unique=True)
    image = models.ImageField(
        upload_to="images/", help_text="Article image, 1200x630 pixels"
    )

    class Meta:
        verbose_name = "Image"
        verbose_name_plural = "Images"

    def __str__(self) -> str:
        return self.name


class Post(models.Model):
    title = models.CharField(max_length=100)
    slug = models.SlugField(unique=True)
    timestamp = models.DateTimeField(db_index=True)
    author = models.ForeignKey(
        User, editable=False, on_delete=models.deletion.SET_NULL, null=True
    )
    topic = models.CharField(max_length=100, db_index=True, choices=TOPICS, default="")
    body = models.TextField()
    body_rendered = models.TextField(
        blank=True, db_column="_body_rendered", editable=False
    )
    summary = models.TextField(
        blank=True, help_text="Will be generated from first body paragraph if empty"
    )
    image = models.ForeignKey(
        Image, on_delete=models.deletion.SET_NULL, blank=True, null=True
    )
    milestone = models.BooleanField(
        blank=True,
        db_index=True,
        default=False,
        help_text="Important milestone, shown in the milestones archive",
    )

    class Meta:
        verbose_name = "Blog post"
        verbose_name_plural = "Blog posts"

    def __str__(self) -> str:
        return self.title

    def save(  # type: ignore[override]
        self,
        *,
        force_insert: bool = False,
        force_update: bool = False,
        using=None,
        update_fields=None,
    ) -> None:
        self.body_rendered = render_markdown(self.body)
        generated_summary = False
        if not self.summary:
            h2t = html2text.HTML2Text()
            h2t.body_width = 0
            h2t.ignore_images = True
            h2t.ignore_links = True
            h2t.ignore_emphasis = True
            text = h2t.handle(self.body_rendered)
            self.summary = text.splitlines()[0]
            generated_summary = bool(self.summary)

        if update_fields is not None:
            update_fields = set(update_fields)
            if "body" in update_fields:
                update_fields.add("body_rendered")
            if generated_summary:
                update_fields.add("summary")

        super().save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )

    def get_absolute_url(self):
        return reverse("post", kwargs={"slug": self.slug})


def generate_secret():
    return get_random_string(64)


def generate_discovery_activation_code():
    return f"discovery_{get_random_string(64)}"


class ServiceKind(IntegerChoices):
    SERVICE = 0, pgettext_lazy("Service kind", "Service")
    DONATION = 10, pgettext_lazy("Service kind", "Donation")


class Package(models.Model):
    name = models.CharField(max_length=150, unique=True)
    verbose = models.CharField(max_length=400)
    price = models.IntegerField()
    limit_projects = models.IntegerField(default=0)
    limit_languages = models.IntegerField(default=0)
    limit_source_strings = models.IntegerField(default=0)
    limit_hosted_words = models.IntegerField(default=0)
    limit_hosted_strings = models.IntegerField(default=0)
    category = models.IntegerField(
        default=ServiceCategory.UNCATEGORIZED, choices=ServiceCategory
    )
    hidden = models.BooleanField(blank=True, db_index=True, default=False)

    class Meta:
        verbose_name = "Service package"
        verbose_name_plural = "Service packages"

    def __str__(self) -> str:
        return self.verbose

    @property
    def monthly_price(self) -> int:
        """
        Calculate monthly price.

        This does not mean that the service is available in the monthly package.
        """
        return self.price // 10

    @property
    def per_month_cost(self) -> int:
        """
        Price of the yearly package on monthly basis.

        This is merely a marketing value to show the monthly cost.
        """
        return self.price // 12

    @property
    def short_name(self) -> str:
        return self.verbose.split("(", 1)[1].split()[0]

    @property
    def can_be_dedicated(self):
        return self.limit_hosted_strings >= DEDICATED_LIMIT

    def get_repeat(self) -> str:
        if self.name in {"basic", "extended", "premium", "backup"}:
            return "y"
        if self.category in {
            ServiceCategory.DEDICATED,
            ServiceCategory.SHARED,
        }:
            if self.name.endswith("-m"):
                return "m"
            return "y"
        return ""

    @property
    def donation_reward(self) -> int:
        if self.category != ServiceCategory.DONATE:
            raise ValueError("Donation reward is only available for donation packages")
        return get_donation_reward_from_package_name(self.name)

    @property
    def donation_reward_display(self) -> str:
        return get_donation_reward_display(self.donation_reward)

    @property
    def donation_payment_description(self) -> str:
        return get_donation_package_verbose(self.donation_reward)


class ServiceQuerySet(models.QuerySet["Service", "Service"]):
    def order(self) -> ServiceQuerySet:
        return self.order_by("site_title", "site_url", "pk")

    def customer_services(self) -> ServiceQuerySet:
        return self.filter(kind=ServiceKind.SERVICE)

    def donations(self) -> ServiceQuerySet:
        return self.filter(kind=ServiceKind.DONATION)


class Service(models.Model):  # ruff:ignore[too-many-public-methods]
    secret = models.CharField(max_length=100, default=generate_secret, db_index=True)
    customer = models.ForeignKey(Customer, on_delete=models.deletion.PROTECT)
    kind = models.IntegerField(default=ServiceKind.SERVICE, choices=ServiceKind)
    status = models.CharField(
        max_length=150,
        choices=(
            ("community", gettext_lazy("Community supported")),
            ("hosted", gettext_lazy("Dedicated hosted service")),
            ("shared", gettext_lazy("Hosted service")),
            ("basic", gettext_lazy("Basic self-hosted support")),
            ("extended", gettext_lazy("Extended self-hosted support")),
            ("premium", gettext_lazy("Premium self-hosted support")),
        ),
        default="community",
    )
    backup_repository = models.CharField(max_length=500, default="", blank=True)
    backup_box = models.IntegerField(default=0)
    backup_directory = models.CharField(max_length=50, default="", blank=True)
    backup_subaccount = models.IntegerField(default=0)
    backup_size = models.BigIntegerField(default=0)
    backup_timestamp = models.DateTimeField(blank=True, null=True)
    backup_removed = models.JSONField(
        default=dict, blank=True, encoder=DjangoJSONEncoder
    )
    limit_languages = models.IntegerField(default=0)
    limit_projects = models.IntegerField(default=0)
    limit_source_strings = models.IntegerField(default=0)
    limit_hosted_words = models.IntegerField(default=0)
    limit_hosted_strings = models.IntegerField(default=0)
    created = models.DateTimeField(auto_now_add=True)
    note = models.TextField(blank=True)
    maintenance_window = models.CharField(
        verbose_name=gettext_lazy("Maintenance window"), max_length=200, blank=True
    )
    hosted_billing = models.PositiveIntegerField(blank=True, null=True, unique=True)
    hosted_snapshot_at = models.DateTimeField(null=True, blank=True, editable=False)
    hosted_synced_at = models.DateTimeField(null=True, blank=True, editable=False)
    hosted_snapshot = models.JSONField(default=dict, blank=True, editable=False)

    discoverable = models.BooleanField(default=False, blank=True)
    discovery_verified_url = models.URLField(default="", blank=True, editable=False)
    site_url = models.URLField(
        verbose_name=gettext_lazy("Server URL"), default="", blank=True
    )
    site_url_lock = models.BooleanField(
        verbose_name="Lock server URL",
        default=False,
        blank=True,
        help_text="Other URLs will get support status as out of limits. The URL needs to be updated manually in case it changes.",
    )
    site_title = models.TextField(default="Weblate")
    site_version = models.TextField(default="", blank=True)
    site_users = models.IntegerField(default=0)
    site_projects = models.IntegerField(default=0)
    activity_drop_state = models.JSONField(default=dict, blank=True)

    discover_text = models.CharField(
        verbose_name=gettext_lazy("Server description"), max_length=200, blank=True
    )
    discover_image = models.ImageField(
        verbose_name=gettext_lazy("Server image"),
        blank=True,
        upload_to="discover/",
        help_text=gettext_lazy(
            "PNG or JPG image with a resolution of 570 x 260 pixels."
        ),
        validators=[
            FileExtensionValidator(["jpg", "jpeg", "png"]),
            validate_bitmap,
        ],
    )
    donation_link_text = models.CharField(
        verbose_name=gettext_lazy("Link text"), max_length=200, blank=True
    )
    donation_link_url = models.URLField(
        verbose_name=gettext_lazy("Link URL"), blank=True
    )
    donation_link_image = models.ImageField(
        verbose_name=gettext_lazy("Link image"), blank=True, upload_to="donations/"
    )
    donation_legacy_id = models.IntegerField(blank=True, null=True, db_index=True)

    # Discover integration
    matched_projects: list[Project]
    non_matched_projects_count: int

    objects = ServiceQuerySet.as_manager()

    class Meta:
        verbose_name = "Customer service"
        verbose_name_plural = "Customer services"

    def __str__(self) -> str:
        if self.is_donation:
            return f"Donation:{self.pk} {self.customer}: {self.get_donation_payment_description()}"
        return f"Service:{self.pk} {self.get_status_display()}: {self.user_emails}: {self.site_domain}"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.was_created = False
        self.skip_intro = False

    def save(  # type: ignore[override]
        self,
        *,
        force_insert: bool = False,
        force_update: bool = False,
        using=None,
        update_fields=None,
    ) -> None:
        if update_fields is None or "site_url" in update_fields:
            self.site_url = normalize_site_url(self.site_url, allow_empty=True)
            if (
                self.discovery_verified_url
                and self.discovery_verified_url != self.site_url
            ):
                if self.site_url == normalize_site_url_for_lock(
                    self.discovery_verified_url
                ):
                    self.discovery_verified_url = self.site_url
                else:
                    self.discovery_verified_url = ""
                    self.discoverable = False
                if update_fields is not None:
                    update_fields = {
                        *update_fields,
                        "discoverable",
                        "discovery_verified_url",
                    }
        super().save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )

    def get_absolute_url(self):
        if self.is_donation:
            return reverse("donate-edit", kwargs={"pk": self.pk})
        return reverse("crm:service-detail", kwargs={"pk": self.pk})

    def clean_fields(self, exclude: Collection[str] | None = None) -> None:
        super().clean_fields(exclude=exclude)
        if exclude is not None and "site_url" in exclude:
            return
        try:
            self.site_url = normalize_site_url(self.site_url, allow_empty=True)
        except ValidationError as error:
            raise ValidationError({"site_url": error}) from error

    @property
    def is_hosted_workspace(self) -> bool:
        return bool(self.hosted_billing and self.hosted_billing > 0)

    @property
    def hosted_checkout_state(self) -> str:
        from .hosted_checkout import authority  # ruff:ignore[import-outside-top-level]

        return authority(self).state

    @property
    def hosted_renewal_blocked(self) -> bool:
        from .hosted_entitlements import legacy_renewal_blocked  # ruff: ignore[import-outside-top-level]

        return bool(
            self.hosted_billing and legacy_renewal_blocked(self.pk, self.hosted_billing)
        )

    @property
    def hosted_workspace_url(self) -> str:
        if workspace_id := self.hosted_snapshot.get("workspace_id"):
            return f"https://hosted.weblate.org/workspaces/{workspace_id}/"
        return ""

    @property
    def is_donation(self) -> bool:
        return self.kind == ServiceKind.DONATION

    def get_discover_text(self):
        return _(self.discover_text)

    @property
    def site_domain(self) -> str:
        """Extract domain from site_url."""
        parts = self.site_url.split("//")
        if len(parts) > 1:
            return parts[1]
        return self.site_url

    @property
    def needs_token(self) -> bool:
        if self.is_donation:
            return False
        return self.status not in {"hosted", "shared", "community"} or bool(
            self.backup_subscriptions
        )

    def projects_limit(self) -> str:
        report = self.last_report
        if report:
            if self.limit_projects:
                return f"{report.projects}/{self.limit_projects}"
            return f"{report.projects}"
        return "0"

    projects_limit.short_description = "Projects"  # type: ignore[attr-defined]

    def languages_limit(self) -> str:
        report = self.last_report
        if report:
            if self.limit_languages:
                return f"{report.languages}/{self.limit_languages}"
            return f"{report.languages}"
        return "0"

    languages_limit.short_description = "Languages"  # type: ignore[attr-defined]

    def source_strings_limit(self) -> str:
        report = self.last_report
        if report:
            if self.limit_source_strings:
                return f"{report.source_strings}/{self.limit_source_strings}"
            return f"{report.source_strings}"
        return "0"

    source_strings_limit.short_description = "Source strings"  # type: ignore[attr-defined]

    def hosted_words_limit(self) -> str:
        report = self.last_report
        if report:
            if self.limit_hosted_words:
                return f"{report.hosted_words}/{self.limit_hosted_words}"
            return f"{report.hosted_words}"
        return "0"

    hosted_words_limit.short_description = "Hosted words"  # type: ignore[attr-defined]

    def hosted_strings_limit(self) -> str:
        report = self.last_report
        if report:
            if self.limit_hosted_strings:
                return f"{report.hosted_strings}/{self.limit_hosted_strings}"
            return f"{report.hosted_strings}"
        return "0"

    hosted_strings_limit.short_description = "Hosted strings"  # type: ignore[attr-defined]

    @cached_property
    def user_emails(self) -> str:
        if not self.pk or not self.customer:
            return ""
        return ", ".join(self.customer.get_notify_emails())

    @cached_property
    def last_report(self) -> Report | None:
        try:
            return self.recent_reports[0]
        except IndexError:
            return None

    @property
    def package_kind(self) -> str:
        if self.is_donation:
            return "Donation"
        packages = [subscription.package for subscription in self.listed_subscriptions]
        if not self.is_hosted_workspace and any(
            package.category == ServiceCategory.DEDICATED for package in packages
        ):
            return "Dedicated service"
        if self.is_hosted_workspace or any(
            package.category == ServiceCategory.SHARED for package in packages
        ):
            return "Hosted service"
        if any(
            package.name in {"basic", "extended", "premium"} for package in packages
        ):
            return "Support"
        if any(package.name == "backup" for package in packages):
            return "Backup"
        return "Community support"

    @cached_property
    def hosted_subscriptions(self) -> models.QuerySet[Subscription]:
        return self.subscription_set.filter(
            package__category=ServiceCategory.DEDICATED
        ).order_by("-expires")

    @cached_property
    def shared_subscriptions(self) -> models.QuerySet[Subscription]:
        return self.subscription_set.filter(
            package__category=ServiceCategory.SHARED
        ).order_by("-expires")

    @cached_property
    def basic_subscriptions(self) -> models.QuerySet[Subscription]:
        return self.subscription_set.filter(package__name="basic").order_by("-expires")

    @cached_property
    def extended_subscriptions(self) -> models.QuerySet[Subscription]:
        return self.subscription_set.filter(package__name="extended").order_by(
            "-expires"
        )

    @property
    def has_active_extended_support(self) -> bool:
        now = timezone.now()
        return any(
            subscription.enabled and subscription.expires >= now
            for subscription in self.extended_subscriptions
        )

    @cached_property
    def premium_subscriptions(self) -> models.QuerySet[Subscription]:
        return self.subscription_set.filter(package__name="premium").order_by(
            "-expires"
        )

    @cached_property
    def support_subscriptions(self) -> models.QuerySet[Subscription]:
        return self.subscription_set.providing_support().order_by("-expires")

    @cached_property
    def backup_subscriptions(self) -> models.QuerySet[Subscription]:
        return self.subscription_set.filter(package__name="backup").order_by("-expires")

    @cached_property
    def donation_subscriptions(self) -> models.QuerySet[Subscription]:
        return self.subscription_set.filter(
            package__category=ServiceCategory.DONATE
        ).order_by("-expires")

    @cached_property
    def donation_subscription(self) -> Subscription | None:
        try:
            return self.donation_subscriptions[0]
        except IndexError:
            return None

    @property
    def donation_is_active(self) -> bool:
        subscription = self.donation_subscription
        return (
            self.is_donation
            and subscription is not None
            and subscription.enabled
            and subscription.expires >= timezone.now()
        )

    def get_donation_amount(self) -> Decimal:
        subscription = self.donation_subscription
        if subscription is None or not subscription.payment:
            return Decimal(0)
        payment = subscription.payment_obj
        if payment.amount_fixed and payment.requested_amount is not None:
            return payment.requested_amount
        return payment.amount

    def get_donation_payment_description(self) -> str:
        subscription = self.donation_subscription
        if subscription is None:
            return get_donation_package_verbose(0)
        return subscription.package.donation_payment_description

    @cached_property
    def latest_subscription(self) -> Subscription | None:
        try:
            return self.support_subscriptions[0]
        except IndexError:
            return None

    @cached_property
    def current_subscription(self) -> Subscription | None:
        if (
            self.latest_subscription is None
            or self.latest_subscription.expires < timezone.now()
        ):
            return None
        return self.latest_subscription

    @cached_property
    def listed_subscriptions(self) -> list[Subscription]:
        """Return packages with ongoing renewals or remaining paid entitlement."""
        prefetched: list[Subscription] | None = getattr(
            self, "prefetched_listed_subscriptions", None
        )
        if prefetched is not None:
            return prefetched
        return list(self.subscription_set.for_service_listing())

    @cached_property
    def enabled_subscriptions(self) -> models.QuerySet[Subscription]:
        return self.subscription_set.filter(enabled=True).order_by("-expires")

    @cached_property
    def expires(self):
        if self.latest_subscription is not None:
            return self.latest_subscription.expires
        return timezone.now()

    def _get_upgrade_subscription(self, package: Package) -> Subscription | None:
        for subscription in self.support_subscriptions:
            if subscription.can_upgrade_to(package):
                return subscription
        return None

    def get_suggestions(self) -> list[ServiceSuggestion]:
        result: list[ServiceSuggestion] = []
        if not self.support_subscriptions:
            result.append(
                (
                    "basic",
                    _("Basic support"),
                    _("Never get held back by a problem."),
                    _("Set priority for all your questions and reported bugs."),
                    "img/Support-Basic.svg",
                    _("Get support"),
                    None,
                )
            )

        if not self.hosted_subscriptions and not self.shared_subscriptions:
            if not self.premium_subscriptions:
                package = Package.objects.get(name="premium")
                subscription = self._get_upgrade_subscription(package)
                result.append(
                    (
                        package.name,
                        _("Upgrade to %s") % package
                        if subscription
                        else _("Premium support"),
                        _("Don’t wait with your work on hold."),
                        _("This guarantees you answers the NBD at the latest."),
                        "img/Support-Premium.svg",
                        _("Be premium"),
                        subscription.pk if subscription else None,
                    )
                )

            if not self.extended_subscriptions:
                package = Package.objects.get(name="extended")
                subscription = self._get_upgrade_subscription(package)
                result.append(
                    (
                        package.name,
                        _("Upgrade to %s") % package
                        if subscription
                        else _("Extended support"),
                        _("Don’t settle with Basic, get a worry-free package."),
                        _("We will manage upgrades for you."),
                        "img/Support-Plus.svg",
                        _("Stay updated"),
                        subscription.pk if subscription else None,
                    )
                )

            if not self.backup_subscriptions:
                result.append(
                    (
                        "backup",
                        _("Backup service"),
                        _("Cloud backups for self-hosted Weblate."),
                        _("No other subscription required."),
                        "img/Support-Backup.svg",
                        _("Back up daily"),
                        None,
                    )
                )
        for subscriptions in (self.hosted_subscriptions, self.shared_subscriptions):
            if not subscriptions:
                continue
            subscription = subscriptions[0]
            if upgrade_package := subscription.upgrade_package:
                result.append(
                    (
                        upgrade_package.name,
                        _("Upgrade to %s") % upgrade_package,
                        _("Increase service limits to translate more content."),
                        "",
                        "img/Support-Plus.svg",
                        _("Upgrade"),
                        subscription.pk,
                    )
                )
                break

        return result

    def update_status(self) -> None:
        if self.is_donation:
            return
        status = "community"
        package = Package.objects.get(name="community")
        if self.hosted_subscriptions.filter(expires__gt=timezone.now()).exists():
            status = "hosted"
            package = self.hosted_subscriptions.latest("expires").package
        elif self.shared_subscriptions.filter(expires__gt=timezone.now()).exists():
            status = "shared"
            package = self.shared_subscriptions.latest("expires").package
        elif self.premium_subscriptions.filter(expires__gt=timezone.now()).exists():
            status = "premium"
        elif self.extended_subscriptions.filter(expires__gt=timezone.now()).exists():
            status = "extended"
        elif self.basic_subscriptions.filter(expires__gt=timezone.now()).exists():
            status = "basic"

        if (
            status != self.status
            or package.limit_source_strings != self.limit_source_strings
            or package.limit_hosted_words != self.limit_hosted_words
            or package.limit_hosted_strings != self.limit_hosted_strings
        ):
            self.status = status
            self.limit_source_strings = package.limit_source_strings
            self.limit_hosted_words = package.limit_hosted_words
            self.limit_hosted_strings = package.limit_hosted_strings
            self.limit_languages = package.limit_languages
            self.limit_projects = package.limit_projects
            self.save(
                update_fields=[
                    "status",
                    "limit_source_strings",
                    "limit_hosted_words",
                    "limit_hosted_strings",
                    "limit_languages",
                    "limit_projects",
                ]
            )

    def has_paid_backup(self) -> bool:
        subscriptions = self.hosted_subscriptions | self.backup_subscriptions
        return subscriptions.filter(expires__gt=timezone.now()).exists()

    def create_backup(self) -> None:
        if (
            not self.backup_repository
            and self.has_paid_backup()
            and (last_report := self.last_report)
        ):
            self.create_backup_repository(last_report)

    def create_backup_repository(self, last_report: Report) -> None:
        """
        Configure backup repository.

        - create filesystem folders
        - store SSH key
        - create subaccount
        """
        dirname = str(uuid4())

        # Create folder and SSH key
        create_storage_folder(dirname, self, last_report)

        # Create account on the service
        data = create_storage_subaccount(dirname, self)

        self.backup_repository = generate_ssh_url(data)
        self.backup_box = settings.STORAGE_BOX
        self.backup_directory = dirname
        self.save(update_fields=["backup_repository", "backup_box", "backup_directory"])

    def get_limits(self):
        return {
            "hosted_words": self.limit_hosted_words,
            "hosted_strings": self.limit_hosted_strings,
            "source_strings": self.limit_source_strings,
            "projects": self.limit_projects,
            "languages": self.limit_languages,
        }

    def get_exceeded_limits(
        self, report: Report | None = None
    ) -> dict[str, dict[str, int]]:
        if report is None:
            report = self.last_report
        if report is None:
            return {}
        return {
            field: {"usage": usage, "limit": limit}
            for field in SERVICE_LIMIT_FIELDS
            if (limit := getattr(self, f"limit_{field}"))
            and (usage := getattr(report, field)) > limit
        }

    def check_in_limits(self, report: Report | None = None) -> bool:
        if report is None and self.last_report is None:
            return False
        return not self.get_exceeded_limits(report)

    @property
    def is_over_limits(self) -> bool:
        return self.status == "hosted" and bool(self.get_exceeded_limits())

    @property
    def limit_usage(self) -> list[dict[str, object]]:
        report = self.last_report
        if report is None:
            return []
        labels = {
            "hosted_words": _("Hosted words"),
            "hosted_strings": _("Hosted strings"),
            "source_strings": _("Source strings"),
            "projects": _("Projects"),
            "languages": _("Languages"),
        }
        return [
            {
                "label": labels[field],
                "usage": usage,
                "limit": limit,
                "exceeded": bool(limit and usage > limit),
            }
            for field in SERVICE_LIMIT_FIELDS
            if (limit := getattr(self, f"limit_{field}"))
            and (usage := getattr(report, field)) is not None
        ]

    def regenerate(self) -> None:
        self.secret = generate_secret()
        self.save(update_fields=["secret"])

    @cached_property
    def recent_reports(self) -> models.QuerySet[Report]:
        reports = self.report_set.all()
        if self.site_url_lock:
            reports = reports.filter(site_url=self.site_url)
        return reports.order_by("-timestamp")[:10]


DISCOVERY_ACTIVATION_CODE_AGE = timedelta(minutes=10)


class DiscoveryActivation(models.Model):
    code = models.CharField(
        max_length=100, unique=True, default=generate_discovery_activation_code
    )
    service = models.ForeignKey(Service, on_delete=models.CASCADE)
    state = models.CharField(max_length=400)
    expires = models.DateTimeField(db_index=True)
    used_at = models.DateTimeField(blank=True, null=True, db_index=True)

    class Meta:
        verbose_name = "Discovery activation"
        verbose_name_plural = "Discovery activations"

    def __str__(self) -> str:
        return f"{self.service_id}:{self.expires}"

    @classmethod
    def create_for_service(cls, service: Service, *, state: str) -> DiscoveryActivation:
        return cls.objects.create(
            service=service,
            state=state,
            expires=timezone.now() + DISCOVERY_ACTIVATION_CODE_AGE,
        )

    @classmethod
    def exchange(cls, code: str) -> DiscoveryActivation:
        with transaction.atomic():
            activation = cls.objects.select_for_update().get(code=code)
            if activation.used_at:
                raise ValidationError(_("Activation code has already been used."))
            if activation.expires < timezone.now():
                raise ValidationError(_("Activation code has expired."))
            activation.used_at = timezone.now()
            activation.save(update_fields=["used_at"])
        return activation


class SubscriptionQuerySet(models.QuerySet["Subscription"]):
    def customer_services(self) -> SubscriptionQuerySet:
        return self.filter(service__kind=ServiceKind.SERVICE)

    def donations(self) -> SubscriptionQuerySet:
        return self.filter(service__kind=ServiceKind.DONATION)

    def providing_support(self) -> SubscriptionQuerySet:
        return self.filter(
            Q(package__category__in=(ServiceCategory.DEDICATED, ServiceCategory.SHARED))
            | Q(package__name__in=("basic", "extended", "premium"))
        )

    def for_service_listing(self) -> SubscriptionQuerySet:
        return (
            self.filter(Q(enabled=True) | Q(expires__gt=timezone.now()))
            .select_related("package")
            .order_by("-expires")
        )

    def payment_lifecycle(self) -> SubscriptionQuerySet:
        return self.filter(enabled=True, reconstruction_id=None).filter(
            Q(payment__isnull=False)
            | Q(pk__in=HostedRecurringAuthority.objects.values("subscription_id"))
        )


class HostedCheckoutRelease(models.Model):
    """Terminal decision and latest accepted snapshot for one release UUID."""

    outcome = models.CharField(
        max_length=9, default="released", db_default="released", editable=False
    )

    release_id = models.UUIDField(primary_key=True)
    service = models.ForeignKey(Service, on_delete=models.PROTECT)
    billing = models.PositiveIntegerField()
    customer_id = models.PositiveBigIntegerField()
    workspace_id = models.UUIDField()
    reserved_at = models.DateTimeField()
    snapshot_at = models.DateTimeField()
    fingerprint = models.CharField(max_length=64)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    outcome__in=["released", "rejected", "activated", "published"]
                ),
                name="hosted_release_outcome",
            )
        ]

    def __str__(self) -> str:
        return f"Hosted release {self.billing} / {self.release_id}"


class HostedCheckoutActivation(models.Model):
    """Permanent authority boundary, independent of temporary rollout switches."""

    service = models.OneToOneField(Service, on_delete=models.PROTECT, primary_key=True)
    billing = models.PositiveIntegerField(unique=True)
    customer_id = models.PositiveBigIntegerField()
    workspace_id = models.UUIDField()
    activated_at = models.DateTimeField(auto_now_add=True)
    reason = models.TextField()
    evidence = models.JSONField()

    def __str__(self) -> str:
        return f"Hosted checkout {self.billing} / service {self.service_id}"

    def matches(self, service: Service) -> bool:
        return (
            self.service_id == service.pk
            and self.billing == service.hosted_billing
            and self.customer_id == service.customer_id
            and str(self.workspace_id) == service.hosted_snapshot.get("workspace_id")
        )


class HostedReconstruction(models.Model):
    """Last verified import, kept separately from replaceable Hosted snapshots."""

    service = models.OneToOneField(Service, on_delete=models.PROTECT, primary_key=True)
    billing = models.PositiveIntegerField(unique=True)
    evidence = models.JSONField()

    def __str__(self) -> str:
        return f"Hosted billing {self.billing} / service {self.service_id}"


SubscriptionManager = models.Manager.from_queryset(SubscriptionQuerySet)


class OperationalSubscriptions(SubscriptionManager):
    """Keep imported history out of reverse relations and operational workflows."""

    def get_queryset(self):
        return super().get_queryset().filter(reconstruction_id=None)


class Subscription(models.Model):  # ruff:ignore[too-many-public-methods]
    service = models.ForeignKey(Service, on_delete=models.deletion.PROTECT)
    payment = models.ForeignKey(
        Payment, on_delete=models.deletion.RESTRICT, blank=True, null=True
    )
    past_payments: models.ManyToManyField[Payment, SubscriptionPastPayment] = (
        models.ManyToManyField(
            Payment,
            through="SubscriptionPastPayment",
            blank=True,
            related_name="past_subscription_set",
        )
    )
    package = models.ForeignKey(Package, on_delete=models.deletion.PROTECT)
    created = models.DateTimeField(auto_now_add=True)
    expires = models.DateTimeField()
    hosted_starts_at = models.DateTimeField(null=True, editable=False)
    renewal_follow_up_dismissed_for = models.DateTimeField(blank=True, null=True)
    # For services, False marks termination and a new paid period starts fresh.
    # For donations, this tracks whether renewal is enabled. Current activity is
    # determined by the expiration date, not this flag alone.
    enabled = models.BooleanField(default=True, blank=True)

    reconstruction = models.ForeignKey(
        HostedReconstruction, null=True, editable=False, on_delete=models.PROTECT
    )
    operational = OperationalSubscriptions()
    objects = SubscriptionQuerySet.as_manager()

    class Meta:
        base_manager_name = "objects"
        verbose_name = "Customer’s subscription"
        verbose_name_plural = "Customer’s subscriptions"

    def __str__(self) -> str:
        return f"{self.package}: {self.service}"

    @transaction.atomic
    def save(  # type: ignore[override]
        self,
        *,
        force_insert: bool = False,
        force_update: bool = False,
        using=None,
        update_fields=None,
        deferred_until: datetime | None = None,
    ) -> None:
        previous = None
        if self.pk and (
            update_fields is None
            or {
                "expires",
                "package",
                "package_id",
                "service",
                "service_id",
            }.intersection(update_fields)
        ):
            previous = (
                Subscription.objects.select_for_update().filter(pk=self.pk).first()
            )
            # Renewing an enabled subscription extends its existing period.
            # Only a fresh settlement after termination resets activation.
            if (
                previous
                and not previous.enabled
                and deferred_until is not None
                and self.package.category == ServiceCategory.SHARED
            ):
                self.hosted_starts_at = deferred_until
                if update_fields is not None:
                    update_fields = {*update_fields, "hosted_starts_at"}
        super().save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )
        if previous:
            # A partial save can leave unrelated in-memory attributes stale.
            saved = (
                Subscription.objects.get(pk=self.pk)
                if update_fields is not None
                else self
            )
            saved.update_hosted_periods(previous, deferred_until)
        self.service.update_status()

    def get_absolute_url(self):
        return reverse("subscription-view", kwargs={"pk": self.pk})

    def update_hosted_periods(
        self, previous: Subscription, boundary: datetime | None
    ) -> None:
        if previous.service_id != self.service_id:
            from .hosted_entitlements import queue_service  # ruff: ignore[import-outside-top-level]

            queue_service(previous.service_id)
        periods = HostedPlanPeriod.objects.filter(subscription=self)
        if boundary is not None and not previous.enabled:
            # Settlement starts a fresh period. An enabled-only toggle, on
            # the other hand, must leave previously purchased periods intact.
            periods.delete()
        elif previous.package_id != self.package_id:
            if (
                boundary is None
                or boundary <= timezone.now()
                or previous.package.category != ServiceCategory.SHARED
                or self.package.category != ServiceCategory.SHARED
            ):
                periods.delete()
            elif previous.package.name.removesuffix(
                MONTHLY_SUFFIX
            ) != self.package.name.removesuffix(MONTHLY_SUFFIX):
                periods.filter(until__lte=timezone.now()).delete()
                # An expiry correction may already have capped the current
                # package at this boundary. Keep that package in force.
                periods.get_or_create(
                    until=boundary,
                    subscription=self,
                    defaults={"package": previous.package},
                )
        elif self.expires < previous.expires:
            # Preserve the package covering the corrected end, even when
            # the subscription already points at a later purchased plan.
            last = periods.filter(until__gte=self.expires).order_by("until").first()
            if last:
                periods.filter(until__gt=last.until).delete()
                if last.until != self.expires:
                    last.until = self.expires
                    last.save(update_fields=["until"])

    @cached_property
    def yearly_package(self):
        if self.package.name.endswith("-m"):
            return Package.objects.filter(name=self.package.name[:-2]).first()
        return None

    def active(self) -> bool:
        return self.expires >= timezone.now()

    @property
    def price(self) -> int:
        return self.package.price

    @cached_property
    def upgrade_package(self) -> Package | None:
        try:
            return self.upgrade_packages[0]
        except IndexError:
            return None

    @cached_property
    def upgrade_packages(self) -> list[Package]:
        packages = []
        for package_name in PACKAGE_UPGRADES.get(self.package.name, ()):
            try:
                package = Package.objects.get(name=package_name)
            except Package.DoesNotExist:
                continue
            if self.can_upgrade_to(package):
                packages.append(package)
        return packages

    def get_upgrade_remaining_days(self) -> int:
        remaining = self.expires - timezone.now()
        return max(ceil(remaining.total_seconds() / 86400), 0)

    def get_upgrade_period_days(self) -> int:
        repeat = self.package.get_repeat()
        if not repeat:
            return 0
        start = self.expires - get_period_delta(repeat)
        return max(
            (timezone.localdate(self.expires) - timezone.localdate(start)).days, 1
        )

    def can_upgrade_to(self, package: Package | None) -> bool:
        if package is None or package.hidden:
            return False
        repeat = self.package.get_repeat()
        return (
            self.enabled
            and self.active()
            and self.get_upgrade_remaining_days() > 0
            and bool(repeat)
            and repeat == package.get_repeat()
            and self.package.category == package.category
            and package.name in PACKAGE_UPGRADES.get(self.package.name, ())
            and package.price > self.package.price
            and not self.has_pending_hosted_change()
        )

    def has_pending_hosted_change(self) -> bool:
        if self.package.category != ServiceCategory.SHARED:
            return False
        now = timezone.now()
        return (self.hosted_starts_at is not None and self.hosted_starts_at > now) or (
            self.pk is not None
            and self.hostedplanperiod_set.filter(until__gt=now).exists()
        )

    def allows_new_package(self, package: Package) -> bool:
        """Prevent new purchases from replacing a paid active period with more limits."""
        if not self.enabled or not self.active():
            return True
        return (
            package.get_repeat() == self.package.get_repeat()
            and package.price <= self.package.price
        )

    @staticmethod
    def round_upgrade_price(price: Decimal) -> Decimal:
        return price.to_integral_value(rounding=ROUND_CEILING)

    def get_valid_upgrade_package(self, package: Package | None = None) -> Package:
        if package is None:
            package = self.upgrade_package
        if package is None or not self.can_upgrade_to(package):
            raise ValueError("Subscription can not be upgraded to this package")
        return package

    def get_prorated_upgrade_price(self, package: Package | None = None) -> Decimal:
        if package is None:
            package = self.upgrade_package
        if package is None or not self.can_upgrade_to(package):
            return Decimal(0)
        price_difference = Decimal(package.price - self.package.price)
        return round_decimal(
            price_difference
            * Decimal(self.get_upgrade_remaining_days())
            / Decimal(self.get_upgrade_period_days())
        )

    def get_upgrade_price(self, package: Package | None = None) -> Decimal:
        return self.round_upgrade_price(self.get_prorated_upgrade_price(package))

    def get_upgrade_unit_price(self, package: Package, currency: Currency) -> Decimal:
        price = self.get_prorated_upgrade_price(package)
        if currency == Currency.EUR:
            return self.round_upgrade_price(price)
        return self.round_upgrade_price(
            ExchangeRates.convert_from_eur(
                price, Currency(currency).label, timezone.localdate()
            )
        )

    def upgrade_requires_payment(self, package: Package | None = None) -> bool:
        package = self.get_valid_upgrade_package(package)
        return self.get_upgrade_price(package) >= MINIMUM_UPGRADE_PAYMENT

    @transaction.atomic
    def upgrade_without_payment(self, package: Package | None = None) -> None:
        # Recheck the schedule under the same lock used by paid upgrades.
        self.refresh_from_db(from_queryset=Subscription.objects.select_for_update())
        package = self.get_valid_upgrade_package(package)
        if self.upgrade_requires_payment(package):
            raise ValueError("Subscription upgrade requires payment")
        self.package = package
        self.save(update_fields=["package"])

    @cached_property
    def payment_obj(self) -> Payment:
        if self.payment is None:
            raise ValueError("Missing payment!")
        return self.payment

    def list_payments(self):
        past = set(self.past_payments.values_list("pk", flat=True))
        query = Q()
        if self.payment_id:
            query |= Q(pk=self.payment_id)
            query |= Q(repeat_id=self.payment_id)
        if past:
            query |= Q(pk__in=past)
            query |= Q(repeat_id__in=past)
        if not query.children:
            return Payment.objects.none()
        return Payment.objects.filter(query).distinct()

    def can_request_invoice(self) -> bool:
        """Allow invoice requests when renewal is due and not already invoiced."""
        return (
            bool(self.package.get_repeat())
            and not self.service.is_donation
            and self.expires <= timezone.now() + timedelta(days=60)
            and self.get_outstanding_renewal_invoice() is None
            and not self.has_accepted_renewal_payment()
        )

    def get_outstanding_renewal_invoice(self) -> Invoice | None:
        return next(self.get_outstanding_renewal_invoices(), None)

    def get_renewal_invoices(self) -> Generator[Invoice]:
        """Find invoices for the current renewal period regardless of payment state."""
        yield from self._get_renewal_invoices(accepted=None)

    def get_outstanding_renewal_invoices(self) -> Generator[Invoice]:
        yield from self._get_renewal_invoices(accepted=False)

    def has_accepted_renewal_payment(self) -> bool:
        """Check for an invoice payment awaiting subscription processing."""
        return next(self._get_renewal_invoices(accepted=True), None) is not None

    def _get_renewal_invoices(self, *, accepted: bool | None) -> Generator[Invoice]:
        start_date = get_subscription_invoice_start(self)
        # Match the local dates Django stores when assigning datetimes to DateField.
        package_ids = {self.package_id}
        package_filter = Q(invoiceitem__package=self.package)
        if self.enabled:
            package_filter &= Q(
                invoiceitem__end_date__in={
                    timezone.localdate(
                        self.expires + get_period_delta(self.package.get_repeat())
                    ),
                    timezone.localdate(
                        start_date
                        + get_period_delta(self.package.get_repeat())
                        - timedelta(days=1)
                    ),
                    timezone.localdate(
                        start_date + get_period_delta(self.package.get_repeat())
                    ),
                }
            )
        if yearly_package := self.yearly_package:
            package_ids.add(yearly_package.pk)
            yearly_filter = Q(invoiceitem__package=yearly_package)
            if self.enabled:
                yearly_filter &= Q(
                    invoiceitem__end_date__in={
                        timezone.localdate(
                            self.expires + get_period_delta(yearly_package.get_repeat())
                        ),
                        timezone.localdate(
                            start_date
                            + get_period_delta(yearly_package.get_repeat())
                            - timedelta(days=1)
                        ),
                        timezone.localdate(
                            start_date + get_period_delta(yearly_package.get_repeat())
                        ),
                    }
                )
            package_filter |= yearly_filter
        payment_filter = Q()
        if accepted is True:
            payment_filter = Q(paid_payment_set__state=Payment.ACCEPTED)
        elif accepted is False:
            payment_filter = Q(paid_payment_set__isnull=True, prepaid=False)
        invoices = Invoice.objects.filter(
            payment_filter,
            customer=self.service.customer,
            extra__subscription=self.pk,
            kind=InvoiceKind.INVOICE,
            fully_credited=False,
            correction_of=None,
        )
        if self.enabled:
            invoices = invoices.filter(
                invoiceitem__start_date=timezone.localdate(start_date)
            )
        invoices = (
            invoices.filter(package_filter)
            .exclude(extra__has_key="subscription_upgrade")
            .order_by("issue_date", "number")
            .distinct()
        )
        # The current payment already renewed this subscription. Excluding its
        # invoice by identity keeps the guard independent of payment transitions.
        if self.payment_id is not None:
            invoices = invoices.exclude(paid_payment_set__pk=self.payment_id)
        # MariaDB JSON comparisons also match numeric strings, which identify
        # new subscription purchases rather than renewals.
        for invoice in invoices.iterator():
            subscription_id = invoice.extra.get("subscription")
            if isinstance(subscription_id, int) and not isinstance(
                subscription_id, bool
            ):
                if not self.enabled:
                    if invoice.paid_payment_set.filter(
                        state=Payment.PROCESSED
                    ).exists():
                        continue
                    # A received payment must still block another renewal even
                    # when its invoice period is now in the past.
                    if invoice.paid_payment_set.filter(state=Payment.ACCEPTED).exists():
                        yield invoice
                        continue
                    if not any(
                        item.package_id in package_ids
                        and item.package is not None
                        and item.start_date is not None
                        and item.start_date == timezone.localdate(start_date)
                        and item.end_date
                        == item.start_date
                        + get_period_delta(item.package.get_repeat())
                        - timedelta(days=1)
                        for item in invoice.all_items
                    ):
                        continue
                yield invoice

    def send_notification(
        self, notification: str, *, audience: str = "both", event_id: int | None = None
    ) -> None:
        context = self.get_notification_context()
        if not self.service.is_donation and notification in {
            "payment_missing",
            "payment_expired",
            "payment_upcoming",
        }:
            invoices = list(self.get_renewal_invoices())
            if invoices:
                invoices = [
                    invoice for invoice in invoices if not invoice.uncollectible
                ]
                if not invoices or any(
                    not invoice.can_be_paid() for invoice in invoices
                ):
                    if audience != "both":
                        raise RuntimeError("Outstanding renewal invoice")
                    return
                invoice = invoices[0]
                context.update(
                    invoice=invoice,
                    outstanding_invoice=invoice,
                )
                if notification == "payment_upcoming":
                    renewal_invoice_ids = {item.pk for item in invoices}
                    context["upcoming_payment_invoices"] = [
                        upcoming
                        for upcoming in self.service.customer.get_upcoming_payment_invoices()
                        if upcoming.pk not in renewal_invoice_ids
                    ]
        if audience != "admin":
            if audience == "customer":
                context["renewal_event_id"] = event_id
            self.service.customer.send_notification(notification, **context)
        if audience == "customer":
            return
        with override("en"):
            send_notification(
                notification,
                settings.NOTIFY_SUBSCRIPTION,
                **context,
            )

    def get_notification_context(self) -> dict[str, Any]:
        if self.service.is_donation:
            return {"donation": self.service}
        return {"subscription": self}

    def uses_obsolete_subscription_skip(self) -> bool:
        return not self.service.is_donation

    def could_be_obsolete(self):
        if not self.uses_obsolete_subscription_skip():
            return False
        expires = timezone.now() + timedelta(days=3)
        return (
            self.package.name in {"basic", "extended", "premium"}
            and self.service.support_subscriptions.exclude(pk=self.pk)
            .filter(expires__gt=expires)
            .exists()
        )

    @property
    def is_expired(self) -> bool:
        return self.expires < timezone.now()

    def should_notify(self, timestamp: datetime) -> bool:
        delta = timestamp - self.expires
        extra_days = self.service.customer.upcoming_payment_notification_days
        days_before = -delta.days

        # Notify before payment
        if days_before in DEFAULT_UPCOMING_PAYMENT_NOTIFICATION_DAYS and (
            days_before != 31 or self.get_notification_period() == "y"
        ):
            return True
        # Additional customer-specific notification before payment
        if extra_days and days_before == extra_days:
            return True
        # Notify monthly after two months
        if delta.days > 60:
            return delta.days % 31 == 0
        # Notify weekly after the payment
        return delta.days > 0 and delta.days % 7 == 0

    def uses_payment_lifecycle(self) -> bool:
        if not self.service.is_hosted_workspace and hasattr(
            self.service, "hostedcheckoutactivation"
        ):
            return False
        return (
            self.reconstruction_id is None
            and (
                not self.service.is_hosted_workspace
                or HostedRecurringAuthority.objects.filter(
                    subscription=self, activation_id=self.service_id
                ).exists()
            )
            and (self.service.is_donation or bool(self.package.get_repeat()))
        )

    def get_recurring_payment_period(self) -> str:
        if self.service.is_donation:
            return self.payment_obj.recurring
        return self.package.get_repeat()

    def get_notification_period(self) -> str:
        if self.service.is_donation:
            try:
                return self.payment_obj.recurring or "y"
            except (Payment.DoesNotExist, ValueError):
                return ""
        return self.package.get_repeat()

    def get_renewal_amount(self) -> Decimal:
        if self.service.is_donation:
            return self.service.get_donation_amount()
        return Decimal(self.package.price)

    def get_renewal_extra(self) -> dict[str, int]:
        if self.service.is_donation:
            return {"donation_service": self.service_id}
        return {"subscription": self.pk}

    def get_expiry_summary_name(self) -> str:
        if self.service.is_donation:
            return (
                f"{self.service.customer}: "
                f"{self.service.get_donation_payment_description()}"
            )
        name = f"{self}"
        if self.service.note:
            name = f"{name} ({self.service.note})"
        return name

    def get_expiry_summary(self) -> tuple[str, list[str], datetime]:
        return (
            self.get_expiry_summary_name(),
            self.service.customer.get_notify_emails(),
            self.expires,
        )

    @classmethod
    def _create_invoice(  # ruff:ignore[too-many-parameters]
        cls,
        *,
        kind: InvoiceKind,
        customer: Customer,
        package: Package,
        customer_reference: str,
        customer_note: str = "",
        currency: Currency,
        extra: dict[str, Any],
        start_date: date | datetime | None = None,
        end_date: date | datetime | None = None,
        description: str = "",
        unit_price: Decimal | None = None,
    ) -> Invoice:
        invoice = Invoice.objects.create(
            customer=customer,
            extra=extra,
            vat_rate=customer.vat_rate,
            discount=customer.discount,
            customer_reference=customer_reference,
            customer_note=customer_note,
            kind=kind,
            currency=currency,
            category=package.category,
        )
        item: dict[str, Any] = {
            "package": package,
            "description": description,
            "start_date": start_date,
            "end_date": end_date,
        }
        if unit_price is not None:
            item["unit_price"] = unit_price
        invoice.invoiceitem_set.create(**item)
        if invoice.has_pdf:
            invoice.generate_files()
        return invoice

    @classmethod
    def new_subscription_invoice(  # ruff:ignore[too-many-parameters]
        cls,
        *,
        kind: InvoiceKind,
        customer: Customer,
        package: Package,
        currency: Currency = Currency.EUR,
        service: Service | None = None,
        customer_reference: str = "",
        customer_note: str = "",
        skip_intro: bool = False,
        allow_hidden: bool = False,
    ) -> Invoice:
        if package.hidden and not allow_hidden:
            msg = "Hidden packages are unavailable for new subscriptions."
            raise ValueError(msg)
        start_date = timezone.now()
        end_date = None
        if service:
            existing = (
                service.hosted_subscriptions
                if package.category == ServiceCategory.DEDICATED
                else service.shared_subscriptions
                if package.category == ServiceCategory.SHARED
                else None
            )
            if existing:
                subscription = existing[0]
                start_date = get_subscription_invoice_start(subscription)
                if repeat := package.get_repeat():
                    end_date = (
                        subscription.expires + get_period_delta(repeat)
                        if subscription.enabled
                        else start_date + get_period_delta(repeat) - timedelta(days=1)
                    )
        if end_date is None and (repeat := package.get_repeat()):
            end_date = start_date + get_period_delta(repeat) - timedelta(days=1)
        return cls._create_invoice(
            kind=kind,
            customer=customer,
            package=package,
            currency=currency,
            extra={
                "subscription": package.name,
                "service": service.pk if service else None,
                "start_date": start_date,
                "skip_intro": skip_intro,
            },
            customer_reference=customer_reference,
            customer_note=customer_note,
            description=package.verbose,
            start_date=start_date if end_date is not None else None,
            end_date=end_date,
        )

    def create_invoice(
        self,
        *,
        kind: InvoiceKind,
        package: Package | None = None,
        customer_reference: str = "",
        customer_note: str = "",
        hosted_renewal: bool = False,
    ) -> Invoice:
        if package is None:
            package = self.package
        elif package not in {self.package, self.yearly_package}:
            raise ValueError("Invalid renewal package")
        period = package.get_repeat()
        currency = CURRENCY_MAP_FROM_PAYMENT[self.payment_obj.currency]
        extra: dict[str, Any] = {"subscription": self.pk}
        if hosted_renewal:
            if (
                not self.service.is_hosted_workspace
                or self.service.customer.origin != HOSTED_ORIGIN
                or currency != Currency.EUR
                or package.category != ServiceCategory.SHARED
                or period not in {"m", "y"}
            ):
                raise ValueError("Invalid Hosted renewal")
            if self.service.hosted_renewal_blocked:
                raise ValueError("Invalid Hosted renewal")
            extra = {
                "hosted_renewal": True,
                "billing": self.service.hosted_billing,
                "service": self.service_id,
                "period": period,
            }
        start_date = get_subscription_invoice_start(self)
        end_date = (
            self.expires + get_period_delta(period)
            if self.enabled
            else start_date + get_period_delta(period) - timedelta(days=1)
        )
        return self._create_invoice(
            kind=kind,
            customer=self.service.customer,
            package=package,
            currency=currency,
            extra={**extra, "start_date": start_date},
            customer_reference=customer_reference,
            customer_note=customer_note,
            description=package.verbose,
            start_date=start_date,
            end_date=end_date,
        )

    def create_upgrade_invoice(
        self,
        *,
        kind: InvoiceKind,
        package: Package | None = None,
        customer_reference: str = "",
        customer_note: str = "",
    ) -> Invoice:
        package = self.get_valid_upgrade_package(package)
        if not self.upgrade_requires_payment(package):
            raise ValueError("Subscription upgrade does not need payment")
        currency = (
            Currency.EUR
            if self.payment_id is None and self.service.is_hosted_workspace
            else CURRENCY_MAP_FROM_PAYMENT[self.payment_obj.currency]
        )
        start_date = timezone.localdate()
        return self._create_invoice(
            kind=kind,
            customer=self.service.customer,
            package=package,
            currency=currency,
            extra={
                "subscription_upgrade": self.pk,
                "package": package.name,
            },
            customer_reference=customer_reference,
            customer_note=customer_note,
            start_date=start_date,
            end_date=timezone.localdate(self.expires),
            description=_("Upgrade to %s") % package,
            unit_price=self.get_upgrade_unit_price(package, currency),
        )

    def get_expected_payment_amount(self) -> Decimal:
        if self.service.is_donation:
            return self.get_renewal_amount()
        if discount := self.service.customer.discount:
            return round_money(
                Decimal(self.package.price)
                * Decimal(100 - discount.percents)
                / Decimal(100)
            )
        return Decimal(self.package.price)


class SubscriptionPastPayment(models.Model):
    subscription = models.ForeignKey(Subscription, on_delete=models.deletion.CASCADE)
    payment = models.ForeignKey(Payment, on_delete=models.deletion.RESTRICT)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("subscription", "payment"),
                name="unique_subscription_past_payment",
            )
        ]
        verbose_name = "Past subscription payment"
        verbose_name_plural = "Past subscription payments"

    def __str__(self) -> str:
        return f"{self.subscription}: {self.payment}"


def add_subscription_past_payments(
    subscription: Subscription, *payments: Payment
) -> None:
    if not payments:
        return
    SubscriptionPastPayment.objects.bulk_create(
        [
            SubscriptionPastPayment(subscription=subscription, payment=payment)
            for payment in payments
        ],
        ignore_conflicts=True,
    )


class ServiceActivity(models.Model):
    service = models.ForeignKey(
        Service, related_name="activity", on_delete=models.CASCADE
    )
    month = models.DateField()
    changes = models.PositiveBigIntegerField()

    class Meta:
        ordering = ["month"]
        verbose_name_plural = "Service activity"
        constraints = [
            models.UniqueConstraint(
                fields=("service", "month"), name="unique_service_activity_month"
            ),
            models.CheckConstraint(
                condition=Q(month__day=1), name="service_activity_month_start"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.service_id}: {self.month}: {self.changes}"


class HostedBillingAdministrator(models.Model):
    service = models.ForeignKey(
        Service, on_delete=models.CASCADE, related_name="hosted_administrators"
    )
    user = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    external_id = models.CharField(max_length=255)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("service", "external_id"),
                name="unique_hosted_service_administrator",
            )
        ]

    def __str__(self) -> str:
        return f"{self.service_id}: {self.external_id}"


class Report(models.Model):
    service = models.ForeignKey(Service, on_delete=models.deletion.CASCADE)
    site_url = models.URLField(default="")
    site_title = models.TextField(default="")
    version = models.TextField(default="")
    ssh_key = models.TextField(default="")
    users = models.IntegerField(default=0)
    projects = models.IntegerField(default=0)
    components = models.IntegerField(default=0)
    languages = models.IntegerField(default=0)
    source_strings = models.IntegerField(default=0)
    hosted_strings = models.IntegerField(default=0)
    hosted_words = models.IntegerField(default=0)
    timestamp = models.DateTimeField(default=timezone.now, editable=False)
    discoverable = models.BooleanField(default=False)

    class Meta:
        verbose_name = "Weblate report"
        verbose_name_plural = "Weblate reports"

    def __str__(self) -> str:
        return self.site_url

    def save(  # type: ignore[override]
        self,
        *,
        force_insert: bool = False,
        force_update: bool = False,
        using=None,
        update_fields=None,
    ) -> None:
        if self._state.adding:
            self.timestamp = timezone.now()
        self.site_url = normalize_site_url(self.site_url, allow_empty=True)
        super().save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )
        if not self.is_valid_site_url():
            self.create_locked_site_url_followup()
            return

        self.reconcile_expired_dedicated_followup()

        if self.service.status == "hosted" and (
            exceeded_limits := self.service.get_exceeded_limits(self)
        ):
            self.create_over_limit_followup(exceeded_limits)

        self.service.discoverable = bool(
            self.discoverable
            and self.site_url
            and self.site_url
            == normalize_site_url_for_lock(self.service.discovery_verified_url)
        )
        self.service.site_url = (
            normalize_site_url_for_lock(self.site_url)
            if self.service.site_url_lock
            else self.site_url
        )
        self.service.site_title = self.site_title
        self.service.site_version = self.version
        self.service.site_users = self.users
        self.service.site_projects = self.projects
        self.service.save(
            update_fields=[
                "discoverable",
                "site_url",
                "site_title",
                "site_version",
                "site_users",
                "site_projects",
            ]
        )

    def is_valid_site_url(self) -> bool:
        return not self.service.site_url_lock or normalize_site_url_for_lock(
            self.site_url
        ) == normalize_site_url_for_lock(self.service.site_url)

    def create_locked_site_url_followup(self) -> None:
        note = _("Locked URL mismatch: %(url)s") % {"url": self.site_url}
        CustomerFollowUp.objects.update_or_create(
            service=self.service,
            type=CustomerFollowUp.Type.LOCKED_SITE_URL,
            defaults={
                "customer": self.service.customer,
                "follow_up_at": timezone.now(),
                "note": note[:200],
                "details": {
                    "service_id": self.service_id,
                    "report_id": self.pk,
                    "locked_site_url": self.service.site_url,
                    "reported_site_url": self.site_url,
                },
            },
        )

    def create_over_limit_followup(
        self, exceeded_limits: dict[str, dict[str, int]]
    ) -> None:
        CustomerFollowUp.objects.update_or_create(
            service=self.service,
            type=CustomerFollowUp.Type.OVER_LIMIT,
            defaults={
                "customer": self.service.customer,
                "follow_up_at": timezone.now(),
                "details": {
                    "service_id": self.service_id,
                    "report_id": self.pk,
                    "site_url": self.site_url,
                    "exceeded_limits": exceeded_limits,
                },
            },
        )

    def reconcile_expired_dedicated_followup(self) -> None:
        latest_subscription = self.service.hosted_subscriptions.first()
        if latest_subscription is None:
            return

        current_time = timezone.now()
        if latest_subscription.expires > current_time:
            self.service.followups.filter(
                type=CustomerFollowUp.Type.EXPIRED_DEDICATED
            ).delete()
            return
        if latest_subscription.expires > current_time - DEDICATED_CONTRACT_GRACE_PERIOD:
            return

        CustomerFollowUp.objects.update_or_create(
            service=self.service,
            type=CustomerFollowUp.Type.EXPIRED_DEDICATED,
            defaults={
                "customer": self.service.customer,
                "follow_up_at": current_time,
                "details": {
                    "service_id": self.service_id,
                    "report_id": self.pk,
                    "site_url": self.site_url,
                    "contract_expired_at": latest_subscription.expires.isoformat(),
                },
            },
        )


class DiscoveryVerification(models.Model):
    service = models.OneToOneField(Service, on_delete=models.CASCADE, primary_key=True)
    report = models.OneToOneField(Report, on_delete=models.CASCADE)
    next_attempt = models.DateTimeField(default=timezone.now, db_index=True)

    def __str__(self) -> str:
        return str(self.report)


class Project(models.Model):
    service = models.ForeignKey(Service, on_delete=models.deletion.CASCADE)

    name = models.CharField(max_length=60, db_index=True)
    url = models.CharField(max_length=120)
    web = models.URLField()

    class Meta:
        verbose_name = "Weblate project"
        verbose_name_plural = "Weblate projects"

    def __str__(self) -> str:
        return f"{self.service.site_title}: {self.name}"


def get_packages() -> Generator[tuple[ServiceCategory, str, str, int, int]]:
    for limit, price in PACKAGES.items():
        name = PACKAGE_NAMES[limit]
        if limit >= DEDICATED_LIMIT:
            yield (
                ServiceCategory.DEDICATED,
                f"Weblate hosting ({name} strings, dedicated, yearly)",
                f"{DEDICATED_PREFIX}{name.lower()}",
                limit,
                price,
            )
        yield (
            ServiceCategory.SHARED,
            f"Weblate hosting ({name} strings, yearly)",
            f"{HOSTED_PREFIX}{name.lower()}",
            limit,
            price,
        )
        yield (
            ServiceCategory.SHARED,
            f"Weblate hosting ({name} strings, monthly)",
            f"{HOSTED_PREFIX}{name.lower()}{MONTHLY_SUFFIX}",
            limit,
            price // 10,
        )
    for verbose, name, price in SUPPORT_PACKAGES:
        yield (
            ServiceCategory.SUPPORT,
            verbose,
            name,
            0,
            price,
        )
    for reward, name in DONATION_REWARD_PACKAGE_NAMES.items():
        yield (
            ServiceCategory.DONATE,
            get_donation_package_verbose(reward),
            name,
            0,
            REWARD_LEVELS[reward],
        )


def sync_packages() -> list[str]:
    # Service.update_status needs this fallback even for a paid service.
    _, created = Package.objects.get_or_create(
        name="community",
        defaults={"price": 0, "hidden": True, "verbose": "Community support"},
    )
    output = ["Created community"] if created else []
    for category, verbose, name, limit, price in get_packages():
        created = False
        try:
            package = Package.objects.get(name=name)
        except Package.DoesNotExist:
            if name.endswith(MONTHLY_SUFFIX):
                packages = Package.objects.filter(name__endswith=MONTHLY_SUFFIX)
            else:
                packages = Package.objects.exclude(name__endswith=MONTHLY_SUFFIX)
            if limit:
                package, created = packages.get_or_create(
                    limit_hosted_strings=limit,
                    category=category,
                    defaults={
                        "verbose": verbose,
                        "name": name,
                        "price": price,
                    },
                )
            else:
                package, created = packages.get_or_create(
                    name=name,
                    category=category,
                    defaults={
                        "verbose": verbose,
                        "price": price,
                    },
                )
        if created:
            output.append(f"Created {verbose}")
        else:
            modified = False
            if package.verbose != verbose:
                output.append(f"Updating {package.verbose!r} -> {verbose!r}")
                package.verbose = verbose
                modified = True
            if package.name != name:
                output.append(f"Updating {verbose}: {package.name!r} -> {name!r}")
                package.name = name
                modified = True
            if package.category != category:
                output.append(
                    f"Updating {verbose} category: {package.category} -> {category.value}"
                )
                package.category = category
                modified = True
            if package.price != price:
                output.append(f"Updating {verbose}: {package.price!r} -> {price!r}")
                package.price = price
                modified = True
            if modified:
                package.save()
    for slug, (
        label,
        monthly_price,
        strings,
        languages,
        projects,
    ) in LEGACY_HOSTED_PACKAGES.items():
        for period, interval, price in (
            ("y", "yearly", monthly_price * 10),
            ("m", "monthly", monthly_price),
        ):
            name = hosted_plan_to_package(slug, period)
            defaults = {
                "category": ServiceCategory.SHARED,
                "verbose": f"Weblate hosting ({label}, {interval})",
                "price": price,
                "limit_source_strings": strings,
                "limit_languages": languages,
                "limit_projects": projects,
                "hidden": True,
            }
            package, created = Package.objects.get_or_create(
                name=name, defaults=defaults
            )
            if created:
                output.append(f"Created {package.verbose}")
                continue
            changes = {
                field: value
                for field, value in defaults.items()
                if getattr(package, field) != value
            }
            if changes:
                for field, value in changes.items():
                    setattr(package, field, value)
                package.save(update_fields=list(changes))
                output.append(f"Updating {name}: {', '.join(changes)}")
    return output


class HostedPlanPeriod(models.Model):
    """Package in force before an already settled future package change."""

    subscription = models.ForeignKey(Subscription, on_delete=models.CASCADE)
    package = models.ForeignKey(Package, on_delete=models.PROTECT)
    until = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["subscription", "until"], name="unique_hosted_period"
            )
        ]

    def __str__(self) -> str:
        return f"{self.subscription_id} / {self.package_id} / {self.until}"


class HostedEntitlementPublication(models.Model):
    """Keep billing revision history even when the source records disappear."""

    billing = models.PositiveIntegerField(primary_key=True)
    service_id = models.PositiveBigIntegerField(db_index=True)
    desired = models.JSONField()
    revision = models.PositiveBigIntegerField(default=1)
    acknowledged_revision = models.PositiveBigIntegerField(null=True)
    acknowledged_at = models.DateTimeField(null=True)
    status = models.CharField(max_length=32, default="pending")
    attempts = models.PositiveIntegerField(default=0)
    next_attempt = models.DateTimeField(null=True, db_index=True)
    lease_until = models.DateTimeField(null=True)
    diagnostic = models.CharField(max_length=200, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(revision__gt=0), name="positive_hosted_revision"
            )
        ]

    def __str__(self) -> str:
        return f"{self.billing} / {self.revision} / {self.status}"


class HostedConsentRevocation(models.Model):
    """Owner withdrawal before transfer, independent of immutable receipts."""

    activation = models.ForeignKey(HostedCheckoutActivation, on_delete=models.PROTECT)
    generation = models.PositiveIntegerField()
    payment_id = models.UUIDField()
    actor_id = models.PositiveBigIntegerField()
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("activation", "generation"), name="hosted_consent_revocation"
            )
        ]

    def __str__(self) -> str:
        return f"Revoked Hosted consent {self.payment_id}"


class HostedRecurringAuthority(models.Model):
    """The transfer survives checkout pauses and cancellation of individual mandates."""

    activation = models.OneToOneField(
        HostedCheckoutActivation, primary_key=True, on_delete=models.PROTECT
    )
    subscription = models.OneToOneField(
        Subscription, on_delete=models.PROTECT, related_name="hosted_renewal"
    )
    source = models.OneToOneField(Payment, null=True, on_delete=models.PROTECT)
    generation = models.PositiveIntegerField(default=1)
    disable_at = models.DateTimeField(null=True)
    created = models.DateTimeField(auto_now_add=True)
    reason = models.TextField()
    evidence = models.JSONField()

    def __str__(self) -> str:
        return f"Hosted renewal {self.pk}/{self.generation}"


class HostedRenewalAttempt(models.Model):
    """Reserve each provider UID before submitting a scheduled charge."""

    payment = models.OneToOneField(Payment, primary_key=True, on_delete=models.PROTECT)
    authority = models.ForeignKey(HostedRecurringAuthority, on_delete=models.PROTECT)
    generation = models.PositiveIntegerField()
    boundary = models.DateTimeField()
    number = models.PositiveIntegerField()
    submitted = models.DateTimeField(null=True)
    rejected_at = models.DateTimeField(null=True)
    withdrawn = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("authority", "generation", "boundary", "number"),
                name="hosted_renewal_attempt",
            )
        ]

    def __str__(self) -> str:
        return f"Hosted attempt {self.payment_id}"


class HostedRenewalEvent(models.Model):
    """Immutable transition evidence and unique notification claims."""

    authority = models.ForeignKey(HostedRecurringAuthority, on_delete=models.PROTECT)
    key = models.CharField(max_length=180)
    created = models.DateTimeField(auto_now_add=True)
    evidence = models.JSONField(default=dict)
    delivered = models.DateTimeField(null=True)
    customer_sent = models.DateTimeField(null=True)
    superseded = models.DateTimeField(null=True)
    failures = models.PositiveIntegerField(default=0)
    retry_at = models.DateTimeField(null=True)
    last_error = models.CharField(max_length=180, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("authority", "key"), name="hosted_renewal_event"
            )
        ]

        indexes = [
            models.Index(
                fields=["delivered", "superseded", "retry_at"], name="hosted_notice_due"
            )
        ]

    def __str__(self) -> str:
        return f"Hosted renewal {self.authority_id} {self.key}"


class HostedNoticeArchive(models.Model):
    """Retain the dispatched message until the CRM copy is complete."""

    event = models.OneToOneField(
        HostedRenewalEvent, primary_key=True, on_delete=models.PROTECT
    )
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT)
    content = models.TextField()
    details = models.JSONField()
    message = models.BinaryField()
    interaction = models.OneToOneField(
        "CRM.Interaction", null=True, on_delete=models.SET_NULL
    )
    completed = models.DateTimeField(null=True)
    failures = models.PositiveIntegerField(default=0)
    retry_at = models.DateTimeField(null=True)
    last_error = models.CharField(max_length=180, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["completed", "retry_at"], name="hosted_archive_due")
        ]

    def __str__(self) -> str:
        return f"Hosted notice archive {self.event_id}"
