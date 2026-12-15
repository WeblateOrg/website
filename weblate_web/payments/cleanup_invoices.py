# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Read-only evidence for old Hosted invoice payments."""

from __future__ import annotations

import re
from configparser import Error as ConfigError
from configparser import RawConfigParser
from datetime import timedelta
from pathlib import Path
from stat import S_ISREG
from typing import TYPE_CHECKING

from django.conf import settings

from .models import Payment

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
    if not re.fullmatch(r"P20[0-9]{7}", payment.invoice) or (
        payment.details.get("proforma", payment.invoice) != payment.invoice
        or payment.extra.get("invoice", payment.invoice) != payment.invoice
    ):
        return "Conflicting historical references"
    if getattr(payment, "current_invoice", True):
        return "Existing invoice found"
    if payment.card_info or payment.details.keys() - {"proforma"}:
        return "Review bank transaction evidence"
    return archive_status(payment.invoice, payment.customer_id)
