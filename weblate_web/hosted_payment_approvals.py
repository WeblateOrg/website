# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Reviewed legacy payments which did not buy Hosted coverage."""

from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING
from uuid import UUID

from django.core.management.base import CommandError
from django.db.models import Q

from weblate_web.hosted_purchases import Review
from weblate_web.payments.models import Payment

if TYPE_CHECKING:
    from pathlib import Path

    from weblate_web.hosted_purchases import Row
    from weblate_web.models import Service


def validate_entry(entry: Row) -> None:
    identifiers = {"billing", "customer", "service"}
    fields = identifiers | {"payment", "invoice", "amount", "reason", "currency"}
    duplicate = entry["reason"] == "duplicate"
    if duplicate:
        fields.update({"duplicate_payment", "duplicate_amount", "hosted_invoice"})
        identifiers.add("hosted_invoice")
    elif entry["reason"] in {"chargeback", "refund"}:
        fields.add("reversal_invoice")
    else:
        raise ValueError
    if set(entry) != fields or entry["currency"] != "EUR":
        raise ValueError
    for key in identifiers:
        if (
            not isinstance(entry[key], int)
            or isinstance(entry[key], bool)
            or entry[key] <= 0
        ):
            raise ValueError
    for key in fields - identifiers:
        value = entry[key]
        if not isinstance(value, str) or not value:
            raise ValueError
        if key.endswith("payment") and str(UUID(value)) != value:
            raise ValueError
        if key.endswith("amount") and (
            not Decimal(value).is_finite() or Decimal(value) <= 0
        ):
            raise ValueError
    if entry["invoice"] == entry.get("reversal_invoice") or entry[
        "payment"
    ] == entry.get("duplicate_payment"):
        raise ValueError


def validate_entries(entries: list[Row]) -> dict[int, Row]:
    if not isinstance(entries, list) or not entries:
        raise ValueError
    result = {}
    for entry in entries:
        validate_entry(entry)
        if entry["billing"] in result:
            raise ValueError
        result[entry["billing"]] = entry
    return result


def payment_approvals(path: Path) -> dict[int, Row]:
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
        return validate_entries(entries)
    except (OSError, InvalidOperation, ValueError, TypeError, KeyError) as exc:
        raise CommandError("Invalid Hosted payment approvals.") from exc


def invoice_payments(number: str) -> set[UUID]:
    return set(
        Payment.objects.filter(
            Q(invoice=number) | Q(paid_invoice__number=number),
            state=Payment.PROCESSED,
        ).values_list("pk", flat=True)
    )


def reviewed_duplicate(
    row: Row, entry: Row, original: Payment, payments: dict[UUID, Payment]
) -> Payment:
    duplicate = payments.get(UUID(entry["duplicate_payment"]))
    invoice = next(
        (i for i in row["invoices"] if i["id"] == entry["hosted_invoice"]), None
    )
    if (
        not invoice
        or invoice["payment"] != str(original.pk)
        or invoice["ref"] != original.invoice
        or invoice["currency"] != entry["currency"]
        or invoice["amount"] != original.amount
    ):
        raise Review("payment_approval_conflict", invoice=entry["invoice"])
    if (
        not duplicate
        or duplicate.invoice != original.invoice
        or duplicate.amount != Decimal(entry["duplicate_amount"])
        or duplicate.backend != "import"
        or original.backend != "import"
    ):
        raise Review("payment_approval_conflict", invoice=entry["invoice"])
    if (
        duplicate.paid_invoice_id
        or duplicate.draft_invoice_id
        or duplicate.repeat_id
        or str(duplicate.pk) in row["references"]
        or any(
            i["id"] != invoice["id"] and i["ref"] == original.invoice
            for i in row["invoices"]
        )
    ):
        raise Review("payment_approval_conflict", invoice=entry["invoice"])
    return duplicate


def matches_number(payment: Payment, number: str) -> bool:
    return (not payment.invoice or payment.invoice == number) and (
        not payment.paid_invoice or payment.paid_invoice.number == number
    )


def reviewed_reversal(
    row: Row, entry: Row, original: Payment, payments: dict[UUID, Payment]
) -> Payment:
    number = entry["reversal_invoice"]
    candidates = invoice_payments(number)
    reversal = payments.get(next(iter(candidates))) if len(candidates) == 1 else None
    if (
        invoice_payments(entry["invoice"]) != {original.pk}
        or not reversal
        or reversal.created <= original.created
        or reversal.amount != -original.amount
        or not matches_number(reversal, number)
    ):
        raise Review(
            "payment_approval_conflict",
            invoice=entry["invoice"],
            reversal_invoice=number,
            candidates=sorted(map(str, candidates)),
        )
    if any(i["ref"] in {number, original.invoice} for i in row["invoices"]):
        raise Review("payment_approval_conflict", invoice=entry["invoice"])
    return reversal


def payment_exclusions(
    row: Row, service: Service, entry: Row, payments: dict[UUID, Payment]
) -> Row:
    original = payments.get(UUID(entry["payment"]))
    if (
        service.pk != entry["service"]
        or service.customer_id != entry["customer"]
        or not original
    ):
        raise Review("payment_approval_conflict", invoice=entry["invoice"])
    if (
        original.invoice != entry["invoice"]
        or not matches_number(original, entry["invoice"])
        or original.amount != Decimal(entry["amount"])
        or original.currency != Payment.CURRENCY_EUR
    ):
        raise Review("payment_approval_conflict", invoice=entry["invoice"])
    if entry["reason"] == "duplicate":
        other = reviewed_duplicate(row, entry, original, payments)
        excluded = [other]
    else:
        other = reviewed_reversal(row, entry, original, payments)
        excluded = [original, other]
    keys = [str(p.pk) for p in excluded]
    if (
        other.currency != original.currency
        or row["recurring_payment"] in keys
        or any(i["payment"] in keys for i in row["invoices"])
        or any(p.recurring for p in excluded)
        or any(str(p.repeat_id) in keys for p in payments.values())
    ):
        raise Review("payment_approval_conflict", invoice=entry["invoice"])
    return {
        "approval": entry,
        "payments": keys,
        "documents": [str(p.paid_invoice_id) for p in excluded if p.paid_invoice_id],
    }
