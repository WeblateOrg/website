# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Read-only attribution of open obligations for former Hosted customers."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Any, NamedTuple

from django.db import connection
from django.db.models import CharField, Func, Prefetch, Q
from django.db.models.lookups import Exact

from weblate_web.categories import ServiceCategory
from weblate_web.hosted_association import MIGRATION_CATEGORIES, billing_alias
from weblate_web.hosted_reconciliation import unpaid_invoices
from weblate_web.invoices.models import Invoice, InvoiceKind, QuoteStatus
from weblate_web.models import Package, Service, ServiceKind, Subscription
from weblate_web.payments.models import Payment

if TYPE_CHECKING:
    from uuid import UUID


class Target(NamedTuple):
    responsibility: str
    service: int | None = None
    billing: int | None = None


REVIEW = Target("Unresolved")
WEBSITE_CATEGORIES = {
    "Dedicated": ServiceCategory.DEDICATED,
    "Support": ServiceCategory.SUPPORT,
    "Donation": ServiceCategory.DONATE,
}


def positive_id(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


class CustomerLinks:
    def __init__(
        self,
        customer: int,
        associations: list[dict[str, Any]],
        packages: dict[str, int],
    ) -> None:
        self.packages = packages
        self.customer = customer
        self.billing: dict[str, Target] = {}
        self.services: dict[int, set[Target]] = defaultdict(set)
        self.subscriptions: dict[int, Target] = {}
        self.donations: dict[int, set[Target]] = defaultdict(set)
        self.payments: dict[UUID, set[Target]] = defaultdict(set)
        for row in associations:
            if row["customer"] != customer:
                continue
            hosted = Target("Hosted", row["service"], row["billing"])
            self.billing[str(row["billing"])] = hosted
            if row["service"]:
                self.services[row["service"]].add(hosted)
        for sub in (
            Subscription.objects.filter(service__customer_id=customer)
            .select_related("service", "package")
            .prefetch_related(
                Prefetch("past_payments", queryset=Payment.objects.only("pk"))
            )
        ):
            category = sub.package.category
            target = REVIEW
            if sub.service.kind == ServiceKind.SERVICE:
                if sub.service.hosted_billing:
                    target = self.billing.get(str(sub.service.hosted_billing), REVIEW)
                elif category in MIGRATION_CATEGORIES:
                    target = Target(
                        ServiceCategory(category).name.title(), sub.service_id
                    )
            elif (
                sub.service.kind == ServiceKind.DONATION
                and sub.service.hosted_billing is None
                and category == ServiceCategory.DONATE
            ):
                target = Target("Donation", sub.service_id)
                if sub.service.donation_legacy_id:
                    self.donations[sub.service.donation_legacy_id].add(target)
            self.services[sub.service_id].add(target)
            self.subscriptions[sub.pk] = target
            if sub.payment_id:
                self.payments[sub.payment_id].add(target)
            for payment in sub.past_payments.all():
                self.payments[payment.pk].add(target)

    def purchase_target(
        self, draft: Invoice | None, extra: dict[str, Any]
    ) -> Target | None:
        """Recognize a new website purchase before a service ID exists."""
        if (
            draft is None
            or draft.kind != InvoiceKind.DRAFT
            or draft.category not in MIGRATION_CATEGORIES
            or not isinstance(draft.extra, dict)
            or draft.extra.get("service") is not None
        ):
            return None
        # Invoice.create_payment copies the package name and null service.
        package = draft.extra.get("subscription")
        if not isinstance(package, str) or extra.get("service") is not None:
            return None
        if (
            self.packages.get(package) != draft.category
            or extra.get("subscription", package) != package
        ):
            return REVIEW
        return Target(ServiceCategory(draft.category).name.title())

    def metadata(
        self, extra: dict[str, Any], draft: Invoice | None = None
    ) -> set[Target]:
        if not isinstance(extra, dict):
            return {REVIEW}
        targets: set[Target] = set()
        if "billing" in extra:
            targets.add(self.billing.get(str(extra["billing"]), REVIEW))
        purchase = self.purchase_target(draft, extra)
        if purchase is not None:
            targets.add(purchase)
        elif "service" in extra:
            service = positive_id(extra["service"])
            targets.update(self.services.get(service or 0) or {REVIEW})
        if "donation_service" in extra:
            service = positive_id(extra["donation_service"])
            donation = Target("Donation", service)
            targets.add(
                donation if self.services.get(service or 0) == {donation} else REVIEW
            )
        if "donation" in extra:
            legacy = positive_id(extra["donation"])
            targets.update(self.donations.get(legacy or 0) or {REVIEW})
        for key in ("subscription", "subscription_upgrade"):
            if key in extra and not (
                key == "subscription" and isinstance(extra[key], str)
            ):
                targets.add(
                    self.subscriptions.get(positive_id(extra[key]) or 0, REVIEW)
                )
        if {"hosted_renewal", "hosted_purchaser", "plan"}.intersection(
            extra
        ) and not any(t.billing for t in targets):
            targets.add(REVIEW)
        return targets

    def invoice(self, invoice: Invoice) -> set[Target]:
        if invoice.customer_id != self.customer:
            return {REVIEW}
        return self.metadata(invoice.extra, invoice)

    def payment(self, payment: Payment) -> set[Target]:
        # Attribute a legacy obligation to another known billing on this payer.
        # Unknown IDs and conflicting service or invoice links still require review.
        extra = payment.extra
        if isinstance(extra, dict) and (billing := billing_alias(extra.get("billing"))):
            extra = {**extra, "billing": billing}
        targets = self.metadata(extra, payment.draft_invoice)
        targets.update(self.payments[payment.pk])
        if payment.repeat_id:
            targets.update(self.payments[payment.repeat_id])
        for invoice in (payment.draft_invoice, payment.paid_invoice):
            if invoice:
                targets.update(self.invoice(invoice))
        return targets


def resolve(targets: set[Target], invoice: Invoice | None) -> Target:
    if len(targets) != 1:
        return REVIEW
    target = next(iter(targets))
    if invoice and target != REVIEW:
        category = (
            ServiceCategory.SHARED
            if target.billing
            else WEBSITE_CATEGORIES[target.responsibility]
        )
        if invoice.category not in {category, ServiceCategory.UNCATEGORIZED}:
            return REVIEW
    return target


def migration_obligations(associations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Only explicit evidence can take a payment out of the Hosted inventory."""
    customers = {
        row["customer"]
        for row in associations
        if row["outcome"] == "historical_migration"
    }
    return customer_obligations(associations, customers)


def blocking_obligation(
    service: Service, *, include_quotes: bool = False, current: Payment | None = None
) -> dict[str, Any] | None:
    """Block ambiguous debts without blocking unrelated services on the payer."""
    associations = [
        {"service": pk, "billing": billing, "customer": service.customer_id}
        for pk, billing in Service.objects.filter(
            customer_id=service.customer_id, hosted_billing__gt=0
        ).values_list("pk", "hosted_billing")
    ]
    for item in customer_obligations(
        associations, {service.customer_id}, include_quotes=include_quotes
    ):
        own_document = current and (
            item.get("payment") == str(current.pk)
            or (
                current.draft_invoice
                and current.draft_invoice.kind == InvoiceKind.DRAFT
                and item.get("invoice") == str(current.draft_invoice_id)
            )
        )
        if own_document:
            if (
                item["responsibility"] == "Hosted"
                and item["service"] == service.pk
                and item["billing"] == service.hosted_billing
            ):
                continue
            return item
        if (
            item["responsibility"] == REVIEW.responsibility
            or item["billing"] == service.hosted_billing
        ):
            return item
    return None


def customer_obligations(
    associations: list[dict[str, Any]],
    customers: set[int],
    *,
    include_quotes: bool = False,
) -> list[dict[str, Any]]:
    if not customers:
        return []
    packages = dict(
        Package.objects.filter(category__in=MIGRATION_CATEGORIES).values_list(
            "name", "category"
        )
    )
    result = []
    for customer in sorted(customers):
        links = CustomerLinks(customer, associations, packages)
        attempts = (
            Payment.objects.filter(
                customer_id=customer,
                state__in=[Payment.NEW, Payment.PENDING, Payment.ACCEPTED],
            )
            .select_related("draft_invoice", "paid_invoice")
            .order_by("pk")
        )
        documents: dict[UUID, set[Target]] = defaultdict(set)
        payments = {attempt: links.payment(attempt) for attempt in attempts}
        for attempt, targets in payments.items():
            for invoice in (attempt.draft_invoice, attempt.paid_invoice):
                if invoice:
                    documents[invoice.pk].update(targets)
        for attempt, targets in payments.items():
            for invoice in (attempt.draft_invoice, attempt.paid_invoice):
                if invoice:
                    targets.add(resolve(documents[invoice.pk], invoice))
            destination = resolve(targets, None)
            result.append(
                {
                    "customer": customer,
                    "payment": str(attempt.pk),
                    **destination._asdict(),
                }
            )
        invoices = unpaid_invoices(Q(customer_id=customer))
        if include_quotes:
            invoices |= Invoice.objects.filter(
                customer_id=customer,
                kind=InvoiceKind.QUOTE,
                quote_status=QuoteStatus.OPEN,
                invoice__isnull=True,
            )
        for invoice in invoices.order_by("pk"):
            destination = resolve(
                links.invoice(invoice) | documents[invoice.pk], invoice
            )
            result.append(
                {
                    "customer": customer,
                    "invoice": str(invoice.pk),
                    **destination._asdict(),
                }
            )
    return result


def renewal_metadata(service: Service, ids: list[int]) -> Q:
    """Match payment and invoice metadata for this service and its subscriptions."""
    renewal = Q(extra__subscription__in=ids)
    if connection.vendor == "mysql":
        # MariaDB also compares numeric JSON strings equal to integers.
        renewal &= Q(
            Exact(
                Func(
                    "extra__subscription",
                    function="JSON_TYPE",
                    output_field=CharField(),
                ),
                "INTEGER",
            )
        )
    return (
        Q(extra__service=service.pk) | renewal | Q(extra__subscription_upgrade__in=ids)
    )


def renewal_obligations(service: Service) -> tuple[set[UUID], Q]:
    """Find outstanding website invoices and payment links before Hosted changes."""
    subscriptions = list(Subscription.objects.filter(service=service))
    ids = [sub.pk for sub in subscriptions]
    match = renewal_metadata(service, ids)
    invoices = set(unpaid_invoices(match).values_list("pk", flat=True))
    for sub in subscriptions:
        invoices.update(
            invoice.pk for invoice in sub.get_outstanding_renewal_invoices()
        )
        match |= Q(pk__in=sub.list_payments().values("pk"))
    return invoices, match | Q(draft_invoice_id__in=invoices)
