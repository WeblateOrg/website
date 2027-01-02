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

import os.path
import re
import uuid
from datetime import timedelta
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from email.message import Message
from typing import TYPE_CHECKING, cast

from appconf import AppConf
from django.conf import settings
from django.contrib.auth.models import User
from django.core import serializers
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.files.base import ContentFile
from django.core.mail import EmailAlternative
from django.core.serializers.json import DjangoJSONEncoder
from django.core.validators import MaxValueValidator
from django.db import models, transaction
from django.urls import reverse
from django.utils import formats, timezone
from django.utils.functional import cached_property
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy, pgettext_lazy
from django_countries.fields import CountryField
from unidecode import unidecode

from weblate_web.conference_donations import CONFERENCE_DONATIONS_BY_ORIGIN
from weblate_web.const import (
    DEFAULT_UPCOMING_PAYMENT_NOTIFICATION_DAYS,
    MAX_UPCOMING_PAYMENT_NOTIFICATION_DAYS,
    SERVICE_RENEWAL_FOLLOW_UP_DAYS,
)
from weblate_web.utils import HOSTED_ORIGIN, get_site_url, hosted_id

from .mailboxes import mailbox_address
from .utils import (
    InvoiceEmailFormat,
    prepare_notification,
    send_notification,
    validate_email,
)
from .validators import (
    VAT_VALIDITY_DAYS,
    is_vies_transient_validation_error,
    validate_vatin,
    validate_vatin_offline,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from datetime import datetime

    from django_countries.fields import Country

    from weblate_web.hosted_cutover_merge import CutoverMerge
    from weblate_web.invoices.models import Invoice

SHORT_NAME_DISCARD = re.compile(r"[^a-zA-Z0-9_\s-]")
SHORT_NAME_SPACE = re.compile(r"[\s_-]+")
SHORT_NAME_SPLIT = re.compile(r"[,(-]")
THEPAY_REJECTION_REASONS = {
    "expired": gettext_lazy("The payment expired."),
    "preauth_cancelled": gettext_lazy("The payment preauthorization was cancelled."),
    "preauth_expired": gettext_lazy("The payment preauthorization expired."),
    "Payment error": gettext_lazy("Payment error"),
    "Payment cancelled": gettext_lazy("Payment cancelled"),
    "Recurring payment is no longer available": gettext_lazy(
        "Recurring payment is no longer available"
    ),
    "Recurring payment failed": gettext_lazy("Recurring payment failed"),
}

EU_VAT_RATES = {
    "BE": 21,
    "BG": 20,
    "CZ": 21,
    "DK": 25,
    "DE": 19,
    "EE": 20,
    "IE": 23,
    "GR": 24,
    "ES": 21,
    "FR": 20,
    "HR": 25,
    "IT": 22,
    "CY": 19,
    "LV": 21,
    "LT": 21,
    "LU": 17,
    "HU": 27,
    "MT": 18,
    "NL": 21,
    "AT": 20,
    "PL": 23,
    "PT": 23,
    "RO": 19,
    "SI": 22,
    "SK": 20,
    "FI": 24,
    "SE": 25,
}

VAT_COUNTRY_CODE_ALIASES = {
    "CHE": "CH",
    "EL": "GR",
    "XI": "GB",
}
VAT_RATE = 21
VAT_ISSUANCE_GRACE_DAYS = 30
DELETED_MAIL = re.compile(r"noreply\+[0-9]+@weblate.org")
PAYMENT_QUANTUM = Decimal("0.01")


def round_payment_amount(amount: Decimal | int) -> Decimal:
    """Round a fiat payment amount to cents."""
    return Decimal(amount).quantize(PAYMENT_QUANTUM, rounding=ROUND_HALF_UP)


def calculate_vat_amount(tax_basis: Decimal, vat_rate: int) -> Decimal:
    """Calculate VAT from a cent-denominated tax basis."""
    return round_payment_amount(tax_basis * Decimal(vat_rate) / Decimal(100))


def get_compliant_fixed_amount(
    requested_amount: Decimal | int, vat_rate: int
) -> tuple[Decimal, Decimal]:
    """Return the greatest compliant tax basis and gross not above requested."""
    requested = round_payment_amount(requested_amount)
    if not requested or vat_rate <= 0:
        return requested, requested
    sign = Decimal(-1) if requested < 0 else Decimal(1)
    requested = abs(requested)

    rate = Decimal(100 + vat_rate)
    tax_basis = (requested * Decimal(100) / rate).quantize(
        PAYMENT_QUANTUM, rounding=ROUND_FLOOR
    )

    def get_gross(candidate: Decimal) -> Decimal:
        return candidate + calculate_vat_amount(candidate, vat_rate)

    while get_gross(tax_basis) > requested:
        tax_basis -= PAYMENT_QUANTUM
    while get_gross(tax_basis + PAYMENT_QUANTUM) <= requested:
        tax_basis += PAYMENT_QUANTUM
    return sign * tax_basis, sign * get_gross(tax_basis)


class CustomerQuerySet(models.QuerySet["Customer", "Customer"]):
    def order(self) -> CustomerQuerySet:
        return self.order_by("name", "email", "pk")

    def for_owner(self, user: User) -> CustomerQuerySet:
        return self.filter(owners=user).distinct()

    def active(self) -> CustomerQuerySet:
        # ruff:ignore[import-outside-top-level]
        from weblate_web.models import ServiceKind

        return self.filter(
            service__kind=ServiceKind.SERVICE,
            service__subscription__reconstruction_id=None,
            service__subscription__expires__gte=timezone.now()
            - timedelta(days=4 * 365),
        ).distinct()


class CustomerFollowUpQuerySet(models.QuerySet["CustomerFollowUp", "CustomerFollowUp"]):
    def order(self) -> CustomerFollowUpQuerySet:
        return self.select_related(
            "customer", "service", "subscription__package"
        ).order_by("follow_up_at", "customer__name", "customer__email", "pk")

    def due(self) -> CustomerFollowUpQuerySet:
        return self.order().filter(follow_up_at__lte=timezone.now())

    def upcoming(self) -> CustomerFollowUpQuerySet:
        return self.order().filter(follow_up_at__gt=timezone.now())


class Customer(models.Model):
    class VatValidationState(models.IntegerChoices):
        UNKNOWN = 0, gettext_lazy("Unknown")
        VALID = 1, gettext_lazy("Valid")
        INVALID = 2, gettext_lazy("Invalid")

    vat = models.CharField(
        max_length=200,
        blank=True,
        null=True,
        default="",
        verbose_name=gettext_lazy("VAT ID"),
        help_text=gettext_lazy(
            "Include the country prefix for European Union VAT IDs. "
            "Leave blank if not applicable."
        ),
    )
    vat_validated = models.DateTimeField(blank=True, null=True, db_index=True)
    vat_validation_state = models.PositiveSmallIntegerField(
        choices=VatValidationState,
        default=VatValidationState.UNKNOWN,
        db_index=True,
    )
    vat_validation_error = models.JSONField(
        default=dict, blank=True, encoder=DjangoJSONEncoder
    )
    tax = models.CharField(
        max_length=200,
        blank=True,
        verbose_name=gettext_lazy("Company identification number"),
        help_text=gettext_lazy(
            "Please fill in your company registration number if it should "
            "appear on the invoice."
        ),
    )
    name = models.CharField(
        max_length=200,
        default="",
        verbose_name=gettext_lazy("Name"),
        help_text=gettext_lazy(
            "Company or individual name as it should appear on the invoice."
        ),
        db_index=True,
    )
    address = models.CharField(
        max_length=200,
        default="",
        verbose_name=gettext_lazy("Address"),
    )
    address_2 = models.CharField(
        max_length=200,
        default="",
        verbose_name=gettext_lazy("Additional address information"),
        blank=True,
    )
    city = models.CharField(
        max_length=200,
        default="",
        verbose_name=gettext_lazy("City"),
    )
    postcode = models.CharField(
        max_length=20,
        default="",
        verbose_name=gettext_lazy("Postcode"),
    )
    country = CountryField(
        default="",
        verbose_name=gettext_lazy("Country"),
    )
    email = models.EmailField(
        blank=True,
        max_length=190,
        validators=[validate_email],
        verbose_name=gettext_lazy("Billing e-mail"),
        help_text=gettext_lazy("Additional e-mail to receive billing notifications"),
    )
    contact_point = models.CharField(
        max_length=200,
        blank=True,
        verbose_name=gettext_lazy("Contact point"),
        help_text=gettext_lazy(
            "Person, team, or department to show as the invoice contact."
        ),
    )
    accounting_reference = models.CharField(
        max_length=200,
        blank=True,
        verbose_name=gettext_lazy("Accounting reference"),
        help_text=gettext_lazy(
            "Line-level accounting code for the customer's internal invoice "
            "processing, such as a cost center, project, internal order, or GL "
            "account. Separate from the customer reference or purchase order number."
        ),
    )
    invoice_email_format = models.CharField(
        max_length=4,
        choices=InvoiceEmailFormat,
        default=InvoiceEmailFormat.BOTH,
        db_default="both",
        verbose_name=gettext_lazy("Invoice email format"),
        help_text=gettext_lazy(
            "Choose the invoice files included in billing emails. With XML only, "
            "download payment receipts from your account."
        ),
    )
    upcoming_payment_notification_days = models.PositiveIntegerField(
        default=0,
        validators=[MaxValueValidator(MAX_UPCOMING_PAYMENT_NOTIFICATION_DAYS)],
        verbose_name=gettext_lazy("Additional upcoming payment notification"),
        help_text=format_lazy(
            gettext_lazy(
                "Number of days before the payment due date to send one extra "
                "upcoming payment notification, from 0 to {}. Set to 0 to use "
                "only default notifications."
            ),
            MAX_UPCOMING_PAYMENT_NOTIFICATION_DAYS,
        ),
    )
    origin = models.URLField(max_length=300)
    user_id = models.IntegerField()
    discount = models.ForeignKey(
        "invoices.Discount",
        on_delete=models.deletion.SET_NULL,
        blank=True,
        null=True,
    )
    end_client = models.CharField(
        max_length=200,
        default="",
        blank=True,
        verbose_name="End client name",
    )
    note = models.TextField(blank=True, verbose_name="Note")
    owners = models.ManyToManyField(
        User,
        blank=True,
        verbose_name=gettext_lazy("Account administrators"),
        help_text=gettext_lazy(
            "Account administrators have full control over this customer account. "
            "They can manage billing, services, and secrets. They can also add or "
            "remove other administrators. Only add people you trust."
        ),
    )
    created = models.DateTimeField(auto_now_add=True)

    zammad_id = models.IntegerField(default=0, editable=False)

    objects = CustomerQuerySet.as_manager()

    class Meta:
        verbose_name = "Customer"
        verbose_name_plural = "Customers"

    def __str__(self) -> str:
        if self.email:
            return f"{self.verbose_name} ({self.email})"
        return self.verbose_name

    def save(self, **kwargs) -> None:
        update_fields = kwargs.get("update_fields")
        validate_vat = update_fields is None or bool(
            {"vat", "country"} & set(update_fields)
        )

        if validate_vat and self.is_eu and self.vat:
            try:
                # This should be cached due to UI validation
                validate_vatin(self.vat, force=self.vat_recently_invalid)
            except ValidationError as error:
                if is_vies_transient_validation_error(error):
                    self._clear_vat_validation()
                else:
                    self._set_vat_invalid(error)
            else:
                self._set_vat_valid()
        elif validate_vat:
            self._clear_vat_validation()

        if validate_vat and update_fields is not None:
            kwargs["update_fields"] = (
                set(update_fields) | self._vat_validation_update_fields
            )

        super().save(**kwargs)

    def get_absolute_url(self) -> str:
        return reverse("crm:customer-detail", kwargs={"pk": self.pk})

    @property
    def _vat_validation_update_fields(self) -> set[str]:
        return {"vat_validated", "vat_validation_state", "vat_validation_error"}

    def _clear_vat_validation(self) -> None:
        self.vat_validated = None
        self.vat_validation_state = self.VatValidationState.UNKNOWN
        self.vat_validation_error = {}

    def _set_vat_valid(self) -> None:
        self.vat_validated = timezone.now()
        self.vat_validation_state = self.VatValidationState.VALID
        self.vat_validation_error = {}

    def _set_vat_invalid(self, error: ValidationError) -> None:
        self.vat_validated = timezone.now()
        self.vat_validation_state = self.VatValidationState.INVALID
        self.vat_validation_error = {
            "vat": str(self.vat),
            "code": str(error.code) if error.code else "",
            "message": str(error.message),
        }

    @property
    def verbose_name(self) -> str:
        if self.end_client:
            return f"{self.end_client} ({self.name})"
        if self.name:
            return self.name
        return f"Customer:{self.pk}"

    @property
    def short_filename(self) -> str:
        """Short customer name suitable for file names."""
        return SHORT_NAME_SPACE.sub(
            "_",
            SHORT_NAME_DISCARD.sub(
                "", SHORT_NAME_SPLIT.split(unidecode(self.name), 1)[0]
            ),
        ).strip("_")

    @property
    def country_code(self):
        country = cast("Country", self.country)
        if country and country.code:
            return country.code.upper()
        return None

    @property
    def legacy_address(self):
        if self.address_2:
            return f"{self.address} {self.address_2}"
        return self.address

    @property
    def legacy_city(self):
        if self.postcode:
            return f"{self.postcode} {self.city}"
        return self.city

    @property
    def vat_country_code(self):
        if self.vat:
            if hasattr(self.vat, "country_code"):
                return self.vat.country_code.upper()
            return self.vat[:2].upper()
        return None

    def clean_fields(self, exclude: Collection[str] | None = None) -> None:
        super().clean_fields(exclude=exclude)
        if exclude and "vat" in exclude:
            return
        if self.is_eu and self.vat:
            # Use the same normalization as django-vies for EU identifiers.
            self.vat = str(self.vat).upper().replace(" ", "")
            try:
                validate_vatin(self.vat)
            except ValidationError as error:
                raise ValidationError({"vat": error}) from error

    def clean(self) -> None:
        vat_country_code = self.vat_country_code
        country_code = self.country_code
        if vat_country_code:
            vat_country_code = VAT_COUNTRY_CODE_ALIASES.get(
                vat_country_code, vat_country_code
            )
        if self.is_eu and self.vat and vat_country_code != country_code:
            raise ValidationError(
                {"country": gettext_lazy("The country has to match your VAT code")}
            )
        if self.upcoming_payment_notification_days in {
            *DEFAULT_UPCOMING_PAYMENT_NOTIFICATION_DAYS - {31}
        }:
            raise ValidationError(
                {
                    "upcoming_payment_notification_days": gettext_lazy(
                        "Choose a day different from the default payment "
                        "notifications: 2 and 7."
                    )
                }
            )
        if self.upcoming_payment_notification_days == 31 and (
            self.service_set.donations()
            .filter(
                subscription__enabled=True,
                subscription__expires__gte=timezone.now(),
            )
            .exists()
            or any(
                subscription.package.get_repeat() == "y"
                for service in self.service_set.customer_services().prefetch_related(
                    "subscription_set__package"
                )
                for subscription in service.subscription_set.all()
            )
        ):
            raise ValidationError(
                {
                    "upcoming_payment_notification_days": gettext_lazy(
                        "Choose a day different from the default yearly payment "
                        "notification: 31."
                    )
                }
            )

    @property
    def is_conference_guest(self) -> bool:
        return self.origin in CONFERENCE_DONATIONS_BY_ORIGIN

    @property
    def is_empty(self) -> bool:
        if self.is_conference_guest:
            return not self.name
        return (
            not self.name
            or not self.address
            or not self.city
            or not self.postcode
            or not self.country
        )

    @property
    def is_eu(self) -> bool:
        return self.country_code in EU_VAT_RATES

    @property
    def is_eu_enduser(self) -> bool:
        return self.is_eu and not self.vat

    @property
    def has_valid_vat(self) -> bool:
        return bool(
            self.is_eu
            and self.vat
            and self.vat_validation_state == self.VatValidationState.VALID
        )

    @property
    def needs_vat(self) -> bool:
        return (
            not self.country_code
            or self.country_code == "CZ"
            or (self.is_eu and not self.has_valid_vat)
        )

    @property
    def vat_rate(self) -> int:
        if self.needs_vat:
            return VAT_RATE
        return 0

    def get_notify_emails(self) -> list[str]:
        mails = {self.email, *self.owners.values_list("email", flat=True)}
        return sorted(
            (mail for mail in mails if mail and not DELETED_MAIL.match(mail)),
            key=str.casefold,
        )

    @property
    def pending_owner_invitations(self):
        return self.owner_invitations.filter(
            status=CustomerOwnerInvitation.Status.PENDING,
            expires_at__gt=timezone.now(),
        ).order_by("email", "created")

    @cached_property
    def hosted_workspaces(self):
        return list(
            self.service_set.customer_services()
            .filter(hosted_billing__gt=0)
            .exclude(hosted_snapshot__has_key="historical_migration")
            .order()
        )

    @property
    def ordered_owners(self) -> models.QuerySet[User, User]:
        return self.owners.order_by("email", "username", "pk")

    def get_upcoming_payment_invoices(self) -> models.QuerySet[Invoice]:
        # ruff:ignore[import-outside-top-level]
        from weblate_web.invoices.models import InvoiceKind

        recent = timezone.now().date() - timedelta(days=31)
        return (
            self.invoice_set.filter(
                prepaid=False,
                correction_of=None,
                fully_credited=False,
                uncollectible=False,
            )
            .prefetch_related(
                "invoiceitem_set", "draft_payment_set", "paid_payment_set"
            )
            .exclude(paid_payment_set__state=Payment.PROCESSED)
            .exclude(draft_payment_set__state=Payment.PROCESSED)
            .filter(
                models.Q(
                    kind=InvoiceKind.INVOICE,
                )
                & (
                    models.Q(
                        paid_payment_set__state__in={
                            Payment.NEW,
                            Payment.PENDING,
                            Payment.REJECTED,
                        }
                    )
                    | models.Q(paid_payment_set=None)
                )
                | models.Q(
                    kind=InvoiceKind.PROFORMA,
                    issue_date__gte=recent,
                )
                & (
                    models.Q(
                        draft_payment_set__state__in={
                            Payment.NEW,
                            Payment.PENDING,
                            Payment.REJECTED,
                        }
                    )
                    | models.Q(draft_payment_set=None)
                )
            )
            .distinct()
            .order_by("-issue_date", "-number")[:10]
        )

    def send_notification(
        self,
        notification: str,
        invoice: Invoice | None = None,
        *,
        recipients: Sequence[str] | None = None,
        sent_by: User | None = None,
        invoice_attachment: InvoiceEmailFormat | None = None,
        **kwargs,
    ) -> None:
        # ruff:ignore[import-outside-top-level]
        from weblate_web.crm.models import Interaction

        if (
            notification == "payment_upcoming"
            and "upcoming_payment_invoices" not in kwargs
        ):
            kwargs["upcoming_payment_invoices"] = self.get_upcoming_payment_invoices()

        notification_recipients = (
            self.get_notify_emails()
            if recipients is None
            else sorted(set(recipients), key=str.casefold)
        )
        event_id = kwargs.pop("renewal_event_id", None)
        prepare = prepare_notification if event_id is not None else send_notification
        email = prepare(
            notification,
            notification_recipients,
            invoice=invoice,
            invoice_format=invoice_attachment
            or InvoiceEmailFormat(self.invoice_email_format),
            invoice_only=invoice_attachment is not None,
            **kwargs,
        )

        # Extract HTML content
        content = ""
        for alternative in email.alternatives:
            if (
                isinstance(alternative, (Message, EmailAlternative))
                and alternative.mimetype.startswith("text/html")
                and isinstance(alternative.content, str)
            ):
                content = alternative.content

        # Store interaction log
        attachment_filename = (
            f"{notification}-{self.short_filename}-"
            f"{timezone.localtime().date().isoformat()}.eml"
        )
        details = {
            "notification": notification,
            "recipients": list(notification_recipients),
            "subject": str(email.subject),
            "invoice": invoice.number if invoice else "",
            "attachment": attachment_filename,
        }
        if event_id is not None:
            from weblate_web.models import HostedNoticeArchive  # ruff: ignore[import-outside-top-level]

            # The caller's savepoint rolls this back if SMTP rejects the message.
            HostedNoticeArchive.objects.create(
                event_id=event_id,
                customer=self,
                details=details,
                content=content,
                message=email.message().as_bytes(),
            )
            if not notification_recipients or not email.send():
                raise RuntimeError("Notification not dispatched")
            return
        interaction = self.interaction_set.create(
            origin=Interaction.Origin.EMAIL,
            user=sent_by,
            summary=str(email.subject),
            content=content,
            details=details,
        )
        interaction.attachment.save(
            attachment_filename,
            ContentFile(email.message().as_bytes()),
        )

    def _reconcile_owner_invitations(self, user: User | None) -> None:
        # ruff:ignore[import-outside-top-level]
        from weblate_web.crm.models import Interaction

        now = timezone.now()
        owner_emails = {
            address
            for email in self.owners.exclude(email="").values_list("email", flat=True)
            if (address := mailbox_address(email)) is not None
        }
        retained_emails: set[str] = set()
        fulfilled: list[str] = []
        revoked: list[str] = []
        invitations = list(
            self.owner_invitations.select_for_update()
            .filter(status=CustomerOwnerInvitation.Status.PENDING)
            .order_by("-expires_at", "-created", "pk")
        )
        for invitation in invitations:
            address = mailbox_address(invitation.email)
            if address in owner_emails:
                invitation.status = CustomerOwnerInvitation.Status.FULFILLED_BY_STAFF
                fulfilled.append(str(invitation.pk))
            elif (
                address is None
                or invitation.expires_at <= now
                or address in retained_emails
            ):
                invitation.status = CustomerOwnerInvitation.Status.REVOKED
                revoked.append(str(invitation.pk))
            else:
                retained_emails.add(address)
                continue
            invitation.acted_at = now
            invitation.acted_by = user

        changed = [
            invitation
            for invitation in invitations
            if invitation.status != CustomerOwnerInvitation.Status.PENDING
        ]
        if not changed:
            return
        CustomerOwnerInvitation.objects.bulk_update(
            changed, ("status", "acted_at", "acted_by")
        )
        self.interaction_set.create(
            origin=Interaction.Origin.CUSTOMER_OWNER,
            summary="Reconciled account administrator invitations after merge",
            content=(
                f"Fulfilled {len(fulfilled)} and revoked {len(revoked)} account "
                "administrator invitations after merging customers."
            ),
            details={
                "action": "reconcile_invitations_after_merge",
                "fulfilled_invitations": fulfilled,
                "revoked_invitations": revoked,
            },
            user=user,
        )

    @transaction.atomic
    def merge(
        self,
        other: Customer,
        *,
        user: User | None = None,
        confirm_migration: bool = False,
        cutover: CutoverMerge | None = None,
    ) -> None:
        # ruff:ignore[import-outside-top-level]
        from weblate_web.crm.models import Interaction
        from weblate_web.hosted_merge import prepare_merge  # ruff: ignore[import-outside-top-level]

        migration = prepare_merge(
            other, self, user=user, confirmed=confirm_migration, cutover=cutover
        )
        other.payment_set.update(customer=self)
        other.invoice_set.update(customer=self)
        other.agreement_set.update(customer=self)
        other.service_set.update(customer=self)
        # prepare_merge locks both customers before archives and interactions.
        other.hostednoticearchive_set.update(customer=self)
        other.interaction_set.update(customer=self)
        other.followups.update(customer=self)
        other.owner_invitations.update(customer=self)
        if not migration:
            owners = list(other.owners.all())
            if owners:
                self.owners.add(*owners)
            self._reconcile_owner_invitations(user)
        interaction = self.interaction_set.create(
            origin=Interaction.Origin.MERGE,
            summary=f"Merged with {other.name} ({other.pk})",
            content=other.verbose_name,
            details={
                **migration,
                "merged_customer": other.verbose_name,
                "merged_customer_id": other.pk,
                "merged_customer_email": other.email,
                "merged_customer_end_client": other.end_client,
            },
            user=user,
        )
        interaction.attachment.save(
            f"customer-{other.pk}.json",
            ContentFile(serializers.serialize("json", [other])),
        )
        other.delete()

    @property
    def vat_recently_validated(self) -> bool:
        return (
            self.is_eu
            and self.vat_validation_state == self.VatValidationState.VALID
            and self.vat_validated is not None
            and self.vat_validated > timezone.now() - timedelta(days=VAT_VALIDITY_DAYS)
        )

    @property
    def vat_recently_invalid(self) -> bool:
        return (
            self.is_eu
            and self.vat_validation_state == self.VatValidationState.INVALID
            and self.vat_validated is not None
            and self.vat_validated > timezone.now() - timedelta(days=VAT_VALIDITY_DAYS)
            and self.vat_validation_error.get("vat") == str(self.vat)
        )

    def prepayment_validation(
        self, *, automated: bool = False, force: bool = False
    ) -> None:
        # ruff:ignore[import-outside-top-level]
        from weblate_web.crm.models import Interaction

        if not self.is_eu or not self.vat:
            return

        # Skip payment originated validation if we have validated recently
        if not force and not automated and self.vat_recently_validated:
            # Perform offline validation only
            validate_vatin_offline(self.vat)
            return
        if not force and automated and self.vat_recently_invalid:
            return

        previous_state = self.vat_validation_state
        try:
            validate_vatin(
                self.vat,
                force=force or (not automated and self.vat_recently_invalid),
            )
        except ValidationError as error:
            if is_vies_transient_validation_error(error):
                raise

            self._set_vat_invalid(error)
            self.save(update_fields=self._vat_validation_update_fields)
            if automated and previous_state == self.VatValidationState.VALID:
                self.interaction_set.create(
                    origin=Interaction.Origin.VIES,
                    summary=self.vat_validation_error["code"]
                    or self.vat_validation_error["message"],
                    content=self.vat_validation_error["message"],
                    details={
                        "automated": automated,
                        **self.vat_validation_error,
                    },
                )
            raise
        self._set_vat_valid()
        self.save(update_fields=self._vat_validation_update_fields)

    def validate_vat_for_issuance(self) -> ValidationError | None:
        """Validate reverse-charge eligibility before issuing an invoice."""
        if not (self.is_eu and self.country_code != "CZ" and self.vat):
            return None

        if self.vat_recently_validated:
            self.prepayment_validation()
            return None

        previously_valid = self.has_valid_vat
        previous_validation = self.vat_validated
        try:
            self.prepayment_validation(force=True)
        except ValidationError as error:
            if (
                is_vies_transient_validation_error(error)
                and previously_valid
                and previous_validation is not None
                and previous_validation
                >= timezone.now() - timedelta(days=VAT_ISSUANCE_GRACE_DAYS)
            ):
                return error
            raise
        return None

    def record_stale_vat_issuance(
        self, *, invoice: Invoice, user: User, warning: ValidationError
    ) -> None:
        """Record an invoice issued during a transient VIES outage."""
        # ruff:ignore[import-outside-top-level]
        from weblate_web.crm.models import Interaction

        self.interaction_set.create(
            origin=Interaction.Origin.VIES,
            summary=Interaction.VIES_OUTAGE_INVOICE_ISSUED,
            content="",
            details={
                "automated": False,
                "invoice": invoice.number,
                "invoice_id": str(invoice.pk),
                "vat": str(self.vat),
                "validated": self.vat_validated.isoformat()
                if self.vat_validated
                else None,
                "stale_validation_used": True,
                "code": str(warning.code) if warning.code else "",
                "issued_by": user.get_username(),
            },
            user=user,
        )


class CustomerFollowUp(models.Model):
    class Type(models.IntegerChoices):
        MANUAL = 1, gettext_lazy("Manual")
        DUPLICATE_PAYMENT = 2, gettext_lazy("Duplicate payment")
        LOCKED_SITE_URL = 3, gettext_lazy("Locked site URL")
        OVER_LIMIT = 4, gettext_lazy("Service over limits")
        EXPIRED_DEDICATED = 5, gettext_lazy("Expired dedicated service")
        ACTIVITY_DROP = 6, gettext_lazy("Activity drop")
        SERVICE_RENEWAL = 7, gettext_lazy("Service renewal")

    customer = models.ForeignKey(
        Customer, related_name="followups", on_delete=models.deletion.CASCADE
    )
    service = models.ForeignKey(
        "weblate_web.Service",
        related_name="followups",
        on_delete=models.deletion.CASCADE,
        blank=True,
        null=True,
    )
    subscription = models.OneToOneField(
        "weblate_web.Subscription",
        related_name="renewal_follow_up",
        on_delete=models.deletion.CASCADE,
        blank=True,
        null=True,
    )
    follow_up_at = models.DateTimeField(
        db_index=True,
        verbose_name=gettext_lazy("Follow-up date"),
        help_text=gettext_lazy("Date and time when this customer needs attention."),
    )
    note = models.CharField(
        max_length=200,
        blank=True,
        verbose_name=gettext_lazy("Follow-up note"),
        help_text=gettext_lazy("Short description of the next action."),
    )
    type = models.PositiveSmallIntegerField(
        choices=Type,
        default=Type.MANUAL,
        db_index=True,
        verbose_name=gettext_lazy("Follow-up type"),
    )
    details = models.JSONField(default=dict, blank=True, encoder=DjangoJSONEncoder)

    objects = CustomerFollowUpQuerySet.as_manager()

    class Meta:
        ordering = ["follow_up_at"]
        verbose_name = "Customer follow-up"
        verbose_name_plural = "Customer follow-ups"
        constraints = [
            models.UniqueConstraint(
                fields=("service", "type"),
                condition=models.Q(service__isnull=False, type=6),
                name="unique_activity_drop_followup_per_service",
            ),
            models.UniqueConstraint(
                fields=("service", "type"),
                condition=models.Q(service__isnull=False, type=3),
                name="unique_locked_site_url_followup_per_service",
            ),
            models.UniqueConstraint(
                fields=("service", "type"),
                condition=models.Q(service__isnull=False, type=4),
                name="unique_over_limit_followup_per_service",
            ),
            models.UniqueConstraint(
                fields=("service", "type"),
                condition=models.Q(service__isnull=False, type=5),
                name="unique_expired_dedicated_followup_per_service",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.customer}: {self.note or self.get_type_display()}"

    @property
    def is_activity_drop(self) -> bool:
        return self.type == self.Type.ACTIVITY_DROP

    @property
    def renewal_expires_at(self) -> datetime:
        return self.follow_up_at + timedelta(days=SERVICE_RENEWAL_FOLLOW_UP_DAYS)

    @property
    def display_note(self) -> str:
        if self.note:
            return self.note
        if self.type == self.Type.ACTIVITY_DROP:
            return gettext("Contact the customer to understand the activity decrease.")
        if self.type == self.Type.OVER_LIMIT:
            return gettext("Review usage and upgrade the dedicated instance.")
        if self.type == self.Type.EXPIRED_DEDICATED:
            return gettext(
                "Stop the dedicated instance because its support contract expired "
                "over two months ago."
            )
        if (
            self.type == self.Type.SERVICE_RENEWAL
            and self.subscription
            and self.service
        ):
            return gettext(
                "Contact the customer about renewing %(package)s for %(service)s "
                "before it expires on %(date)s."
            ) % {
                "package": self.subscription.package,
                "service": self.service.site_title
                or self.service.site_domain
                or f"#{self.service_id}",
                "date": formats.date_format(
                    timezone.localdate(self.renewal_expires_at)
                ),
            }
        return ""


RECURRENCE_CHOICES = [
    ("y", gettext_lazy("Annual")),
    ("b", gettext_lazy("Biannual")),
    ("q", gettext_lazy("Quarterly")),
    ("m", gettext_lazy("Monthly")),
    ("", gettext_lazy("One-time")),
]


class PaymentQuerySet(models.QuerySet["Payment", "Payment"]):
    def order(self) -> PaymentQuerySet:
        return self.order_by("-created", "description", "uuid")


class CustomerOwnerInvitation(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", gettext_lazy("Pending")
        ACCEPTED = "accepted", gettext_lazy("Accepted")
        REVOKED = "revoked", gettext_lazy("Revoked")
        DELIVERY_FAILED = "delivery_failed", gettext_lazy("Delivery failed")
        FULFILLED_BY_STAFF = "fulfilled_by_staff", gettext_lazy("Fulfilled by staff")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    customer = models.ForeignKey(
        Customer, on_delete=models.CASCADE, related_name="owner_invitations"
    )
    email = models.EmailField()
    invited_by = models.ForeignKey(
        User,
        null=True,
        on_delete=models.SET_NULL,
        related_name="customer_owner_invitations",
    )
    status = models.CharField(
        max_length=20, choices=Status, default=Status.PENDING, db_index=True
    )
    created = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    acted_at = models.DateTimeField(null=True, blank=True)
    acted_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="acted_customer_owner_invitations",
    )

    class Meta:
        ordering = ("-created", "pk")

    def __str__(self) -> str:
        return f"{self.email} → {self.customer}"


class Payment(models.Model):
    NEW = 1
    PENDING = 2
    REJECTED = 3
    ACCEPTED = 4
    PROCESSED = 5
    CANCELLED = 6

    VAT_VALIDATION_FAILURE = "vat_validation"
    RECURRING_AUTHORIZATION_FAILURE = "recurring_authorization_unavailable"
    RECURRING_ATTEMPT_LIMIT = 3
    RECURRING_ATTEMPTS_EXHAUSTED = "recurring_attempts_exhausted"

    CURRENCY_EUR = 0
    CURRENCY_BTC = 1
    CURRENCY_USD = 2
    CURRENCY_CZK = 3
    CURRENCY_GBP = 4

    uuid = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    amount = models.DecimalField(decimal_places=2, max_digits=12)
    requested_amount = models.DecimalField(
        blank=True, decimal_places=2, max_digits=12, null=True
    )
    currency = models.IntegerField(
        choices=(
            (CURRENCY_EUR, "EUR"),
            (CURRENCY_BTC, "BTC"),
            (CURRENCY_USD, "USD"),
            (CURRENCY_CZK, "CZK"),
            (CURRENCY_GBP, "GBP"),
        ),
        default=CURRENCY_EUR,
    )
    description = models.TextField()
    recurring = models.CharField(
        choices=RECURRENCE_CHOICES, default="", blank=True, max_length=10
    )
    created = models.DateTimeField(auto_now_add=True)
    state = models.IntegerField(
        choices=[
            (NEW, pgettext_lazy("Payment state", "New payment")),
            (PENDING, pgettext_lazy("Payment state", "Awaiting payment")),
            (REJECTED, pgettext_lazy("Payment state", "Payment rejected")),
            (ACCEPTED, pgettext_lazy("Payment state", "Payment accepted")),
            (PROCESSED, pgettext_lazy("Payment state", "Payment processed")),
            (CANCELLED, pgettext_lazy("Payment state", "Cancelled")),
        ],
        db_index=True,
        default=NEW,
    )
    backend = models.CharField(max_length=100, default="", blank=True)
    # Payment details from the gateway
    details = models.JSONField(default=dict, blank=True, encoder=DjangoJSONEncoder)
    # Payment extra information from the origin
    extra = models.JSONField(default=dict, blank=True, encoder=DjangoJSONEncoder)
    customer = models.ForeignKey(Customer, on_delete=models.deletion.PROTECT)
    repeat = models.ForeignKey(
        "Payment", on_delete=models.deletion.PROTECT, null=True, blank=True
    )
    invoice = models.CharField(max_length=20, blank=True, default="")
    draft_invoice = models.ForeignKey(
        "invoices.Invoice",
        on_delete=models.deletion.PROTECT,
        blank=True,
        null=True,
        related_name="draft_payment_set",
    )
    paid_invoice = models.ForeignKey(
        "invoices.Invoice",
        on_delete=models.deletion.PROTECT,
        blank=True,
        null=True,
        related_name="paid_payment_set",
    )
    amount_fixed = models.BooleanField(blank=True, default=False)
    start = models.DateField(blank=True, null=True)
    end = models.DateField(blank=True, null=True)
    card_info = models.JSONField(default=dict, blank=True)

    objects = PaymentQuerySet.as_manager()

    class Meta:
        ordering = ["-created"]
        verbose_name = "Payment"
        verbose_name_plural = "Payments"

    def __str__(self) -> str:
        return f"payment:{self.pk}"

    def save(  # type: ignore[override]
        self,
        *,
        force_insert: bool = False,
        force_update: bool = False,
        using=None,
        update_fields=None,
    ) -> None:
        if self._state.adding:
            if self.currency != self.CURRENCY_BTC:
                self.amount = round_payment_amount(self.amount)
            if self.amount_fixed and self.requested_amount is None:
                self.requested_amount = self.amount
            if self.state == self.NEW:
                self.normalize_fixed_amount()
        super().save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )

    def get_absolute_url(self):
        return reverse("payment", kwargs={"pk": self.pk})

    @property
    def hosted_payment_blocked(self) -> bool:
        return self.is_hosted_payment_blocked(lock=False)

    def is_hosted_payment_blocked(self, *, lock: bool) -> bool:
        from weblate_web.hosted_checkout import (  # ruff:ignore[import-outside-top-level]
            marked,
            targets_activation,
            valid_payment,
        )
        from weblate_web.hosted_entitlements import legacy_renewal_blocked  # ruff: ignore[import-outside-top-level]
        from weblate_web.invoices.models import HostedRenewalValidationError  # ruff: ignore[import-outside-top-level]

        if marked(self):
            return not valid_payment(self, lock=lock)
        renewal = self.extra.get("hosted_renewal") is True
        invoice = self.draft_invoice
        if invoice and invoice.extra.get("hosted_renewal") is True:
            # Old links may not carry the original invoice metadata.
            try:
                invoice.validate_hosted_renewal_payment(self)
            except HostedRenewalValidationError:
                return True
            return invoice.hosted_renewal_blocked
        if renewal and invoice:
            return True
        # Initial Hosted purchases omit the key. An explicit null is invalid.
        raw_billing = self.extra.get("billing", ...)
        if not renewal and (
            self.customer.origin != HOSTED_ORIGIN or raw_billing is ...
        ):
            return raw_billing is ... and targets_activation(self)
        billing = hosted_id(raw_billing, historical=not renewal)
        return billing is None or legacy_renewal_blocked(None, billing)

    def normalize_fixed_amount(self) -> None:
        """Recalculate a new fixed payment from the originally requested amount."""
        if (
            not self.amount_fixed
            or self.currency == self.CURRENCY_BTC
            or self.draft_invoice_id
            or self.paid_invoice_id
        ):
            return
        requested = round_payment_amount(
            self.amount if self.requested_amount is None else self.requested_amount
        )
        self.requested_amount = requested
        if self.customer.needs_vat:
            self.amount = get_compliant_fixed_amount(requested, self.customer.vat_rate)[
                1
            ]
        else:
            self.amount = requested

    def get_reject_reason(self) -> str:
        if self.details.get("failure_code") == self.VAT_VALIDATION_FAILURE:
            if failure_detail := self.details.get("failure_detail"):
                return gettext(
                    "The VAT ID could not be validated, so the recurring payment was "
                    "not attempted. Validation service response: {}"
                ).format(failure_detail)
            return gettext(
                "The VAT ID could not be validated, so the recurring payment was not attempted."
            )
        reason = str(self.details.get("reject_reason") or "")
        if self.backend.startswith("thepay2-"):
            return str(THEPAY_REJECTION_REASONS.get(reason, reason))
        return reason

    @property
    def has_unavailable_recurring_authorization(self) -> bool:
        return self.details.get("failure_code") == self.RECURRING_AUTHORIZATION_FAILURE

    @property
    def is_final_recurring_attempt(self) -> bool:
        return (
            self.has_unavailable_recurring_authorization
            or self.details.get("recurring_attempt", 0) >= self.RECURRING_ATTEMPT_LIMIT
        )

    @transaction.atomic
    def disable_recurring(self, child: Payment, *, reason: str, failed: bool) -> None:
        from weblate_web.crm.models import Interaction  # ruff:ignore[import-outside-top-level]

        recurring, details = (
            Payment.objects.select_for_update()
            .values_list("recurring", "details")
            .get(pk=self.pk)
        )
        if not recurring:
            return
        self.details = {**details, "disabled_recurring_period": recurring}
        self.recurring = ""
        self.save(update_fields=["recurring", "details"])
        if reason == self.RECURRING_AUTHORIZATION_FAILURE:
            content = "The payment provider reported that the saved authorization is no longer available."
        else:
            content = f"Automatic renewal reached its limit of {self.RECURRING_ATTEMPT_LIMIT} failed attempts."
        self.customer.interaction_set.create(
            origin=Interaction.Origin.MANUAL_NOTE,
            summary="Automatic renewal disabled",
            content=content,
            details={
                "reason": reason,
                "payment_id": str(self.pk),
                "failed_payment_id" if failed else "child_payment_id": str(child.pk),
            },
        )

    @property
    def recurring_period_for_settlement(self) -> str:
        return self.recurring or str(self.details.get("disabled_recurring_period", ""))

    @property
    def is_under_settlement_review(self) -> bool:
        return bool(self.details.get("settlement_review"))

    @property
    def is_waiting_for_user(self):
        """Whether payment is waiting for user action."""
        return (
            self.state in {self.NEW, self.PENDING}
            and not self.is_under_settlement_review
        )

    @cached_property
    def invoice_filename(self) -> str:
        return f"{self.invoice}.pdf"

    @cached_property
    def invoice_full_filename(self):
        return os.path.join(
            settings.PAYMENT_FAKTURACE,
            "proforma" if self.state == self.PENDING else "pdf",
            self.invoice_filename,
        )

    @cached_property
    def invoice_filename_valid(self):
        return os.path.exists(self.invoice_full_filename)

    def get_amount_display(self):
        if self.currency == self.CURRENCY_BTC:
            return self.amount / Decimal(100000000)
        return self.amount

    @property
    def amount_was_adjusted(self) -> bool:
        return (
            self.requested_amount is not None
            and self.currency != self.CURRENCY_BTC
            and round_payment_amount(self.requested_amount)
            != round_payment_amount(self.amount)
        )

    @property
    def vat_amount(self) -> Decimal:
        amount = round_payment_amount(self.amount)
        if self.customer.needs_vat and not self.amount_fixed:
            return amount + calculate_vat_amount(amount, self.customer.vat_rate)
        return amount

    @property
    def vat_amount_minor(self) -> int:
        """Charged fiat amount in minor currency units."""
        return int(self.vat_amount * 100)

    @property
    def amount_without_vat(self) -> Decimal:
        if self.paid_invoice and self.paid_invoice.correction_of_id:
            return self.paid_invoice.total_amount_no_vat
        if self.customer.needs_vat and self.amount_fixed:
            tax_basis, _gross = get_compliant_fixed_amount(
                self.amount, self.customer.vat_rate
            )
            return tax_basis
        return round_payment_amount(self.amount)

    def get_payment_url(self) -> str:
        return get_site_url("payment", strip_language=False, pk=self.pk)

    def get_complete_url(self) -> str:
        return get_site_url("payment-complete", strip_language=False, pk=self.pk)

    def is_backend_valid(self) -> bool:
        try:
            self.get_payment_backend_class()
        except KeyError:
            return False
        return True

    def get_payment_backend_class(self):
        from .backends import get_backend  # ruff:ignore[import-outside-top-level]

        return get_backend(self.backend)

    def get_payment_backend(self):
        return self.get_payment_backend_class()(self)

    def masked_card(self) -> str:
        number = (
            self.card_info.get("number") if isinstance(self.card_info, dict) else None
        )
        if (
            isinstance(number, str)
            and number[-4:].isascii()
            and number[-4:].isdigit()
            and len(number) >= 4
        ):
            return f"•••• {number[-4:]}"
        return ""

    def get_card_number(self) -> str:
        if self.card_info:
            card_number = self.card_info["number"]
            return " ".join(
                [card_number[i : i + 4] for i in range(0, len(card_number), 4)]
            )
        return ""

    def get_payment_description(self) -> str:
        if not self.is_backend_valid():
            backend_name = self.backend
        else:
            backend_name = self.get_payment_backend_class().verbose
        if self.card_info:
            return f"{backend_name} ({self.get_card_number()})"
        return backend_name

    def repeat_payment(
        self,
        skip_previous: bool = False,
        amount: Decimal | int | None = None,
        extra: dict[str, int] | None = None,
        **kwargs,
    ):
        if self.state == self.CANCELLED:
            return False
        # Check if backend is still valid
        try:
            self.get_payment_backend_class()
        except KeyError:
            return False

        with transaction.atomic():
            # Check for failed payments
            previous = Payment.objects.filter(repeat=self)
            if not skip_previous and previous.exists():
                failures = previous.filter(state=Payment.REJECTED)
                try:
                    last_good = previous.filter(state=Payment.PROCESSED).order_by(
                        "-created"
                    )[0]
                except IndexError:
                    pass
                else:
                    failures = failures.filter(created__gt=last_good.created)
                if failures.count() >= self.RECURRING_ATTEMPT_LIMIT:
                    return False

            # Create new payment object
            if extra is None:
                extra = {**self.extra, **kwargs}
            repeated_amount = self.amount if amount is None else Decimal(amount)
            requested_amount = None
            if self.amount_fixed:
                requested_amount = (
                    self.requested_amount if amount is None else repeated_amount
                )
                repeated_amount = requested_amount or repeated_amount
            return Payment.objects.create(
                amount=repeated_amount,
                requested_amount=requested_amount,
                backend=self.backend,
                currency=self.currency,
                description=self.description,
                recurring="",
                customer=self.customer,
                amount_fixed=self.amount_fixed,
                repeat=self,
                extra=extra,
            )

    def trigger_recurring(self) -> None:
        """Trigger recurring payment."""
        # ruff:ignore[import-outside-top-level]
        from weblate_web.models import process_payment

        # Initiate the payment
        with transaction.atomic():
            backend = self.get_payment_backend()
            result = backend.initiate(
                None, self.get_payment_url(), self.get_complete_url()
            )
        if result is not None:
            raise ValueError(f"Recurring backend did not complete: {result}")
        # Collect payment information
        with transaction.atomic():
            backend = self.get_payment_backend()
            if backend.payment.state == self.PENDING:
                backend.complete(None)

        # Refresh from the database as initial/complete fetch a copy for select_for_update
        self.refresh_from_db()

        if self.state != self.ACCEPTED:
            return

        # Process payment
        with transaction.atomic():
            process_payment(self)


class ThePayNotification(models.Model):
    # An independent row lets notification writes commit while the worker holds
    # the payment lock during settlement.
    payment_id = models.UUIDField(primary_key=True)
    revision = models.UUIDField(default=uuid.uuid4)
    ready_at = models.DateTimeField(db_index=True)
    legacy_language = models.CharField(max_length=32, blank=True)

    def __str__(self) -> str:
        return str(self.payment_id)

    @classmethod
    def enqueue(cls, payment_id: uuid.UUID, *, legacy_language: str = "") -> None:
        cls.objects.update_or_create(
            payment_id=payment_id,
            defaults={
                "revision": uuid.uuid4(),
                "ready_at": timezone.now(),
                "legacy_language": legacy_language,
            },
        )


class PaymentConf(AppConf):
    DEBUG = False
    SECRET = None
    FAKTURACE = None
    THEPAY_MERCHANTID = None
    THEPAY_ACCOUNTID = None
    THEPAY_PASSWORD = None
    THEPAY_DATAAPI = None
    FIO_TOKEN = None

    def configure_secret(self, value: str | None) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ImproperlyConfigured(
                "PAYMENT_SECRET must be configured with a non-empty value."
            )
        return value

    class Meta:
        prefix = "PAYMENT"
