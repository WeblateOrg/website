# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Private, read-only review of Hosted payment attempts."""

from __future__ import annotations

from collections import Counter
from operator import itemgetter
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core.management import CommandError
from django.utils import timezone

from weblate_web.hosted_association import PAYMENT_STATES
from weblate_web.hosted_users import iter_chunks
from weblate_web.payments.cleanup import (
    manual_candidate,
    recurring_exclusion,
    review_payments,
    with_cleanup_evidence,
)
from weblate_web.payments.cleanup_report import (
    invoice_evidence,
    settlement_reason,
    with_diagnostics,
)
from weblate_web.utils import HOSTED_ORIGIN

if TYPE_CHECKING:
    from weblate_web.payments.models import Payment


def billing_key(value: object) -> str | None:
    if value is None:
        return None
    if type(value) not in {int, str}:
        raise CommandError(
            "Invalid billing ID. Check the payment and Hosted inventory."
        )
    return str(value)


def payment_kind(payment: Payment) -> str:
    if payment.repeat_id:
        return "Recurring attempt"
    if payment.extra.get("hosted_renewal"):
        return "CRM renewal"
    if "billing" in payment.extra:
        return "Existing billing"
    return "Initial purchase"


def payment_report(data: dict[str, Any], audit: dict[str, Any]) -> dict[str, Any]:
    now = timezone.now()
    expected = {
        str(item["billing"]): item["customer"] for item in audit["associations"]
    }
    obligations = {
        item["payment"]: item
        for item in audit["migration_obligations"]
        if "payment" in item
    }
    candidates = set(audit["legacy_candidates"])
    rows = []
    attempts = {item["payment"]: item for item in data["outstanding"]}
    url = settings.SITE_URL.rstrip("/")
    for batch in iter_chunks(attempts, 400):
        payments = with_diagnostics(with_cleanup_evidence()).filter(
            pk__in=batch, customer__origin=HOSTED_ORIGIN
        )
        for payment, later, action, renewal in review_payments(
            payments, now, verbose=True
        ):
            item = attempts[str(payment.pk)]
            billing = billing_key(item["billing"])
            required = payment.extra.get("hosted_reconciliation_required") is True
            if (
                PAYMENT_STATES.get(payment.state) != item["state"]
                or payment.customer_id != item["customer"]
                or billing_key(payment.extra.get("billing")) != billing
                or item.get("reconciliation_required", required) != required
            ):
                raise CommandError("Payment changed. Export a fresh Hosted inventory.")
            invoice = payment.paid_invoice or payment.draft_invoice
            evidence = invoice_evidence(payment, now.date())
            exclusion = recurring_exclusion(payment, now)
            response = payment.details.get("response")
            rows.append(
                {
                    **item,
                    "reconciliation_required": required,
                    "legacy_candidate": str(payment.pk) in candidates,
                    "kind": payment_kind(payment),
                    "obligation": obligations.get(str(payment.pk)),
                    "created": payment.created.isoformat(),
                    "age_days": (now - payment.created).days,
                    "backend": payment.backend,
                    "amount": str(payment.amount),
                    "currency": payment.get_currency_display(),
                    "name": payment.customer.name,
                    "customer_url": url + payment.customer.get_absolute_url(),
                    "expected_customer": expected.get(billing) if billing else None,
                    "invoice": str(invoice.number) if invoice else payment.invoice,
                    "invoice_url": url + invoice.get_absolute_url() if invoice else "",
                    "notification_queued": getattr(
                        payment, "notification_queued", False
                    ),
                    "invoice_kind": evidence.kind,
                    "invoice_status": evidence.status,
                    "recurring_eligible": exclusion is not None and not exclusion,
                    "recurring_exclusion": exclusion,
                    "invoice_due": invoice.due_date.isoformat() if invoice else None,
                    "settlement_reason": settlement_reason(payment),
                    "crm_followup": getattr(payment, "crm_followup", False),
                    "manual_candidate": manual_candidate(payment, now),
                    "provider_state": payment.details.get("cleanup_review")
                    or (response.get("state") if isinstance(response, dict) else None),
                    "later_payment": str(later.pk) if later else None,
                    "later_created": later.created.isoformat() if later else None,
                    "later_plan": later.extra.get("plan") if later else None,
                    "action": action,
                    "renewal": renewal,
                    "overdue_days": evidence.overdue_days,
                }
            )
    if len(rows) != len(data["outstanding"]):
        raise CommandError(
            "Payment missing or duplicated. Export a fresh Hosted inventory."
        )
    rows.sort(key=itemgetter("created", "payment"))
    return {
        "generated_at": data["generated_at"],
        "summary": dict(sorted(Counter(row["action"] for row in rows).items())),
        "payments": rows,
    }
