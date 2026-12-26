# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Website renewal mandates for explicitly transferred Hosted services."""

from __future__ import annotations

from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from weblate_web import hosted_checkout
from weblate_web.models import (
    HostedEntitlementPublication,
    HostedReconstruction,
    HostedRecurringAuthority,
    HostedRenewalAttempt,
    HostedRenewalEvent,
    Service,
    Subscription,
)
from weblate_web.payments.models import Payment

if TYPE_CHECKING:
    from decimal import Decimal
    from uuid import UUID


def selected(service: Service) -> bool:
    return (service.pk, service.hosted_billing) in settings.HOSTED_RECURRING_ALLOWLIST


def activity(service: Service, sub: Subscription) -> dict[str, Any] | None:
    snapshot = service.hosted_snapshot
    data = snapshot.get("recurring_activity")
    stamp = service.hosted_snapshot_at
    if (
        not isinstance(data, dict)
        or not stamp
        or not timezone.now() - timedelta(minutes=15) <= stamp <= timezone.now()
        or snapshot.get("website_checkout_service") != service.pk
        or snapshot.get("payment_mode") != "external"
    ):
        return None
    if any(
        not isinstance(data.get(k), int) or isinstance(data.get(k), bool)
        for k in (
            "version",
            "service",
            "subscription",
            "revision",
            "notice_days",
            "inactive_days",
        )
    ) or any(
        not isinstance(data.get(k), bool)
        for k in ("has_projects", "has_project_admin", "pending_disable")
    ):
        return None
    if (
        data["version"] != 1
        or data["pending_disable"]
        or data["service"] != service.pk
        or data["subscription"] != sub.pk
        or not 0 <= data["notice_days"] <= 3650
    ):
        return None
    if (
        not service.hosted_billing
        or not isinstance(data.get("findings"), dict)
        or not HostedEntitlementPublication.objects.filter(
            pk=service.hosted_billing,
            service_id=service.pk,
            revision=data["revision"],
            acknowledged_revision=data["revision"],
            status="acknowledged",
        ).exists()
    ):
        return None
    return data


def valid_source(source: Payment, service: Service) -> bool:
    return (
        source.state == Payment.PROCESSED
        and not source.repeat_id
        and source.customer_id == service.customer_id
        and source.recurring in {"m", "y"}
        and source.backend == "thepay2-card"
        and source.get_currency_display() == "EUR"
        and not source.details.get(Payment.RECURRING_AUTHORIZATION_FAILURE)
        and source.extra.get("period", source.recurring) == source.recurring
        and not source.is_under_settlement_review
        and not source.details.get("disabled_recurring_period")
        and not source.has_unavailable_recurring_authorization
        and not source.extra.get("hosted_reconciliation_required")
        and not source.details.get("settlement_review")
        and not source.details.get("thepay_renewal_not_found")
        and not source.details.get("hosted_checkout_review")
        and not (source.paid_invoice and source.paid_invoice.is_credited)
    )


def mandate(sub: Subscription) -> HostedRecurringAuthority | None:
    record = HostedRecurringAuthority.objects.filter(
        subscription=sub, activation_id=sub.service_id
    ).first()
    if record and record.activation.matches(sub.service):
        return record
    return None


def verified_source(record: HostedRecurringAuthority, source: Payment) -> bool:
    """Bind the live payment to its original transfer or a later consent event."""
    service = record.subscription.service
    if not valid_source(source, service):
        return False
    if record.generation == 1:
        if record.evidence.get("source") != str(source.pk):
            return False
    elif not HostedRenewalEvent.objects.filter(
        authority=record,
        key=f"generation:{record.generation}",
        evidence__source=str(source.pk),
    ).exists():
        return False
    if hosted_checkout.marked(source):
        return (
            source.extra.get("hosted_checkout") is True
            and source.extra.get("hosted_consent") == source.recurring
            and source.extra.get("service") == service.pk
            and source.extra.get("hosted_billing") == service.hosted_billing
            and "billing" not in source.extra
            and source.draft_invoice is not None
            and source.draft_invoice.extra == source.extra
        )
    evidence = record.evidence.get("recurring", {})
    history = HostedReconstruction.objects.filter(service=service).first()
    if not history or evidence != history.evidence.get("recurring"):
        return False
    billings = [service.hosted_billing, *history.evidence.get("merged_billings", [])]
    return (
        evidence.get("status") == "active"
        and evidence.get("source") == str(source.pk)
        and evidence.get("backend") == source.backend
        and evidence.get("period") == source.recurring
        and str(source.extra.get("billing", service.hosted_billing))
        in {str(pk) for pk in billings}
        and history.evidence.get("workspace_id") == str(record.activation.workspace_id)
        and any(
            item.get("payment") == str(source.pk)
            for item in history.evidence.get("purchases", [])
        )
    )


def chargeable(record: HostedRecurringAuthority) -> bool:
    sub = record.subscription
    service = sub.service
    data = activity(service, sub)
    source = record.source
    return bool(
        settings.HOSTED_RECURRING_ENABLED
        and selected(service)
        and source
        and verified_source(record, source)
        and record.activation.matches(service)
        and not record.disable_at
        and data
        and not data["findings"]
        and data["has_projects"]
        and data["has_project_admin"]
        and service.hosted_snapshot.get("state") == "active"
        and sub.enabled
        and sub.package.get_repeat() in {"m", "y"}
        and not sub.reconstruction_id
        and sub.list_payments().filter(pk=source.pk).exists()
        and not HostedRenewalEvent.objects.filter(
            authority=record, evidence__retired=str(source.pk)
        ).exists()
    )


def change_source(
    record: HostedRecurringAuthority, payment: Payment | None, reason: str
) -> None:
    """Rotate consent under the service lock, preserving the historical payment."""
    if record.source_id == (payment.pk if payment else None):
        return
    retired = str(record.source_id) if record.source_id else None
    record.generation += 1
    record.source = payment
    record.disable_at = None
    record.save(update_fields=["source", "generation", "disable_at"])
    HostedRenewalEvent.objects.create(
        authority=record,
        key=f"generation:{record.generation}",
        evidence={
            "reason": reason,
            "retired": retired,
            "source": str(payment.pk) if payment else None,
        },
    )
    for attempt in HostedRenewalAttempt.objects.filter(
        authority=record, submitted=None, withdrawn=False
    ):
        attempt.withdrawn = True
        attempt.save(update_fields=["withdrawn"])
        transaction.on_commit(partial(withdraw, attempt.pk))


def withdraw(pk: UUID) -> None:
    # Do not acquire a payment lock while holding a service lock.
    Payment.objects.filter(
        pk=pk, state=Payment.PENDING, hostedrenewalattempt__withdrawn=True
    ).update(state=Payment.CANCELLED)


def purchase_settled(sub: Subscription, payment: Payment) -> None:
    record = HostedRecurringAuthority.objects.filter(
        activation_id=sub.service_id
    ).first()
    if not record:
        return
    if payment.repeat_id:
        if payment.details.get(Payment.RECURRING_AUTHORIZATION_FAILURE):
            change_source(record, None, "unavailable")
        return
    if (
        payment.extra.get("hosted_consent_generation", record.generation)
        != record.generation
    ):
        # Consent submitted before an intervening cancellation cannot replace it.
        return
    record.subscription = sub
    record.save(update_fields=["subscription"])
    source = (
        payment
        if valid_source(payment, sub.service)
        and payment.extra.get("hosted_consent") == payment.recurring
        else None
    )
    change_source(record, source, "purchase")


def instruction(payment: Payment, service: Service, *, settling: bool) -> bool:
    extra = payment.extra
    if not payment.repeat_id:
        if "hosted_automatic" in extra or "hosted_generation" in extra:
            return False
        if "hosted_consent" not in extra:
            return not payment.recurring
        return (
            (settling or selected(service))
            and isinstance(extra["hosted_consent"], str)
            and extra["hosted_consent"] in {"m", "y"}
            and payment.draft_invoice is not None
            and (package := payment.draft_invoice.get_package()) is not None
            and extra["hosted_consent"] == package.get_repeat()
            and (
                payment.recurring == extra["hosted_consent"]
                or (settling and not payment.recurring)
            )
        )
    if (
        extra.get("hosted_automatic") is not True
        or payment.recurring
        or "hosted_consent" in extra
        or not isinstance(extra.get("hosted_generation"), int)
        or isinstance(extra.get("hosted_generation"), bool)
    ):
        return False
    attempt = HostedRenewalAttempt.objects.filter(
        payment=payment,
        authority_id=service.pk,
        generation=extra["hosted_generation"],
        withdrawn=False,
    ).first()
    if not attempt or (settling and not attempt.submitted):
        return False
    record = attempt.authority
    return (
        record.subscription_id == extra.get("subscription")
        and record.generation == attempt.generation
        and record.source_id == payment.repeat_id
        and payment.repeat is not None
        and payment.repeat.backend == payment.backend
        and payment.repeat.customer_id == payment.customer_id
        and verified_source(record, payment.repeat)
        and record.subscription.expires == attempt.boundary
        and extra.get("start_date") == attempt.boundary.isoformat()
        and extra.get("hosted_package") == record.subscription.package.name
        and payment.details.get("recurring_attempt")
        in range(1, Payment.RECURRING_ATTEMPT_LIMIT + 1)
    )


def notify(
    record: HostedRecurringAuthority, kind: str, slot: str, **details: Any
) -> None:
    category = (
        "reminder"
        if kind in {"payment_upcoming", "payment_missing", "payment_expired"}
        else kind
    )
    event, created = HostedRenewalEvent.objects.get_or_create(
        authority=record,
        key=f"{category}:{slot}",
        defaults={"evidence": {"kind": kind, **details}},
    )
    if created:
        transaction.on_commit(partial(deliver_notice, event.pk), robust=True)


@transaction.atomic
def deliver_notice(pk: int) -> None:
    event = HostedRenewalEvent.objects.select_for_update().get(pk=pk)
    if event.delivered:
        return
    sub = event.authority.subscription
    if not event.authority.activation.matches(sub.service):
        return
    if payment_id := event.evidence.get("payment"):
        payment = Payment.objects.get(pk=payment_id)
        payment.get_payment_backend().send_notification("payment_failed")
    else:
        sub.send_notification(event.evidence["kind"])
    event.delivered = timezone.now()
    event.save(update_fields=["delivered"])


@transaction.atomic
def check_activity(service_id: int) -> None:
    service = Service.objects.select_for_update().get(pk=service_id)
    record = HostedRecurringAuthority.objects.get(pk=service_id)
    if (
        not record.activation.matches(service)
        or not record.source_id
        or record.subscription.service_id != service_id
    ):
        return
    data = activity(service, record.subscription)
    if not data:
        return
    if not data["has_projects"]:
        # An empty workspace cannot renew and provides no recovery evidence.
        return
    if not data["findings"]:
        if record.disable_at:
            record.disable_at = None
            record.save(update_fields=["disable_at"])
        return
    now = timezone.now()
    if not record.disable_at:
        record.disable_at = now + timedelta(days=data["notice_days"])
        record.save(update_fields=["disable_at"])
        notify(
            record,
            "hosted_inactive",
            record.disable_at.isoformat(),
            findings=data["findings"],
        )
    if (
        record.disable_at <= now
        and service.hosted_snapshot_at
        and record.disable_at <= service.hosted_snapshot_at
    ):
        change_source(record, None, "inactive")


def management(service: Service) -> HostedRecurringAuthority | None:
    record = HostedRecurringAuthority.objects.filter(pk=service.pk).first()
    if (
        record
        and record.activation.matches(service)
        and record.subscription.service_id == service.pk
    ):
        return record
    return None


def estimate(sub: Subscription) -> Decimal:
    from weblate_web.payments.models import calculate_vat_amount  # ruff: ignore[import-outside-top-level]

    amount = sub.get_expected_payment_amount()
    return amount + calculate_vat_amount(amount, sub.service.customer.vat_rate)


def failed_attempt(payment: Payment) -> None:
    attempt = HostedRenewalAttempt.objects.filter(payment=payment).first()
    if not attempt:
        return
    service = Service.objects.select_for_update().get(pk=attempt.authority_id)
    record = management(service)
    if not record or record.generation != attempt.generation:
        return
    notify(record, "payment_failed", str(payment.pk), payment=str(payment.pk))
    if payment.is_final_recurring_attempt:
        change_source(
            record,
            None,
            "unavailable"
            if payment.has_unavailable_recurring_authorization
            else "exhausted",
        )


def reminders(sub: Subscription, now: datetime) -> None:
    record = mandate(sub)
    if not record or not (
        sub.should_notify(now) or timedelta(0) <= now - sub.expires < timedelta(days=1)
    ):
        return
    if Payment.objects.filter(
        extra__hosted_billing=sub.service.hosted_billing,
        state__in=[Payment.PENDING, Payment.ACCEPTED],
    ).exists():
        return
    kind = "payment_missing"
    if sub.expires <= now:
        kind = "payment_expired"
    elif record.source_id and chargeable(record):
        kind = "payment_upcoming"
    notify(record, kind, f"{sub.expires.isoformat()}:{(now - sub.expires).days}")


def eligible(record: HostedRecurringAuthority, now: datetime) -> bool:
    sub = record.subscription
    decision = hosted_checkout.authority(sub.service, financial=True, settling=True)
    return (
        decision.state == "external"
        and decision.subscription == sub
        and now - timedelta(days=10) <= sub.expires <= now + timedelta(days=3)
        and chargeable(record)
    )


@transaction.atomic(durable=True)
def claim(payment: Payment) -> bool:
    """Commit a single submission decision before making the provider request."""
    backend = payment.get_payment_backend()
    current = backend.payment
    if current.state != Payment.PENDING:
        return False
    service = Service.objects.select_for_update().get(pk=current.extra["service"])
    list(
        Subscription.objects.select_for_update().filter(service=service).order_by("pk")
    )
    attempt = HostedRenewalAttempt.objects.select_for_update().get(payment=current)
    if attempt.submitted or attempt.withdrawn:
        return False
    if not eligible(
        attempt.authority, timezone.now()
    ) or not hosted_checkout.valid_payment(current):
        attempt.withdrawn = True
        attempt.save(update_fields=["withdrawn"])
        current.state = Payment.CANCELLED
        current.save(update_fields=["state"])
        return False
    attempt.submitted = timezone.now()
    attempt.save(update_fields=["submitted"])
    return True
