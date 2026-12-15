# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Review abandoned checkouts without initiating or settling payments."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from http import HTTPStatus

import sentry_sdk
from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone

from weblate_web.models import Subscription, SubscriptionPastPayment

from .backends import PaymentError, ThePay2Card
from .cleanup_report import RETIRED_THEPAY, CleanupReport, Disposition, with_diagnostics
from .models import Payment, ThePayNotification
from .notifications import thepay_backend

NEW_RETENTION = timedelta(days=90)
THEPAY_DELAY = timedelta(days=14)
DELETE = "Delete abandoned checkout"
CHECK = "Check ThePay status"
EXPIRE = "Expire retired ThePay attempt"


def with_cleanup_evidence() -> QuerySet[Payment]:
    return Payment.objects.annotate(
        notification_queued=Exists(
            ThePayNotification.objects.filter(pk=OuterRef("pk"))
        ),
        referenced=(
            Exists(Subscription.objects.filter(payment_id=OuterRef("pk")))
            | Exists(SubscriptionPastPayment.objects.filter(payment_id=OuterRef("pk")))
            | Exists(Payment.objects.filter(repeat_id=OuterRef("pk")))
        ),
    )


def legacy_settlement(payment: Payment) -> bool:
    # The retired API used numeric states for paid, underpaid and deposit confirmed.
    return payment.backend in RETIRED_THEPAY and any(
        str(value).casefold()
        in {"2", "6", "9", "paid", "underpaid", "deposit confirmed"}
        for key, value in payment.details.items()
        if key.casefold() in {"state", "status", "paymentstatus", "reject_reason"}
    )


def settlement_hold(payment: Payment) -> str:
    if payment.state == Payment.ACCEPTED:
        return "Await settlement"
    if legacy_settlement(payment):
        return "Review settlement"
    response = payment.details.get("response")
    state = response.get("state") if isinstance(response, dict) else None
    if getattr(payment, "notification_queued", False):
        return "Await notification processing"
    if (
        payment.is_under_settlement_review
        or payment.details.get("thepay_checkout_verification")
        or state == "paid"
        or (isinstance(state, str) and state in ThePay2Card.refund_states)
    ):
        return "Review settlement"
    if payment.details.get("cleanup_review"):
        state = payment.details["cleanup_review"]
        if not isinstance(state, str) or state not in {
            "paid",
            "refunded",
            "partially_refunded",
            "not_found",
        }:
            state = "unknown"
        return f"Review ThePay result ({state})"
    return ""


def protected_payment(payment: Payment) -> str:
    if payment.repeat_id or "recurring_attempt" in payment.details:
        return "Reconcile recurring attempt"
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
    if getattr(payment, "referenced", False):
        return "Review payment references"
    if str(payment.pk) in settings.PAYMENT_LEGACY_PAYMENT_IDS:
        return "Review legacy exception"
    return ""


def cleanup_action(payment: Payment, now: datetime) -> str:
    """Classify a row from with_cleanup_evidence for both reporting and execution."""
    if reason := settlement_hold(payment) or protected_payment(payment):
        return reason
    if payment.state == Payment.NEW:
        if payment.backend or payment.details or payment.card_info:
            return "Review initiation evidence"
        return (
            DELETE
            if now - payment.created >= NEW_RETENTION
            else "Retain recent checkout"
        )
    return pending_action(payment, now)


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


def outcome(state: str) -> str:
    if (
        state
        in ThePay2Card.failed_payment_states
        | ThePay2Card.closed_preauthorization_states
    ):
        return "Reject"
    if state in ThePay2Card.pending_payment_states:
        return "Keep pending"
    return "Manual review"


@transaction.atomic
def apply_result(original: Payment, action: str, state: str, now: datetime) -> str:
    # The payment can change while waiting for the gateway. Lock first, then
    # read related rows again, including notifications committed during lookup.
    locked = Payment.objects.select_for_update().filter(pk=original.pk).first()
    if not locked:
        return "Already removed"
    payment = with_cleanup_evidence().get(pk=original.pk)
    if (
        any(
            getattr(payment, field) != getattr(original, field)
            for field in (
                "state",
                "created",
                "backend",
                "customer_id",
                "amount",
                "currency",
                "details",
                "extra",
            )
        )
        or cleanup_action(payment, now) != action
    ):
        return "Changed during cleanup"
    if action == DELETE:
        payment.delete()
        return DELETE
    result = outcome(state)
    if result == "Reject":
        payment.details["reject_reason"] = {
            "error": "Payment error",
            "cancelled": "Payment cancelled",
            "payment_cancelled": "Payment cancelled",
        }.get(state, state)
        payment.state = Payment.REJECTED
        payment.save(update_fields=["details", "state"])
    elif result == "Manual review":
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
            | Q(state=Payment.PENDING, created__lte=now - THEPAY_DELAY)
        )
        .order_by("pk")
    )
    if verbose:
        candidates = with_diagnostics(candidates)
    report = CleanupReport(verbose=verbose, now=now)
    failures = 0
    for payment in candidates.iterator(chunk_size=200):
        action = cleanup_action(payment, now)
        state = "expired" if action == EXPIRE else ""
        if action == CHECK:
            if failures >= 3:
                report.record(payment, "Deferred provider checks", Disposition.DEFER)
                continue
            try:
                state = provider_result(payment)
            except PaymentError as error:
                failures += 1
                if error.status_code == HTTPStatus.TOO_MANY_REQUESTS:
                    failures = 3
                report.record(payment, "Provider unavailable", Disposition.DEFER)
                continue
            failures = 0
        result = outcome(state) if state else action
        if apply and action in {CHECK, DELETE, EXPIRE} and result != "Keep pending":
            result = apply_result(payment, action, state, now)
        if result == DELETE:
            report.record(payment, result, Disposition.DELETE)
        elif result == "Reject" and action == EXPIRE:
            report.record(payment, EXPIRE, Disposition.EXPIRE)
        else:
            report.record(
                payment,
                f"{result} ({state})" if state else result,
                Disposition.REJECT if result == "Reject" else Disposition.RETAIN,
            )
    return report
