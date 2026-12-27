# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Authority, offers and invoice validation for manual Hosted purchases."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.translation import gettext_lazy as _

from weblate_web.categories import ServiceCategory
from weblate_web.hosted_association import (
    HostedAssociationConflict,
    has_billing_alias,
    reconstructed_billings,
)
from weblate_web.hosted_entitlements import Entitlement, calculate_entitlement, enabled
from weblate_web.hosted_obligations import renewal_obligations
from weblate_web.hosted_reconciliation import unpaid_invoices
from weblate_web.invoices.models import (
    CURRENCY_MAP,
    Currency,
    HostedRenewalValidationError,
    Invoice,
    InvoiceKind,
)
from weblate_web.models import (
    ExternalSyncState,
    HostedCheckoutActivation,
    HostedEntitlementPublication,
    HostedReconstruction,
    Package,
    Service,
    ServiceKind,
    Subscription,
    get_period_delta,
)
from weblate_web.packages import PACKAGE_HOSTED_PLANS
from weblate_web.payments.models import Payment
from weblate_web.utils import hosted_id

if TYPE_CHECKING:
    from django.utils.functional import Promise


@dataclass(frozen=True)
class Authority:
    state: str
    subscription: Subscription | None = None

    @property
    def available(self) -> bool:
        return self.state in {"external", "reserved"}


def authority(
    service: Service, *, financial: bool = False, settling: bool = False
) -> Authority:
    """Check availability. Financial actions must also check shared payment tags."""
    billing = service.hosted_billing
    snapshot = service.hosted_snapshot
    mode = snapshot.get("payment_mode")
    reservation = snapshot.get("website_checkout_service")
    invalid = Authority("inconsistent")
    waiting = Authority("transitioning")
    if (
        not billing
        or service.kind != ServiceKind.SERVICE
        or ExternalSyncState.objects.filter(key=f"hosted-deleted-{billing}").exists()
    ):
        return invalid
    publication = HostedEntitlementPublication.objects.filter(pk=billing).first()
    activation = HostedCheckoutActivation.objects.filter(
        Q(service=service) | Q(billing=billing)
    ).first()
    if reservation is not None and reservation != service.pk:
        return invalid
    if not activation:
        if publication or reservation or enabled(service.pk, billing):
            return waiting
        return Authority("local") if mode == "local" or not snapshot else invalid
    return activated_authority(
        service,
        activation,
        publication,
        financial=financial or settling,
        settling=settling,
    )


def activated_authority(
    service: Service,
    activation: HostedCheckoutActivation,
    publication: HostedEntitlementPublication | None,
    *,
    financial: bool,
    settling: bool,
) -> Authority:
    billing = service.hosted_billing
    snapshot = service.hosted_snapshot
    invalid = Authority("inconsistent")
    waiting = Authority("transitioning")
    if (
        not billing
        or not service.hosted_snapshot_at
        or snapshot.get("historical_migration")
        or not activation.matches(service)
    ):
        return invalid
    if not settling and not (
        settings.HOSTED_CHECKOUT_ENABLED
        and (service.pk, billing) in settings.HOSTED_CHECKOUT_ALLOWLIST
        and enabled(service.pk, billing)
    ):
        return Authority("paused")
    if billing_conflict(service, billing, financial=financial):
        return invalid
    if publication:
        return external_authority(service, publication, settling=settling)
    if first_purchase_reserved(service, activation):
        return Authority("reserved")
    return waiting


def billing_conflict(service: Service, billing: int, *, financial: bool) -> bool:
    record = HostedReconstruction.objects.filter(
        Q(service=service) | Q(billing=billing)
    ).first()
    try:
        billings = (
            reconstructed_billings(service, billing, record) if record else {billing}
        )
    except HostedAssociationConflict:
        return True
    return financial and has_billing_alias(billings)


def first_purchase_reserved(
    service: Service, activation: HostedCheckoutActivation
) -> bool:
    """Expiration does not release a signed reservation or rewrite its evidence."""
    snapshot = service.hosted_snapshot
    evidence = activation.evidence
    state = evidence.get("state")
    allowed = {state, "terminated"}
    if state == "active" and evidence.get("plan") in {"libre", "libre-2-5m"}:
        allowed.add("trial")
    elif state not in {"trial", "terminated"}:
        return False
    return (
        evidence.get("first_purchase") is True
        and snapshot.get("payment_mode") == "local"
        and snapshot.get("website_checkout_service") == service.pk
        and snapshot.get("state") in allowed
        and snapshot.get("plan") == evidence.get("plan")
        and not Subscription.objects.filter(service=service).exists()
        and not HostedReconstruction.objects.filter(service=service).exists()
        and not Payment.objects.filter(
            extra__billing__in=[activation.billing, str(activation.billing)],
            state=Payment.PROCESSED,
        ).exists()
    )


def external_authority(
    service: Service, publication: HostedEntitlementPublication, *, settling: bool
) -> Authority:
    invalid = Authority("inconsistent")
    waiting = Authority("transitioning")
    if (
        publication.service_id != service.pk
        or publication.status == "conflict"
        or not hosted_id(publication.desired.get("subscription"))
    ):
        return invalid
    acknowledged = (
        publication.status == "acknowledged"
        and publication.acknowledged_revision == publication.revision
    )
    if service.hosted_snapshot.get("payment_mode") != "external" or (
        not acknowledged and not settling
    ):
        return waiting
    now = timezone.now()
    current = calculate_entitlement(service, now, publication)
    if not isinstance(current, Entitlement):
        return invalid
    sub = service.shared_subscriptions.filter(pk=current.subscription).first()
    if (
        not sub
        or service.shared_subscriptions.exclude(pk=sub.pk)
        .filter(enabled=True, expires__gt=now)
        .exists()
    ):
        return invalid
    if (
        acknowledged
        and publication.desired == current.snapshot()
        and snapshot_matches(service, current)
    ):
        return Authority("external", sub)
    return (
        Authority("reconciling", sub)
        if settling and reconciling(service, publication, current, sub, now)
        else invalid
    )


def snapshot_matches(service: Service, entitlement: Entitlement) -> bool:
    states = {
        "active": {"active"},
        "expired": {"active", "terminated"},
        "terminated": {"terminated"},
    }
    return (
        service.hosted_snapshot.get("plan") == entitlement.plan
        and service.hosted_snapshot.get("state") in states[entitlement.state]
    )


def reconciling(
    service: Service,
    publication: HostedEntitlementPublication,
    current: Entitlement,
    sub: Subscription,
    now: datetime,
) -> bool:
    """Only allow lag explained by the same subscription's purchased periods."""
    if (
        publication.status not in {"acknowledged", "pending", "failed"}
        or (publication.acknowledged_revision or 0) > publication.revision
    ):
        return False
    possible = [current]
    if current.state == "expired":
        possible.append(replace(current, state="active"))
    previous = (
        sub.hostedplanperiod_set.filter(until__lte=now).order_by("-until").first()
    )
    if previous and sub.enabled:
        possible.append(
            replace(
                current,
                plan=PACKAGE_HOSTED_PLANS[previous.package.name],
                state="active",
                paid_until=previous.until,
            )
        )
    return any(item.snapshot() == publication.desired for item in possible) and any(
        snapshot_matches(service, item) for item in possible
    )


@dataclass(frozen=True)
class Offer:
    action: Promise
    package: Package
    price: Decimal
    start: datetime
    upgrade: bool = False


def offers(sub: Subscription | None) -> list[Offer]:
    now = timezone.now()
    result = []
    packages = Package.objects.filter(
        category=ServiceCategory.SHARED, name__in=PACKAGE_HOSTED_PLANS, price__gt=0
    ).order_by("price")
    for package in packages:
        if package.hidden and (not sub or package.pk != sub.package_id):
            continue
        price = Decimal(package.price)
        if not sub:
            result.append(Offer(_("Purchase"), package, price, now))
        elif package.pk == sub.package_id or package == sub.yearly_package:
            start = sub.expires if sub.enabled and sub.expires > now else now
            result.append(
                Offer(
                    _("Renew")
                    if package.pk == sub.package_id
                    else _("Switch to yearly billing"),
                    package,
                    price,
                    start,
                )
            )
        elif sub.can_upgrade_to(package):
            price = (
                sub.get_upgrade_price(package)
                if sub.upgrade_requires_payment(package)
                else Decimal(0)
            )
            result.append(Offer(_("Upgrade"), package, price, now, True))
        elif sub.allows_new_package(package):
            start = sub.expires if sub.enabled and sub.expires > now else now
            result.append(Offer(_("Change plan"), package, price, start))
    if sub:
        result.sort(key=lambda offer: offer.package.pk != sub.package_id)
    return result


def obligations(service: Service) -> tuple[Invoice | None, Payment | None]:
    """Resume one compatible obligation. Refuse ambiguous or legacy obligations."""
    from weblate_web.management.commands.recurring_payments import (  # ruff: ignore[import-outside-top-level]
        unresolved_thepay_renewals,
    )

    ids, match = renewal_obligations(service)
    tagged = Q(
        extra__billing__in=[service.hosted_billing, str(service.hosted_billing)]
    ) | Q(extra__hosted_billing=service.hosted_billing)
    ids.update(unpaid_invoices(tagged).values_list("pk", flat=True))
    if (
        unresolved_thepay_renewals()
        .filter(match | tagged, state=Payment.CANCELLED)
        .exists()
    ):
        raise ValueError
    attempts = list(
        Payment.objects.filter(
            match | tagged, state__in=[Payment.NEW, Payment.PENDING, Payment.ACCEPTED]
        )[:2]
    )
    if ids:
        closed = Invoice.objects.filter(
            pk__in=ids,
            kind=InvoiceKind.DRAFT,
            extra__hosted_checkout=True,
            draft_payment_set__state__in=[Payment.CANCELLED, Payment.REJECTED],
        ).exclude(
            draft_payment_set__state__in=[
                Payment.NEW,
                Payment.PENDING,
                Payment.ACCEPTED,
            ]
        )
        ids.difference_update(closed.values_list("pk", flat=True))
    if len(attempts) > 1 or len(ids) > 1:
        raise ValueError
    payment = attempts[0] if attempts else None
    invoice = Invoice.objects.get(pk=ids.pop()) if ids else None
    if invoice and payment and payment.draft_invoice_id != invoice.pk:
        raise ValueError
    if payment and (
        payment.extra.get("hosted_checkout") is not True
        or payment.customer_id != service.customer_id
        or payment.extra.get("service") != service.pk
    ):
        raise ValueError
    if invoice and (
        invoice.extra.get("hosted_checkout") is not True
        or invoice.customer_id != service.customer_id
        or invoice.extra.get("service") != service.pk
    ):
        raise ValueError
    return invoice, payment


def checkout_obligations(
    service: Service, decision: Authority
) -> tuple[Invoice | None, Payment | None] | None:
    if not decision.available:
        return None
    try:
        return obligations(service)
    except ValueError:
        return None


def baseline(sub: Subscription | None) -> list:
    if sub is None:
        return []
    return [
        sub.pk,
        sub.package_id,
        sub.enabled,
        sub.expires.isoformat(),
        sub.hosted_starts_at.isoformat() if sub.hosted_starts_at else None,
        str(sub.payment_id),
        [
            [period.package_id, period.until.isoformat()]
            for period in sub.hostedplanperiod_set.order_by("until")
        ],
    ]


def offer_version(
    service: Service, sub: Subscription | None, choices: list[Offer]
) -> str:
    """Reject stale forms, including first purchases replayed after settlement."""
    from weblate_web import hosted_recurring  # ruff: ignore[import-outside-top-level]

    renewal = hosted_recurring.management(service)
    discount = service.customer.discount
    state = (
        renewal.generation if renewal else hosted_recurring.pending_generation(service),
        service.pk,
        service.hosted_billing,
        service.customer_id,
        discount.percents if discount else 0,
        baseline(sub),
        [
            (
                offer.package.name,
                offer.price,
                offer.upgrade,
                timezone.localdate(offer.start),
            )
            for offer in choices
        ],
    )
    return salted_hmac(
        "weblate.hosted.checkout", repr(state), algorithm="sha256"
    ).hexdigest()


def renewal_invoice(
    service: Service,
    subscription: Subscription,
    kind: InvoiceKind,
    reference: str,
    note: str,
) -> Invoice:
    if obligations(service) != (None, None):
        raise ValueError
    current = authority(service, financial=True).subscription
    if current != subscription or current is None:
        raise ValueError
    for offer in offers(current):
        if offer.package == current.package:
            return checkout_invoice(
                service,
                current,
                offer,
                kind=kind,
                customer_reference=reference,
                customer_note=note,
            )
    raise ValueError


def checkout_invoice(  # ruff:ignore[too-many-parameters]
    service: Service,
    sub: Subscription | None,
    offer: Offer,
    *,
    kind: InvoiceKind,
    customer_reference: str = "",
    customer_note: str = "",
) -> Invoice:
    package = offer.package
    if offer.upgrade and sub:
        invoice = sub.create_upgrade_invoice(
            kind=kind,
            package=package,
            customer_reference=customer_reference,
            customer_note=customer_note,
        )
    else:
        end = offer.start + get_period_delta(package.get_repeat())
        invoice = Subscription._create_invoice(  # pylint: disable=protected-access
            kind=kind,
            customer=service.customer,
            package=package,
            currency=Currency.EUR,
            customer_reference=customer_reference,
            customer_note=customer_note,
            start_date=timezone.localdate(offer.start),
            end_date=timezone.localdate(end - timedelta(days=1)),
            description=package.verbose,
            extra={
                "subscription": sub.pk if sub else package.name,
                "start_date": offer.start.isoformat(),
            },
        )
    item = invoice.invoiceitem_set.get()
    invoice.extra.update(
        hosted_checkout=True,
        hosted_billing=service.hosted_billing,
        service=service.pk,
        hosted_baseline=baseline(sub),
        hosted_package=package.name,
        hosted_price=package.price,
        hosted_discount=invoice.discount.percents if invoice.discount else 0,
        hosted_unit_price=str(item.unit_price),
        hosted_dates=[str(item.start_date), str(item.end_date)],
    )
    invoice.save(update_fields=["extra"])
    return invoice


def marked(payment: Payment) -> bool:
    return any(
        bool(
            {
                "hosted_checkout",
                "hosted_billing",
                "hosted_automatic",
                "hosted_generation",
                "hosted_consent",
            }.intersection(extra)
        )
        for extra in (
            payment.extra,
            payment.draft_invoice.extra if payment.draft_invoice else {},
            payment.paid_invoice.extra if payment.paid_invoice else {},
        )
    )


def validate_quote(quote: Invoice) -> None:
    try:
        service = validate_invoice(quote)
        outstanding = obligations(service)
    except (ValueError, KeyError, TypeError, ArithmeticError) as error:
        raise HostedRenewalValidationError("Invalid Hosted quote") from error
    if outstanding != (None, None):
        raise HostedRenewalValidationError("Outstanding Hosted payment")


def invoice_service(invoice: Invoice, *, lock: bool) -> Service:
    extra = invoice.extra
    service_id = hosted_id(extra.get("service"))
    if not service_id or not hosted_id(extra.get("hosted_billing")):
        raise ValueError
    services = Service.objects.filter(
        pk=service_id,
        customer_id=invoice.customer_id,
        hosted_billing=hosted_id(extra.get("hosted_billing")),
    )
    if lock:
        services = services.select_for_update()
    service = services.first()
    if (
        not service
        or extra.get("hosted_checkout") is not True
        or "billing" in extra
        or "hosted_renewal" in extra
    ):
        raise ValueError
    if lock:
        list(
            Subscription.objects.select_for_update()
            .filter(service=service)
            .order_by("pk")
        )
    return service


def validate_invoice(invoice: Invoice, *, lock: bool = True) -> Service:
    service = invoice_service(invoice, lock=lock)
    check_invoice(
        invoice,
        service,
        authority(
            service,
            financial=lock,
            settling=invoice.extra.get("hosted_automatic") is True,
        ),
        settling=False,
    )
    return service


def check_invoice(
    invoice: Invoice, service: Service, decision: Authority, *, settling: bool
) -> None:
    extra = invoice.extra
    sub = decision.subscription
    if not decision.available and not (settling and decision.state == "reconciling"):
        raise ValueError
    if baseline(sub) != extra.get("hosted_baseline"):
        raise ValueError
    items = list(invoice.invoiceitem_set.select_related("package")[:2])
    if len(items) != 1:
        raise ValueError
    item = items[0]
    package = item.package
    if (
        not package
        or item.quantity != 1
        or item.unit_price != Decimal(extra["hosted_unit_price"])
    ):
        raise ValueError
    if (
        invoice.category != ServiceCategory.SHARED
        or invoice.is_credited
        or invoice.hosted_checkout_expired
    ):
        raise ValueError
    if (
        package.category != ServiceCategory.SHARED
        or package.name not in PACKAGE_HOSTED_PLANS
        or package.name != extra.get("hosted_package")
    ):
        raise ValueError
    if [str(item.start_date), str(item.end_date)] != extra.get("hosted_dates") or (
        invoice.discount.percents if invoice.discount else 0
    ) != extra.get("hosted_discount"):
        raise ValueError
    if not settling and (
        service.customer.discount_id != invoice.discount_id
        or package.price != extra.get("hosted_price")
    ):
        raise ValueError
    if "subscription_upgrade" in extra:
        if "subscription" in extra:
            raise ValueError
        if (
            not sub
            or hosted_id(extra["subscription_upgrade"]) != sub.pk
            or extra.get("package") != package.name
            or not sub.can_upgrade_to(package)
            or item.end_date != timezone.localdate(sub.expires)
        ):
            raise ValueError
        # Proration can change while a draft is open. Honor issued and paid terms.
        if (
            not settling
            and invoice.kind in {InvoiceKind.DRAFT, InvoiceKind.QUOTE}
            and item.unit_price
            != sub.get_upgrade_unit_price(package, Currency(invoice.currency))
        ):
            raise ValueError
    else:
        if not settling and not any(
            o.package == package and not o.upgrade for o in offers(sub)
        ):
            raise ValueError
        start = datetime.fromisoformat(extra["start_date"])
        if (
            timezone.is_naive(start)
            or not item.start_date
            or item.start_date != timezone.localdate(start)
        ):
            raise ValueError
        if (
            extra.get("subscription") != (sub.pk if sub else package.name)
            or (sub and hosted_id(extra.get("subscription")) != sub.pk)
            or start + get_period_delta(package.get_repeat()) <= timezone.now()
        ):
            raise ValueError


class PendingEntitlement(Exception):
    """The accepted payment is valid but must wait for synchronization."""


@transaction.atomic
def valid_payment(
    payment: Payment, *, settling: bool = False, lock: bool = True
) -> bool:
    invoice = payment.draft_invoice
    if payment.is_under_settlement_review or payment.details.get(
        "hosted_checkout_review"
    ):
        return False
    if (
        not invoice
        or payment.extra.get("hosted_checkout") is not True
        or {"billing", "hosted_renewal", "hosted_purchaser"}.intersection(payment.extra)
    ):
        return False
    try:
        service = invoice_service(invoice, lock=lock)
        decision = authority(
            service, financial=lock, settling=settling or bool(payment.repeat_id)
        )
        check_invoice(invoice, service, decision, settling=settling)
        _, current = obligations(service)
        if current != payment or not all(
            matches_document(document, payment, invoice)
            for document in (invoice, payment.paid_invoice)
            if document
        ):
            return False
    except (ValueError, TypeError, KeyError, OverflowError, ArithmeticError):
        return False
    from weblate_web.hosted_recurring import instruction  # ruff: ignore[import-outside-top-level]

    matched = (
        instruction(payment, service, settling=settling)
        and all(
            type(payment.extra.get(key)) is type(value)
            and payment.extra.get(key) == value
            for key, value in invoice.extra.items()
        )
        and all(
            payment.extra.get(key) == invoice.extra.get(key)
            for key in (
                "subscription",
                "subscription_upgrade",
                "package",
                "start_date",
                "hosted_generation",
                "hosted_automatic",
                "hosted_consent",
                "hosted_consent_generation",
            )
        )
    )
    if matched and decision.state == "reconciling":
        raise PendingEntitlement
    return matched


def targets_activation(payment: Payment) -> bool:
    """Never use the generic subscription path for an activated workspace."""
    service = hosted_id(payment.extra.get("service"))
    sub = hosted_id(payment.extra.get("subscription")) or hosted_id(
        payment.extra.get("subscription_upgrade")
    )
    match = Q(pk__in=[])
    if service:
        match |= Q(service_id=service)
    if sub:
        match |= Q(service__subscription__pk=sub)
    if payment.repeat_id:
        match |= Q(service__subscription__payment_id=payment.repeat_id)
    return HostedCheckoutActivation.objects.filter(match).exists()


def matches_document(document: Invoice, payment: Payment, invoice: Invoice) -> bool:
    if document != invoice and document.parent_id != invoice.pk:
        return False
    return not (
        document.customer_id != payment.customer_id
        or payment.amount != document.total_amount
        or payment.currency != CURRENCY_MAP[Currency(document.currency)]
        or document.extra != invoice.extra
        or document.get_package() != invoice.get_package()
    )
