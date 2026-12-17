# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Review abandoned checkouts without initiating or settling payments."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta
from http import HTTPStatus
from time import monotonic, sleep
from typing import TYPE_CHECKING

import sentry_sdk
from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone
from django.utils.http import parse_http_date_safe

from weblate_web.hosted_users import iter_chunks
from weblate_web.invoices.models import Invoice
from weblate_web.models import Subscription, SubscriptionPastPayment
from weblate_web.utils import HOSTED_ORIGIN

from .backends import PaymentError, ThePay2Card
from .cleanup_invoices import (
    CANCEL_DRAFT,
    CANCEL_DUPLICATE,
    CANCEL_FIO,
    CANCEL_MERGED,
    CANCEL_PROFORMA,
    CHECK_DRAFT,
    CHECK_DUPLICATE,
    EXPIRED_INVOICES,
    RENEWAL_KEYS,
    flag_duplicate_receipt,
    historical_fio,
    hosted_billing,
    invoice_action,
    merged_customers,
)
from .cleanup_report import (
    RETIRED_THEPAY,
    CleanupReport,
    Disposition,
    renewal_evidence,
    with_diagnostics,
    with_invoice_evidence,
)
from .models import Payment, ThePayNotification
from .notifications import thepay_backend

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

NEW_RETENTION = timedelta(days=90)
THEPAY_DELAY = timedelta(days=14)
REQUEST_INTERVAL = 1.1
MAX_RETRY_DELAY = 120
DELETE = "Delete abandoned checkout"
CANCEL = "Cancel superseded checkout"
CHECK = "Check ThePay status"
CHECK_REPEAT = "Check stale recurring attempt"
CANCEL_REPEAT = "Cancel stale recurring attempt"
EXPIRE = "Expire retired ThePay attempt"
CHECK_ACTIONS = {CHECK, CHECK_REPEAT, CHECK_DRAFT, CHECK_DUPLICATE}
CANCEL_ACTIONS = {
    CANCEL,
    CANCEL_REPEAT,
    CANCEL_FIO,
    CANCEL_MERGED,
    *EXPIRED_INVOICES,
    CANCEL_DUPLICATE,
}


def with_cleanup_evidence() -> QuerySet[Payment]:
    return with_invoice_evidence(
        Payment.objects.annotate(
            hosted_origin=Q(customer__origin=HOSTED_ORIGIN),
            current_invoice=Exists(Invoice.objects.filter(number=OuterRef("invoice"))),
            notification_queued=Exists(
                ThePayNotification.objects.filter(pk=OuterRef("pk"))
            ),
            referenced=(
                Exists(Subscription.objects.filter(payment_id=OuterRef("pk")))
                | Exists(
                    SubscriptionPastPayment.objects.filter(payment_id=OuterRef("pk"))
                )
                | Exists(Payment.objects.filter(repeat_id=OuterRef("pk")))
            ),
        )
    )


def review_payments(
    payments: Iterable[Payment], now: datetime, *, verbose: bool
) -> Iterator[tuple[Payment, Payment | None, str, str]]:
    """Share batched evidence between the private report and the weekly job."""
    for batch in iter_chunks(payments, 200):
        ids = {key for payment in batch if (key := hosted_billing(payment)) is not None}
        latest: dict[int, Payment] = {}
        if ids:
            purchases = (
                Payment.objects.filter(
                    state=Payment.PROCESSED,
                    customer__origin=HOSTED_ORIGIN,
                    extra__billing__in=[*ids, *map(str, ids)],
                    created__gt=min(payment.created for payment in batch),
                )
                .annotate(hosted_origin=Q(customer__origin=HOSTED_ORIGIN))
                .only("pk", "created", "extra")
                .order_by("-created", "-pk")
            )
            for purchase in purchases.iterator(chunk_size=200):
                if (key := hosted_billing(purchase)) is not None:
                    latest.setdefault(key, purchase)
        merged = merged_customers(batch, now)
        renewals = renewal_evidence(batch) if verbose else {}
        for payment in batch:
            later = latest.get(hosted_billing(payment) or 0)
            if later and later.created <= payment.created:
                later = None
            action = cleanup_action(
                payment, now, later, merged.get(payment.customer_id, set())
            )
            yield payment, later, action, renewals.get(payment, "")


def legacy_settlement(payment: Payment) -> bool:
    # The retired API used numeric states for paid, underpaid and deposit confirmed.
    return payment.backend in RETIRED_THEPAY and any(
        str(value).casefold()
        in {"2", "6", "9", "paid", "underpaid", "deposit confirmed"}
        for key, value in payment.details.items()
        if key.casefold() in {"state", "status", "paymentstatus", "reject_reason"}
    )


def settlement_hold(payment: Payment, *, recheck_missing: bool = False) -> str:
    if payment.state == Payment.ACCEPTED:
        status = "Await settlement"
        if payment.details.get("hosted_checkout_review"):
            status = "Reconcile website Hosted checkout manually"
        elif payment.extra.get("hosted_reconciliation_required") is True:
            status = "Reconcile Hosted payment manually"
        return status
    if legacy_settlement(payment):
        return "Review settlement"
    received = any(
        isinstance(response, dict)
        and isinstance(response.get("state"), str)
        and response["state"] in {"paid", *ThePay2Card.refund_states}
        for response in (
            payment.details.get("response"),
            payment.details.get("repeat_response"),
        )
    )
    if getattr(payment, "notification_queued", False):
        return "Await notification processing"
    if (
        payment.is_under_settlement_review
        or payment.details.get("thepay_checkout_verification")
        or received
        or "transaction" in payment.details
    ):
        return "Review settlement"
    if not recheck_missing and payment.details.get("cleanup_review"):
        state = payment.details["cleanup_review"]
        if not isinstance(state, str) or state not in {
            "paid",
            "refunded",
            "partially_refunded",
            "not_found",
            *ThePay2Card.pending_payment_states,
        }:
            state = "unknown"
        return f"Review ThePay result ({state})"
    return ""


def protected_reference(payment: Payment, *, include_legacy: bool = True) -> str:
    if getattr(payment, "hosted_origin", False) and RENEWAL_KEYS.intersection(
        payment.extra
    ):
        return "Review renewal"
    if getattr(payment, "referenced", False):
        return "Review payment references"
    if include_legacy and str(payment.pk) in settings.PAYMENT_LEGACY_PAYMENT_IDS:
        return "Review legacy exception"
    return ""


def protected_payment(payment: Payment, *, include_legacy: bool = True) -> str:
    if (
        payment.invoice
        or payment.draft_invoice_id
        or payment.paid_invoice_id
        or any(
            key in payment.extra
            for key in ("invoice", "hosted_renewal", "subscription_upgrade")
        )
    ):
        return "Review invoice"
    return protected_reference(payment, include_legacy=include_legacy)


def recurring_source_exclusion(payment: Payment) -> str:
    if "recurring_attempt" in payment.details or any(
        key in payment.extra for key in ("subscription", "donation_service")
    ):
        return "Website renewal"
    if not payment.repeat_id or hosted_billing(payment) is None:
        return "Missing Hosted billing or recurring parent"
    if (
        payment.state not in {Payment.NEW, Payment.PENDING}
        or payment.backend != "thepay2-card"
    ):
        return "Requires open ThePay card attempt"
    return ""


def recurring_exclusion(payment: Payment, now: datetime) -> str | None:
    """Return None for ordinary payments and an empty reason for eligible repeats."""
    if not payment.repeat_id and "recurring_attempt" not in payment.details:
        return None
    # Older cleanup runs stored this flag even for unsubmitted attempts.
    missing = payment.state == Payment.NEW and payment.details == {
        "cleanup_review": "not_found"
    }
    if (
        reason := settlement_hold(payment, recheck_missing=missing)
        or protected_payment(payment)
        or recurring_source_exclusion(payment)
    ):
        return reason
    if payment.state == Payment.PENDING:
        return "Less than 14 days old" if now - payment.created < THEPAY_DELAY else ""
    if (payment.details and not missing) or payment.card_info:
        return "Review initiation evidence"
    if now - payment.created < NEW_RETENTION:
        return "Less than 90 days old"
    return ""


def cleanup_action(
    payment: Payment,
    now: datetime,
    later: Payment | None = None,
    merged: set[int] | None = None,
) -> str:
    """Classify a row from with_cleanup_evidence for both reporting and execution."""
    if merged is None:
        merged = merged_customers([payment], now).get(payment.customer_id, set())
    if (exclusion := recurring_exclusion(payment, now)) is not None:
        if not exclusion:
            return CHECK_REPEAT if payment.state == Payment.NEW else CHECK
        return settlement_hold(payment) or "Reconcile recurring attempt"
    if (
        reason := settlement_hold(payment)
        or protected_reference(payment)
        or historical_fio(payment, now, merged)
        or invoice_action(payment, now, later)
        or protected_payment(payment)
    ):
        return reason
    if payment.state == Payment.NEW:
        return checkout_action(payment, now, later)
    return pending_action(payment, now)


def checkout_action(payment: Payment, now: datetime, later: Payment | None) -> str:
    if payment.backend or payment.details or payment.card_info:
        return "Review initiation evidence"
    if later is not None:
        return CANCEL
    return (
        DELETE if now - payment.created >= NEW_RETENTION else "Retain recent checkout"
    )


def manual_candidate(payment: Payment, now: datetime) -> bool:
    """Limit operator cancellation to old, unclassified Hosted attempts."""
    return (
        getattr(payment, "hosted_origin", False)
        and now - payment.created >= timedelta(days=730)
        and payment.state == Payment.PENDING
        and not payment.backend
        and not payment.repeat_id
        and not payment.details
        and not payment.card_info
        and not getattr(payment, "crm_followup", True)
        and not settlement_hold(payment)
        and not protected_payment(payment)
    )


def pending_action(payment: Payment, now: datetime) -> str:
    if payment.state != Payment.PENDING:
        return "Review changed payment"
    if not payment.backend:
        return "Review missing backend"
    if payment.backend not in RETIRED_THEPAY and not thepay_backend(payment.backend):
        return "Reconcile with provider"
    if now - payment.created < THEPAY_DELAY:
        return "Await ThePay notification"
    return EXPIRE if payment.backend in RETIRED_THEPAY else CHECK


def provider_result(payment: Payment) -> str:
    backend = thepay_backend(payment.backend)
    if backend is None:
        raise ValueError(payment.backend)
    try:
        response = backend.request("get", f"payments/{payment.pk}")
    except PaymentError as error:
        if error.status_code == HTTPStatus.NOT_FOUND:
            return "not_found"
        raise
    state = response["state"]
    if state in (
        backend.failed_payment_states
        | backend.closed_preauthorization_states
        | backend.pending_payment_states
        | backend.refund_states
        | {"paid"}
    ):
        return state
    return "unknown"


def retry_delay(header: str | None) -> float:
    value = (header or "").strip()
    if re.fullmatch(r"[0-9]+", value):
        return float(value)
    if (timestamp := parse_http_date_safe(value)) is not None:
        return max(0.0, timestamp - timezone.now().timestamp())
    return 60.0


class ProviderChecks:
    """Pace cleanup lookups across payment types, including retries."""

    def __init__(self) -> None:
        self.next_request = 0.0

    def lookup(self, payment: Payment) -> str:
        if (delay := self.next_request - monotonic()) > 0:
            sleep(delay)
        self.next_request = monotonic() + REQUEST_INTERVAL
        return provider_result(payment)

    def check(self, payment: Payment) -> str:
        try:
            return self.lookup(payment)
        except PaymentError as error:
            if error.status_code != HTTPStatus.TOO_MANY_REQUESTS:
                raise
            delay = retry_delay(error.retry_after)
            if delay > MAX_RETRY_DELAY:
                raise
            self.next_request = max(self.next_request, monotonic() + delay)
        return self.lookup(payment)


def outcome(action: str, state: str) -> str:
    if action == CHECK_REPEAT and state == "not_found":
        return CANCEL_REPEAT
    if (
        state
        in ThePay2Card.failed_payment_states
        | ThePay2Card.closed_preauthorization_states
    ):
        return {
            CHECK_REPEAT: CANCEL_REPEAT,
            CHECK_DUPLICATE: CANCEL_DUPLICATE,
            CHECK_DRAFT: CANCEL_DRAFT,
        }.get(action, "Reject")
    if state in ThePay2Card.pending_payment_states:
        return "Keep pending"
    return "Manual review"


def still_superseded(payment: Payment, later: Payment | None) -> bool:
    """Revalidate the successful purchase while the checkout is locked."""
    billing = hosted_billing(payment)
    if later is None or billing is None:
        return False
    successor = (
        Payment.objects.select_for_update()
        .annotate(hosted_origin=Q(customer__origin=HOSTED_ORIGIN))
        .filter(pk=later.pk, state=Payment.PROCESSED, created__gt=payment.created)
        .first()
    )
    return successor is not None and hosted_billing(successor) == billing


@transaction.atomic
def apply_result(
    original: Payment,
    action: str,
    state: str,
    now: datetime,
    later: Payment | None = None,
) -> str:
    # The payment can change while waiting for the gateway. Lock first, then
    # read related rows again, including notifications committed during lookup.
    if (
        original.draft_invoice_id
        and not Invoice.objects.select_for_update()
        .filter(pk=original.draft_invoice_id)
        .exists()
    ):
        return "Changed during cleanup"
    locked = Payment.objects.select_for_update().filter(pk=original.pk).first()
    if not locked:
        return "Already removed"
    payment = with_cleanup_evidence().get(pk=original.pk)
    if (
        (action in {CANCEL, CANCEL_PROFORMA} and not still_superseded(payment, later))
        or any(
            getattr(payment, field) != getattr(original, field)
            for field in (
                "state",
                "created",
                "backend",
                "customer_id",
                "repeat_id",
                "invoice",
                "draft_invoice_id",
                "paid_invoice_id",
                "amount",
                "currency",
                "details",
                "extra",
            )
        )
        or cleanup_action(payment, now, later) != action
    ):
        return "Changed during cleanup"
    result = outcome(action, state) if state else action
    if result in CANCEL_ACTIONS:
        payment.state = Payment.CANCELLED
        payment.details.pop("cleanup_review", None)
        if result in EXPIRED_INVOICES:
            payment.details["hosted_invoice_expired"] = now.isoformat()
        if result in EXPIRED_INVOICES or result == CANCEL_DUPLICATE:
            payment.details["cleanup_reason"] = result
        payment.save(update_fields=["state", "details"])
        return result
    if action == DELETE:
        payment.delete()
        return DELETE
    if result == "Reject":
        payment.details["reject_reason"] = {
            "error": "Payment error",
            "cancelled": "Payment cancelled",
            "payment_cancelled": "Payment cancelled",
        }.get(state, state)
        payment.state = Payment.REJECTED
        payment.save(update_fields=["details", "state"])
    elif result == "Keep pending" and action == CHECK_REPEAT:
        # A real provider record rules out treating a future 404 as unsubmitted.
        payment.details["cleanup_review"] = state
        payment.save(update_fields=["details"])
    elif result == "Manual review":
        if action == CHECK_DUPLICATE and state == "paid":
            flag_duplicate_receipt(payment)
        payment.details["cleanup_review"] = state
        payment.save(update_fields=["details"])
        transaction.on_commit(
            lambda: sentry_sdk.capture_message(
                "ThePay payment requires manual reconciliation",
                level="warning",
                extras={
                    "state": state,
                    "reference": hashlib.sha256(original.pk.bytes).hexdigest()[:16],
                },
            )
        )
    return result


def cleanup_payments(*, apply: bool, verbose: bool = False) -> CleanupReport:
    now = timezone.now()
    candidates = (
        with_cleanup_evidence()
        .filter(
            Q(state=Payment.NEW, created__lte=now - NEW_RETENTION)
            | Q(state=Payment.NEW, hosted_origin=True, draft_invoice_id__isnull=False)
            | Q(state=Payment.PENDING, created__lte=now - THEPAY_DELAY)
            | Q(
                state__in=[Payment.NEW, Payment.PENDING],
                hosted_origin=True,
                extra__has_key="billing",
            )
        )
        # Keep Hosted attempts together so other origins do not split lookup batches.
        .order_by("-hosted_origin", "pk")
    )
    if verbose:
        candidates = with_diagnostics(candidates)
    report = CleanupReport(verbose=verbose, now=now)
    checks = ProviderChecks()
    failures = 0
    for payment, later, action, renewal in review_payments(
        candidates.iterator(chunk_size=200), now, verbose=verbose
    ):
        threshold = NEW_RETENTION if payment.state == Payment.NEW else THEPAY_DELAY
        if (
            later is None
            and now - payment.created < threshold
            and not payment.draft_invoice_id
        ):
            continue
        if verbose:
            report.record_diagnostics(
                payment, later, action, recurring_exclusion(payment, now), renewal
            )
        state = "expired" if action == EXPIRE else ""
        if action in CHECK_ACTIONS:
            if failures >= 3:
                report.record(payment, "Deferred provider checks", Disposition.DEFER)
                continue
            try:
                state = checks.check(payment)
            except PaymentError as error:
                limited = error.status_code == HTTPStatus.TOO_MANY_REQUESTS
                failures = 3 if limited else failures + 1
                report.record(
                    payment,
                    "Provider rate limited" if limited else "Provider unavailable",
                    Disposition.DEFER,
                )
                continue
            failures = 0
        result = outcome(action, state) if state else action
        if (
            apply
            and action in CHECK_ACTIONS | CANCEL_ACTIONS | {DELETE, EXPIRE}
            and (result != "Keep pending" or action == CHECK_REPEAT)
        ):
            result = apply_result(payment, action, state, now, later)
        if result == DELETE:
            report.record(payment, result, Disposition.DELETE)
        elif result in CANCEL_ACTIONS:
            report.record(
                payment, f"{result} ({state})" if state else result, Disposition(result)
            )
        elif result == "Reject" and action == EXPIRE:
            report.record(payment, EXPIRE, Disposition.EXPIRE)
        else:
            report.record(
                payment,
                f"{result} ({state})" if state else result,
                Disposition.REJECT if result == "Reject" else Disposition.RETAIN,
            )
    return report
