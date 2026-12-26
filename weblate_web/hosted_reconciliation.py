# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Read-only customer comparisons for historical Hosted payer conflicts."""

from __future__ import annotations

from collections import Counter, defaultdict
from itertools import combinations
from typing import Any

from django.conf import settings
from django.core.management import CommandError
from django.db.models import Exists, OuterRef, Q, QuerySet

from weblate_web.hosted_users import iter_chunks
from weblate_web.invoices.models import Invoice, InvoiceKind
from weblate_web.models import Service, Subscription
from weblate_web.payments.mailboxes import mailbox_address
from weblate_web.payments.models import Customer, CustomerOwnerInvitation, Payment
from weblate_web.utils import HOSTED_ORIGIN

Row = dict[str, Any]


def normalized(value: str | None) -> str:
    return " ".join((value or "").casefold().split())


def identity(customer: Customer) -> dict[str, str]:
    return {
        "VAT": "".join(ch for ch in normalized(customer.vat) if ch.isalnum()),
        "registration": normalized(customer.tax),
        "country": normalized(str(customer.country)),
        "end client": normalized(customer.end_client),
        "name": normalized(customer.name),
        "address": normalized(
            f"{customer.address} {customer.address_2} {customer.city} {customer.postcode}"
        ),
        "email": mailbox_address(customer.email.strip()) or "",
    }


def compare(left: Customer, right: Customer) -> Row:
    first, second = identity(left), identity(right)
    common = [key for key, value in first.items() if value and second[key]]
    matches = [key for key in common if first[key] == second[key]]
    differences = [key for key in common if first[key] != second[key]]
    if {"VAT", "registration", "country", "end client"}.intersection(differences):
        classification = "Conflicting identity"
    elif (
        "country" in matches
        and {"VAT", "registration"}.intersection(matches)
        and first["end client"] == second["end client"]
    ):
        classification = "Strong duplicate"
    elif {"VAT", "registration", "name", "email"}.intersection(matches) or (
        "address" in matches
        and all(normalized(c.address) or normalized(c.address_2) for c in (left, right))
    ):
        classification = "Possible duplicate"
    else:
        classification = "Insufficient evidence"
    return {
        "classification": classification,
        "matches": matches,
        "differences": differences,
    }


def customer_details(customer: Customer) -> Row:
    return {
        "id": customer.pk,
        "url": settings.SITE_URL.rstrip("/") + customer.get_absolute_url(),
        "name": customer.name,
        "country": str(customer.country),
        "address": " ".join(
            filter(
                None,
                (
                    customer.address,
                    customer.address_2,
                    customer.city,
                    customer.postcode,
                ),
            )
        ),
        "email": customer.email,
        "vat": customer.vat or "",
        "registration": customer.tax,
        "end_client": customer.end_client,
        "origin": customer.origin,
        "user": customer.user_id,
        "owners": sorted(owner.pk for owner in customer.owners.all()),
        "invitations": sorted(
            inv.email
            for inv in customer.owner_invitations.all()
            if inv.status == CustomerOwnerInvitation.Status.PENDING
        ),
        "services": [],
        "subscriptions": set(),
        "service_payments": {},
        "billings": set(),
        "linked": set(),
        "open": [],
        "unpaid": [],
        "recurring": set(),
    }


def account_evidence(
    customers: dict[int, Customer], rows: list[Row], audit: Row
) -> dict[int, Row]:
    accounts = {pk: customer_details(customer) for pk, customer in customers.items()}
    for row in rows:
        if row.get("customer_id") in accounts:
            account = accounts[row["customer_id"]]
            account["linked"].add(row["id"])
            account["billings"].add(row["id"])
    for association in audit["associations"]:
        if association["customer"] in accounts:
            accounts[association["customer"]]["billings"].add(association["billing"])
    for service in Service.objects.filter(customer_id__in=accounts).order_by("pk"):
        account = accounts[service.customer_id]
        account["services"].append(service.pk)
        if service.hosted_billing:
            account["linked"].add(service.hosted_billing)
            account["billings"].add(service.hosted_billing)
    for sub, customer, current, past, service_id in (
        Subscription.objects.filter(service__customer_id__in=accounts)
        .order_by("pk")
        .values_list(
            "pk",
            "service__customer_id",
            "payment_id",
            "past_payments__pk",
            "service_id",
        )
    ):
        account = accounts[customer]
        account["subscriptions"].add(sub)
        for key in (current, past):
            if key:
                account["service_payments"].setdefault(str(key), set()).add(service_id)
    from weblate_web.management.commands.recurring_payments import (  # ruff: ignore[import-outside-top-level]
        unresolved_thepay_renewals,
    )

    for payment in (
        Payment.objects.filter(
            Q(
                state__in=[
                    Payment.NEW,
                    Payment.PENDING,
                    Payment.ACCEPTED,
                    Payment.PROCESSED,
                ]
            )
            | Q(pk__in=unresolved_thepay_renewals().values("pk")),
            customer_id__in=accounts,
        )
        .only("pk", "customer_id", "state", "extra")
        .order_by("pk")
    ):
        tag = payment.extra.get("billing") if isinstance(payment.extra, dict) else None
        billing_id = str(tag)
        if billing_id.isascii() and billing_id.isdigit() and len(billing_id) <= 10:
            accounts[payment.customer_id]["billings"].add(int(billing_id))
        if payment.state == Payment.PROCESSED:
            continue
        accounts[payment.customer_id]["open"].append(
            {
                "id": str(payment.pk),
                "state": "Cancelled, awaiting ThePay reconciliation"
                if payment.state == Payment.CANCELLED
                else str(payment.get_state_display()),
                "billing": tag,
            }
        )
    for invoice in unpaid_invoices(Q(customer_id__in=list(accounts))).order_by("pk"):
        accounts[invoice.customer_id]["unpaid"].append(
            {
                "id": str(invoice.pk),
                "number": str(invoice.number),
                "url": settings.SITE_URL.rstrip("/") + invoice.get_absolute_url(),
            }
        )
    return accounts


def unpaid_invoices(match: Q) -> QuerySet[Invoice]:
    # Drafts and pro formas remain in history after the backend issues their successor.
    superseded = Invoice.objects.filter(
        parent_id__isnull=False,
        correction_of=None,
        kind__in=[InvoiceKind.PROFORMA, InvoiceKind.INVOICE],
    ).values("parent_id")
    return (
        Invoice.objects.filter(
            match,
            kind__in=[InvoiceKind.DRAFT, InvoiceKind.INVOICE, InvoiceKind.PROFORMA],
            paid_payment_set__isnull=True,
            prepaid=False,
            fully_credited=False,
            correction_of=None,
        )
        .exclude(
            Q(kind__in=[InvoiceKind.DRAFT, InvoiceKind.PROFORMA])
            & Exists(
                Payment.objects.filter(
                    draft_invoice_id=OuterRef("pk"),
                    state=Payment.CANCELLED,
                    details__has_key="hosted_invoice_expired",
                )
            )
            & ~Exists(
                Payment.objects.filter(
                    draft_invoice_id=OuterRef("pk"),
                    state__in=[
                        Payment.NEW,
                        Payment.PENDING,
                        Payment.ACCEPTED,
                        Payment.REJECTED,
                    ],
                )
            )
        )
        .exclude(
            Q(kind=InvoiceKind.DRAFT, extra__hosted_checkout=True)
            & Exists(
                Payment.objects.filter(
                    draft_invoice_id=OuterRef("pk"),
                    state__in=[Payment.REJECTED, Payment.CANCELLED],
                )
            )
            & ~Exists(
                Payment.objects.filter(
                    draft_invoice_id=OuterRef("pk"),
                    state__in=[Payment.NEW, Payment.PENDING, Payment.ACCEPTED],
                )
            )
        )
        .exclude(pk__in=superseded)
        .exclude(draft_payment_set__paid_invoice__isnull=False)
    )


def compare_accounts(left: Row, right: Row, billing: int, comparison: Row) -> Row:
    pair = [left, right]
    concerns = []
    incompatible = comparison["classification"] == "Conflicting identity"
    if any(item["origin"] != HOSTED_ORIGIN for item in pair):
        concerns.append("Incompatible origin")
        incompatible = True
    if left["owners"] != right["owners"]:
        concerns.append("Different owners")
    if left["user"] != right["user"] and max(left["user"], right["user"]) > 0:
        concerns.append("Different legacy purchasers")
    for key, label in [
        ("open", "Outstanding payments"),
        ("invitations", "Pending invitations"),
        ("unpaid", "Unpaid invoices"),
        ("subscriptions", "Subscription history"),
        ("services", "Existing services"),
        ("recurring", "Recurring payment"),
        ("linked", "Existing association"),
    ]:
        if left[key] or right[key]:
            concerns.append(label)
    if any(set(item["billings"]) - {billing} for item in pair):
        concerns.append("Other billing claims")
    if len(left["related_services"]) + len(right["related_services"]) > 1:
        concerns.append("Competing services")
    if comparison["classification"] != "Strong duplicate":
        concerns.append("Confirm legal identity")
    decision = "Ready for manual review"
    if incompatible:
        decision = "Incompatible"
    elif concerns:
        decision = "Requires reconciliation"
    survivor = None
    if not incompatible and comparison["classification"] == "Strong duplicate":
        linked = [item for item in pair if billing in item["linked"]]
        preferred = [
            item
            for item in pair
            if billing in item["recurring"] or item["related_services"]
        ]
        candidates = linked or preferred
        if not candidates and not any(item["services"] for item in pair):
            candidates = [max(pair, key=lambda item: (item["last"], -item["id"]))]
        if len(candidates) == 1 and not {
            "Competing services",
            "Other billing claims",
        }.intersection(concerns):
            survivor = candidates[0]["id"]
    return {
        **comparison,
        "left": left["id"],
        "right": right["id"],
        "decision": decision,
        "concerns": concerns,
        "survivor": survivor,
    }


def timeline(
    row: Row,
    payments: list[Payment],
    accounts: dict[int, Row],
    claims: dict[str, set[int]],
) -> list[Row]:
    entries = []
    counts = Counter(payment.customer_id for payment in payments)
    payers = {payment.pk: payment.customer_id for payment in payments}
    previous = None
    for payment in payments:
        key = str(payment.pk)
        payer = payment.customer_id
        flags = []
        if previous is not None and payer != previous:
            flags.append("Payer changed")
        if counts[payer] == 1:
            flags.append("Single payment")
        if payment.repeat_id in payers and payers[payment.repeat_id] != payer:
            flags.append("Repeat crosses payers")
        tag = payment.extra.get("billing") if isinstance(payment.extra, dict) else None
        if (tag is not None and str(tag) != str(row["id"])) or claims[key] - {
            row["id"]
        }:
            flags.append("Billing conflict")
        sources = list(row["references"].get(key, []))
        if key in row["received"]:
            sources.append("event")
        invoice = payment.paid_invoice or payment.draft_invoice
        entries.append(
            {
                "id": key,
                "customer": payer,
                "name": accounts[payer]["name"],
                "date": payment.created.isoformat(),
                "amount": str(payment.amount),
                "currency": payment.get_currency_display(),
                "billing": tag,
                "invoice": str(invoice.number) if invoice else payment.invoice,
                "invoice_url": settings.SITE_URL.rstrip("/")
                + invoice.get_absolute_url()
                if invoice
                else "",
                "sources": sources,
                "claims": sorted(claims[key]),
                "recurring": payment.recurring,
                "parent": str(payment.repeat_id or ""),
                "flags": flags,
            }
        )
        previous = payer
    return entries


def payment_evidence(
    rows: dict[int, Row], conflicts: list[Row], accounts: dict[int, Row]
) -> tuple[dict[str, Payment], dict[str, set[int]]]:
    claims: dict[str, set[int]] = defaultdict(set)
    recurring: dict[str, set[int]] = defaultdict(set)
    for row in rows.values():
        for key in {*row["references"], *row["received"]}:
            claims[key].add(row["id"])
            if "billing.recurring" in row["references"].get(key, []):
                recurring[key].add(row["id"])
    keys = {key for item in conflicts for key in item["evidence"]["payment_ids"]}
    payments = {}
    for batch in iter_chunks(keys | claims.keys(), 400):
        for payment in Payment.objects.filter(
            pk__in=batch, customer_id__in=accounts
        ).select_related("paid_invoice", "draft_invoice"):
            pk = str(payment.pk)
            if pk in keys and payment.state == Payment.PROCESSED:
                payments[pk] = payment
            account = accounts[payment.customer_id]
            account["billings"].update(claims[pk])
            account["recurring"].update(recurring[pk])
    for conflict in conflicts:
        for pk in conflict["evidence"]["customer_ids"]:
            if pk not in accounts:
                raise CommandError(
                    "Customer changed during reconciliation. Rerun the report."
                )
            accounts[pk]["billings"].add(conflict["billing"])
    return payments, claims


def group_members(
    evidence: Row, history: list[Payment], accounts: dict[int, Row]
) -> dict[int, Row]:
    members = {}
    for pk in evidence["customer_ids"]:
        dates = [p.created.isoformat() for p in history if p.customer_id == pk]
        account = accounts[pk].copy()
        service_payments = account.pop("service_payments")
        account["related_services"] = sorted(
            {
                service_id
                for key in evidence["payment_ids"]
                for service_id in service_payments.get(key, ())
            }
        )
        for field in ("billings", "linked", "recurring", "subscriptions"):
            account[field] = sorted(account[field])
        members[pk] = {
            **account,
            "first": dates[0],
            "last": dates[-1],
            "count": len(dates),
        }
    return members


def add_outside_evidence(groups: list[Row]) -> None:
    """Check service ownership independently of the compared customers."""
    claims: dict[str, set[int]] = defaultdict(set)
    owners: dict[int, dict[int, Row]] = defaultdict(dict)
    for group in groups:
        for payment in group["payments"]:
            claims[payment["id"]].add(group["billing"])
    for batch in iter_chunks(claims, 400):
        subscriptions = Subscription.objects.filter(
            Q(payment_id__in=batch) | Q(past_payments__in=batch)
        ).values_list(
            "pk",
            "payment_id",
            "past_payments__pk",
            "service_id",
            "service__customer_id",
        )
        for sub, current, past, service, owner in subscriptions:
            for key in (current, past):
                for billing in claims.get(str(key), ()):
                    owners[billing][sub] = {
                        "subscription": sub,
                        "service": service,
                        "customer": owner,
                    }

    ids = {pk for group in groups for pk in group["other_open_payers"]}
    ids.update(
        item["customer"] for services in owners.values() for item in services.values()
    )
    customers = Customer.objects.only("pk", "name").in_bulk(sorted(ids))
    for group in groups:
        services = owners[group["billing"]]
        members = {member["id"] for member in group["customers"]}
        outside = [
            services[pk]
            for pk in sorted(services)
            if services[pk]["customer"] not in members
        ]
        group["outside_services"] = outside
        outside_ids = set(group["other_open_payers"]) | {
            item["customer"] for item in outside
        }
        group["outside_customers"] = [
            {
                "id": pk,
                "name": customers[pk].name if pk in customers else "",
                "url": settings.SITE_URL.rstrip("/") + customers[pk].get_absolute_url()
                if pk in customers
                else "",
            }
            for pk in sorted(outside_ids)
        ]
        service_owners = {item["customer"] for item in services.values()}
        for pair in group["pairs"]:
            other_owners = service_owners - {pair["left"], pair["right"]}
            if group["other_open_payers"]:
                pair["concerns"].append("Open payment with another customer")
            if other_owners:
                pair["concerns"].append(
                    "Subscription service owned by another customer"
                )
            if other_owners or group["other_open_payers"]:
                pair["survivor"] = None
                if pair["decision"] == "Ready for manual review":
                    pair["decision"] = "Requires reconciliation"


def reconciliation(data: Row, audit: Row) -> Row:
    conflicts = [
        item for item in audit["findings"] if item["code"] == "multiple_payers"
    ]
    rows = {row["id"]: row for row in data["billings"]}
    ids = {pk for item in conflicts for pk in item["evidence"]["customer_ids"]}
    customers = Customer.objects.prefetch_related(
        "owners", "owner_invitations"
    ).in_bulk(sorted(ids))
    accounts = account_evidence(customers, data["billings"], audit)
    payments, claims = payment_evidence(rows, conflicts, accounts)
    groups = []
    open_payers: dict[str, set[int]] = defaultdict(set)
    for pending in data["outstanding"]:
        open_payers[str(pending["billing"])].add(pending["customer"])
    for conflict in conflicts:
        billing = conflict["billing"]
        evidence = conflict["evidence"]
        history = sorted(
            (payments[key] for key in evidence["payment_ids"] if key in payments),
            key=lambda payment: (payment.created, payment.pk),
        )
        if len(history) != len(evidence["payment_ids"]) or {
            p.customer_id for p in history
        } != set(evidence["customer_ids"]):
            raise CommandError(
                "Payment history changed during reconciliation. Rerun the report."
            )
        members = group_members(evidence, history, accounts)
        outside = sorted(open_payers[str(billing)] - members.keys())
        pairs = [
            compare_accounts(
                members[a], members[b], billing, compare(customers[a], customers[b])
            )
            for a, b in combinations(members, 2)
        ]
        groups.append(
            {
                "billing": billing,
                "customers": list(members.values()),
                "pairs": pairs,
                "payments": timeline(rows[billing], history, members, claims),
                "other_open_payers": outside,
                "outstanding": bool(outside)
                or any(member["open"] for member in members.values()),
            }
        )
    add_outside_evidence(groups)
    groups.sort(
        key=lambda group: (
            not any(
                pair["decision"] == "Ready for manual review" for pair in group["pairs"]
            ),
            len(group["customers"]),
            group["billing"],
        )
    )
    return {
        "version": 1,
        "generated_at": data["generated_at"],
        "groups": groups,
        "reference_findings": [
            item
            for item in audit["findings"]
            if item["code"]
            in {
                "ignored_attempt",
                "payment_unavailable",
                "payment_billing_conflict",
                "customer_origin",
                "missing_reference",
                "invalid_reference",
                "unknown_payer",
                "payer_conflict",
                "payer_required",
            }
        ],
        "migration_obligations": audit.get("migration_obligations", []),
        "summary": dict(
            Counter(pair["decision"] for group in groups for pair in group["pairs"])
        ),
    }
