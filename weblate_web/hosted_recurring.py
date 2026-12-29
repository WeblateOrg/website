# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Website renewal mandates for explicitly transferred Hosted services."""

from __future__ import annotations

from datetime import datetime, timedelta
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING, Any
from uuid import UUID

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.signing import BadSignature, Signer
from django.db import OperationalError, connection, transaction
from django.db.models import Q
from django.utils import timezone

from weblate_web import hosted_checkout
from weblate_web.hosted_obligations import blocking_obligation
from weblate_web.models import (
    HostedCheckoutActivation,
    HostedConsentRevocation,
    HostedEntitlementPublication,
    HostedNoticeArchive,
    HostedReconstruction,
    HostedRecurringAuthority,
    HostedRenewalAttempt,
    HostedRenewalEvent,
    Service,
    Subscription,
)
from weblate_web.payments.models import Customer, Payment

if TYPE_CHECKING:
    from collections.abc import Callable
    from decimal import Decimal

    from weblate_web.payments.backends import Backend


def pending_generation(service: Service) -> int:
    return HostedConsentRevocation.objects.filter(activation_id=service.pk).count()


def matches_generation(value: object, expected: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value == expected


def withdrawn_consent(record: HostedRecurringAuthority, payment: Payment) -> bool:
    return HostedRenewalEvent.objects.filter(
        authority=record, key=f"withdrawn:{payment.pk}"
    ).exists()


def pending_consent(service: Service) -> Payment | None:
    activation = HostedCheckoutActivation.objects.filter(pk=service.pk).first()
    if not activation or not activation.matches(service):
        return None
    record = management(service)
    states = [Payment.NEW, Payment.PENDING, Payment.ACCEPTED]
    if not record:
        states.append(Payment.PROCESSED)
    payment = (
        Payment.objects.filter(
            customer_id=service.customer_id,
            created__gte=activation.activated_at,
            extra__hosted_checkout=True,
            extra__service=service.pk,
            extra__hosted_billing=service.hosted_billing,
            repeat=None,
            extra__hosted_consent__in=["m", "y"],
            state__in=states,
        )
        .order_by("-created", "-pk")
        .first()
    )
    if (
        not payment
        or not payment.draft_invoice
        or payment.draft_invoice.extra != payment.extra
    ):
        return None
    generation = payment.extra.get("hosted_consent_generation")
    expected = record.generation if record else pending_generation(service)
    if not matches_generation(generation, expected) or (
        record and withdrawn_consent(record, payment)
    ):
        return None
    if (
        payment.recurring in {"m", "y"}
        and payment.extra.get("hosted_consent") == payment.recurring
        and (
            payment.state != Payment.PROCESSED
            or Subscription.operational.filter(
                service=service, payment=payment
            ).exists()
        )
    ):
        return payment
    return None


def pending_token(payment: Payment) -> str:
    return f"pending:{payment.pk}:{payment.extra.get('hosted_consent_generation')}"


def disable_signer(record: HostedRecurringAuthority) -> Signer:
    return Signer(salt=f"hosted.disable-all.{record.pk}")


def disable_token(record: HostedRecurringAuthority, pending: Payment | None) -> str:
    if pending:
        return disable_signer(record).sign(
            f"all:pending:{pending.pk}:{record.generation}"
        )
    return str(record.generation)


class Revocation(StrEnum):
    DISABLED = "disabled"
    WITHDRAWN = "withdrawn"
    ALREADY_OFF = "already_off"
    STALE = "stale"


def ended_replacement(record: HostedRecurringAuthority, token: str) -> bool:
    """Match the original mandate after the displayed replacement disappeared."""
    prefix, _, suffix = token.rpartition(":")
    if suffix != str(record.generation) or not prefix.startswith("all:pending:"):
        return False
    try:
        pk = UUID(prefix.removeprefix("all:pending:"))
    except ValueError:
        return False
    activation = record.activation
    payment = Payment.objects.filter(
        pk=pk,
        customer_id=activation.customer_id,
        created__gte=activation.activated_at,
        extra__hosted_checkout=True,
        extra__service=activation.service_id,
        extra__hosted_billing=activation.billing,
        extra__hosted_consent__in=["m", "y"],
        repeat=None,
    ).first()
    return bool(
        payment
        and token == f"all:{pending_token(payment)}"
        and matches_generation(
            payment.extra.get("hosted_consent_generation"), record.generation
        )
        and (
            payment.state in {Payment.CANCELLED, Payment.REJECTED}
            or withdrawn_consent(record, payment)
        )
    )


def matches_disable(
    record: HostedRecurringAuthority, payment: Payment | None, token: str
) -> bool:
    """Honor the displayed generation even after cleanup of a failed draft."""
    try:
        original = disable_signer(record).unsign(token)
    except BadSignature:
        # Forms opened before this deployment require existing payment evidence.
        original = token
    else:
        if not payment and original.endswith(f":{record.generation}"):
            return True
    if payment:
        return original == f"all:{pending_token(payment)}"
    source = record.source
    if source and source.extra.get("hosted_consent"):
        adopted = pending_token(source)
        if original in {adopted, f"all:{adopted}"}:
            return True
    return original == str(record.generation) or ended_replacement(record, original)


def revoke(
    service: Service, record: HostedRecurringAuthority | None, token: str, actor: int
) -> Revocation:
    """Revoke consent under the service lock shared with transfer and settlement."""
    payment = pending_consent(service)
    if record and record.source:
        if matches_disable(record, payment, token):
            change_source(record, None, "owner")
            return Revocation.DISABLED
        if not payment and ended_replacement(record, f"all:{token}"):
            return Revocation.WITHDRAWN
    if payment and token == pending_token(payment):
        if record:
            HostedRenewalEvent.objects.create(
                authority=record,
                key=f"withdrawn:{payment.pk}",
                evidence={
                    "actor": actor,
                    "generation": record.generation,
                    "payment": str(payment.pk),
                    "reason": "owner",
                },
            )
        else:
            HostedConsentRevocation.objects.create(
                activation_id=service.pk,
                generation=pending_generation(service),
                payment_id=payment.pk,
                actor_id=actor,
            )
        return Revocation.WITHDRAWN
    if not payment:
        if record and not record.source_id:
            return Revocation.ALREADY_OFF
        if not record:
            previous = (
                HostedConsentRevocation.objects.filter(activation_id=service.pk)
                .order_by("-generation")
                .first()
            )
            if (
                previous
                and token == f"pending:{previous.payment_id}:{previous.generation}"
            ):
                return Revocation.ALREADY_OFF
    return Revocation.STALE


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
    if record.generation == record.evidence.get("initial_generation", 1):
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
    retire_warnings(record)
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
    generation = payment.extra.get("hosted_consent_generation")
    record.subscription = sub
    record.save(update_fields=["subscription"])
    if "hosted_consent" in payment.extra and (
        not matches_generation(generation, record.generation)
        or withdrawn_consent(record, payment)
    ):
        # A withdrawn replacement grants coverage without replacing the mandate.
        return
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
        defaults={
            "evidence": {
                "kind": kind,
                "generation": record.generation,
                "subscription": record.subscription_id,
                "boundary": record.subscription.expires.isoformat(),
                **details,
            }
        },
    )
    if created:
        transaction.on_commit(
            partial(deliver_notice, event.pk, scheduled=True), robust=True
        )


def warnings_for(record: HostedRecurringAuthority):
    return HostedRenewalEvent.objects.filter(
        authority=record, evidence__kind="hosted_inactive", superseded=None
    )


def retire_warnings(record: HostedRecurringAuthority) -> None:
    warnings_for(record).update(superseded=timezone.now())


def retry_time(failures: int) -> datetime | None:
    intervals = (1, 2, 4, 7)
    if failures > len(intervals):
        return None
    return timezone.now() + timedelta(days=intervals[failures - 1])


def attempt_delivery(task: Callable[[], None]) -> str:
    # Mail and storage backends raise provider-specific exceptions. Record
    # only the class name so payloads and recipient addresses stay private.
    try:
        task()
    except Exception as exc:  # pylint: disable=broad-exception-caught
        return type(exc).__name__[:180]
    return ""


def archive_status(
    service_id: int, *, event_id: int | None = None
) -> list[dict[str, Any]]:
    """Inspect CRM recovery metadata independently of the activation identity."""
    archives = HostedNoticeArchive.objects.filter(event__authority_id=service_id)
    if event_id is None:
        archives = archives.filter(completed=None)
    else:
        archives = archives.filter(event_id=event_id)
    rows = archives.order_by("event_id").values(
        "event_id",
        "customer_id",
        "interaction_id",
        "failures",
        "last_error",
        "retry_at",
        "completed",
    )
    result = []
    for values in rows:
        row = dict(values)
        stage = "attachment" if row.pop("interaction_id") else "interaction"
        status = "pending"
        if row["completed"]:
            status = "completed"
        elif row["failures"] and not row["retry_at"]:
            status = "exhausted"
        result.append(
            {
                **row,
                "service_id": service_id,
                "status": status,
                "stage": None if row["completed"] else stage,
            }
        )
    return result


def archive_notice(pk: int, *, scheduled: bool = False) -> None:
    """Lock the customer before the archive, as in Customer.merge()."""
    pending = HostedNoticeArchive.objects.filter(pk=pk, completed=None)
    # A merge may delete the original customer while we wait. Look up the
    # survivor in a fresh transaction. Further merges defer to the next scan.
    for _ in range(2):
        with transaction.atomic():
            customer_id = pending.values_list("customer_id", flat=True).first()
            if customer_id is None:
                return
            customer = (
                Customer.objects.select_for_update().filter(pk=customer_id).first()
            )
            if customer is None:
                continue
            archive = pending.select_for_update().filter(customer=customer).first()
            if archive:
                save_archive(archive, scheduled=scheduled)
                return


def save_archive(archive: HostedNoticeArchive, *, scheduled: bool) -> None:
    """Retry CRM persistence without sending or re-rendering customer mail."""
    if (
        scheduled
        and archive.failures
        and (not archive.retry_at or archive.retry_at > timezone.now())
    ):
        return
    archive.retry_at = None
    if error := attempt_delivery(partial(persist_archive, archive)):
        archive.failures += 1
        stage = "attachment" if archive.interaction_id else "interaction"
        archive.last_error = f"{stage}:{error}"[:180]
        archive.retry_at = retry_time(archive.failures)
    else:
        archive.completed = timezone.now()
        archive.message = b""
        archive.content = ""
        archive.details = {}
    archive.save()


def persist_archive(archive: HostedNoticeArchive) -> None:
    from weblate_web.crm.models import Interaction  # ruff: ignore[import-outside-top-level]

    sent = archive.event.customer_sent
    if not sent:
        raise RuntimeError("Missing customer dispatch timestamp")
    interaction = archive.interaction
    if interaction is None:
        with transaction.atomic():
            interaction = Interaction.objects.create(
                customer_id=archive.customer_id,
                origin=Interaction.Origin.EMAIL,
                timestamp=sent,
                summary=archive.details["subject"],
                content=archive.content,
                details=archive.details,
            )
        archive.interaction = interaction
    with transaction.atomic():
        interaction.attachment.save(
            archive.details["attachment"], ContentFile(bytes(archive.message))
        )


def retry_notices(now: datetime) -> None:
    due = HostedRenewalEvent.objects.filter(
        Q(retry_at__lte=now) | Q(failures=0),
        delivered=None,
        superseded=None,
        evidence__has_key="kind",
    )
    for pk in due.values_list("pk", flat=True).iterator(chunk_size=200):
        deliver_notice(pk, scheduled=True)
    archives = HostedNoticeArchive.objects.filter(
        Q(retry_at__lte=now) | Q(failures=0), completed=None
    )
    for pk in archives.values_list("pk", flat=True).iterator(chunk_size=200):
        archive_notice(pk, scheduled=True)


def relevant(
    event: HostedRenewalEvent, record: HostedRecurringAuthority, payment: Payment | None
) -> bool:
    sub = record.subscription
    evidence = event.evidence
    kind = evidence["kind"]
    if evidence.get("subscription", sub.pk) != sub.pk or not sub.enabled:
        return False
    if payment:
        return relevant_failure(record, payment)
    if evidence.get("generation", record.generation) != record.generation:
        return False
    if kind == "hosted_inactive":
        if not record.source_id:
            return False
        data = activity(sub.service, sub)
        if not data:
            raise RuntimeError("Missing activity")
        return bool(data["has_projects"] and data["findings"])
    return relevant_reminder(event, record)


def relevant_failure(record: HostedRecurringAuthority, payment: Payment) -> bool:
    sub = record.subscription
    if (
        payment.state != Payment.REJECTED
        or payment.customer_id != sub.service.customer_id
    ):
        return False
    attempt = HostedRenewalAttempt.objects.get(payment=payment)
    return attempt.boundary == sub.expires and (
        attempt.generation == record.generation
        or (
            attempt.generation + 1 == record.generation
            and not record.source_id
            and HostedRenewalEvent.objects.filter(
                authority=record,
                key=f"generation:{record.generation}",
                evidence__reason__in=["exhausted", "unavailable"],
            ).exists()
        )
    )


def relevant_reminder(
    event: HostedRenewalEvent, record: HostedRecurringAuthority
) -> bool:
    sub = record.subscription
    kind = event.evidence["kind"]
    if not event.key.startswith(f"reminder:{sub.expires.isoformat()}:"):
        return False
    now = timezone.now()
    # A new reminder slot replaces any unsent reminder for an earlier slot.
    if (now - sub.expires).days != (
        event.created - sub.expires
    ).days and sub.should_notify(now):
        return False
    return kind == reminder_kind(record, now)


def reminder_kind(record: HostedRecurringAuthority, now: datetime) -> str | None:
    sub = record.subscription
    if Payment.objects.filter(
        extra__hosted_billing=sub.service.hosted_billing,
        state__in=[Payment.PENDING, Payment.ACCEPTED],
    ).exists():
        return None
    if sub.expires <= now:
        return "payment_expired"
    return "payment_upcoming" if chargeable(record) else "payment_missing"


@transaction.atomic
def deliver_notice(pk: int, *, scheduled: bool = False) -> None:
    event = HostedRenewalEvent.objects.select_related("authority__activation").get(
        pk=pk
    )
    if event.delivered or event.superseded or "kind" not in event.evidence:
        return
    # Merge locks customers before services. The archive customer FK can be
    # checked as late as commit, after SMTP acceptance. Lock the original
    # customer first, then revalidate the activation under the service lock.
    if not event.customer_sent:
        # NO KEY UPDATE excludes merges and recipient edits while allowing
        # unrelated foreign key checks from payment callbacks.
        Customer.objects.select_for_update(
            no_key=connection.features.has_select_for_no_key_update
        ).filter(pk=event.authority.activation.customer_id).first()
    backend = None
    if payment_id := event.evidence.get("payment"):
        # Keep callback order (invoices, payment, service). Activation can
        # already hold a payment while waiting for this customer. Leave the
        # event due for the next scan instead of waiting in the opposite order.
        payment = Payment.objects.get(pk=payment_id)
        try:
            with transaction.atomic():
                backend = payment.get_payment_backend_class()(
                    payment, nowait=connection.vendor == "postgresql"
                )
        except OperationalError as exc:
            if getattr(exc.__cause__, "sqlstate", None) != "55P03":
                raise
            return
    service = Service.objects.select_for_update().get(pk=event.authority_id)
    event = HostedRenewalEvent.objects.select_for_update().get(pk=pk)
    if event.delivered or event.superseded:
        return
    if (
        scheduled
        and event.failures
        and (not event.retry_at or event.retry_at > timezone.now())
    ):
        return
    event.retry_at = None
    if error := attempt_delivery(partial(dispatch, event, service, backend)):
        event.failures += 1
        event.last_error = error
        event.retry_at = retry_time(event.failures)
    event.save(
        update_fields=[
            "delivered",
            "superseded",
            "failures",
            "last_error",
            "retry_at",
            "customer_sent",
        ]
    )


def dispatch(
    event: HostedRenewalEvent, service: Service, backend: Backend | None
) -> None:
    record = event.authority
    sub = record.subscription
    kind = event.evidence["kind"]
    if not record.activation.matches(service) or sub.service_id != service.pk:
        raise RuntimeError("Invalid renewal authority")
    if not relevant(event, record, backend.payment if backend else None):
        event.superseded = timezone.now()
    else:
        if not event.customer_sent:
            with transaction.atomic():
                if backend:
                    backend.send_notification("payment_failed", event_id=event.pk)
                else:
                    sub.send_notification(kind, audience="customer", event_id=event.pk)
            event.customer_sent = timezone.now()
            transaction.on_commit(
                partial(archive_notice, event.pk, scheduled=True), robust=True
            )
            if kind == "hosted_inactive":
                record.disable_at = event.customer_sent + timedelta(
                    days=service.hosted_snapshot["recurring_activity"]["notice_days"]
                )
                record.save(update_fields=["disable_at"])
        if not backend:
            with transaction.atomic():
                sub.send_notification(kind, audience="admin")
        event.delivered = timezone.now()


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
        retire_warnings(record)
        if record.disable_at:
            record.disable_at = None
            record.save(update_fields=["disable_at"])
        return
    now = timezone.now()
    if not record.disable_at and not warnings_for(record).exists():
        notify(
            record,
            "hosted_inactive",
            now.isoformat(),
            findings=data["findings"],
        )
    if (
        record.disable_at
        and record.disable_at <= now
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
    HostedRenewalAttempt.objects.filter(
        pk=attempt.pk, rejected_at=None, withdrawn=False
    ).update(rejected_at=timezone.now())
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
    kind = reminder_kind(record, now)
    if not kind:
        return
    notify(record, kind, f"{sub.expires.isoformat()}:{(now - sub.expires).days}")


def clear_obligations(service: Service, current: Payment | None) -> bool:
    from weblate_web.management.commands.recurring_payments import (  # ruff: ignore[import-outside-top-level]
        unresolved_thepay_renewals,
    )

    unresolved = unresolved_thepay_renewals().filter(
        extra__hosted_billing=service.hosted_billing
    )
    if current:
        unresolved = unresolved.exclude(pk=current.pk)
    if unresolved.exists() or blocking_obligation(
        service, include_quotes=True, current=current
    ):
        return False
    try:
        invoice, payment = hosted_checkout.obligations(service)
    except ValueError:
        return False
    return payment == current and (
        not invoice or bool(current and invoice == current.draft_invoice)
    )


def eligible(
    record: HostedRecurringAuthority, now: datetime, current: Payment | None = None
) -> bool:
    sub = record.subscription
    decision = hosted_checkout.authority(sub.service, financial=True, settling=True)
    return (
        decision.state == "external"
        and decision.subscription == sub
        and now - timedelta(days=10) <= sub.expires <= now + timedelta(days=3)
        and sub.uses_payment_lifecycle()
        and not sub.could_be_obsolete()
        and chargeable(record)
        and clear_obligations(sub.service, current)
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
        attempt.authority, timezone.now(), current
    ) or not hosted_checkout.valid_payment(current):
        attempt.withdrawn = True
        attempt.save(update_fields=["withdrawn"])
        current.state = Payment.CANCELLED
        current.save(update_fields=["state"])
        return False
    attempt.submitted = timezone.now()
    attempt.save(update_fields=["submitted"])
    return True
