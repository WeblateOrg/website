# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Classify old Hosted invoice payments and flag duplicate receipts."""

from __future__ import annotations

import re
from collections import defaultdict
from configparser import Error as ConfigError
from configparser import RawConfigParser
from datetime import timedelta
from pathlib import Path
from stat import S_ISREG
from typing import TYPE_CHECKING

from django.conf import settings

from weblate_web.crm.models import Interaction
from weblate_web.invoices.models import Invoice, InvoiceKind

from .backends import Backend, DuplicatePaymentRecord
from .models import Customer, Payment
from .notifications import thepay_backend

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

CANCEL_FIO = "Cancel historical bank transfer"
CANCEL_MERGED = "Cancel historical bank transfer (verified customer merge)"
RENEWAL_KEYS = frozenset(
    {"hosted_renewal", "subscription", "subscription_upgrade", "donation_service"}
)


def metadata_id(value: object) -> int | None:
    """Only accept positive database IDs from structured JSON metadata."""
    if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 2**63:
        return value
    return None


def merged_customers(payments: Iterable[Payment], now: datetime) -> dict[int, set[int]]:
    """Earlier merge interactions move with the surviving customer."""
    customers = {p.customer_id for p in payments if historical_candidate(p, now)}
    if not customers:
        return {}
    merged: dict[int, set[int]] = defaultdict(set)
    sources: set[int] = set()
    for customer, details in Interaction.objects.filter(
        customer_id__in=customers, origin=Interaction.Origin.MERGE
    ).values_list("customer_id", "details"):
        if not isinstance(details, dict):
            continue
        source = metadata_id(details.get("merged_customer_id"))
        if source is not None:
            merged[customer].add(source)
            sources.add(source)
    live = set(Customer.objects.filter(pk__in=sources).values_list("pk", flat=True))
    return {customer: ids - live for customer, ids in merged.items()}


def archive_status(reference: str, customer_id: int, merged: set[int]) -> str:
    """Check for the .paid marker written even for partial transfers."""
    if not settings.PAYMENT_FAKTURACE:
        return "Historical archive unavailable"
    directory = Path(settings.PAYMENT_FAKTURACE) / "proforma"
    try:
        directory.stat()
        return check_document(directory / f"{reference}.ini", customer_id, merged)
    except (OSError, UnicodeError, ConfigError):
        return "Historical archive unavailable"


def check_document(path: Path, customer_id: int, merged: set[int]) -> str:
    try:
        if not S_ISREG(path.lstat().st_mode):
            return "Invalid historical pro forma"
        config = RawConfigParser()
        with path.open(encoding="utf-8") as handle:
            config.read_file(handle)
    except FileNotFoundError:
        return "Historical pro forma missing"
    contact = config.get("invoice", "contact", fallback="")
    action = CANCEL_FIO
    if contact != f"web-{customer_id}":
        if not any(contact == f"web-{source}" for source in merged):
            return "Conflicting historical customer"
        action = CANCEL_MERGED
    try:
        path.with_suffix(".paid").lstat()
    except FileNotFoundError:
        return action
    return "Historical payment marker found"


def historical_candidate(payment: Payment, now: datetime) -> bool:
    return (
        getattr(payment, "hosted_origin", False)
        and payment.backend == "fio-bank"
        and payment.state == Payment.PENDING
        and not payment.draft_invoice_id
        and not payment.paid_invoice_id
        and bool(payment.invoice)
        and now - payment.created >= timedelta(days=730)
    )


def historical_fio(payment: Payment, now: datetime, merged: set[int]) -> str:
    if not historical_candidate(payment, now):
        return ""
    if getattr(payment, "current_invoice", True):
        return "Existing invoice found"
    if not re.fullmatch(r"P20[0-9]{7}", payment.invoice) or (
        payment.details.get("proforma", payment.invoice) != payment.invoice
        or payment.extra.get("invoice", payment.invoice) != payment.invoice
    ):
        return "Conflicting historical references"
    if payment.card_info or payment.details.keys() - {"proforma"}:
        return "Review bank transaction evidence"
    return archive_status(payment.invoice, payment.customer_id, merged)


CANCEL_PROFORMA = "Expire overdue Hosted pro forma"
CANCEL_AGED = "Expire Hosted pro forma (365 days overdue)"
CANCEL_DRAFT = "Expire overdue Hosted draft"
EXPIRED_INVOICES = {CANCEL_PROFORMA, CANCEL_AGED, CANCEL_DRAFT}
CANCEL_DUPLICATE = "Cancel redundant invoice checkout"
CHECK_DRAFT = "Check overdue Hosted draft"
CHECK_DUPLICATE = "Check redundant invoice checkout"


def invoice_checkout(payment: Payment, *, duplicate: bool) -> str:
    if payment.state == Payment.NEW and not (
        payment.backend or payment.details or payment.card_info
    ):
        return CANCEL_DUPLICATE if duplicate else CANCEL_DRAFT
    if payment.state == Payment.PENDING and thepay_backend(payment.backend):
        return CHECK_DUPLICATE if duplicate else CHECK_DRAFT
    return "Review invoice"


def hosted_billing(payment: Payment) -> int | None:
    """Match canonical numeric billing IDs only, including historical strings."""
    if not getattr(payment, "hosted_origin", False) or not isinstance(
        payment.extra, dict
    ):
        return None
    tag = str(payment.extra.get("billing"))
    return int(tag) if re.fullmatch(r"[1-9][0-9]{0,18}", tag) else None


def eligible_document(payment: Payment, invoice: Invoice) -> bool:
    return (
        invoice.customer_id == payment.customer_id
        and invoice.kind
        in {InvoiceKind.DRAFT, InvoiceKind.PROFORMA, InvoiceKind.INVOICE}
        and (
            "billing" not in invoice.extra
            or str(invoice.extra["billing"]) == str(payment.extra.get("billing"))
        )
        and not payment.paid_invoice_id
        and not payment.invoice
        and "invoice" not in payment.extra
        and not RENEWAL_KEYS.intersection(invoice.extra)
        and not invoice.correction_of_id
        and not invoice.credited_amount
        and not invoice.fully_credited
        and (not invoice.prepaid or getattr(payment, "paid_elsewhere", False))
        and not invoice.uncollectible
        and not getattr(payment, "competing_checkout", True)
    )


def invoice_action(payment: Payment, now: datetime, later: Payment | None) -> str:
    invoice = payment.draft_invoice
    if not getattr(payment, "hosted_origin", False) or invoice is None:
        return ""
    if not eligible_document(payment, invoice):
        return "Review invoice (protected document or competing payment)"
    if payment.state == Payment.PENDING and now - payment.created < timedelta(days=14):
        return "Review invoice (recent gateway attempt)"
    if getattr(payment, "paid_elsewhere", False):
        return invoice_checkout(payment, duplicate=True)
    if getattr(
        payment, "superseded", True
    ) or now.date() - invoice.due_date < timedelta(days=90):
        return "Review invoice (successor or less than 90 days overdue)"
    return (
        invoice_checkout(payment, duplicate=False)
        if invoice.kind == InvoiceKind.DRAFT
        else proforma_action(payment, invoice, later, now)
    )


def proforma_action(
    payment: Payment, invoice: Invoice, later: Payment | None, now: datetime
) -> str:
    if (
        invoice.kind == InvoiceKind.PROFORMA
        and payment.backend == "fio-bank"
        and payment.state == Payment.PENDING
        and not (payment.details or payment.card_info)
    ):
        if later is not None:
            return CANCEL_PROFORMA
        if (
            "billing" in invoice.extra or "billing" in payment.extra
        ) and hosted_billing(payment) is None:
            return "Review invoice (invalid billing reference)"
        if now.date() - invoice.due_date >= timedelta(days=365):
            return CANCEL_AGED
    if invoice.kind == InvoiceKind.PROFORMA and later is None:
        return "Review invoice (no later Hosted purchase)"
    return "Review invoice"


def flag_duplicate_receipt(payment: Payment) -> None:
    invoice = payment.draft_invoice
    if invoice is None:
        return
    Backend.record_duplicate_payment(
        invoice,
        DuplicatePaymentRecord(
            duplicate_key=Backend.get_duplicate_payment_key(invoice, payment),
            summary=f"Possible duplicate payment for paid invoice {invoice.number}",
            content="ThePay reported a paid checkout for an already settled invoice. Review the receipt before applying it.",
            details={
                "duplicate_payment_id": str(payment.pk),
                "duplicate_payment_backend": payment.backend,
            },
        ),
    )
