# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Coordinated release of a signed Hosted reservation before activation."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from weblate_web.hosted_association import (
    HostedAssociationConflict,
    collect_history,
    validate_payment_tags,
)
from weblate_web.hosted_obligations import (
    blocking_obligation,
    renewal_metadata,
    renewal_obligations,
)
from weblate_web.hosted_purchases import Review
from weblate_web.hosted_reconciliation import unpaid_invoices
from weblate_web.hosted_reconstruction import (
    check_payment,
    crm_merge_evidence,
    existing,
)
from weblate_web.hosted_services import (
    apply_snapshot,
    lock_hosted_sync,
    read_counter,
    read_string,
    snapshot_timestamp,
    validate_hosted_snapshot,
)
from weblate_web.invoices.models import Invoice, InvoiceKind, QuoteStatus
from weblate_web.management.commands.recurring_payments import (
    unresolved_thepay_renewals,
)
from weblate_web.models import (
    ExternalSyncState,
    HostedCheckoutActivation,
    HostedCheckoutRelease,
    HostedEntitlementPublication,
    HostedReconstruction,
    Service,
    ServiceKind,
    Subscription,
)
from weblate_web.payments.cleanup import settlement_hold, with_cleanup_evidence
from weblate_web.payments.models import Payment

if TYPE_CHECKING:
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
    if action in {"release_checkout", "resolve_checkout_release"}:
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
    if str(reservation.workspace_id) != data["workspace_id"]:
        raise ValueError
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
        "resolve_checkout_release",
        "release_id",
        "reserved_at",
        "service_id",
        "customer_id",
    }.intersection(data["snapshot"]):
        raise ValueError
    # Hosted restores the marker when resolving a lost acknowledgement.
    # Validate it separately so the original final request has the same digest.
    content = data["snapshot"].copy()
    content.pop("website_checkout_service", None)
    encoded = json.dumps(content, sort_keys=True, separators=(",", ":")).encode()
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


def check_identity(
    reservation: Reservation, service: Service, *, deleting: bool
) -> None:
    billing = reservation.billing
    snapshot = service.hosted_snapshot
    if (
        service.kind != ServiceKind.SERVICE
        or snapshot.get("workspace_id") != str(reservation.workspace_id)
        or snapshot.get("payment_mode") != "local"
        or snapshot.get("historical_migration")
    ):
        raise HostedAssociationConflict("checkout_identity_conflict")
    if (
        not deleting
        and ExternalSyncState.objects.filter(key=f"hosted-deleted-{billing}").exists()
    ):
        raise HostedAssociationConflict("checkout_identity_conflict")


def check_authority(service: Service, billing: int) -> None:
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


def reconstruction_history(
    service: Service, billing: int
) -> tuple[set[int], set[UUID], datetime | None]:
    """Only Step 05 can authorize source billing IDs and recovered purchases."""
    record = HostedReconstruction.objects.filter(
        Q(service=service) | Q(billing=billing)
    ).first()
    if not record:
        return {billing}, set(), None
    if record.service_id != service.pk or record.billing != billing:
        raise HostedAssociationConflict("checkout_reconstruction_conflict")
    try:
        return verified_history(service, billing, record.evidence)
    except (AttributeError, KeyError, TypeError, ValueError, Review) as exc:
        raise HostedAssociationConflict("checkout_reconstruction_conflict") from exc


def verified_history(
    service: Service, billing: int, evidence: dict[str, Any]
) -> tuple[set[int], set[UUID], datetime | None]:
    sources = evidence.get("merged_billings", [])
    if (
        read_counter(evidence["customer"], minimum=1) != service.customer_id
        or evidence["workspace_id"] != service.hosted_snapshot["workspace_id"]
        or evidence["subscriptions"] != existing(service)
    ):
        raise HostedAssociationConflict("checkout_reconstruction_conflict")
    if (
        not isinstance(sources, list)
        or sources != sorted({read_counter(pk, minimum=1) for pk in sources})
        or billing in sources
    ):
        raise HostedAssociationConflict("checkout_reconstruction_conflict")
    billings = {billing, *sources}
    generated = datetime.fromisoformat(evidence["generated_at"])
    if timezone.is_naive(generated) or generated > timezone.now():
        raise HostedAssociationConflict("checkout_reconstruction_conflict")
    for proof in evidence.get("crm_merges", []):
        customer = read_counter(proof["customer"], minimum=1)
        if proof["billing"] not in billings or proof != {
            "billing": proof["billing"],
            **crm_merge_evidence(customer, service.customer_id, generated),
        }:
            raise HostedAssociationConflict("checkout_reconstruction_conflict")
    purchases = {
        UUID(item["payment"]) for item in evidence["purchases"] if item["payment"]
    }
    purchases.update(
        UUID(pk) for pk in evidence.get("payment_exclusions", {}).get("payments", [])
    )
    return billings, purchases, generated


def financial_targets(service: Service, billings: set[int], tags: list[int | str]) -> Q:
    """Discover obligations independently of the proof of payment ownership."""
    sources = Service.objects.filter(hosted_billing__in=billings).exclude(pk=service.pk)
    if HostedReconstruction.objects.filter(
        Q(service__in=sources) | Q(billing__in=billings - {service.hosted_billing})
    ).exists():
        raise HostedAssociationConflict("checkout_reconstruction_conflict")
    tagged = Q(extra__billing__in=tags) | Q(extra__hosted_billing__in=tags)
    documents = tagged
    targets = tagged
    for linked in [service, *sources]:
        if (
            linked.customer_id != service.customer_id
            or linked.kind != ServiceKind.SERVICE
        ):
            raise HostedAssociationConflict("checkout_identity_conflict")
        if blocking_obligation(linked, include_quotes=True):
            raise HostedAssociationConflict("outstanding_obligation")
        invoices, match = renewal_obligations(linked)
        if invoices:
            raise HostedAssociationConflict("invoice_conflict")
        targets |= match
        ids = list(
            Subscription.objects.filter(service=linked).values_list("pk", flat=True)
        )
        documents |= renewal_metadata(linked, ids)
    linked_invoices = Invoice.objects.filter(documents)
    if (
        unpaid_invoices(documents).exists()
        or linked_invoices.filter(
            ~Q(customer_id=service.customer_id)
            | Q(extra__has_key="hosted_checkout")
            | Q(extra__has_key="hosted_billing")
            | Q(
                kind=InvoiceKind.QUOTE,
                quote_status=QuoteStatus.OPEN,
                invoice__isnull=True,
            )
        ).exists()
    ):
        raise HostedAssociationConflict("invoice_conflict")
    return (
        targets
        | Q(draft_invoice__in=linked_invoices)
        | Q(paid_invoice__in=linked_invoices)
    )


def check_ownership(
    payment: Payment,
    service: Service,
    history: dict[UUID, Payment],
    tags: list[int | str],
) -> None:
    if payment.customer_id != service.customer_id or (
        payment.state == Payment.PROCESSED and payment.pk not in history
    ):
        raise HostedAssociationConflict("payment_ownership_conflict")
    for item in (payment, payment.draft_invoice, payment.paid_invoice):
        if not item:
            continue
        extra = item.extra
        if not isinstance(extra, dict) or {
            "hosted_checkout",
            "hosted_billing",
        }.intersection(extra):
            raise HostedAssociationConflict("payment_ownership_conflict")
        if "billing" in extra:
            tag = extra["billing"]
            if type(tag) not in {int, str} or tag not in tags:
                raise HostedAssociationConflict("payment_ownership_conflict")
    try:
        check_payment(payment, service)
    except Review as exc:
        raise HostedAssociationConflict("payment_ownership_conflict") from exc


def check_finances(service: Service, snapshot: HostedSnapshot | None) -> None:
    billing = service.hosted_billing
    if not billing:
        raise HostedAssociationConflict("checkout_identity_conflict")
    billings, purchases, generated = reconstruction_history(service, billing)
    stored = service.hosted_snapshot.get("reservation_payments")
    if stored is None and not snapshot and not purchases:
        raise HostedAssociationConflict("reservation_snapshot_required")
    try:
        references = {UUID(pk) for pk in stored or []}
    except (AttributeError, TypeError, ValueError) as exc:
        raise HostedAssociationConflict("reservation_snapshot_required") from exc
    if snapshot:
        references.update(snapshot.payment_ids)
    history, missing = collect_history(billings, list(references | purchases))
    if missing or not purchases.issubset(history):
        raise HostedAssociationConflict("payment_unavailable")
    validate_payment_tags(history, billings)
    if generated and any(payment.created > generated for payment in history.values()):
        raise HostedAssociationConflict("checkout_reconstruction_conflict")
    tags: list[int | str] = [*billings, *map(str, billings)]
    targets = (
        financial_targets(service, billings, tags)
        | Q(pk__in=references)
        | Q(pk__in=history)
        | Q(repeat_id__in=history)
    )
    if unresolved_thepay_renewals().filter(targets).exists():
        raise HostedAssociationConflict("outstanding_payment")
    for payment in (
        with_cleanup_evidence()
        .filter(targets)
        .select_related("draft_invoice", "paid_invoice")
    ):
        check_ownership(payment, service, history, tags)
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
            or marker != (None if previous.outcome == "released" else service.pk)
        ):
            raise HostedAssociationConflict("checkout_release_conflict")
    elif marker != service.pk or service.hosted_snapshot_at != reservation.reserved_at:
        raise HostedAssociationConflict("stale_reservation")
    return previous


def recovery_outcome(service: Service, billing: int) -> str:
    """Fence an uncommitted request at the furthest established authority step."""
    match = Q(service_id=service.pk) | Q(billing=billing)
    activation = HostedCheckoutActivation.objects.filter(match).first()
    publications = HostedEntitlementPublication.objects.filter(match)
    if (activation and not activation.matches(service)) or publications.exclude(
        service_id=service.pk, billing=billing
    ).exists():
        raise HostedAssociationConflict("checkout_authority_conflict")
    if publications.exists():
        return "published"
    return "activated" if activation else "rejected"


def validate_release_snapshot(
    snapshot: HostedSnapshot, reservation: Reservation, *, resolve: bool
) -> None:
    if (
        snapshot.billing != reservation.billing
        or snapshot.metadata["workspace_id"] != str(reservation.workspace_id)
        or snapshot.metadata["payment_mode"] != "local"
        or snapshot.timestamp <= reservation.reserved_at
    ):
        raise HostedAssociationConflict("checkout_snapshot_conflict")
    marker = snapshot.metadata.get("website_checkout_service")
    if marker != (reservation.service_id if resolve else None) or (
        snapshot.deleted and not resolve
    ):
        raise HostedAssociationConflict("checkout_snapshot_conflict")


def store_release(
    service: Service,
    snapshot: HostedSnapshot,
    receipt: HostedCheckoutRelease,
    previous: HostedCheckoutRelease | None,
) -> None:
    if previous and previous.snapshot_at == snapshot.timestamp:
        if previous.fingerprint != receipt.fingerprint:
            raise HostedAssociationConflict("checkout_release_conflict")
        return
    if (
        not service.hosted_snapshot_at
        or snapshot.timestamp <= service.hosted_snapshot_at
    ):
        raise HostedAssociationConflict("stale_snapshot")
    if receipt.outcome == "released":
        metadata = snapshot.metadata.copy()
        metadata.pop("website_checkout_service", None)
        snapshot = replace(snapshot, metadata=metadata)
    apply_snapshot(service, snapshot, None, release=True)
    if previous:
        previous.snapshot_at = snapshot.timestamp
        previous.fingerprint = receipt.fingerprint
        previous.save(update_fields=["snapshot_at", "fingerprint", "updated"])
    else:
        receipt.save(force_insert=True)


def release_service(reservation: Reservation, *, lock: bool) -> Service:
    services = Service.objects.filter(
        pk=reservation.service_id,
        hosted_billing=reservation.billing,
        customer_id=reservation.customer_id,
    )
    if lock:
        lock_hosted_sync()
        # Financial writes lock invoices, payments and then the service.
        for model in (Invoice, Payment):
            list(
                model.objects.select_for_update()
                .filter(customer_id=reservation.customer_id)
                .order_by("pk")
                .values_list("pk", flat=True)
            )
        # Lock possible source services in the same order as reconstruction.
        list(
            Service.objects.select_for_update()
            .filter(customer_id=reservation.customer_id, hosted_billing__isnull=False)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        HostedReconstruction.objects.select_for_update().filter(
            service_id=reservation.service_id
        ).first()
    service = services.first()
    if not service:
        raise HostedAssociationConflict("checkout_identity_conflict")
    return service


@transaction.atomic
def checkout_release(
    reservation: Reservation,
    receipt: HostedCheckoutRelease | None,
    snapshot: HostedSnapshot | None,
    *,
    resolve: bool,
) -> dict[str, Any]:
    service = release_service(reservation, lock=receipt is not None)
    check_identity(
        reservation, service, deleting=bool(resolve and snapshot and snapshot.deleted)
    )
    previous = check_generation(service, reservation, receipt)
    if not resolve:
        if previous and previous.outcome != "released":
            raise HostedAssociationConflict("checkout_release_invalidated")
        check_authority(service, reservation.billing)
        check_finances(service, snapshot)
    if not receipt or not snapshot:
        return {"can_release": True, "release_recovery": 1}
    validate_release_snapshot(snapshot, reservation, resolve=resolve)
    if resolve:
        receipt.outcome = (
            previous.outcome
            if previous
            else recovery_outcome(service, reservation.billing)
        )
    store_release(service, snapshot, receipt, previous)
    response = {
        "release_id": str(receipt.pk),
        "billing": reservation.billing,
        "service_id": service.pk,
        "customer_id": service.customer_id,
        "snapshot_at": snapshot.timestamp.isoformat(),
    }
    if resolve:
        return {
            **response,
            "workspace_id": str(reservation.workspace_id),
            "reserved_at": reservation.reserved_at.isoformat(),
            "outcome": receipt.outcome,
            "invalidated": receipt.outcome != "released",
        }
    return {**response, "released": True}
