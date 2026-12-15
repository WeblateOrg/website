# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Classify old Hosted invoice payments and flag duplicate receipts."""

from __future__ import annotations

import re
from configparser import Error as ConfigError
from configparser import RawConfigParser
from datetime import timedelta
from pathlib import Path
from stat import S_ISREG
from typing import TYPE_CHECKING

from django.conf import settings

from weblate_web.invoices.models import Invoice, InvoiceKind

from .backends import Backend, DuplicatePaymentRecord
from .models import Payment
from .notifications import thepay_backend

if TYPE_CHECKING:
    from datetime import datetime

CANCEL_FIO = "Cancel historical bank transfer"
RENEWAL_KEYS = frozenset(
    {"hosted_renewal", "subscription", "subscription_upgrade", "donation_service"}
)


def archive_status(reference: str, customer_id: int) -> str:
    """Check for the .paid marker written even for partial transfers."""
    if not settings.PAYMENT_FAKTURACE:
        return "Historical archive unavailable"
    directory = Path(settings.PAYMENT_FAKTURACE) / "proforma"
    try:
        directory.stat()
        return check_document(directory / f"{reference}.ini", customer_id)
    except (OSError, UnicodeError, ConfigError):
        return "Historical archive unavailable"


def check_document(path: Path, customer_id: int) -> str:
    try:
        if not S_ISREG(path.lstat().st_mode):
            return "Invalid historical pro forma"
        config = RawConfigParser()
        with path.open(encoding="utf-8") as handle:
            config.read_file(handle)
    except FileNotFoundError:
        return "Historical pro forma missing"
    if config.get("invoice", "contact", fallback="") != f"web-{customer_id}":
        return "Conflicting historical customer"
    try:
        path.with_suffix(".paid").lstat()
    except FileNotFoundError:
        return CANCEL_FIO
    return "Historical payment marker found"


def historical_fio(payment: Payment, now: datetime) -> str:
    if not (
        getattr(payment, "hosted_origin", False)
        and payment.backend == "fio-bank"
        and payment.state == Payment.PENDING
        and not payment.draft_invoice_id
        and not payment.paid_invoice_id
        and payment.invoice
        and now - payment.created >= timedelta(days=730)
    ):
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
    return archive_status(payment.invoice, payment.customer_id)


CANCEL_PROFORMA = "Expire overdue Hosted pro forma"
CANCEL_DRAFT = "Expire overdue Hosted draft"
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
        else proforma_action(payment, invoice, later)
    )


def proforma_action(payment: Payment, invoice: Invoice, later: Payment | None) -> str:
    if (
        invoice.kind == InvoiceKind.PROFORMA
        and payment.backend == "fio-bank"
        and payment.state == Payment.PENDING
        and later is not None
        and not (payment.details or payment.card_info)
    ):
        return CANCEL_PROFORMA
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
