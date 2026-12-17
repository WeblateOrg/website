# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from itertools import pairwise
from operator import itemgetter
from typing import TYPE_CHECKING, Any
from uuid import UUID

from dateutil.relativedelta import relativedelta

from weblate_web.categories import ServiceCategory
from weblate_web.models import Package
from weblate_web.packages import (
    HOSTED_NONPROFIT_PLANS,
    HOSTED_PACKAGE_LIMITS,
    LEGACY_HOSTED_PACKAGES,
    hosted_plan_requires_nonprofit_discount,
    hosted_plan_to_package,
    package_to_hosted_plan,
)
from weblate_web.payments.models import Payment

if TYPE_CHECKING:
    from zoneinfo import ZoneInfo

    from weblate_web.hosted_reconstruction import Inventory

Row = dict[str, Any]
NONCOMMERCIAL = {"libre", "libre-2-5m", "weblate-unlimited"}


class Review(Exception):
    def __init__(self, code: str, **details: Any) -> None:
        super().__init__(code)
        self.finding = {"code": code, **details}


def midnight(day: date, zone: ZoneInfo) -> datetime:
    # Hosted compares a DateField to timezone.now() in its default zone.
    return datetime.combine(day, time.min, zone).astimezone(UTC)


@dataclass(frozen=True)
class Purchase:
    invoice: int
    start: datetime
    end: datetime
    slug: str
    period: str
    package: Package
    payment: UUID | None

    def evidence(self) -> Row:
        return {
            "invoice": self.invoice,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "plan": self.slug,
            "period": self.period,
            "package": self.package.name,
            "payment": str(self.payment) if self.payment else None,
        }


@dataclass(frozen=True)
class PlanTransition:
    previous: Purchase
    following: Purchase
    at: datetime


@dataclass(frozen=True)
class Episode:
    purchases: tuple[Purchase, ...]
    enabled: bool
    source: UUID | None
    transitions: tuple[PlanTransition, ...]
    historical: tuple[UUID, ...] = ()

    @property
    def past_payments(self) -> set[UUID]:
        return {key for key in self.payments if key != self.payment} | set(
            self.historical
        )

    @property
    def periods(self) -> list[tuple[datetime, Package]]:
        return [(change.at, change.previous.package) for change in self.transitions]

    @property
    def latest(self) -> Purchase:
        return self.purchases[-1]

    @property
    def payments(self) -> list[UUID]:
        return [p.payment for p in self.purchases if p.payment]

    @property
    def payment(self) -> UUID | None:
        return self.source or (self.payments[-1] if self.payments else None)


def upgrade_time(
    previous: Purchase, purchase: Purchase, row: Row, inventory: Inventory
) -> datetime | None:
    """Use the Hosted receipt time only for a confirmed increase in string limits."""
    old = HOSTED_PACKAGE_LIMITS.get(previous.package.name)
    new = HOSTED_PACKAGE_LIMITS.get(purchase.package.name)
    if not purchase.payment or not old or not new or new <= old:
        return None
    receipts = [
        event
        for event in row["events"]
        if event["event"] == "payment"
        and event.get("payment_id") == str(purchase.payment)
    ]
    if len(receipts) != 1:
        return None
    receipt = receipts[0]
    received = datetime.fromisoformat(receipt["timestamp"]).astimezone(UTC)
    if not previous.start < received < purchase.start or received > inventory.generated:
        return None
    if (
        "old_plan_id" in receipt
        and inventory.plans.get(str(receipt["old_plan_id"])) != previous.slug
    ):
        return None
    # Preserve scheduled changes when Hosted still enforces the earlier plan.
    if row["plan"] in NONCOMMERCIAL or (
        hosted_plan_to_package(row["plan"], purchase.period) != purchase.package.name
        and (purchase.start > inventory.generated or "new_plan_id" not in receipt)
    ):
        return None
    return received


def plan_transitions(
    group: list[Purchase], row: Row, inventory: Inventory
) -> tuple[PlanTransition, ...]:
    return tuple(
        PlanTransition(
            previous,
            purchase,
            upgrade_time(previous, purchase, row, inventory) or previous.end,
        )
        for previous, purchase in pairwise(group)
        if previous.package.pk != purchase.package.pk
    )


def invoice_payment(invoice: Row, payments: dict[UUID, Payment]) -> Payment | None:
    candidates = {
        pk
        for pk, payment in payments.items()
        if invoice["ref"] and payment.invoice == invoice["ref"]
    }
    if invoice["payment"]:
        candidates.add(UUID(invoice["payment"]))
    if len(candidates) > 1:
        raise Review(
            "ambiguous_payment",
            invoice=invoice["id"],
            payments=sorted(map(str, candidates)),
        )
    if not candidates:
        return None
    pk = candidates.pop()
    if pk not in payments:
        raise Review("payment_unavailable", payment=str(pk), invoice=invoice["id"])
    return payments[pk]


def plan_events(
    events: list[Row], key: str | None, start: date, zone: ZoneInfo
) -> list[Row]:
    """Use a receipt's own plan or a documented surrounding transition."""
    result = []
    previous = None
    pending = []
    for event in events:
        if event["event"] not in {"payment", "plan_changed", "created"}:
            continue
        if key and event.get("payment_id") == key:
            if "plan_id" in event or "new_plan_id" in event:
                result.append(event)
            else:
                pending.append(event)
                if previous:
                    result.append({"plan_id": previous})
        elif (
            not key
            and event["event"] in {"plan_changed", "created"}
            and datetime.fromisoformat(event["timestamp"]).astimezone(zone).date()
            == start
        ):
            result.append(event)
        if "old_plan_id" in event and pending:
            result.append({"plan_id": event["old_plan_id"]})
            pending.clear()
        if event["event"] == "plan_changed" or "new_plan_id" in event:
            previous = event.get("new_plan_id", event.get("plan_id"))
        elif "plan_id" in event:
            previous = event["plan_id"]
    return result + pending


def unchanged_plan(
    previous: Purchase | None, key: str | None, start: datetime, events: list[Row]
) -> str | None:
    """Carry forward the preceding payment's plan for an unchanged renewal."""
    if not key or not previous or not previous.payment or previous.end != start:
        return None
    # Receipts can precede invoice dates. A logged renewal needs a unique
    # earlier receipt. For legacy renewals without a receipt, check through
    # the end of the available log.
    previous_key = str(previous.payment)
    receipts = {}
    for index, event in enumerate(events):
        payment = event.get("payment_id")
        if event["event"] == "payment" and payment in {previous_key, key}:
            if payment in receipts:
                return None
            receipts[payment] = index
    if key in receipts and (
        previous_key not in receipts or receipts[previous_key] >= receipts[key]
    ):
        return None
    changes = {
        "plan_changed",
        "merged",
        "terminated",
        "automatic_termination",
        "libre_approved",
    }
    start_index = receipts.get(previous_key, -1) + 1
    end_index = receipts.get(key, len(events))
    if any(event["event"] in changes for event in events[start_index:end_index]):
        return None
    return previous.slug


def invoice_period(
    invoice: Row,
    start: date,
    periods: set[str],
    *,
    consecutive: bool,
    approved: str | None = None,
) -> str:
    """Recognize both inclusive end dates used by Hosted for a full period."""
    end = date.fromisoformat(invoice["end"])
    expected = {}
    for code, months in (("m", 1), ("y", 12)):
        anniversary = start + relativedelta(months=months)
        # Hosted cf9bcf43 started subtracting a day in February 2019.
        expected[code] = (anniversary - timedelta(days=1), anniversary)
    period = next((code for code, dates in expected.items() if end in dates), None)
    if approved:
        periods.add(approved)
        # Corrections preserve the exact purchased range, including extended years.
        if period is None:
            period = approved
    # Adjustments change coverage while retaining the purchased package cadence.
    if period is None and consecutive and periods in ({"m"}, {"y"}):
        stop = end + timedelta(days=1)
        months = (stop.year - start.year) * 12 + stop.month - start.month
        if 2 <= months <= 11 and start + relativedelta(months=months) == stop:
            period = next(iter(periods))
    if not period or periods - {period} or invoice["amount"] < 0:
        raise Review(
            "conflicting_period",
            invoice=invoice["id"],
            start=start.isoformat(),
            end=end.isoformat(),
            expected_ends={
                code: [day.isoformat() for day in dates]
                for code, dates in expected.items()
            },
            periods=sorted(periods),
            derived=period,
            negative_amount=invoice["amount"] < 0,
        )
    return period


def consistent_history(
    row: Row,
    ordered: list[tuple[Row, Payment | None]],
    zone: ZoneInfo,
    packages: dict[int, str],
) -> bool:
    """Only backfill a single uninterrupted, consistently documented plan."""
    if not ordered or any(
        date.fromisoformat(left["end"]) + timedelta(days=1)
        != date.fromisoformat(right["start"])
        for (left, _), (right, _) in pairwise(ordered)
    ):
        return False
    canonical = HOSTED_NONPROFIT_PLANS.get(row["plan"], row["plan"])
    if any(package_to_hosted_plan(name) != canonical for name in packages.values()):
        return False
    current = str(row["plan_id"])
    positions = {}
    for index, (_, payment) in enumerate(ordered):
        if not payment or payment.extra.get("plan") not in {
            None,
            "",
            current,
            row["plan_id"],
        }:
            return False
        if (described := described_plan(payment)) and described != row["plan"]:
            return False
        positions[str(payment.pk)] = index
    return consistent_events(
        row, positions, zone, date.fromisoformat(ordered[-1][0]["start"])
    )


def consistent_events(
    row: Row, positions: dict[str, int], zone: ZoneInfo, final_start: date
) -> bool:
    current = str(row["plan_id"])
    last = -1
    for event in row["events"]:
        kind = event["event"]
        if kind in {"merged", "libre_approved"}:
            return False
        if kind in {"terminated", "automatic_termination"}:
            # A late receipt can settle an invoice that already ended.
            stamp = datetime.fromisoformat(event["timestamp"]).astimezone(zone)
            if row["state"] != "terminated" or stamp.date() < final_start:
                return False
        if kind not in {"created", "payment", "plan_changed"}:
            continue
        if kind == "plan_changed" and not (
            "old_plan_id" in event and "new_plan_id" in event
        ):
            return False
        if any(
            str(event[key]) != current
            for key in ("old_plan_id", "new_plan_id", "plan_id")
            if key in event
        ):
            return False
        if kind == "payment":
            position = positions.get(event.get("payment_id"), -1)
            if position <= last:
                return False
            last = position
    return True


# Hosted formats these from plan.name and strftime("%-d %b %Y"). The
# description dates are estimates, never evidence of purchased coverage.
HOSTED_DESCRIPTION = re.compile(
    r"Weblate hosting \(([^()\n]+)\) "
    r"\[\d{1,2} [A-Za-z]{3} \d{4} - \d{1,2} [A-Za-z]{3} \d{4}\]"
)
DESCRIPTION_PLANS = {
    **{values[0]: slug for slug, values in LEGACY_HOSTED_PACKAGES.items()},
    "10k strings": "10k",
    "40k strings": "40k",
    "160k strings": "160k",
    "640k strings": "640k",
    "10k strings for non-profit": "10k-3c1a385f",
    "Advanced for non-profit": "advanced-for-non-profit",
}


def described_plan(payment: Payment | None) -> str | None:
    if not payment or not (match := HOSTED_DESCRIPTION.fullmatch(payment.description)):
        return None
    return DESCRIPTION_PLANS.get(match[1])


def invoiced_package(payment: Payment | None) -> str | None:
    if not payment or not payment.paid_invoice:
        return None
    names = set(
        payment.paid_invoice.all_items.exclude(package=None).values_list(
            "package__name", flat=True
        )
    )
    if len(names) > 1:
        raise Review(
            "invoice_package_conflict", payment=str(payment.pk), packages=sorted(names)
        )
    name = next(iter(names), None)
    if name:
        try:
            package_to_hosted_plan(name)
        except ValueError as exc:
            raise Review(
                "invoice_package_conflict", payment=str(payment.pk), package=name
            ) from exc
    return name


@dataclass(frozen=True)
class PlanHints:
    inventory: Inventory
    approval: Row | None
    inferred: dict[str, str]
    fallback: str | None
    packages: dict[int, str]
    corrections: dict[int, Row]

    def corrected_plan(
        self, invoice: int, ids: set[str], payment: Payment | None
    ) -> str:
        entry = self.corrections[invoice]
        slug = entry["plan"]
        described = described_plan(payment)
        recorded = self.recorded_plan(invoice, ids)
        if "replaces_plan_id" in entry:
            # Bank invoice edited after the original payment was created.
            valid = (
                ids == {str(entry["replaces_plan_id"])}
                and payment is not None
                and str(payment.extra.get("plan")) in ids
                and described is None
                and self.packages.get(invoice)
                == hosted_plan_to_package(slug, entry["period"])
            )
        elif "replaces_description" in entry:
            valid = not ids and described == entry["replaces_description"]
        else:
            valid = (not ids or recorded == slug) and described in {None, slug}
        if not valid:
            raise Review(
                "invoice_approval_conflict",
                invoice=invoice,
                plan_ids=sorted(ids),
                description_plan=described,
            )
        return slug

    def recorded_plan(self, invoice: int, ids: set[str]) -> str | None:
        if len(ids) != 1:
            return None
        plan_id = next(iter(ids))
        slug = self.inventory.plans.get(plan_id)
        if (
            not slug
            and self.approval
            and invoice in self.approval["invoices"]
            and str(self.approval.get("historical_plan_id", "")) == plan_id
        ):
            return self.approval["plan"]
        return slug

    def resolve(
        self,
        invoice: int,
        ids: set[str],
        payment: Payment | None,
        carried: str | None,
    ) -> str | None:
        if invoice in self.corrections:
            return self.corrected_plan(invoice, ids, payment)
        saved = self.inferred.get(str(invoice))
        slug = self.recorded_plan(invoice, ids)
        if ids and not slug:
            return None
        described = described_plan(payment)
        if slug and described and slug != described:
            raise Review(
                "plan_conflict", invoice=invoice, plan=slug, description_plan=described
            )
        slug = slug or described
        if saved and slug and saved != slug:
            raise Review("changed_history", invoice=invoice)
        if slug or saved:
            return slug or saved
        approved = (
            self.approval["plan"]
            if self.approval and invoice in self.approval["invoices"]
            else None
        )
        if invoice in self.packages:
            canonical = package_to_hosted_plan(self.packages[invoice])
            # An invoice identifies the tier but cannot distinguish a nonprofit
            # from a regular purchase of the same website package.
            hint = approved or carried or self.fallback
            if hint and HOSTED_NONPROFIT_PLANS.get(hint) == canonical:
                return hint
            return canonical
        if not approved and not carried and self.fallback:
            self.inferred[str(invoice)] = self.fallback
        return approved or carried or self.fallback


def resolve_purchase(
    invoice: Row,
    payment: Payment | None,
    row: Row,
    previous: Purchase | None,
    hints: PlanHints,
) -> Purchase:
    zone = hints.inventory.zone
    start = date.fromisoformat(invoice["start"])
    end = date.fromisoformat(invoice["end"])
    key = str(payment.pk) if payment else None
    records = plan_events(row["events"], key, start, zone)
    extra = payment.extra if payment else {}
    ids = {
        str(record[k])
        for record in records
        for k in ("plan_id", "new_plan_id")
        if record.get(k)
    }
    if extra.get("plan") not in {None, ""}:
        correction = hints.corrections.get(invoice["id"], {})
        # Ignore only the reviewed payment metadata. Independent plan events
        # and the financial invoice still have to agree with the description.
        if "inherited_plan_id" in correction and str(extra["plan"]) == str(
            correction["inherited_plan_id"]
        ):
            if described_plan(payment) != correction["plan"]:
                raise Review("invoice_approval_conflict", invoice=invoice["id"])
        else:
            ids.add(str(extra["plan"]))
    starts_at = midnight(start, zone)
    carried = (
        unchanged_plan(previous, key, starts_at, row["events"]) if not ids else None
    )
    slug = hints.resolve(invoice["id"], ids, payment, carried)
    if not slug:
        raise Review(
            "plan_conflict" if len(ids) > 1 else "missing_plan",
            invoice=invoice["id"],
            plan_ids=sorted(ids),
            payment=key,
        )
    periods = {record["period"] for record in [*records, extra] if record.get("period")}
    period = invoice_period(
        invoice,
        start,
        periods,
        approved=hints.corrections.get(invoice["id"], {}).get("period"),
        consecutive=payment is not None
        and (
            (previous is not None and previous.end == starts_at)
            or any(
                other["start"] == (end + timedelta(days=1)).isoformat()
                for other in row["invoices"]
            )
        ),
    )
    try:
        name = hosted_plan_to_package(slug, period)
    except ValueError as exc:
        raise Review("unsupported_package", plan=slug, invoice=invoice["id"]) from exc
    if (invoiced := hints.packages.get(invoice["id"])) and invoiced != name:
        raise Review(
            "invoice_package_conflict", payment=key, package=invoiced, expected=name
        )
    package = Package.objects.filter(name=name, category=ServiceCategory.SHARED).first()
    if not package:
        raise Review("missing_package", package=name)
    return Purchase(
        invoice["id"],
        starts_at,
        midnight(end + timedelta(days=1), zone),
        slug,
        period,
        package,
        payment.pk if payment else None,
    )


def purchases(
    row: Row,
    payments: dict[UUID, Payment],
    inventory: Inventory,
    decisions: Row,
    receipts: dict[UUID, Payment],
) -> list[Purchase]:
    result: list[Purchase] = []
    used: set[UUID] = set()
    ordered = [
        (invoice, invoice_payment(invoice, payments))
        for invoice in sorted(row["invoices"], key=itemgetter("start", "end", "id"))
    ]
    packages = {
        invoice["id"]: name
        for invoice, payment in ordered
        if (name := invoiced_package(payment))
    }
    for item in decisions.get("manual_invoices", []):
        if item["package"]:
            invoice = item["invoice"]
            if invoice in packages or any(i["id"] == invoice and p for i, p in ordered):
                raise Review("ambiguous_payment", invoice=invoice)
            try:
                package_to_hosted_plan(item["package"])
            except ValueError as exc:
                raise Review(
                    "invoice_package_conflict", invoice=invoice, package=item["package"]
                ) from exc
            packages[invoice] = item["package"]
    inferred = decisions.get("inferred_plans", {})
    hints = PlanHints(
        inventory,
        decisions.get("plan_approval"),
        inferred,
        row["plan"]
        if row["plan"] not in NONCOMMERCIAL
        and consistent_history(row, ordered, inventory.zone, packages)
        else None,
        packages,
        {a["invoice"]: a for a in decisions.get("invoice_approvals", [])},
    )
    for invoice, payment in ordered:
        if payment:
            if payment.pk in used:
                raise Review("ambiguous_payment", payment=str(payment.pk))
            used.add(payment.pk)
        purchase = resolve_purchase(
            invoice, payment, row, result[-1] if result else None, hints
        )
        if payment and payment.repeat_id:
            # A reviewed historical charge can still identify a renewal's
            # parent without being eligible as a recurring source.
            root = receipts[payment.repeat_id]
            period = root.recurring_period_for_settlement or root.extra.get("period")
            # A prepaid source can cover a later period than its renewals.
            # Uninvoiced sources still fail the complete payment check below.
            if root.created >= payment.created:
                raise Review(
                    "recurring_conflict",
                    payment=str(payment.pk),
                    reason="source_chronology",
                )
            if (period and period != purchase.period) or (
                root.backend and payment.backend and root.backend != payment.backend
            ):
                raise Review("recurring_conflict", payment=str(payment.pk))
        if result and result[-1].end > purchase.start:
            raise Review("overlapping_periods", invoice=purchase.invoice)
        result.append(purchase)
    if not result or payments.keys() - used:
        raise Review(
            "missing_period", payments=sorted(map(str, payments.keys() - used))
        )
    if inferred:
        decisions["inferred_plans"] = inferred
    return result


def cancellation_schedule(row: Row) -> Row:
    notice = row.get("inactive_recurring_notification")
    deadline = row.get("inactive_recurring_disable")
    last = next(
        (
            event
            for event in reversed(row["events"])
            if event["event"]
            in {
                "inactive_recurring_scheduled",
                "inactive_recurring_cleared",
                "disabled_recurring",
            }
        ),
        None,
    )
    if not notice and not deadline:
        if last and last["event"] == "inactive_recurring_scheduled":
            raise Review("recurring_conflict", event=last["id"])
        return {}
    if (
        not row["recurring_payment"]
        or not notice
        or not deadline
        or datetime.fromisoformat(notice) >= datetime.fromisoformat(deadline)
    ):
        raise Review("recurring_conflict", payment=row["recurring_payment"])
    if last:
        if last["event"] != "inactive_recurring_scheduled":
            raise Review("recurring_conflict", event=last["id"])
        for field, value in (("notification", notice), ("planned_disable", deadline)):
            if field in last and datetime.fromisoformat(
                last[field]
            ) != datetime.fromisoformat(value):
                raise Review("recurring_conflict", event=last["id"])
    return {"notification": notice, "planned_disable": deadline}


def recurring(row: Row, payments: dict[UUID, Payment], history: list[Purchase]) -> Row:
    pointer = row["recurring_payment"]
    roots = [
        payments[p.payment]
        for p in history
        if p.payment and not payments[p.payment].repeat_id
    ]
    roots.sort(key=lambda payment: payment.created)
    source = payments.get(UUID(pointer)) if pointer else None
    if pointer and (not source or not roots or roots[-1] != source):
        raise Review("recurring_conflict", payment=pointer)
    historical = row["plan"] in NONCOMMERCIAL
    if source and not historical:
        if source.extra.get("period", source.recurring) != source.recurring:
            raise Review("recurring_conflict", payment=pointer)
        if (
            not source.backend
            or source.recurring != history[-1].period
            or source.has_unavailable_recurring_authorization
            or row["state"] == "terminated"
        ):
            raise Review("recurring_conflict", payment=pointer)
    if not source and roots and roots[-1].recurring_period_for_settlement:
        source = roots[-1]
    status = "active" if pointer else "cancelled" if source else "none"
    for event in row["events"]:
        if event["event"] == "payment" and event.get("payment_id"):
            receipt = payments[UUID(event["payment_id"])]
            if (
                event.get("automatic", bool(receipt.repeat_id))
                != bool(receipt.repeat_id)
                or event.get("outcome", "received") != "received"
            ):
                raise Review("receipt_review", event=event["id"])
        if event.get("review_required"):
            raise Review("receipt_review", event=event["id"])
        if (
            source
            and event.get("payment_id") == str(source.pk)
            and event["event"] == "disabled_recurring"
            and pointer
            and not historical
        ):
            raise Review("recurring_conflict", payment=pointer)
    schedule = cancellation_schedule(row)
    if historical and pointer:
        status = "historical"
    if schedule:
        status = "pending_cancellation"
    return {
        **schedule,
        "status": status,
        "source": str(source.pk) if source else None,
        "backend": source.backend if source else None,
        "period": source.recurring_period_for_settlement if source else None,
    }


def termination_history(
    row: Row, generated: datetime, previous: Row | None
) -> tuple[list[datetime], datetime | None]:
    terminations = [
        datetime.fromisoformat(event["timestamp"])
        for event in row["events"]
        if event["event"] in {"terminated", "automatic_termination"}
    ]
    # Only earlier terminations were followed by reactivation. The final
    # termination applies to outstanding coverage, even across future gaps.
    if row["state"] != "terminated":
        return terminations, None
    if terminations:
        cutoff = min(generated, terminations.pop())
    elif previous and previous["terminated"]:
        # Older reconstructions only recorded the export timestamp.
        cutoff = datetime.fromisoformat(
            previous.get("termination_cutoff") or previous["generated_at"]
        )
    else:
        cutoff = generated
    return terminations, cutoff


def late_reactivation(
    row: Row, purchase: Purchase, terminations: list[datetime], generated: datetime
) -> Row | None:
    if not purchase.payment:
        return None
    stamps = [stamp for stamp in terminations if purchase.start <= stamp < purchase.end]
    if not stamps:
        return None
    receipts = [
        e
        for e in row["events"]
        if e["event"] == "payment" and e.get("payment_id") == str(purchase.payment)
    ]
    if len(receipts) != 1:
        return None
    received = datetime.fromisoformat(receipts[0]["timestamp"])
    if stamps[-1] < received < purchase.end and received <= generated:
        return {
            "invoice": purchase.invoice,
            "payment": str(purchase.payment),
            "terminated_at": stamps[-1].isoformat(),
            "received_at": received.isoformat(),
        }
    return None


def historical_payments(group: list[Purchase], decisions: Row) -> tuple[UUID, ...]:
    approval = decisions.get("payment_exclusions", {}).get("approval", {})
    if approval.get("reason") != "historical_payment":
        return ()
    for purchase in group:
        if purchase.invoice != approval["hosted_invoice"]:
            continue
        if "duplicate_group" not in approval and any(
            not purchase.start <= datetime.fromisoformat(item["created"]) < purchase.end
            for item in approval["history"]
        ):
            raise Review("payment_approval_conflict", invoice=purchase.invoice)
        return tuple(UUID(item["payment"]) for item in approval["history"])
    return ()


def episodes(
    row: Row,
    history: list[Purchase],
    previous: Row | None,
    inventory: Inventory,
    decisions: Row,
) -> tuple[Episode, ...]:
    groups: list[list[Purchase]] = []
    disabled = set()
    pending, cutoff = termination_history(row, inventory.generated, previous)
    for purchase in history:
        # A renewal may have settled after automatic termination even though
        # the invoice starts immediately after the previous paid period.
        restored = late_reactivation(row, purchase, pending, inventory.generated)
        # Keep an established episode boundary if Hosted later terminates it.
        if (
            restored
            and row["state"] != "active"
            and (not previous or restored not in previous.get("reactivations", []))
        ):
            restored = None
        if restored:
            decisions.setdefault("reactivations", []).append(restored)
            pending = [stamp for stamp in pending if stamp >= purchase.end]
        replaced = groups and (
            restored
            or any(groups[-1][-1].start <= stamp < purchase.start for stamp in pending)
        )
        if replaced:
            disabled.add(groups[-1][0].invoice)
        if not groups or groups[-1][-1].end != purchase.start or replaced:
            groups.append([])
        groups[-1].append(purchase)
    if cutoff is not None:
        decisions["termination_cutoff"] = cutoff.isoformat()
        disabled.update(group[0].invoice for group in groups if group[-1].end > cutoff)
        disabled.add(groups[-1][0].invoice)
    elif pending and pending[-1] >= history[-1].start:
        raise Review("reactivation_review")
    source = (
        UUID(row["recurring_payment"])
        if row["recurring_payment"] and row["plan"] not in NONCOMMERCIAL
        else None
    )
    if source and source not in {p.payment for p in groups[-1]}:
        raise Review("recurring_conflict", payment=str(source))
    return tuple(
        Episode(
            tuple(group),
            group[0].invoice not in disabled,
            source if group is groups[-1] else None,
            plan_transitions(group, row, inventory),
            historical_payments(group, decisions),
        )
        for group in groups
    )


def discount_review(
    history: list[Purchase], payments: dict[UUID, Payment], discount: int
) -> Row | None:
    flags = {hosted_plan_requires_nonprofit_discount(p.slug) for p in history}
    rounding = []
    for purchase in history:
        if not purchase.payment or not hosted_plan_requires_nonprofit_discount(
            purchase.slug
        ):
            continue
        payment = payments[purchase.payment]
        if (
            payment.currency == Payment.CURRENCY_EUR
            and payment.amount != Decimal(purchase.package.price) / 2
        ):
            rounding.append(str(payment.pk))
    if len(flags) > 1 or discount != (50 if True in flags else 0) or rounding:
        return {
            "code": "discount_review",
            "current_percent": discount,
            "mixed": len(flags) > 1,
            "required_percent": 50
            if hosted_plan_requires_nonprofit_discount(history[-1].slug)
            else 0,
            "price_differences": rounding,
        }
    return None
