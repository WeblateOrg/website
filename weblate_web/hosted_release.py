# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Coordinated release of a signed Hosted reservation before activation."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.db.models import Q

from weblate_web.hosted_association import HostedAssociationConflict, validated_history
from weblate_web.hosted_obligations import blocking_obligation, renewal_obligations
from weblate_web.hosted_services import (
    apply_snapshot,
    lock_hosted_sync,
    read_counter,
    read_string,
    snapshot_timestamp,
    validate_hosted_snapshot,
)
from weblate_web.invoices.models import Invoice
from weblate_web.management.commands.recurring_payments import (
    unresolved_thepay_renewals,
)
from weblate_web.models import (
    ExternalSyncState,
    HostedCheckoutActivation,
    HostedCheckoutRelease,
    HostedEntitlementPublication,
    Service,
    ServiceKind,
)
from weblate_web.payments.cleanup import settlement_hold, with_cleanup_evidence
from weblate_web.payments.models import Payment

if TYPE_CHECKING:
    from datetime import datetime

    from weblate_web.hosted_services import HostedSnapshot


@dataclass(frozen=True)
class Reservation:
    billing: int
    service_id: int
    customer_id: int
    workspace_id: UUID
    reserved_at: datetime


def parse_release(
    payload: dict[str, Any],
) -> tuple[Reservation, HostedCheckoutRelease | None, HostedSnapshot | None]:
    if len(payload) != 1:
        raise ValueError
    action, data = next(iter(payload.items()))
    keys = {"billing", "service_id", "customer_id", "workspace_id", "reserved_at"}
    if action == "release_checkout":
        keys.update({"release_id", "snapshot"})
    if not isinstance(data, dict) or set(data) != keys:
        raise ValueError
    reservation = Reservation(
        billing=read_counter(data["billing"], minimum=1),
        service_id=read_counter(data["service_id"], minimum=1),
        customer_id=read_counter(data["customer_id"], minimum=1),
        workspace_id=UUID(read_string(data["workspace_id"], 36)),
        reserved_at=snapshot_timestamp(data["reserved_at"]),
    )
    if action == "check_checkout_release":
        return reservation, None, None
    release_id = UUID(read_string(data["release_id"], 36))
    if str(release_id) != data["release_id"]:
        raise ValueError
    snapshot = validate_hosted_snapshot(data["snapshot"])
    if {
        "lookup_billings",
        "check_checkout_release",
        "release_checkout",
        "service_id",
        "customer_id",
    }.intersection(data["snapshot"]):
        raise ValueError
    encoded = json.dumps(
        data["snapshot"], sort_keys=True, separators=(",", ":")
    ).encode()
    receipt = HostedCheckoutRelease(
        release_id=release_id,
        billing=reservation.billing,
        service_id=reservation.service_id,
        customer_id=reservation.customer_id,
        workspace_id=reservation.workspace_id,
        reserved_at=reservation.reserved_at,
        snapshot_at=snapshot.timestamp,
        fingerprint=hashlib.sha256(encoded).hexdigest(),
    )
    return reservation, receipt, snapshot


def check_authority(reservation: Reservation, service: Service) -> None:
    billing = reservation.billing
    snapshot = service.hosted_snapshot
    if (
        service.kind != ServiceKind.SERVICE
        or snapshot.get("workspace_id") != str(reservation.workspace_id)
        or snapshot.get("payment_mode") != "local"
        or snapshot.get("historical_migration")
        or ExternalSyncState.objects.filter(key=f"hosted-deleted-{billing}").exists()
    ):
        raise HostedAssociationConflict("checkout_identity_conflict")
    pair = (service.pk, billing)
    if (
        pair in settings.HOSTED_CHECKOUT_ALLOWLIST
        or pair in settings.HOSTED_ENTITLEMENTS_ALLOWLIST
    ):
        raise HostedAssociationConflict("checkout_allowlisted")
    match = Q(service_id=service.pk) | Q(billing=billing)
    if (
        HostedCheckoutActivation.objects.filter(match).exists()
        or HostedEntitlementPublication.objects.filter(match).exists()
    ):
        raise HostedAssociationConflict("checkout_authority_conflict")


def check_finances(service: Service, references: list[UUID]) -> None:
    if blocking_obligation(service, include_quotes=True):
        raise HostedAssociationConflict("outstanding_obligation")
    billing = service.hosted_billing
    if not billing:
        raise HostedAssociationConflict("checkout_identity_conflict")
    history = validated_history(billing, references)
    tags = [billing, str(billing)]
    invoices, match = renewal_obligations(service)
    tagged = Q(extra__billing__in=tags) | Q(extra__hosted_billing__in=tags)
    linked = Invoice.objects.filter(tagged | Q(extra__service=service.pk))
    if (
        invoices
        or linked.filter(
            ~Q(customer_id=service.customer_id)
            | Q(extra__has_key="hosted_checkout")
            | Q(extra__has_key="hosted_billing")
        ).exists()
    ):
        raise HostedAssociationConflict("invoice_conflict")
    targets = (
        match
        | tagged
        | Q(pk__in=references)
        | Q(pk__in=history)
        | Q(repeat_id__in=history)
    )
    if unresolved_thepay_renewals().filter(targets).exists():
        raise HostedAssociationConflict("outstanding_payment")
    for payment in with_cleanup_evidence().filter(targets):
        if (
            payment.customer_id != service.customer_id
            or not isinstance(payment.extra, dict)
            or payment.extra.get("billing", billing) not in tags
            or payment.extra.get("service", service.pk) != service.pk
            or {"hosted_checkout", "hosted_billing"}.intersection(payment.extra)
        ):
            raise HostedAssociationConflict("payment_ownership_conflict")
        if (
            payment.extra.get("hosted_reconciliation_required")
            or payment.is_under_settlement_review
            or payment.details.get("hosted_checkout_review")
            or payment.state in {Payment.NEW, Payment.PENDING, Payment.ACCEPTED}
        ):
            raise HostedAssociationConflict("outstanding_payment")
        if payment.state != Payment.PROCESSED and (
            payment.paid_invoice_id or settlement_hold(payment)
        ):
            raise HostedAssociationConflict("outstanding_payment")


def check_generation(
    service: Service, reservation: Reservation, receipt: HostedCheckoutRelease | None
) -> HostedCheckoutRelease | None:
    previous = (
        HostedCheckoutRelease.objects.filter(pk=receipt.pk).first() if receipt else None
    )
    marker = service.hosted_snapshot.get("website_checkout_service")
    if previous:
        if (
            Reservation(
                previous.billing,
                previous.service_id,
                previous.customer_id,
                previous.workspace_id,
                previous.reserved_at,
            )
            != reservation
            or previous.snapshot_at != service.hosted_snapshot_at
            or marker is not None
        ):
            raise HostedAssociationConflict("checkout_release_conflict")
    elif marker != service.pk or service.hosted_snapshot_at != reservation.reserved_at:
        raise HostedAssociationConflict("stale_reservation")
    return previous


def store_release(
    service: Service,
    snapshot: HostedSnapshot,
    receipt: HostedCheckoutRelease,
    previous: HostedCheckoutRelease | None,
) -> None:
    if (
        snapshot.deleted
        or snapshot.billing != receipt.billing
        or snapshot.metadata["workspace_id"] != str(receipt.workspace_id)
        or snapshot.metadata["payment_mode"] != "local"
        or "website_checkout_service" in snapshot.metadata
    ):
        raise HostedAssociationConflict("checkout_snapshot_conflict")
    if previous and previous.snapshot_at == snapshot.timestamp:
        if previous.fingerprint != receipt.fingerprint:
            raise HostedAssociationConflict("checkout_release_conflict")
        return
    if (
        not service.hosted_snapshot_at
        or snapshot.timestamp <= service.hosted_snapshot_at
    ):
        raise HostedAssociationConflict("stale_snapshot")
    apply_snapshot(service, snapshot, None)
    if previous:
        previous.snapshot_at = snapshot.timestamp
        previous.fingerprint = receipt.fingerprint
        previous.save(update_fields=["snapshot_at", "fingerprint", "updated"])
    else:
        receipt.save(force_insert=True)


@transaction.atomic
def checkout_release(
    reservation: Reservation,
    receipt: HostedCheckoutRelease | None,
    snapshot: HostedSnapshot | None,
) -> dict[str, Any]:
    services = Service.objects.filter(
        pk=reservation.service_id,
        hosted_billing=reservation.billing,
        customer_id=reservation.customer_id,
    )
    if receipt:
        lock_hosted_sync()
        # Financial writes lock invoices, payments and then the service.
        for model in (Invoice, Payment):
            list(
                model.objects.select_for_update()
                .filter(customer_id=reservation.customer_id)
                .order_by("pk")
                .values_list("pk", flat=True)
            )
        services = services.select_for_update()
    service = services.first()
    if not service:
        raise HostedAssociationConflict("checkout_identity_conflict")
    check_authority(reservation, service)
    previous = check_generation(service, reservation, receipt)
    check_finances(service, snapshot.payment_ids if snapshot else [])
    if not receipt or not snapshot:
        return {"can_release": True}
    store_release(service, snapshot, receipt, previous)
    return {
        "released": True,
        "release_id": str(receipt.pk),
        "billing": reservation.billing,
        "service_id": service.pk,
        "customer_id": service.customer_id,
        "snapshot_at": snapshot.timestamp.isoformat(),
    }
