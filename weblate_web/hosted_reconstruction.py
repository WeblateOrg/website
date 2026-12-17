# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from weblate_web.categories import ServiceCategory
from weblate_web.crm.models import Interaction
from weblate_web.hosted_association import (
    FAILED_ATTEMPTS,
    PAYMENT_STATES,
    HostedAssociationConflict,
    collect_history,
    validate_payment_tags,
)
from weblate_web.hosted_entitlements import (
    Outcome,
    PurchasedPeriod,
    calculate_entitlement,
    choose_period,
    legacy_renewal_blocked,
    period_entitlement,
)
from weblate_web.hosted_invoice_approvals import reviewed_invoices
from weblate_web.hosted_obligations import renewal_obligations
from weblate_web.hosted_payment_approvals import (
    WITHOUT_COVERAGE,
    invoice_payments,
    payment_detail,
    payment_exclusions,
)
from weblate_web.hosted_purchases import (
    NONCOMMERCIAL,
    Episode,
    Review,
    discount_review,
    episodes,
    purchases,
    recurring,
)
from weblate_web.hosted_reconciliation import unpaid_invoices
from weblate_web.invoices.models import Invoice, InvoiceKind
from weblate_web.management.commands.recurring_payments import (
    unresolved_thepay_renewals,
)
from weblate_web.models import (
    ExternalSyncState,
    HostedPlanPeriod,
    HostedReconstruction,
    Package,
    Service,
    ServiceKind,
    Subscription,
    SubscriptionPastPayment,
)
from weblate_web.packages import (
    hosted_plan_requires_nonprofit_discount,
    hosted_plan_to_package,
    package_to_hosted_plan,
)
from weblate_web.payments.cleanup import (
    NEW_RETENTION,
    protected_payment,
    protected_reference,
    settlement_hold,
    with_cleanup_evidence,
)
from weblate_web.payments.cleanup_invoices import (
    CANCEL_FIO,
    CANCEL_MERGED,
    historical_fio,
    merged_customers,
    metadata_id,
)
from weblate_web.payments.models import Customer, Payment
from weblate_web.utils import HOSTED_ORIGIN

if TYPE_CHECKING:
    from zoneinfo import ZoneInfo

    from weblate_web.hosted_purchases import Purchase, Row


@dataclass(frozen=True)
class Inventory:
    generated: datetime
    plans: dict[str, str]
    snapshots_enabled: bool
    zone: ZoneInfo
    payment_approvals: dict[int, Row] = field(default_factory=dict)
    invoice_approvals: dict[int, list[Row]] = field(default_factory=dict)
    plan_approvals: dict[int, Row] = field(default_factory=dict)
    discount_approvals: dict[int, Row] = field(default_factory=dict)
    merged_into: dict[int, int] = field(default_factory=dict)
    sources: dict[int, set[int]] = field(default_factory=dict)
    claims: dict[int, set[UUID]] = field(default_factory=dict)
    conflicts: dict[int, set[UUID]] = field(default_factory=dict)
    deferred: set[int] = field(default_factory=set)
    invalid_merges: dict[int, Row] = field(default_factory=dict)
    merge_customers: dict[int, int | None] = field(default_factory=dict)
    rejected_attempts: dict[int, set[UUID]] = field(default_factory=dict)

    def reject_merge(self, reason: str, *billings: int, **details: Any) -> None:
        for billing in billings:
            self.invalid_merges.setdefault(billing, {"reason": reason, **details})

    def billing_ids(self, billing: int) -> set[int]:
        return {billing} | self.sources.get(billing, set())


@dataclass(frozen=True)
class Plan:
    service: Service
    groups: tuple[Episode, ...]
    ids: tuple[int | None, ...]
    evidence: Row
    previous: Row | None
    review: Row | None
    action: str


def crm_merge_evidence(old: int, survivor: int, generated: datetime) -> Row:
    """Verify a deleted customer against the surviving CRM interaction history."""
    records = Interaction.objects.filter(
        origin=Interaction.Origin.MERGE, details__merged_customer_id=old
    ).order_by("pk")
    matches = [
        item
        for item in records
        if isinstance(item.details, dict)
        and metadata_id(item.details.get("merged_customer_id")) == old
    ]
    if len(matches) > 1:
        raise Review(
            "merge_conflict",
            reason="ambiguous_customer_merge",
            customer=old,
            interactions=[item.pk for item in matches],
        )
    if (
        not matches
        or matches[0].customer_id != survivor
        or Customer.objects.filter(pk=old).exists()
    ):
        raise Review(
            "merge_conflict",
            reason="customer_mismatch",
            customer=old,
            expected_customer=survivor,
        )
    interaction = matches[0]
    # Earlier interactions follow the surviving customer through subsequent
    # merges. A newer merge could have moved this proof after the export.
    if Interaction.objects.filter(
        origin=Interaction.Origin.MERGE, customer_id=survivor, timestamp__gt=generated
    ).exists():
        raise Review(
            "merge_conflict",
            reason="merge_after_export",
            customer=old,
            interaction=interaction.pk,
        )
    return {"customer": old, "survivor": survivor, "interaction": interaction.pk}


def check_rejected_attempts(
    source: int, target: int, inventory: Inventory, survivor: int | None
) -> None:
    """Require the shared database to confirm every residual rejection."""
    attempts = inventory.rejected_attempts.get(source)
    if not attempts:
        return
    if survivor is None:
        raise Review(
            "merge_conflict", reason="customer_mismatch", source=source, target=target
        )
    failed = Payment.objects.filter(
        pk__in=attempts,
        state__in=FAILED_ATTEMPTS,
        paid_invoice=None,
        customer_id=survivor,
        created__lte=inventory.generated,
    ).exclude(pk__in=unresolved_thepay_renewals().values("pk"))
    payments = failed.in_bulk()
    if (
        payments.keys() != attempts
        or any(
            p.is_under_settlement_review
            or p.extra.get("hosted_reconciliation_required")
            for p in payments.values()
        )
        or unpaid_invoices(Q(pk__in=failed.values("draft_invoice_id"))).exists()
    ):
        raise Review(
            "merge_conflict",
            reason="source_has_remaining_history",
            source=source,
            target=target,
            payments=sorted(map(str, attempts)),
        )
    validate_payment_tags(payments, inventory.billing_ids(target))


def resolve_customer_merges(
    billing: int, inventory: Inventory, survivor: int | None
) -> list[Row]:
    """Resolve only customer aliases within an independently proven billing merge."""
    destination = inventory.merged_into.get(billing, billing)
    if destination not in inventory.sources:
        return []
    target = inventory.merge_customers[destination]
    evidence = []
    for source in sorted(inventory.billing_ids(destination)):
        check_rejected_attempts(source, destination, inventory, survivor)
        customer = inventory.merge_customers.get(source)
        if customer is None or (customer == survivor and target):
            continue
        if not target or not survivor:
            raise Review(
                "merge_conflict",
                reason="customer_mismatch",
                source=source,
                target=destination,
                customer=customer,
                target_customer=target,
            )
        try:
            proof = crm_merge_evidence(customer, survivor, inventory.generated)
        except Review as exc:
            exc.finding.update(
                source=source, target=destination, target_customer=target
            )
            raise
        evidence.append({"billing": source, **proof})
    return evidence


def check_snapshot(row: Row, service: Service, inventory: Inventory) -> None:
    billing = row["id"]
    if not row["customer_id"]:
        raise Review("missing_customer")
    if row["customer_id"] != service.customer_id or service.kind != ServiceKind.SERVICE:
        raise Review("customer_conflict", exported_customer=row["customer_id"])
    if (
        row["payment_mode"] != "local"
        or legacy_renewal_blocked(service.pk, billing, reconstruction=True)
        or ExternalSyncState.objects.filter(key=f"hosted-deleted-{billing}").exists()
    ):
        raise Review("ineligible_billing")
    if (
        not inventory.snapshots_enabled
        or not row["snapshot_at"]
        or not row["acknowledged_at"]
        or not service.hosted_snapshot_at
    ):
        raise Review("stale_inventory")
    if (
        service.hosted_snapshot_at > inventory.generated
        or service.hosted_snapshot_at != datetime.fromisoformat(row["snapshot_at"])
        or service.hosted_snapshot_at != datetime.fromisoformat(row["acknowledged_at"])
        or any(
            service.hosted_snapshot.get(k) != row[k]
            for k in ("workspace_id", "plan", "state", "payment_mode", "paid")
        )
        or inventory.plans.get(str(row["plan_id"])) != row["plan"]
    ):
        raise Review("stale_inventory")


def check_payment(payment: Payment, service: Service | None) -> None:
    if not service:
        return
    linked = payment.extra.get("service")
    if linked is not None and (
        isinstance(linked, bool) or not isinstance(linked, int) or linked != service.pk
    ):
        raise Review(
            "ambiguous_payment",
            payment=str(payment.pk),
            reason="service_mismatch",
            linked_service=payment.extra.get("service"),
        )
    for key in ("subscription", "subscription_upgrade"):
        target = payment.extra.get(key)
        if (
            isinstance(target, int)
            and not Subscription.objects.filter(service=service, pk=target).exists()
        ):
            raise Review(
                "ambiguous_payment",
                payment=str(payment.pk),
                subscription=target,
                reason="subscription_mismatch",
            )
    for invoice in (payment.draft_invoice, payment.paid_invoice):
        if invoice and invoice.customer_id != service.customer_id:
            raise Review(
                "invoice_customer_conflict",
                payment=str(payment.pk),
                invoice=str(invoice.pk),
            )


def resolve_history(
    row: Row, inventory: Inventory
) -> tuple[dict[UUID, Payment], set[UUID]]:
    refs = {UUID(key) for key in row["references"]}
    # A unique financial invoice number can recover an untagged legacy payer.
    numbers = {i["ref"] for i in row["invoices"] if i["ref"] and not i["payment"]}
    refs.update(
        Payment.objects.filter(
            invoice__in=numbers, state=Payment.PROCESSED
        ).values_list("pk", flat=True)
    )
    approval = inventory.payment_approvals.get(row["id"])
    if approval and "reversal_invoice" in approval:
        refs.update(invoice_payments(approval["reversal_invoice"]))
    return collect_history(inventory.billing_ids(row["id"]), sorted(refs))


def open_obligations(
    row: Row, service: Service | None, inventory: Inventory, refs: set[UUID]
) -> tuple[set[UUID], set[UUID]]:
    billings = inventory.billing_ids(row["id"])
    match = Q(extra__billing__in=[*billings, *map(str, billings)])
    invoices = set(unpaid_invoices(match).values_list("pk", flat=True))
    related = match | Q(pk__in=refs) | Q(draft_invoice_id__in=invoices)
    services = [service] if service else []
    if len(billings) > 1:
        for source in Service.objects.filter(hosted_billing__in=billings - {row["id"]}):
            if (
                source.customer_id != row["customer_id"]
                or HostedReconstruction.objects.filter(service=source).exists()
            ):
                raise Review(
                    "merge_conflict",
                    service=source.pk,
                    source=source.hosted_billing,
                    target=row["id"],
                    customer=source.customer_id,
                    target_customer=row["customer_id"],
                    reason="customer_mismatch"
                    if source.customer_id != row["customer_id"]
                    else "source_has_remaining_history",
                )
            services.append(source)
    for linked in services:
        website_invoices, website_payments = renewal_obligations(linked)
        invoices.update(website_invoices)
        related |= website_payments
    processed = Payment.objects.filter(related, state=Payment.PROCESSED)
    outstanding = Payment.objects.filter(
        related | Q(repeat_id__in=processed.values("pk"))
    ).filter(
        Q(state__in=[Payment.NEW, Payment.PENDING, Payment.ACCEPTED])
        | Q(pk__in=unresolved_thepay_renewals().values("pk"))
    )
    return invoices, set(outstanding.values_list("pk", flat=True))


def initiation_only(row: Row, pk: UUID, inventory: Inventory) -> bool:
    key = str(pk)
    if (
        key == row["recurring_payment"]
        or key in row["received"]
        or any(i["payment"] == key for i in row["invoices"])
    ):
        return False
    events = [e for e in row["events"] if e.get("payment_id") == key]
    if not events or set(row["references"].get(key, [])) != {
        f"event:{e['id']}" for e in events
    }:
        return False
    return all(
        e["event"] == "payment_initiated"
        and e.get("automatic") is False
        and e.get("outcome") == "initiated"
        and not e.get("review_required")
        and datetime.fromisoformat(e["timestamp"]) <= inventory.generated
        for e in events
    )


def attempt_evidence(payment: Payment, row: Row, inventory: Inventory) -> Row:
    # Bearer access protects a checkout from cleanup. It does not show payment.
    evidence = {
        "payment": str(payment.pk),
        "state": PAYMENT_STATES[payment.state],
        "customer": payment.customer_id,
        "backend": payment.backend,
        "invoice": payment.invoice,
        "initiation_only": initiation_only(row, payment.pk, inventory),
        "legacy_access": str(payment.pk) in settings.PAYMENT_LEGACY_PAYMENT_IDS,
        "protection": protected_payment(payment, include_legacy=False),
        "settlement_hold": settlement_hold(payment),
        "blocker": attempt_blocker(payment, row, inventory.generated),
    }
    if (
        payment.backend == "fio-bank"
        and payment.invoice
        and not inventory.claims[row["id"]]
    ):
        merged = merged_customers([payment], inventory.generated)
        evidence["archive_status"] = (
            historical_fio(
                payment, inventory.generated, merged.get(payment.customer_id, set())
            )
            or "Ineligible historical bank transfer"
        )
    return evidence


def attempt_blocker(payment: Payment, row: Row, generated: datetime) -> str:
    if payment.state not in {Payment.NEW, Payment.PENDING}:
        return "payment_state"
    if payment.repeat_id or "recurring_attempt" in payment.details:
        return "recurring_attempt"
    if payment.created > generated:
        return "after_export"
    if row["customer_id"] is None:
        # A checkout without purchases does not establish a trial's payer.
        if (
            row["state"] not in {"trial", "terminated"}
            or row["invoices"]
            or row["received"]
            or str(payment.extra.get("billing")) != str(row["id"])
        ):
            return "unconfirmed_billing"
    elif payment.customer_id != row["customer_id"]:
        return "customer_mismatch"
    return (
        "reconciliation_required"
        if payment.extra.get("hosted_reconciliation_required")
        else ""
    )


def ignored_attempt(payment: Payment, row: Row, evidence: Row) -> str:
    if evidence["blocker"] or evidence["settlement_hold"]:
        return ""
    if evidence["initiation_only"] and not evidence["protection"]:
        return "unpaid_legacy_checkout" if evidence["legacy_access"] else "unpaid"
    # Only an empty terminated billing can be deferred on archival evidence.
    # Never run the cleanup action or change the pending bank transfer.
    if (
        evidence.get("archive_status") in {CANCEL_FIO, CANCEL_MERGED}
        and row["state"] == "terminated"
        and not row["paid"]
        and not any(
            row[k] for k in ("invoices", "references", "received", "customer_id")
        )
        and not protected_reference(payment)
    ):
        return "unpaid_historical_transfer"
    return ""


def check_attempts(
    row: Row,
    inventory: Inventory,
    missing: set[UUID],
    outstanding: set[UUID],
    result: Row,
) -> None:
    candidates = outstanding | {
        pk for pk in missing if initiation_only(row, pk, inventory)
    }
    if not candidates:
        return
    attempts = with_cleanup_evidence().filter(pk__in=candidates).in_bulk()
    validate_payment_tags(attempts, inventory.billing_ids(row["id"]))
    ignored = []
    for pk in sorted(candidates):
        if pk in attempts:
            if pk not in outstanding:
                continue
            payment = attempts[pk]
            evidence = attempt_evidence(payment, row, inventory)
            reason = ignored_attempt(payment, row, evidence)
            if not reason:
                result.setdefault("outstanding_attempts", []).append(evidence)
                continue
            outstanding.remove(pk)
        else:
            if pk in outstanding or any(
                datetime.fromisoformat(e["timestamp"])
                > inventory.generated - NEW_RETENTION
                for e in row["events"]
                if e.get("payment_id") == str(pk)
            ):
                continue
            reason = "removed"
        missing.discard(pk)
        ignored.append({"payment": str(pk), "reason": reason})
    if ignored:
        result["ignored_checkouts"] = ignored


def check_open_invoices(
    row: Row, invoices: set[UUID], outstanding: set[UUID], result: Row
) -> None:
    documents = []
    for document in Invoice.objects.filter(pk__in=invoices).order_by("pk"):
        matches = [
            i for i in row["invoices"] if i["ref"] and i["ref"] == document.number
        ]
        if (
            document.kind == InvoiceKind.INVOICE
            and document.customer_id == row["customer_id"]
            and len(matches) == 1
            and not matches[0]["payment"]
            and not document.draft_payment_set.exists()
        ):
            packages = set(
                document.all_items.exclude(package=None).values_list(
                    "package__name", flat=True
                )
            )
            if len(packages) > 1:
                raise Review(
                    "invoice_package_conflict",
                    invoice=matches[0]["id"],
                    packages=sorted(packages),
                )
            result.setdefault("manual_invoices", []).append(
                {
                    "invoice": matches[0]["id"],
                    "document": str(document.pk),
                    "package": next(iter(packages), None),
                }
            )
            continue
        documents.append(
            {
                "id": str(document.pk),
                "number": document.number,
                "kind": document.kind,
                "issued": document.issue_date.isoformat(),
                "hosted_invoices": [i["id"] for i in matches],
            }
        )
    if documents or outstanding:
        raise Review(
            "outstanding_payment",
            payments=sorted(map(str, outstanding)),
            invoices=[d["id"] for d in documents],
            documents=documents,
        )


def payment_history(
    row: Row, service: Service | None, inventory: Inventory, result: Row
) -> dict[UUID, Payment]:
    billings = inventory.billing_ids(row["id"])
    payments, missing_refs = resolve_history(row, inventory)
    if inventory.claims[row["id"]] != payments.keys():
        raise Review("stale_inventory")
    refs = set(payments) | {UUID(key) for key in row["references"]}
    invoices, outstanding = open_obligations(row, service, inventory, refs)
    check_attempts(row, inventory, missing_refs, outstanding, result)
    if invoices or outstanding:
        check_open_invoices(row, invoices, outstanding, result)
    if any(e["event"] == "payment" and not e.get("payment_id") for e in row["events"]):
        raise Review("ambiguous_payment", sources=row["unresolved_sources"])
    if row["invalid_sources"]:
        raise Review("ambiguous_payment", sources=row["invalid_sources"])
    if missing_refs:
        raise HostedAssociationConflict(
            "payment_unavailable", payment_ids=sorted(map(str, missing_refs))
        )
    validate_payment_tags(payments, billings)
    for pk, payment in payments.items():
        try:
            check_payment(payment, service)
        except Review as exc:
            exc.finding["hosted_invoices"] = [
                i["id"]
                for i in row["invoices"]
                if i["payment"] == str(pk) or (i["ref"] and i["ref"] == payment.invoice)
            ]
            raise

        if service and payment.customer_id != service.customer_id:
            raise Review(
                "payment_customer_conflict", payment=str(pk), payer=payment.customer_id
            )
        if (
            payment.created > inventory.generated
            or payment.extra.get("hosted_reconciliation_required")
            or payment.is_under_settlement_review
        ):
            raise Review("stale_inventory", payment=str(pk))
        if payment.repeat_id and payment.repeat_id not in payments:
            raise Review("recurring_conflict", payment=str(pk))
    missing = set(row["received"]) - set(map(str, payments))
    if missing:
        raise Review("payment_unavailable", payments=sorted(missing))
    return payments


def subscription_state(sub: Subscription) -> Row:
    return {
        "id": sub.pk,
        "managed": sub.reconstruction_id,
        "package": sub.package_id,
        "start": sub.hosted_starts_at.isoformat() if sub.hosted_starts_at else None,
        "end": sub.expires.isoformat(),
        "enabled": sub.enabled,
        "payment": str(sub.payment_id) if sub.payment_id else None,
        "past": sorted(str(p.pk) for p in sub.past_payments.all()),
        "periods": sorted(
            [
                [p.until.isoformat(), p.package_id]
                for p in sub.hostedplanperiod_set.all()
            ]
        ),
    }


def desired(group: Episode) -> Row:
    return {
        "package": group.latest.package.pk,
        "start": group.purchases[0].start.isoformat(),
        "end": group.latest.end.isoformat(),
        "enabled": group.enabled,
        "payment": str(group.payment) if group.payment else None,
        "past": sorted(map(str, group.past_payments)),
        "periods": [
            [until.isoformat(), package.pk] for until, package in group.periods
        ],
    }


def existing(service: Service) -> list[Row]:
    return [
        subscription_state(sub)
        for sub in Subscription.objects.filter(
            service=service, package__category=ServiceCategory.SHARED
        )
        .prefetch_related("past_payments", "hostedplanperiod_set")
        .order_by("expires", "pk")
    ]


def match_groups(
    service: Service,
    groups: tuple[Episode, ...],
    evidence: Row,
    review: Row | None,
    record: HostedReconstruction | None,
) -> Plan:
    previous = record.evidence if record else None
    states = existing(service)
    if record and (
        record.billing != service.hosted_billing
        or record.evidence["subscriptions"] != states
    ):
        raise Review(
            "existing_subscription_conflict", subscriptions=[s["id"] for s in states]
        )
    if previous:
        if datetime.fromisoformat(previous["generated_at"]) > datetime.fromisoformat(
            evidence["generated_at"]
        ):
            raise Review("stale_inventory")
        old = previous["purchases"]
        if (
            previous["customer"] != service.customer_id
            or previous["workspace_id"] != evidence["workspace_id"]
            or old != evidence["purchases"][: len(old)]
        ):
            raise Review("changed_history")
    targets: list[Row] = []
    ids: list[int | None] = []
    for group in groups:
        target = desired(group)
        matches = [
            s
            for s in states
            if s["start"] == target["start"]
            or (
                s["start"] is None
                and s["payment"]
                and s["payment"] == target["payment"]
            )
        ]
        if len(matches) > 1:
            raise Review(
                "existing_subscription_conflict",
                subscriptions=[s["id"] for s in matches],
            )
        if not matches:
            targets.append(target)
            ids.append(None)
            continue
        state = matches[0]
        if state["managed"] is None:
            if (
                state["start"] is None
                and service.hosted_snapshot_at
                and group.purchases[0].start <= service.hosted_snapshot_at
            ):
                target["start"] = None
            if any(state[k] != v for k, v in target.items()):
                raise Review("existing_subscription_conflict", subscription=state["id"])
        elif not previous or state["managed"] != service.pk:
            raise Review("existing_subscription_conflict", subscription=state["id"])
        targets.append({**state, **target})
        ids.append(state["id"])
    if unmatched := [s["id"] for s in states if s["id"] not in ids]:
        raise Review("existing_subscription_conflict", subscriptions=unmatched)
    if (
        previous
        and previous["terminated"]
        and not evidence["terminated"]
        and len(previous["purchases"]) == len(evidence["purchases"])
    ):
        raise Review("reactivation_review")
    if (
        previous
        and previous["recurring"]["status"] == "cancelled"
        and evidence["recurring"]["status"] in {"active", "pending_cancellation"}
        and previous["recurring"]["source"] == evidence["recurring"]["source"]
    ):
        raise Review("recurring_conflict", payment=evidence["recurring"]["source"])
    # A new export with identical evidence must not touch the database.
    if previous and previous == {
        **evidence,
        "generated_at": previous["generated_at"],
        "subscriptions": targets,
    }:
        action = "synchronized"
    else:
        action = "create" if not states else "update"
    return Plan(service, groups, tuple(ids), evidence, previous, review, action)


def reviewed_plan(
    row: Row, service: Service, inventory: Inventory, previous: Row
) -> Row | None:
    saved = previous.get("plan_approval")
    approval = inventory.plan_approvals.get(row["id"], saved)
    if not approval:
        return None
    if saved and saved != approval:
        raise Review("plan_approval_conflict")
    if (
        approval["billing"] != row["id"]
        or approval["service"] != service.pk
        or approval["customer"] != service.customer_id
        or not set(approval["invoices"]).issubset(i["id"] for i in row["invoices"])
    ):
        raise Review("plan_approval_conflict")
    if "historical_plan_id" in approval:
        mapped = inventory.plans.get(str(approval["historical_plan_id"]))
        if mapped is not None and mapped != approval["plan"]:
            raise Review("plan_approval_conflict")
    return approval


def purchase_decisions(
    row: Row,
    service: Service,
    inventory: Inventory,
    previous: Row,
    result: Row,
) -> Row:
    decisions: Row = {}
    if result.get("manual_invoices"):
        decisions["manual_invoices"] = result["manual_invoices"]
    approval = reviewed_plan(row, service, inventory, previous)
    corrections = reviewed_invoices(row, service, inventory, previous)
    if corrections:
        decisions["invoice_approvals"] = corrections
    if approval:
        decisions["plan_approval"] = approval
    if previous.get("payment_exclusions"):
        decisions["payment_exclusions"] = previous["payment_exclusions"]
    if previous.get("inferred_plans"):
        decisions["inferred_plans"] = dict(previous["inferred_plans"])
    if row["plan"] in NONCOMMERCIAL:
        transition = next(
            (
                e["timestamp"]
                for e in reversed(row["events"])
                if (
                    e["event"] == "plan_changed"
                    and e.get("new_plan_id") == row["plan_id"]
                )
                or (e["event"] == "libre_approved" and row["plan"] == "libre")
            ),
            None,
        )
        decisions["noncommercial"] = {
            "plan": row["plan"],
            "changed_at": transition,
        }
    return decisions


def record_discount_approval(
    billing: int,
    inventory: Inventory,
    record: HostedReconstruction | None,
    evidence: Row,
) -> Row | None:
    saved = record.evidence.get("discount_approval") if record else None
    approval = inventory.discount_approvals.get(billing, saved)
    if record and "previous_discount_approval" in record.evidence:
        evidence["previous_discount_approval"] = record.evidence[
            "previous_discount_approval"
        ]
    if saved and saved != approval:
        # Only acknowledge an independently corrected customer discount.
        # customer_review rechecks the live percent and related services.
        if saved["current_percent"] != 0 or approval != {
            **saved,
            "current_percent": 50,
        }:
            raise Review("discount_approval_conflict")
        evidence["previous_discount_approval"] = saved
    if approval:
        evidence["discount_approval"] = approval
    return approval


def inactive_hosted_service(service: Service) -> bool:
    if (
        not service.hosted_billing
        or service.hosted_snapshot.get("state") != "terminated"
    ):
        return False
    if Subscription.objects.filter(
        service=service, enabled=True, expires__gt=timezone.now()
    ).exists():
        return False
    invoices, related = renewal_obligations(service)
    tagged = Q(extra__billing__in=[service.hosted_billing, str(service.hosted_billing)])
    if invoices or unpaid_invoices(tagged).exists():
        return False
    return (
        not Payment.objects.filter(related | tagged)
        .filter(
            Q(state__in=[Payment.NEW, Payment.PENDING, Payment.ACCEPTED])
            | Q(pk__in=unresolved_thepay_renewals().values("pk"))
        )
        .exists()
    )


def customer_review(
    service: Service,
    history: list[Purchase],
    payments: dict[UUID, Payment],
    approval: Row | None,
    result: Row,
) -> Row | None:
    discount = service.customer.discount
    percent = discount.percents if discount else 0
    review = discount_review(history, payments, percent)
    nonprofit = hosted_plan_requires_nonprofit_discount(history[-1].slug)
    if not review and not nonprofit and not approval:
        return None
    other_services = {}
    for other in service.customer.service_set.exclude(pk=service.pk).order_by("pk"):
        if approval and percent == 50 and inactive_hosted_service(other):
            result.setdefault("inactive_services", []).append(other.pk)
            continue
        plan = other.hosted_snapshot.get("plan")
        try:
            discounted = hosted_plan_requires_nonprofit_discount(plan) if plan else None
        except ValueError:
            discounted = None
        other_services[other.pk] = discounted
    unrelated = list(
        Subscription.operational.filter(service__customer=service.customer)
        .exclude(service=service, package__category=ServiceCategory.SHARED)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    if approval:
        expected = {
            "billing": service.hosted_billing,
            "service": service.pk,
            "customer": service.customer_id,
            "plan": history[-1].slug,
            "current_percent": percent,
            "percent": 50,
        }
        if approval != expected or unrelated or other_services:
            raise Review(
                "discount_approval_conflict",
                current_percent=percent,
                plan=history[-1].slug,
                other_services=list(other_services),
                other_subscriptions=unrelated,
            )
        result["discount"] = {
            "current_percent": percent,
            "required_percent": approval["percent"],
            "action": "retain" if percent else "apply_at_transfer",
            "mixed": bool(review and review.get("mixed")),
            "price_differences": review.get("price_differences", []) if review else [],
        }
        return None
    if not review and (
        unrelated or any(value != nonprofit for value in other_services.values())
    ):
        review = {
            "code": "discount_review",
            "current_percent": percent,
            "required_percent": 50,
        }
    if review:
        review.update(
            other_services=list(other_services),
            other_subscriptions=unrelated,
            mixed_services=any(
                value is not None and value != nonprofit
                for value in other_services.values()
            ),
        )
    return review


def billing_service(
    row: Row, inventory: Inventory, result: Row
) -> tuple[Service | None, Row]:
    service = (
        Service.objects.select_related("customer__discount")
        .filter(hosted_billing=row["id"])
        .first()
    )
    if service:
        result.update(service=service.pk, customer=service.customer_id)
    proofs = resolve_customer_merges(
        row["id"], inventory, service.customer_id if service else None
    )
    if proofs and service:
        result["crm_merges"] = proofs
        row = {**row, "customer_id": service.customer_id}
    return service, row


def check_current_plan(
    row: Row, history: list[Purchase], generated: datetime, decisions: Row
) -> None:
    if row["plan"] in NONCOMMERCIAL:
        if history[-1].end > generated:
            raise Review(
                "commercial_coverage_remaining",
                plan=row["plan"],
                end=history[-1].end.isoformat(),
            )
        return
    if row["state"] == "trial":
        if (
            history[-1].end > generated
            or row["recurring_payment"]
            or not row["expiry"]
            or datetime.fromisoformat(row["expiry"]) <= history[-1].end
            or row["plan"] != history[-1].slug
        ):
            raise Review("commercial_trial")
        decisions["commercial_trial"] = {
            "expires": row["expiry"],
            "purchased_until": history[-1].end.isoformat(),
        }
    try:
        current = package_to_hosted_plan(hosted_plan_to_package(row["plan"], "m"))
    except ValueError as exc:
        raise Review("unsupported_package", plan=row["plan"]) from exc
    # Hosted applies a newly purchased plan immediately even when its invoice
    # starts later. Either that purchase or the currently covering one can match.
    applicable = {package_to_hosted_plan(history[-1].package.name)}
    applicable.update(
        package_to_hosted_plan(p.package.name)
        for p in history
        if p.start <= generated < p.end
    )
    if current not in applicable:
        raise Review("plan_conflict", plan=current, purchases=sorted(applicable))


def check_payment_approval(
    row: Row,
    service: Service,
    inventory: Inventory,
    payments: dict[UUID, Payment],
    decisions: Row,
) -> None:
    saved = decisions.get("payment_exclusions")
    approval = inventory.payment_approvals.get(row["id"])
    if not approval:
        if saved:
            raise Review("payment_approval_conflict")
        return
    excluded = payment_exclusions(row, service, approval, payments)
    if saved and saved != excluded:
        raise Review("payment_approval_conflict")
    decisions["payment_exclusions"] = excluded


def resolve_purchases(
    row: Row,
    receipts: dict[UUID, Payment],
    inventory: Inventory,
    decisions: Row,
    result: Row,
) -> list[Purchase]:
    excluded = decisions.get("payment_exclusions", {})
    reason = excluded.get("approval", {}).get("reason")
    if reason in WITHOUT_COVERAGE:
        decisions["classification"] = reason
        return []
    payments = receipts
    if excluded:
        payments = {
            pk: p for pk, p in receipts.items() if str(pk) not in excluded["payments"]
        }
    try:
        return purchases(row, payments, inventory, decisions, receipts)
    except Review as exc:
        if exc.finding["code"] in {"missing_period", "ambiguous_payment"}:
            result["payment_details"] = [
                payment_detail(payments[UUID(key)])
                for key in exc.finding.get("payments", [])
                if UUID(key) in payments
            ]
        raise


def latest_purchase_payment(
    history: list[Purchase], payments: dict[UUID, Payment]
) -> str | None:
    latest = max(
        (payments[p.payment] for p in history if p.payment),
        key=lambda payment: (payment.created, payment.pk),
        default=None,
    )
    return str(latest.pk) if latest else None


def plan_billing(row: Row, inventory: Inventory, result: Row) -> Plan | None:
    service, row = billing_service(row, inventory, result)
    payments = payment_history(row, service, inventory, result)
    result["payments"] = sorted(map(str, payments))
    unpaid = (
        not payments
        and not any(i["amount"] or i["payment"] for i in row["invoices"])
        and not row["recurring_payment"]
        and not any(s.startswith("event:") for s in row["unresolved_sources"])
    )
    if unpaid and (
        row.get("inactive_recurring_notification")
        or row.get("inactive_recurring_disable")
    ):
        raise Review("recurring_conflict")
    if unpaid and (
        row["is_libre"]
        or row["state"] in {"trial", "terminated"}
        or row["plan"] == "weblate-unlimited"
    ):
        if service and HostedReconstruction.objects.filter(service=service).exists():
            raise Review("changed_history")
        result["status"] = "deferred"
        return None
    if not service:
        raise Review("missing_service")
    check_snapshot(row, service, inventory)
    if service.hosted_snapshot.get("historical_migration"):
        if row["state"] != "terminated":
            raise Review("migration_reactivated")
        result["status"] = "historical_migration"
        return None
    if service.customer.origin != HOSTED_ORIGIN:
        raise Review("customer_origin")
    claimed = Subscription.objects.filter(
        Q(payment_id__in=payments) | Q(past_payments__in=payments)
    ).exclude(service=service, package__category=ServiceCategory.SHARED)
    if claimed.exists():
        raise Review(
            "ambiguous_payment",
            subscriptions=sorted(set(claimed.values_list("pk", flat=True))),
        )
    record = HostedReconstruction.objects.filter(service=service).first()
    decisions = purchase_decisions(
        row, service, inventory, record.evidence if record else {}, result
    )
    # Validate receipts against the full history, including reversed renewals.
    check_payment_approval(row, service, inventory, payments, decisions)
    history = resolve_purchases(row, payments, inventory, decisions, result)
    result["purchases"] = [p.evidence() for p in history]
    if history:
        check_current_plan(row, history, inventory.generated, decisions)
    renewal = recurring(row, payments, history)
    groups = (
        episodes(
            row, history, record.evidence if record else None, inventory, decisions
        )
        if history
        else ()
    )
    result.update(decisions)
    result["immediate_upgrades"] = [
        {
            "invoice": change.following.invoice,
            "payment": str(change.following.payment),
            "from_plan": change.previous.slug,
            "to_plan": change.following.slug,
            "effective_at": change.at.isoformat(),
        }
        for group in groups
        for change in group.transitions
        if change.at < change.following.start
    ]
    evidence = {
        "generated_at": inventory.generated.isoformat(),
        "customer": service.customer_id,
        "workspace_id": row["workspace_id"],
        "recurring": renewal,
        "latest_payment": latest_purchase_payment(history, payments),
        "purchases": result["purchases"],
        "terminated": row["state"] == "terminated",
    }
    evidence.update(decisions)
    if sources := inventory.sources.get(row["id"]):
        evidence["merged_billings"] = sorted(sources)
        if "crm_merges" in result:
            evidence["crm_merges"] = result["crm_merges"]
        result["merged_billings"] = sorted(sources)
    result.update(
        recurring=renewal,
        latest_payment=evidence["latest_payment"],
        purchases=evidence["purchases"],
        package=history[-1].package.name if history else None,
    )
    approval = record_discount_approval(row["id"], inventory, record, evidence)
    if not history and approval:
        raise Review("discount_approval_conflict")
    review = (
        customer_review(service, history, payments, approval, result)
        if history
        else None
    )
    return match_groups(service, groups, evidence, review, record)


def projection(plan: Plan, now: datetime) -> Row:
    candidates = []
    for group, pk in zip(plan.groups, plan.ids, strict=True):
        until, package = next(
            (period for period in group.periods if period[0] > now),
            (group.latest.end, group.latest.package),
        )
        candidates.append(
            PurchasedPeriod(
                pk or 0,
                group.enabled,
                group.latest.end,
                group.purchases[0].start > now,
                package.name,
                package.category,
                until,
            )
        )
    candidates.sort(
        key=lambda c: (
            c.enabled and not c.scheduled and c.expires > now,
            c.scheduled,
            c.expires,
        ),
        reverse=True,
    )
    choice = choose_period(candidates, now, None)
    expected = period_entitlement(
        plan.service.pk, plan.service.hosted_billing or 0, now, choice
    )
    if isinstance(expected, Outcome):
        if (
            expected.status == "missing"
            and plan.evidence.get("classification") in WITHOUT_COVERAGE
        ):
            return {"state": "missing"}
        if expected.status != "scheduled":
            raise Review("entitlement_mismatch", actual=expected.status)
        return {"state": "scheduled"}
    return {
        "subscription": expected.subscription or None,
        "state": expected.state,
        "plan": expected.plan,
        "paid_until": expected.snapshot()["paid_until"],
    }


def readiness_findings(plan: Plan, entitlement: Row, now: datetime) -> list[Row]:
    """Hosted can already be enforcing a prepaid plan before its invoice starts."""
    findings = [plan.review] if plan.review else []
    if trial := plan.evidence.get("commercial_trial"):
        findings.append({"code": "commercial_trial", **trial})
    renewal = plan.evidence["recurring"]
    if renewal["status"] == "pending_cancellation":
        deadline = renewal["planned_disable"]
        findings.append(
            {
                "code": "pending_cancellation",
                "payment": renewal["source"],
                "planned_disable": deadline,
                "overdue": datetime.fromisoformat(deadline) <= now,
            }
        )
    if plan.evidence.get("classification") in WITHOUT_COVERAGE:
        return findings
    if "noncommercial" in plan.evidence:
        if entitlement["state"] not in {"terminated", "expired"}:
            raise Review("entitlement_mismatch", actual=entitlement["state"])
        return findings
    hosted = package_to_hosted_plan(
        hosted_plan_to_package(plan.service.hosted_snapshot["plan"], "m")
    )
    if entitlement["state"] == "active" and entitlement["plan"] != hosted:
        purchase = next(
            p
            for group in plan.groups
            for p in group.purchases
            if p.start <= now < p.end
        )
        findings.append(
            {
                "code": "effective_plan_mismatch",
                "hosted_plan": hosted,
                "website_plan": entitlement["plan"],
                "subscription": entitlement.get("subscription"),
                "purchased_start": purchase.start.isoformat(),
                "purchased_end": purchase.end.isoformat(),
                "transition": entitlement["paid_until"],
            }
        )
    return findings


def verify(plan: Plan, now: datetime) -> Row:
    expected = projection(plan, now)
    result = calculate_entitlement(plan.service, now, include_reconstructed=True)
    actual = (
        {"state": result.status} if isinstance(result, Outcome) else result.snapshot()
    )
    inactive = plan.evidence["terminated"] or "noncommercial" in plan.evidence
    if inactive and actual["state"] == "active":
        raise Review(
            "entitlement_mismatch",
            expected={
                "state": "terminated" if plan.evidence["terminated"] else "expired"
            },
            actual=actual,
        )
    if any(
        actual.get(key) != value
        for key, value in expected.items()
        if key != "subscription" or value is not None
    ):
        raise Review("entitlement_mismatch", expected=expected, actual=actual)
    return actual


def write_group(record: HostedReconstruction, group: Episode, pk: int | None) -> None:
    values = {
        "package_id": group.latest.package.pk,
        "hosted_starts_at": group.purchases[0].start,
        "expires": group.latest.end,
        "enabled": group.enabled,
        "payment_id": group.payment,
    }
    if pk is None:
        # Bypass Subscription.save(), service status updates and publication hooks.
        sub = Subscription(service_id=record.pk, reconstruction=record, **values)
        Subscription.objects.bulk_create([sub])
        pk = sub.pk
        if pk is None:
            # MySQL cannot return IDs for bulk inserts. The service is locked.
            matches = list(
                Subscription.objects.filter(
                    service_id=record.pk,
                    reconstruction=record,
                    hosted_starts_at=group.purchases[0].start,
                    expires=group.latest.end,
                ).values_list("pk", flat=True)[:2]
            )
            if len(matches) != 1:
                raise Review("existing_subscription_conflict", subscriptions=matches)
            pk = matches[0]
    else:
        sub = Subscription.objects.get(pk=pk)
        if sub.reconstruction_id is None:
            return
        if not Subscription.objects.filter(pk=pk, reconstruction=record).update(
            **values
        ):
            raise Review("existing_subscription_conflict", subscription=pk)
        HostedPlanPeriod.objects.filter(subscription_id=pk).delete()
    HostedPlanPeriod.objects.bulk_create(
        [
            HostedPlanPeriod(subscription_id=pk, package=package, until=until)
            for until, package in group.periods
        ]
    )
    past = SubscriptionPastPayment.objects.filter(subscription_id=pk)
    # A newly documented termination can split a previously continuous group.
    wanted = group.past_payments
    past.exclude(payment_id__in=wanted).delete()
    missing = wanted - set(past.values_list("payment_id", flat=True))
    SubscriptionPastPayment.objects.bulk_create(
        [
            SubscriptionPastPayment(subscription_id=pk, payment_id=payment)
            for payment in sorted(missing)
        ]
    )


@transaction.atomic
def apply_plan(plan: Plan, row: Row, inventory: Inventory, now: datetime) -> Row:
    service = plan.service
    payment_ids = set(inventory.claims[row["id"]])
    payment_ids.update(UUID(key) for key in row["references"])
    for source in inventory.sources.get(row["id"], ()):
        payment_ids.update(inventory.rejected_attempts.get(source, ()))
    list(Payment.objects.select_for_update().filter(pk__in=payment_ids).order_by("pk"))
    documents = [item["document"] for item in plan.evidence.get("manual_invoices", [])]
    documents.extend(plan.evidence.get("payment_exclusions", {}).get("documents", []))
    if documents:
        list(
            Invoice.objects.select_for_update().filter(pk__in=documents).order_by("pk")
        )
    Customer.objects.select_for_update().get(pk=service.customer_id)
    if proofs := plan.evidence.get("crm_merges"):
        list(
            Interaction.objects.select_for_update()
            .filter(pk__in=[proof["interaction"] for proof in proofs])
            .order_by("pk")
        )
    list(
        Service.objects.select_for_update()
        .filter(hosted_billing__in=inventory.billing_ids(row["id"]))
        .order_by("pk")
    )
    list(
        Package.objects.select_for_update()
        .filter(pk__in=[p.package.pk for g in plan.groups for p in g.purchases])
        .order_by("pk")
    )
    subs = (
        Subscription.objects.select_for_update().filter(service=service).order_by("pk")
    )
    ids = [s.pk for s in subs]
    for model in (HostedPlanPeriod, SubscriptionPastPayment):
        list(
            model.objects.select_for_update()
            .filter(subscription_id__in=ids)
            .order_by("pk")
        )
    HostedReconstruction.objects.select_for_update().filter(service=service).first()
    if plan_billing(row, inventory, {}) != plan:
        raise Review("stale_inventory")
    record, _ = HostedReconstruction.objects.get_or_create(
        service=service, billing=row["id"], defaults={"evidence": {}}
    )
    for group, pk in zip(plan.groups, plan.ids, strict=True):
        write_group(record, group, pk)
    states = existing(service)
    if len(states) != len(plan.groups):
        raise Review("existing_subscription_conflict")
    for group, state in zip(plan.groups, states, strict=True):
        if state["managed"] and any(
            state[k] != value for k, value in desired(group).items()
        ):
            raise Review("existing_subscription_conflict", subscription=state["id"])
    record.evidence = {**plan.evidence, "subscriptions": states}
    record.save(update_fields=["evidence"])
    return {
        "subscriptions": [s["id"] for s in states],
        "entitlement": verify(plan, now),
    }
