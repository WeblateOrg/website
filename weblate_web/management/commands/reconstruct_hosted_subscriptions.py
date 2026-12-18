# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryFile
from typing import TYPE_CHECKING, Any
from uuid import UUID
from zoneinfo import ZoneInfo

import ijson  # type: ignore[import-untyped]
from django.core.exceptions import ObjectDoesNotExist
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError
from django.db.models import Q
from django.utils import timezone

from weblate_web.hosted_association import (
    HostedAssociationConflict,
    registration_evidence,
)
from weblate_web.hosted_invoice_approvals import invoice_approvals
from weblate_web.hosted_payment_approvals import payment_approvals
from weblate_web.hosted_purchases import Review
from weblate_web.hosted_reconciliation import unpaid_invoices
from weblate_web.hosted_reconstruction import (
    Inventory,
    apply_plan,
    plan_billing,
    projection,
    readiness_findings,
    resolve_customer_merges,
    resolve_history,
    verify,
)
from weblate_web.hosted_users import iter_chunks
from weblate_web.management.commands.recurring_payments import (
    unresolved_thepay_renewals,
)
from weblate_web.models import HostedReconstruction, Service
from weblate_web.packages import hosted_plan_to_package

if TYPE_CHECKING:
    from argparse import ArgumentParser
    from typing import BinaryIO

    from weblate_web.hosted_purchases import Row


def timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if timezone.is_naive(parsed):
        raise ValueError
    return parsed


def rows(stream: BinaryIO):
    stream.seek(0)
    return ijson.items(stream, "billings.item")


def identifier(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def discount_approvals(path: Path) -> dict[int, Row]:
    """Read independently reviewed customer discounts for the eventual transfer."""
    try:
        return validate_approvals(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise CommandError("Invalid Hosted discount approvals.") from exc


def validate_approvals(entries: list[Row]) -> dict[int, Row]:
    if not isinstance(entries, list) or not entries:
        raise ValueError
    approvals = {}
    keys = {"billing", "customer", "service", "plan", "percent", "current_percent"}
    for item in entries:
        if set(item) != keys or not all(
            identifier(item[k]) for k in ("billing", "customer", "service")
        ):
            raise ValueError
        if (
            item["billing"] in approvals
            or not isinstance(item["plan"], str)
            or not item["plan"]
        ):
            raise ValueError
        if (
            not identifier(item["percent"])
            or item["percent"] != 50
            or not isinstance(item["current_percent"], int)
            or isinstance(item["current_percent"], bool)
            or item["current_percent"] not in {0, 50}
        ):
            raise ValueError
        approvals[item["billing"]] = item
    return approvals


def plan_approvals(path: Path) -> dict[int, Row]:
    """Accept one bounded set of reviewed invoices per billing."""
    try:
        return validate_plan_approvals(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise CommandError("Invalid Hosted plan approvals.") from exc


def validate_plan_approvals(entries: list[Row]) -> dict[int, Row]:
    if not isinstance(entries, list) or not entries:
        raise ValueError
    approvals = {}
    keys = {"billing", "customer", "service", "plan", "invoices"}
    for item in entries:
        if not isinstance(item, dict) or set(item) - {"historical_plan_id"} != keys:
            raise ValueError
        invoices = item["invoices"]
        if (
            not all(identifier(item[k]) for k in ("billing", "customer", "service"))
            or item["billing"] in approvals
            or not isinstance(item["plan"], str)
            or (
                "historical_plan_id" in item
                and not identifier(item["historical_plan_id"])
            )
        ):
            raise ValueError
        if (
            not isinstance(invoices, list)
            or not invoices
            or not all(identifier(pk) for pk in invoices)
            or len(set(invoices)) != len(invoices)
        ):
            raise ValueError
        hosted_plan_to_package(item["plan"], "y")
        approvals[item["billing"]] = {**item, "invoices": sorted(invoices)}
    return approvals


def load_approvals(inventory: Inventory, options: Row) -> None:
    if options.get("payment_approvals"):
        inventory.payment_approvals.update(
            payment_approvals(options["payment_approvals"])
        )
    if options.get("invoice_approvals"):
        inventory.invoice_approvals.update(
            invoice_approvals(options["invoice_approvals"])
        )
    if options.get("discount_approvals"):
        inventory.discount_approvals.update(
            discount_approvals(options["discount_approvals"])
        )
    if options.get("plan_approvals"):
        inventory.plan_approvals.update(plan_approvals(options["plan_approvals"]))


def validate_row(row: Row) -> None:
    UUID(row["workspace_id"])
    if (
        not identifier(row["id"])
        or not isinstance(row["paid"], bool)
        or not isinstance(row["is_libre"], bool)
    ):
        raise ValueError
    if (
        row["state"] not in {"active", "terminated", "trial"}
        or row["payment_mode"] not in {"local", "external"}
        or not isinstance(row["plan"], str)
        or not identifier(row["plan_id"])
    ):
        raise ValueError
    if (
        row["customer_id"] is not None and not identifier(row["customer_id"])
    ) or not all(
        isinstance(row[k], list)
        for k in (
            "events",
            "invoices",
            "invalid_sources",
            "unresolved_sources",
            "received",
        )
    ):
        raise ValueError
    for field in ("snapshot_at", "acknowledged_at", "expiry", "removal"):
        if row[field] is not None:
            timestamp(row[field])
    for field in ("inactive_recurring_notification", "inactive_recurring_disable"):
        if row.get(field) is not None:
            timestamp(row[field])
    keys = set(row["references"])
    for key, sources in row["references"].items():
        if (
            str(UUID(key)) != key
            or not isinstance(sources, list)
            or ("billing.recurring" in sources) != (key == row["recurring_payment"])
        ):
            raise ValueError
    if (
        row["recurring_payment"] and row["recurring_payment"] not in keys
    ) or not keys.issuperset(row["received"]):
        raise ValueError
    validate_events(row, keys)
    seen = set()
    for invoice in row["invoices"]:
        date.fromisoformat(invoice["start"])
        date.fromisoformat(invoice["end"])
        if (
            not identifier(invoice["id"])
            or invoice["id"] in seen
            or not isinstance(invoice["ref"], str)
            or (invoice["payment"] is not None and invoice["payment"] not in keys)
        ):
            raise ValueError
        if (
            not isinstance(invoice["currency"], str)
            or not isinstance(invoice["amount"], (int, Decimal))
            or isinstance(invoice["amount"], bool)
        ):
            raise TypeError
        seen.add(invoice["id"])


def validate_events(row: Row, keys: set[str]) -> None:
    seen = set()
    last = None
    for event in row["events"]:
        for field in ("planned_disable", "notification"):
            if field in event:
                timestamp(event[field])
        current = (timestamp(event["timestamp"]), event["id"])
        if (last and current <= last) or event["id"] in seen:
            raise ValueError
        last = current
        seen.add(event["id"])
        if (
            not isinstance(event["event"], str)
            or not identifier(event["id"])
            or (event.get("payment_id") and event["payment_id"] not in keys)
        ):
            raise ValueError
        if (
            event["event"] == "payment"
            and event.get("payment_id")
            and event["payment_id"] not in row["received"]
        ):
            raise ValueError


def validate(stream: BinaryIO, now: datetime) -> Inventory:
    stream.seek(0)
    # Retain only the envelope while still parsing the entire document.
    events = (
        event
        for event in ijson.parse(stream)
        if not event[0].startswith("billings.item")
    )
    (data,) = ijson.items(events, "")
    if (
        not identifier(data["version"])
        or data["version"] != 1
        or data["billings"] != []
        or not isinstance(data["snapshots_enabled"], bool)
    ):
        raise ValueError
    if not isinstance(data["plans"], dict) or any(
        not pk.isdecimal() or not isinstance(slug, str)
        for pk, slug in data["plans"].items()
    ):
        raise ValueError
    generated = timestamp(data["generated_at"])
    if generated > now:
        raise CommandError("Inventory generated in the future.")
    if not isinstance(data.get("time_zone"), str):
        raise CommandError("Export a fresh Hosted inventory with time_zone.")
    inventory = Inventory(
        generated, data["plans"], data["snapshots_enabled"], ZoneInfo(data["time_zone"])
    )
    customers: dict[int, int | None] = {}
    for row in rows(stream):
        validate_row(row)
        billing = row["id"]
        if billing in customers:
            raise CommandError(f"Duplicate billing {billing}.")
        customers[billing] = row["customer_id"]
        index_merges(row, inventory)
    for source, destination in inventory.merged_into.items():
        inventory.merge_customers[source] = customers.get(source)
        inventory.merge_customers[destination] = customers[destination]
    return inventory


def index_merges(row: Row, inventory: Inventory) -> None:
    """Walk transferred logs backwards, requiring every edge to reach this row."""
    destination = row["id"]
    sources: set[int] = set()
    transfers: set[tuple[int, int]] = set()
    for event in reversed(row["events"]):
        if event["event"] != "merged":
            continue
        source = event.get("source_billing_id")
        target = event.get("target_billing_id")
        if not identifier(source) or not identifier(target):
            inventory.reject_merge(
                "missing_merge_identifiers",
                destination,
                event=event["id"],
                destination=destination,
                target=target if identifier(target) else None,
                source=source if identifier(source) else None,
            )
            continue
        # Administrators can repeat a transfer after later processing.
        if (source, target) in transfers:
            continue
        transfers.add((source, target))
        if (
            (target != destination and target not in sources)
            or source == destination
            or source in sources
        ):
            inventory.reject_merge(
                "invalid_merge_chain",
                source,
                target,
                destination,
                source=source,
                target=target,
                destination=destination,
                event=event["id"],
            )
            continue
        other = inventory.merged_into.setdefault(source, destination)
        if other != destination:
            inventory.reject_merge(
                "invalid_merge_chain",
                source,
                other,
                destination,
                source=source,
                target=destination,
                other_target=other,
                event=event["id"],
            )
        sources.add(source)
    if sources:
        inventory.sources[destination] = sources


def deferred_candidates(batch: list[Row], inventory: Inventory) -> set[int]:
    candidates = [
        row["id"]
        for row in batch
        if (
            row["is_libre"]
            or row["state"] in {"trial", "terminated"}
            or row["plan"] == "weblate-unlimited"
        )
        and row["id"] not in inventory.merged_into
        and not any(
            row[k]
            for k in (
                "customer_id",
                "references",
                "invoices",
                "invalid_sources",
                "unresolved_sources",
                "inactive_recurring_disable",
                "inactive_recurring_notification",
            )
            if k in row
        )
        and all(
            e["event"]
            in {
                "created",
                "expired",
                "unpaid",
                "terminated",
                "automatic_termination",
                "libre_approved",
            }
            for e in row["events"]
        )
    ]
    if not candidates:
        return set()
    evidence = registration_evidence(candidates)
    tags = [*candidates, *map(str, candidates)]
    open_billings = {
        str(tag)
        for tag in unpaid_invoices(Q(extra__billing__in=tags)).values_list(
            "extra__billing", flat=True
        )
    }
    # A cancelled ThePay attempt can still await a final provider result.
    open_billings.update(
        str(tag)
        for tag in unresolved_thepay_renewals()
        .filter(extra__billing__in=tags)
        .values_list("extra__billing", flat=True)
    )
    return {
        pk
        for pk in candidates
        if evidence[str(pk)] == "none" and str(pk) not in open_billings
    }


def rejected_events_only(row: Row) -> bool:
    """Identify rejected attempts logged after a billing was emptied."""
    if row["state"] != "terminated" or row["received"] or row["recurring_payment"]:
        return False
    expected: dict[str, set[str]] = {}
    for event in row["events"]:
        if (
            event["event"] != "payment_rejected"
            or event.get("outcome", "rejected") != "rejected"
            or event.get("review_required")
            or not event.get("payment_id")
        ):
            return False
        expected.setdefault(event["payment_id"], set()).add(f"event:{event['id']}")
    return expected == {key: set(sources) for key, sources in row["references"].items()}


def merged_source(row: Row, inventory: Inventory) -> bool:
    billing = row["id"]
    target = inventory.merged_into[billing]
    if (
        billing in inventory.sources
        or any(
            row[key] for key in ("invoices", "invalid_sources", "unresolved_sources")
        )
        or (row["references"] and not rejected_events_only(row))
    ):
        inventory.reject_merge(
            "source_has_remaining_history",
            billing,
            target,
            source=billing,
            target=target,
        )
        return False
    if row["references"]:
        inventory.rejected_attempts[billing] = {UUID(key) for key in row["references"]}
    return True


def preflight(stream: BinaryIO, inventory: Inventory, batch_size: int) -> None:
    """Discover competing claims across the full file before targeting or writing."""
    owners: dict[UUID, int] = {}
    for batch in iter_chunks(rows(stream), batch_size):
        inventory.deferred.update(deferred_candidates(batch, inventory))
        # Include saved reversals in cross-billing claims, even on verification.
        candidates = {row["id"] for row in batch} - inventory.deferred
        saved = HostedReconstruction.objects.filter(
            billing__in=candidates, evidence__has_key="payment_exclusions"
        )
        for billing, approval in saved.values_list(
            "billing", "evidence__payment_exclusions__approval"
        ):
            inventory.payment_approvals.setdefault(billing, approval)
        for row in batch:
            billing = row["id"]
            if billing in inventory.deferred:
                continue
            keys = {UUID(ref) for ref in row["references"]}
            if billing in inventory.merged_into and merged_source(row, inventory):
                billing = inventory.merged_into[billing]
            else:
                payments, _ = resolve_history(row, inventory)
                inventory.claims[billing] = set(payments)
                keys.update(payments)
            for key in keys:
                other = owners.setdefault(key, billing)
                if other != billing:
                    for claimant in (other, billing):
                        inventory.conflicts.setdefault(claimant, set()).add(key)


class Command(BaseCommand):
    help = (
        "Reconstruct historical Hosted purchases without switching billing authority."
    )

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--hosted-inventory", type=Path, required=True)
        parser.add_argument(
            "--discount-approvals",
            type=Path,
            help="Record reviewed 50%% discounts for future billing transfer without changing customer pricing.",
        )
        parser.add_argument(
            "--plan-approvals",
            type=Path,
            help="Use reviewed historical plans for specific Hosted invoices.",
        )
        parser.add_argument(
            "--invoice-approvals",
            type=Path,
            help="Reviewed corrections for individual historical invoices.",
        )
        parser.add_argument(
            "--payment-approvals",
            type=Path,
            help="Reviewed historical payments that do not add Hosted coverage.",
        )
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--apply", action="store_true")
        mode.add_argument("--verify", action="store_true")
        parser.add_argument("--billing", type=int)
        parser.add_argument("--service", type=int)
        parser.add_argument("--batch-size", type=int, default=100)
        parser.add_argument("--format", choices=("text", "json"), default="text")

    def process(self, row: Row, inventory: Inventory) -> Row:
        result = {
            "billing": row["id"],
            "customer": row["customer_id"],
            "state": row["state"],
            "status": "blocked",
            "findings": [],
        }
        try:
            self.reconstruct(row, inventory, result)
        except Review as exc:
            result["findings"].append(exc.finding)
        except HostedAssociationConflict as exc:
            result["findings"].append({"code": exc.details["error"], **exc.details})
        except (DatabaseError, ObjectDoesNotExist) as exc:
            result["findings"].append(
                {"code": "database_conflict", "error": type(exc).__name__}
            )
        except (TypeError, ValueError, KeyError, OverflowError, AttributeError) as exc:
            result["findings"].append(
                {"code": "invalid_evidence", "error": type(exc).__name__}
            )
        return result

    def reconstruct(self, row: Row, inventory: Inventory, result: Row) -> None:
        billing = row["id"]
        if billing in inventory.invalid_merges:
            raise Review("merge_conflict", **inventory.invalid_merges[billing])
        if billing in inventory.conflicts:
            raise Review(
                "ambiguous_payment",
                payments=sorted(map(str, inventory.conflicts[billing])),
            )
        if billing in inventory.merged_into:
            target = inventory.merged_into[billing]
            survivor = (
                Service.objects.filter(hosted_billing=target)
                .values_list("customer_id", flat=True)
                .first()
            )
            if proofs := resolve_customer_merges(billing, inventory, survivor):
                result["crm_merges"] = proofs
            result.update(status="merged", target=target)
            return
        if billing in inventory.deferred:
            result.update(status="deferred")
            return
        plan = plan_billing(row, inventory, result)
        if not plan:
            return
        if (
            self.target_service
            and billing == self.target_billing
            and plan.service.pk != self.target_service
        ):
            raise Review("stale_inventory")
        result["subscriptions"] = list(plan.ids)
        result["entitlement"] = projection(plan, self.now)
        if plan.action == "synchronized":
            result["entitlement"] = verify(plan, self.now)
            result["status"] = "synchronized"
        elif self.mode == "apply":
            result.update(apply_plan(plan, row, inventory, self.now))
            result["status"] = plan.action + "d"
        else:
            result["status"] = "would_" + plan.action
            if self.mode == "verify":
                result["findings"].append({"code": "reconstruction_required"})
        result["findings"].extend(
            readiness_findings(plan, result["entitlement"], self.now)
        )

    def get_mode(self, options: Row) -> str:
        return (
            "apply"
            if options["apply"]
            else "verify"
            if options["verify"]
            else "dry_run"
        )

    def handle(self, *args: Any, **options: Any) -> None:
        self.mode = self.get_mode(options)
        self.now = timezone.now()
        self.target_service = options["service"]
        billing = options["billing"]
        if options["service"] is not None:
            target = (
                Service.objects.filter(pk=options["service"])
                .values_list("hosted_billing", flat=True)
                .first()
            )
            if not target or (billing is not None and target != billing):
                raise CommandError(
                    "Service is not linked to the requested Hosted billing."
                )
            billing = target
        if options["batch_size"] < 1:
            raise CommandError("Batch size must be positive.")
        with TemporaryFile() as stream:
            try:
                with Path(options["hosted_inventory"]).open("rb") as source:
                    copyfileobj(source, stream)
                inventory = validate(stream, self.now)
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                ijson.JSONError,
            ) as exc:
                raise CommandError(
                    "Invalid Hosted subscription inventory (expected version 1)."
                ) from exc
            load_approvals(inventory, options)
            preflight(stream, inventory, options["batch_size"])
            self.target_billing = billing
            targets = {billing}
            if self.mode == "verify" and billing in inventory.merged_into:
                # The merge index already resolves transferred logs to the final owner.
                targets.add(inventory.merged_into[billing])
            selected = (
                row for row in rows(stream) if billing is None or row["id"] in targets
            )
            counts: Counter[str] = Counter()
            findings: Counter[str] = Counter()
            failures = 0
            machine = options["format"] == "json"
            if machine:
                self.stdout.write('{"mode":"' + self.mode + '","results":[')
            for batch in iter_chunks(selected, options["batch_size"]):
                for row in batch:
                    result = self.process(row, inventory)
                    if machine:
                        self.stdout.write(
                            ("," if counts else "") + json.dumps(result, sort_keys=True)
                        )
                    else:
                        self.stdout.write(
                            " ".join(f"{key}={value}" for key, value in result.items())
                        )
                    counts[result["status"]] += 1
                    findings.update(f["code"] for f in result["findings"])
                    failures += bool(result["findings"])
            if billing is not None and not counts:
                failures += 1
                counts["missing_billing"] = 1
            summary = {**counts, "blocking": failures, "findings": dict(findings)}
            if machine:
                self.stdout.write(
                    '],"summary":' + json.dumps(summary, sort_keys=True) + "}"
                )
            else:
                self.stdout.write(f"{self.mode} summary {summary}")
            if failures:
                raise CommandError(f"{failures} Hosted billings require review.")
