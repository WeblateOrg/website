# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Private, invoice-specific exceptions for historical Hosted purchases."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal, InvalidOperation
from operator import itemgetter
from typing import TYPE_CHECKING
from uuid import UUID

from django.core.management.base import CommandError

from weblate_web.hosted_purchases import Review
from weblate_web.packages import hosted_plan_to_package

if TYPE_CHECKING:
    from pathlib import Path

    from weblate_web.hosted_purchases import Row
    from weblate_web.hosted_reconstruction import Inventory
    from weblate_web.models import Service


def validate_entry(entry: Row) -> None:
    identifiers = {"billing", "service", "customer", "invoice"}
    fields = identifiers | {
        "start",
        "end",
        "amount",
        "currency",
        "payment",
        "period",
        "plan",
    }
    overrides = {"replaces_description", "replaces_plan_id", "inherited_plan_id"}
    if not isinstance(entry, dict) or set(entry) - overrides != fields:
        raise ValueError
    if len(set(entry) & overrides) > 1 or any(
        not isinstance(entry[k], int) or isinstance(entry[k], bool) or entry[k] <= 0
        for k in identifiers
        | ({"replaces_plan_id", "inherited_plan_id"} & entry.keys())
    ):
        raise ValueError
    if not all(
        isinstance(entry[k], str) and entry[k]
        for k in fields - identifiers - {"payment"}
    ):
        raise ValueError
    if entry["payment"] is not None and str(UUID(entry["payment"])) != entry["payment"]:
        raise ValueError
    if date.fromisoformat(entry["end"]) < date.fromisoformat(entry["start"]):
        raise ValueError
    amount = Decimal(entry["amount"])
    if not amount.is_finite() or amount < 0:
        raise ValueError
    hosted_plan_to_package(entry["plan"], entry["period"])
    if "replaces_description" in entry:
        hosted_plan_to_package(entry["replaces_description"], entry["period"])


def invoice_approvals(path: Path) -> dict[int, list[Row]]:
    try:
        return validate_entries(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, InvalidOperation, ValueError, TypeError, AttributeError) as exc:
        raise CommandError("Invalid Hosted invoice approvals.") from exc


def validate_entries(entries: list[Row]) -> dict[int, list[Row]]:
    result: dict[int, list[Row]] = {}
    seen = set()
    if not isinstance(entries, list) or not entries:
        raise ValueError
    for entry in entries:
        validate_entry(entry)
        if entry["invoice"] in seen:
            raise ValueError
        seen.add(entry["invoice"])
        result.setdefault(entry["billing"], []).append(entry)
    return result


def reviewed_invoices(
    row: Row, service: Service, inventory: Inventory, previous: Row
) -> list[Row]:
    saved: list[Row] = previous.get("invoice_approvals", [])
    entries = sorted(
        inventory.invoice_approvals.get(row["id"], saved), key=itemgetter("invoice")
    )
    if any(entry not in entries for entry in saved):
        raise Review("invoice_approval_conflict")
    invoices = {invoice["id"]: invoice for invoice in row["invoices"]}
    for entry in entries:
        invoice = invoices.get(entry["invoice"])
        if (
            not invoice
            or entry["service"] != service.pk
            or entry["customer"] != service.customer_id
            or Decimal(entry["amount"]) != invoice["amount"]
            or any(
                entry[k] != invoice[k] for k in ("start", "end", "payment", "currency")
            )
        ):
            raise Review("invoice_approval_conflict", invoice=entry["invoice"])
    return entries
