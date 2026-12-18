# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import starmap
from typing import Any

import requests
from django.conf import settings
from django.core.signing import dumps
from django.db import connection, transaction
from django.db.models import F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.db.models.signals import post_delete, post_save
from django.utils import timezone

from weblate_web.categories import ServiceCategory
from weblate_web.models import (
    ExternalSyncState,
    HostedCheckoutActivation,
    HostedCheckoutRelease,
    HostedPlanPeriod,
    Package,
    Service,
    Subscription,
)
from weblate_web.models import HostedEntitlementPublication as Publication
from weblate_web.packages import package_to_hosted_plan

SALT = "weblate.hosted.entitlement"
BACKOFF = (1, 5, 15, 60, 240)


@dataclass(frozen=True)
class Entitlement:
    billing: int
    service: int
    subscription: int
    plan: str
    state: str
    paid_until: datetime | None

    def snapshot(self) -> dict[str, Any]:
        return {
            "version": 1,
            "billing": self.billing,
            "service": self.service,
            "subscription": self.subscription,
            "plan": self.plan,
            "state": self.state,
            "paid_until": self.paid_until.astimezone(UTC)
            .isoformat()
            .replace("+00:00", "Z")
            if self.paid_until
            else None,
        }


@dataclass(frozen=True)
class Outcome:
    status: str
    detail: str = ""


def calculate_entitlement(
    service: Service,
    now: datetime,
    publication: Publication | None = None,
    *,
    include_reconstructed: bool = False,
) -> Entitlement | Outcome:
    billing = service.hosted_billing
    if not billing or billing < 1:
        return Outcome("unlinked")
    if ExternalSyncState.objects.filter(key=f"hosted-deleted-{billing}").exists():
        return Outcome("deleted")

    previous_id = publication.desired["subscription"] if publication else None
    subscription = select_subscription(
        service, now, previous_id, include_reconstructed=include_reconstructed
    )
    return period_entitlement(service.pk, billing, now, subscription)


def period_entitlement(
    service_id: int,
    billing: int,
    now: datetime,
    subscription: PurchasedPeriod | Outcome,
) -> Entitlement | Outcome:
    """Evaluate the same purchased period for persisted and proposed subscriptions."""
    if isinstance(subscription, Outcome):
        return subscription
    until = subscription.until
    if subscription.category != ServiceCategory.SHARED:
        return Outcome("unmapped", subscription.package)
    try:
        plan = package_to_hosted_plan(subscription.package)
    except ValueError:
        return Outcome("unmapped", subscription.package)
    state = "active" if until > now else "expired"
    if not subscription.enabled:
        state = "terminated"
    return Entitlement(
        billing,
        service_id,
        subscription.pk,
        plan,
        state,
        until if subscription.enabled else None,
    )


@dataclass(frozen=True)
class PurchasedPeriod:
    pk: int
    enabled: bool
    expires: datetime
    scheduled: bool
    package: str
    category: int
    until: datetime


def select_subscription(
    service: Service,
    now: datetime,
    previous_id: int | None,
    *,
    include_reconstructed: bool = False,
) -> PurchasedPeriod | Outcome:
    # Read eligibility, competing subscriptions and scheduled periods in one
    # statement. Expiry-only updates need not acquire the service row lock.
    period = HostedPlanPeriod.objects.filter(
        Q(until__gt=now) | Q(until=OuterRef("expires")),
        subscription_id=OuterRef("pk"),
    ).order_by("until")
    scheduled = Q(hosted_starts_at__isnull=False, hosted_starts_at__gt=now)
    subscriptions = service.shared_subscriptions
    if include_reconstructed:
        subscriptions = Subscription.objects.filter(
            service=service, package__category=ServiceCategory.SHARED
        )
    candidates = (
        subscriptions.annotate(
            scheduled=scheduled,
            is_current=Q(enabled=True, expires__gt=now) & ~scheduled,
            is_previous=Q(pk=previous_id),
            effective_package=Coalesce(
                Subquery(period.values("package__name")[:1]), F("package__name")
            ),
            effective_category=Coalesce(
                Subquery(period.values("package__category")[:1]), F("package__category")
            ),
            effective_end=Coalesce(Subquery(period.values("until")[:1]), F("expires")),
        )
        .order_by("-is_current", "-is_previous", "-scheduled", "-expires")
        .values_list(
            "pk",
            "enabled",
            "expires",
            "scheduled",
            "effective_package",
            "effective_category",
            "effective_end",
        )[:2]
    )
    return choose_period(list(starmap(PurchasedPeriod, candidates)), now, previous_id)


def choose_period(
    choices: list[PurchasedPeriod], now: datetime, previous_id: int | None
) -> PurchasedPeriod | Outcome:
    """Resolve candidates ordered by current, previous, scheduled and expiry."""
    if not choices:
        return Outcome("missing")
    first = choices[0]
    active = not first.scheduled and first.enabled and first.expires > now
    # A missing source is not evidence that a different historical
    # subscription should revoke the last published entitlement.
    if not active and previous_id is not None and first.pk != previous_id:
        return Outcome("missing", f"subscription={previous_id}")
    if first.scheduled:
        return Outcome("scheduled", f"subscription={first.pk}")
    if len(choices) > 1:
        second = choices[1]
        if not second.scheduled and second.enabled and second.expires > now:
            return Outcome("ambiguous")
        if previous_id is None and not active and first.expires == second.expires:
            return Outcome("ambiguous")
    return first


def enabled(service_id: int, billing: int | None) -> bool:
    return bool(
        settings.HOSTED_ENTITLEMENTS_ENABLED
        and billing
        and (service_id, billing) in settings.HOSTED_ENTITLEMENTS_ALLOWLIST
    )


def legacy_renewal_blocked(
    service_id: int | None, billing: int, *, reconstruction: bool = False
) -> bool:
    """Only locally managed billings can settle a legacy CRM renewal."""
    # A missing acknowledgement can mean Hosted already applied a snapshot.
    # Retain this protection across retries, subsequent revisions and pauses.
    if (
        HostedCheckoutActivation.objects.filter(billing=billing).exists()
        or Publication.objects.filter(pk=billing).exists()
    ):
        return True
    service = (
        Service.objects.filter(hosted_billing=billing).only("hosted_snapshot").first()
    )
    if service is None:
        # Standalone legacy payments can predate service synchronization.
        return service_id is not None
    return (
        (service_id is not None and service_id != service.pk)
        or (
            not reconstruction and "website_checkout_service" in service.hosted_snapshot
        )
        or HostedCheckoutActivation.objects.filter(service=service).exists()
        or enabled(service.pk, billing)
        or service.hosted_snapshot.get("payment_mode") == "external"
    )


def reconciliation_target(
    service: Service, publication: Publication | None
) -> Entitlement | Outcome:
    """Keep live reconciliation and its read-only preview in agreement."""
    if publication and publication.status == "conflict":
        return Outcome("conflict", publication.diagnostic)
    reservation = service.hosted_snapshot.get("website_checkout_service")
    activation = HostedCheckoutActivation.objects.filter(
        Q(service=service) | Q(billing=service.hosted_billing)
    ).first()
    invalid_reservation = reservation is not None and (
        reservation != service.pk or not activation
    )
    # A worker with stale rollout settings must not publish after release.
    if invalid_reservation or (
        not activation
        and service.hosted_billing is not None
        and HostedCheckoutRelease.objects.filter(
            service=service, billing=service.hosted_billing, outcome="released"
        ).exists()
    ):
        return Outcome("conflict", "checkout_reservation")
    missing_lock = (
        not reservation and service.hosted_snapshot.get("payment_mode") != "external"
    )
    if activation and (
        not activation.matches(service)
        or missing_lock
        or (publication and publication.service_id != service.pk)
    ):
        return Outcome("conflict", "checkout_authority")
    result = calculate_entitlement(service, timezone.now(), publication)
    if not isinstance(result, Outcome):
        return result
    if (
        result.status == "scheduled"
        and publication
        and publication.service_id == service.pk
        and publication.desired["state"] == "terminated"
        and publication.status in {"pending", "failed"}
    ):
        # The scheduled purchase does not supersede the termination until
        # its start. Selection has already verified the subscription identity.
        return Outcome(publication.status, publication.diagnostic)
    return result


def refresh(
    service_id: int,
    *,
    resend: bool = False,
    retry_failed: bool = False,
    billing: int | None = None,
) -> Outcome:
    """Serialize calculation and revision allocation, including the first snapshot."""
    if not settings.HOSTED_ENTITLEMENTS_ENABLED or (
        billing is not None and not enabled(service_id, billing)
    ):
        return Outcome("disabled")
    with transaction.atomic():
        services = Service.objects.filter(pk=service_id)
        if billing is not None:
            services = services.filter(hosted_billing=billing)
        if connection.vendor == "sqlite":
            # SQLite has no row locks. Acquire its writer lock before reading.
            services.update(hosted_billing=F("hosted_billing"))
        service = services.select_for_update().first()
        if (
            not service
            or not service.hosted_billing
            or not enabled(service_id, service.hosted_billing)
        ):
            return Outcome("disabled")
        publication = (
            Publication.objects.select_for_update()
            .filter(pk=service.hosted_billing)
            .first()
        )
        result = reconciliation_target(service, publication)
        if isinstance(result, Outcome):
            if publication and result.status == "failed" and retry_failed:
                return enqueue(publication)
            if (
                publication
                and publication.status == "pending"
                and result.status != "pending"
            ):
                publication.status = "suspended"
                publication.diagnostic = result.status
                publication.save()
            return result
        return stage(publication, result, resend=resend, retry_failed=retry_failed)


def stage(
    publication: Publication | None,
    entitlement: Entitlement,
    *,
    resend: bool,
    retry_failed: bool,
) -> Outcome:
    desired = entitlement.snapshot()
    if publication is None:
        publication = Publication(billing=entitlement.billing)
    elif publication.desired != desired:
        publication.revision += 1
    elif publication.status == "pending":
        return Outcome("pending")
    elif publication.status == "acknowledged" and not resend:
        return Outcome("unchanged")
    elif publication.status == "failed" and not retry_failed:
        return Outcome("failed", publication.diagnostic)
    publication.desired = desired
    publication.service_id = entitlement.service
    return enqueue(publication)


def enqueue(publication: Publication) -> Outcome:
    publication.status = "pending"
    publication.next_attempt = timezone.now()
    # A previous attempt still owns the billing lease. Wait for its result
    # before sending a replacement over potentially conflicting remote state.
    publication.attempts = 0
    publication.diagnostic = ""
    publication.save()
    return Outcome("pending")


def send_snapshot(payload: dict[str, Any]) -> Outcome:
    secret = getattr(settings, "PAYMENT_SECRET", "")
    if not secret:
        return Outcome("failed", "missing_secret")
    try:
        response = requests.post(
            settings.HOSTED_ENTITLEMENTS_API,
            data={"payload": dumps(payload, key=secret, salt=SALT)},
            timeout=60,
            allow_redirects=False,
        )
    except requests.RequestException as error:
        return Outcome("retry", type(error).__name__)
    code = response.status_code
    try:
        data = response.json()
    except ValueError:
        data = None
    if code != 200:
        return response_error(code, data)
    return validate_response(data, payload)


def response_error(code: int, data: Any) -> Outcome:
    # Only retain documented error codes, never arbitrary remote text.
    reason = data.get("error") if isinstance(data, dict) else None
    if not isinstance(reason, str):
        reason = ""
    if code == 409:
        if reason in {
            "stale_revision",
            "service_conflict",
            "revision_conflict",
            "entitlement_drift",
        }:
            return Outcome("conflict", reason)
        return Outcome("conflict", "revision_conflict")
    status = "retry" if code in {408, 429} or code >= 500 else "failed"
    if reason in {
        "entitlements_disabled",
        "not_configured",
        "application_failed",
        "merge_history_changed",
        "invalid_signature",
        "invalid_payload",
        "unsupported_version",
        "invalid_state",
        "invalid_paid_until",
        "unknown_billing",
        "unknown_plan",
        "free_plan",
    }:
        return Outcome(status, reason)
    return Outcome(status, f"HTTP {code}")


def validate_response(data: Any, payload: dict[str, Any]) -> Outcome:
    if isinstance(data, dict):
        for key in ("error", "status"):
            reason = data.get(key)
            if not isinstance(reason, str):
                continue
            if reason == "service_conflict":
                return Outcome("conflict", reason)
            if reason in {"stale", "stale_revision"}:
                return Outcome("conflict", "stale_revision")
            if reason in {"conflict", "revision_conflict", "payload_conflict"}:
                return Outcome("conflict", "revision_conflict")
    if (
        not isinstance(data, dict)
        or "error" in data
        or not isinstance(data.get("status"), str)
        or data["status"] not in {"applied", "unchanged"}
        or any(
            not isinstance(data.get(key), int)
            or isinstance(data[key], bool)
            or data[key] != payload[key]
            for key in ("billing", "service", "revision")
        )
    ):
        return Outcome("failed", "invalid_acknowledgement")
    return Outcome("acknowledged", data["status"])


def deliver(
    service_id: int, billing: int, *, resend: bool = False, retry_failed: bool = False
) -> Outcome:
    """Claim the current snapshot, release locks, then conditionally record its result."""
    with transaction.atomic(durable=True):
        result = refresh(
            service_id, billing=billing, resend=resend, retry_failed=retry_failed
        )
        if result.status != "pending":
            return result
        publication = Publication.objects.get(pk=billing)
        now = timezone.now()
        if (publication.next_attempt and publication.next_attempt > now) or (
            publication.lease_until and publication.lease_until > now
        ):
            return Outcome("pending")
        publication.lease_until = now + timedelta(minutes=3)
        publication.save(update_fields=["lease_until"])
    leased = Publication.objects.filter(pk=billing, lease_until=publication.lease_until)
    current = leased.filter(
        service_id=service_id,
        revision=publication.revision,
        status="pending",
    )
    if (
        not enabled(service_id, billing)
        or not Service.objects.filter(pk=service_id, hosted_billing=billing).exists()
        or ExternalSyncState.objects.filter(key=f"hosted-deleted-{billing}").exists()
        or not current.exists()
    ):
        leased.update(lease_until=None)
        return Outcome("superseded")
    result = send_snapshot({**publication.desired, "revision": publication.revision})
    publication.attempts += 1
    fields: dict[str, Any] = {
        "lease_until": None,
        "next_attempt": None,
        "attempts": publication.attempts,
        "diagnostic": result.detail,
        "status": result.status,
    }
    if result.status == "acknowledged":
        fields.update(
            acknowledged_revision=publication.revision,
            acknowledged_at=timezone.now(),
            diagnostic="",
        )
    elif result.status == "retry":
        if publication.attempts <= len(BACKOFF):
            fields.update(
                status="pending",
                next_attempt=timezone.now()
                + timedelta(minutes=BACKOFF[publication.attempts - 1]),
            )
        else:
            fields["status"] = "failed"
            result = Outcome("failed", result.detail)
    if current.update(**fields):
        return result
    # Never acknowledge or retry a superseded snapshot. A conflict, however,
    # concerns the whole billing, even if a newer local edit is already queued.
    if result.status == "conflict" and leased.filter(
        status__in=["pending", "suspended"]
    ).update(
        status="conflict", diagnostic=result.detail, lease_until=None, next_attempt=None
    ):
        return result
    leased.update(lease_until=None)
    return Outcome("superseded")


def queue_service(service_id: int) -> None:
    if settings.HOSTED_ENTITLEMENTS_ENABLED and any(
        pk == service_id for pk, _ in settings.HOSTED_ENTITLEMENTS_ALLOWLIST
    ):
        transaction.on_commit(partial(refresh, service_id), robust=True)


def source_changed(
    sender, instance, *, raw=False, update_fields=None, **kwargs
) -> None:
    if raw or not settings.HOSTED_ENTITLEMENTS_ENABLED:
        return
    if sender is Subscription:
        queue_service(instance.service_id)
    elif sender is Service:
        if update_fields is None or "hosted_billing" in update_fields:
            queue_service(instance.pk)
    elif update_fields is None or {"category", "name"}.intersection(update_fields):
        transaction.on_commit(partial(refresh_package, instance.pk), robust=True)


def refresh_package(package_id: int) -> None:
    affected = (
        Subscription.objects.filter(
            Q(package_id=package_id) | Q(hostedplanperiod__package_id=package_id),
            service_id__in=[pk for pk, _ in settings.HOSTED_ENTITLEMENTS_ALLOWLIST],
        )
        .order_by()
        .values_list("service_id", flat=True)
        .distinct()
    )
    for service_id in affected.iterator():
        refresh(service_id)


def register_hooks() -> None:
    for model in (Service, Subscription, Package):
        post_save.connect(source_changed, sender=model)
    post_delete.connect(source_changed, sender=Subscription)
