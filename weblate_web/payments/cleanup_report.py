# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Aggregate cleanup outcomes without exposing payment or customer identifiers."""

from __future__ import annotations

from collections import Counter, defaultdict
from enum import StrEnum
from typing import TYPE_CHECKING, NamedTuple

from django.conf import settings
from django.db.models import CharField, Exists, OuterRef, Q, Value
from django.db.models.fields.json import KT
from django.db.models.functions import Cast, Coalesce, Replace

from weblate_web.invoices.models import Invoice, InvoiceKind
from weblate_web.management.commands.recurring_payments import (
    unresolved_thepay_renewals,
)
from weblate_web.models import Service, Subscription
from weblate_web.utils import (
    AUTO_ORIGIN,
    FOSDEM_ORIGIN,
    FOST_ORIGIN,
    HOSTED_ORIGIN,
    PAYMENTS_ORIGIN,
)

from .backends import BACKENDS
from .cleanup_invoices import CANCEL_AGED, CANCEL_MERGED, RENEWAL_KEYS, metadata_id
from .models import CustomerFollowUp, Payment

if TYPE_CHECKING:
    from collections.abc import Iterator
    from datetime import date, datetime

    from django.db.models import QuerySet

ORIGINS = {
    HOSTED_ORIGIN: "Hosted",
    PAYMENTS_ORIGIN: "Website",
    FOSDEM_ORIGIN: "FOSDEM",
    FOST_ORIGIN: "FOST",
    AUTO_ORIGIN: "Automatic",
}
RETIRED_THEPAY = frozenset({"thepay-bitcoin", "thepay-card"})
AGE_BANDS = (
    (14, "0-13 days"),
    (30, "14-29 days"),
    (90, "30-89 days"),
    (180, "90-179 days"),
    (365, "180-364 days"),
    (730, "1-2 years"),
    (1825, "2-5 years"),
)


class Disposition(StrEnum):
    DELETE = "Delete"
    CANCEL = "Cancel superseded checkout"
    CANCEL_REPEAT = "Cancel stale recurring attempt"
    CANCEL_FIO = "Cancel historical bank transfer"
    MERGED = CANCEL_MERGED
    AGED = CANCEL_AGED
    PROFORMA = "Expire overdue Hosted pro forma"
    DRAFT = "Expire overdue Hosted draft"
    DUPLICATE = "Cancel redundant invoice checkout"
    REJECT = "Provider rejection"
    EXPIRE = "Retired ThePay expiry"
    RETAIN = "Retain or review"
    DEFER = "Deferred or failed checks"


def with_diagnostics(candidates: QuerySet[Payment]) -> QuerySet[Payment]:
    # UUIDs have no dashes in SQLite, but CRM stores their canonical text.
    key = Replace(Cast(OuterRef("pk"), CharField()), Value("-"), Value(""))
    followups = CustomerFollowUp.objects.filter(
        customer_id=OuterRef("customer_id")
    ).alias(
        settlement=Replace(
            KT("details__settlement_review_payment"),
            Value("-"),
            Value(""),
            output_field=CharField(),
        ),
        duplicate=Replace(
            KT("details__duplicate_payment_id"),
            Value("-"),
            Value(""),
            output_field=CharField(),
        ),
    )
    return candidates.select_related("customer").annotate(
        crm_followup=Exists(followups.filter(Q(settlement=key) | Q(duplicate=key))),
        website_renewal=Exists(
            unresolved_thepay_renewals().filter(
                pk=OuterRef("pk"),
                extra__has_any_keys=["subscription", "donation_service"],
            )
        ),
    )


def with_invoice_evidence(candidates: QuerySet[Payment]) -> QuerySet[Payment]:
    """Load invoice evidence in the candidate query, before cleanup changes it."""
    invoice = OuterRef("review_invoice")
    return (
        candidates.select_related("draft_invoice", "paid_invoice")
        .alias(review_invoice=Coalesce("paid_invoice_id", "draft_invoice_id"))
        .annotate(
            competing_checkout=Exists(
                Payment.objects.filter(
                    Q(draft_invoice_id=invoice) | Q(paid_invoice_id=invoice),
                    state__in=[
                        Payment.NEW,
                        Payment.PENDING,
                        Payment.ACCEPTED,
                        Payment.REJECTED,
                    ],
                ).exclude(pk=OuterRef("pk"))
            ),
            paid_elsewhere=Exists(
                Payment.objects.filter(
                    Q(paid_invoice_id=invoice)
                    | Q(draft_invoice_id=invoice, paid_invoice_id__isnull=False)
                )
                .filter(state=Payment.PROCESSED)
                .exclude(pk=OuterRef("pk"))
            ),
            superseded=Exists(
                Invoice.objects.filter(
                    parent_id=invoice,
                    correction_of=None,
                    kind__in=[InvoiceKind.PROFORMA, InvoiceKind.INVOICE],
                )
            ),
        )
    )


def backend_label(payment: Payment) -> str:
    if not payment.backend:
        return "unstarted" if payment.state == Payment.NEW else "missing-backend"
    if payment.backend in BACKENDS or payment.backend in RETIRED_THEPAY:
        return payment.backend
    return "unknown-backend"


def recurring_owner(payment: Payment) -> str:
    if getattr(payment, "website_renewal", False):
        return (
            "Website donation"
            if "donation_service" in payment.extra
            else "Website subscription"
        )
    if (
        payment.customer.origin == HOSTED_ORIGIN
        and payment.repeat_id
        and payment.extra.get("billing")
    ):
        return "Hosted"
    return "Unclassified"


def invoice_status(payment: Payment, invoice: Invoice, today: date) -> str:
    if invoice.correction_of_id or invoice.credited_amount or invoice.is_credited:
        return "Credited or corrected"
    if getattr(payment, "paid_elsewhere", False):
        return "Paid through another payment"
    if payment.paid_invoice_id or invoice.prepaid:
        return "Paid or prepaid"
    if getattr(payment, "superseded", False):
        return "Superseded"
    if invoice.uncollectible:
        return "Uncollectible"
    return "Overdue" if invoice.due_date <= today else "Outstanding"


class InvoiceEvidence(NamedTuple):
    kind: str = ""
    status: str = ""
    overdue_days: int | None = None


def invoice_evidence(payment: Payment, today: date) -> InvoiceEvidence:
    invoice = payment.paid_invoice or payment.draft_invoice
    if invoice:
        status = invoice_status(payment, invoice, today)
        days = (today - invoice.due_date).days if status == "Overdue" else None
        return InvoiceEvidence(invoice.get_kind_display(), status, days)
    if payment.invoice or "invoice" in payment.extra:
        return InvoiceEvidence(status="Historical reference without invoice")
    if "hosted_renewal" in payment.extra or "subscription_upgrade" in payment.extra:
        return InvoiceEvidence(status="Renewal or upgrade without invoice")
    return InvoiceEvidence()


def renewal_reference(payment: Payment) -> tuple[str, str, int | None] | None:
    invoice = payment.paid_invoice or payment.draft_invoice
    document = invoice.extra if invoice else {}
    first = RENEWAL_KEYS.intersection(payment.extra)
    second = RENEWAL_KEYS.intersection(document)
    if not first and not second:
        return None
    source = (
        "Payment and invoice" if first and second else "Payment" if first else "Invoice"
    )
    metadata = document | payment.extra
    keys = first | second
    if len(keys) != 1 or any(
        field in document
        and field in payment.extra
        and document[field] != payment.extra[field]
        for field in keys | {"service", "billing"}
    ):
        return source, "Conflicting metadata", None
    key = next(iter(keys))
    reference = metadata[key]
    if key == "subscription" and isinstance(reference, str) and reference:
        return source, "New subscription purchase", None
    if key == "hosted_renewal":
        reference = metadata.get("service") if reference is True else None
    return source, key, metadata_id(reference)


def renewal_status(
    payment: Payment,
    key: str,
    pk: int,
    services: dict[int, Service],
    subscriptions: dict[int, Subscription],
) -> str:
    invoice = payment.paid_invoice or payment.draft_invoice
    service: Service | None
    if key in {"subscription", "subscription_upgrade"}:
        subscription = subscriptions.get(pk)
        if not subscription:
            return "Missing subscription"
        service = subscription.service
    else:
        subscription = None
        service = services.get(pk)
        if not service:
            return "Missing service"
    if service.customer_id != payment.customer_id or (
        invoice and invoice.customer_id != payment.customer_id
    ):
        return "Customer mismatch"
    if subscription:
        return (
            "Active subscription" if subscription.active() else "Expired subscription"
        )
    if key == "hosted_renewal":
        billing = payment.extra.get(
            "billing", invoice.extra.get("billing") if invoice else None
        )
        if not service.hosted_billing or service.hosted_billing != metadata_id(billing):
            return "Billing mismatch"
    state = service.hosted_snapshot.get("state")
    known = isinstance(state, str) and state in {"active", "trial", "terminated"}
    return f"Service {state}" if known else "Linked service"


def renewal_evidence(payments: list[Payment]) -> dict[Payment, str]:
    """Resolve protected Hosted references in batches for read-only diagnostics."""
    refs = {
        payment: ref
        for payment in payments
        if getattr(payment, "hosted_origin", False)
        and (ref := renewal_reference(payment))
    }
    services = Service.objects.in_bulk(
        {
            pk
            for _, key, pk in refs.values()
            if key in {"hosted_renewal", "donation_service"} and pk
        }
    )
    subscriptions = Subscription.objects.select_related("service").in_bulk(
        {
            pk
            for _, key, pk in refs.values()
            if key in {"subscription", "subscription_upgrade"} and pk
        }
    )
    labels = {
        "subscription": "Subscription renewal",
        "subscription_upgrade": "Subscription upgrade",
        "donation_service": "Donation",
        "hosted_renewal": "CRM renewal",
    }
    results = {}
    for payment, (source, key, pk) in refs.items():
        label = f"{source} / {labels.get(key, key)}"
        if pk is None:
            results[payment] = label + (" / Invalid reference" if key in labels else "")
            continue
        status = renewal_status(payment, key, pk, services, subscriptions)
        results[payment] = f"{label} / {status}"
    return results


def settlement_reason(payment: Payment) -> str:
    review = payment.details.get("settlement_review")
    if isinstance(review, dict) and (reason := review.get("reason")):
        return str(reason)
    if state := payment.details.get("cleanup_review"):
        return str(state)
    if "transaction" in payment.details:
        return "Recorded transfer"
    if payment.details.get("thepay_checkout_verification"):
        return "Checkout verification"
    for field in ("response", "repeat_response"):
        response = payment.details.get(field)
        if (
            isinstance(response, dict)
            and isinstance(response.get("state"), str)
            and response["state"] in {"paid", "refunded", "partially_refunded"}
        ):
            return str(response["state"])
    return ""


def age_band(days: int) -> str:
    return next((name for limit, name in AGE_BANDS if days < limit), "5+ years")


class CleanupReport:
    def __init__(self, *, verbose: bool, now: datetime) -> None:
        self.verbose = verbose
        self.now = now
        self.counts: Counter[tuple[str, str]] = Counter()
        self.totals: Counter[Disposition] = Counter()
        self.groups: dict[str, Counter[str]] = defaultdict(Counter)

    def record(self, payment: Payment, action: str, total: Disposition) -> None:
        backend = backend_label(payment)
        self.counts[backend, action] += 1
        self.totals[total] += 1
        if not self.verbose:
            return

        days = (self.now - payment.created).days
        age = age_band(days)
        origin = ORIGINS.get(payment.customer.origin, "Other")
        self.groups["Origin"][f"{origin} / {action}"] += 1
        self.groups["Age"][f"{backend} / {action} / {age}"] += 1
        self.record_exceptions(payment, backend, action, days)

        if payment.repeat_id or "recurring_attempt" in payment.details:
            owner = recurring_owner(payment)
            coverage = (
                "website job"
                if getattr(payment, "website_renewal", False)
                else "outside website job"
            )
            state = "NEW" if payment.state == Payment.NEW else "PENDING"
            self.groups["Recurring"][
                f"{owner} / {coverage} / {backend} / {origin} / {state} / {age}"
            ] += 1

    def record_diagnostics(
        self,
        payment: Payment,
        later: Payment | None,
        action: str,
        exclusion: str | None,
        renewal: str,
    ) -> None:
        self.record_invoices(payment, later, renewal)
        if payment.draft_invoice_id and getattr(payment, "hosted_origin", False):
            self.groups["Hosted invoice decisions"][
                f"{backend_label(payment)} / {action}"
            ] += 1
        if action.startswith(("Review settlement", "Review ThePay result")):
            reason = settlement_reason(payment)
            if reason not in {
                "paid",
                "refunded",
                "partially_refunded",
                "underpayment",
                "invalid_paid_amount",
                "currency_mismatch",
                "invalid_currency",
                "checkout_verification_timeout",
                "Recorded transfer",
                "Checkout verification",
                "not_found",
                "waiting_for_confirmation",
                "waiting_for_payment",
                "preauthorized",
            }:
                reason = "Other"
            followup = (
                "CRM follow-up"
                if getattr(payment, "crm_followup", False)
                else "No CRM follow-up"
            )
            self.groups["Settlement review"][
                f"{backend_label(payment)} / {reason} / {followup}"
            ] += 1
        if later is not None:
            self.record_later_purchase(payment, action)
        if exclusion:
            origin = ORIGINS.get(payment.customer.origin, "Other")
            self.groups["Recurring exclusions"][f"{origin} / {exclusion}"] += 1

    def record_invoices(
        self, payment: Payment, later: Payment | None, renewal: str
    ) -> None:
        kind, status, days = invoice_evidence(payment, self.now.date())
        if renewal:
            detail = status
            if days is not None:
                detail = f"{age_band(days)} overdue" if days else "Due today"
            document = f"{kind} / {detail}" if kind else "No invoice"
            purchase = "Later purchase" if later else "No later purchase"
            self.groups["Hosted renewal evidence"][
                f"{renewal} / {document} / {purchase}"
            ] += 1
        if not status:
            return
        label = f"{kind} / {status}" if kind else status
        self.groups["Invoices"][label] += 1
        origin = ORIGINS.get(payment.customer.origin, "Other")
        age = age_band((self.now - payment.created).days)
        group = (
            "Invoices with later Hosted purchase"
            if later
            else "Invoices without later Hosted purchase"
        )
        self.groups[group][
            f"{origin} / {backend_label(payment)} / {label} / {age}"
        ] += 1

    def record_later_purchase(self, payment: Payment, action: str) -> None:
        state = "NEW" if payment.state == Payment.NEW else "PENDING"
        self.groups["Later processed Hosted purchase"][
            f"{state} / {backend_label(payment)} / {action}"
        ] += 1

    def record_exceptions(
        self, payment: Payment, backend: str, action: str, days: int
    ) -> None:
        exceptions = self.groups["Exceptions"]
        if backend == "unstarted" and days >= 365:
            exceptions["Unstarted at least 365 days old"] += 1
        if backend in {"missing-backend", "unknown-backend"}:
            exceptions[backend] += 1
        if getattr(payment, "notification_queued", False):
            exceptions["Queued notification"] += 1
        if getattr(payment, "referenced", False):
            exceptions["Protected payment references"] += 1
        if str(payment.pk) in settings.PAYMENT_LEGACY_PAYMENT_IDS:
            exceptions["Legacy access exception"] += 1
        if action.startswith(("Manual review", "Review ThePay", "Review settlement")):
            exceptions[action] += 1

    def lines(self) -> Iterator[str]:
        for (backend, action), count in sorted(self.counts.items()):
            yield f"{backend} / {action}: {count}"
        yield f"Inspected: {self.totals.total()}"
        for label in Disposition:
            yield f"  {label}: {self.totals[label]}"
        for group, counts in sorted(self.groups.items()):
            if not counts:
                continue
            yield group
            for key, count in sorted(counts.items()):
                yield f"  {key}: {count}"
