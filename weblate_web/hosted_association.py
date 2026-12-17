# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple, TypedDict

from django.db.models import Q

from weblate_web.categories import ServiceCategory
from weblate_web.hosted_users import iter_chunks
from weblate_web.models import Service, ServiceKind, Subscription
from weblate_web.payments.models import Customer, Payment
from weblate_web.utils import HOSTED_ORIGIN

if TYPE_CHECKING:
    from uuid import UUID

BATCH_SIZE = 400
FAILED_ATTEMPTS = (Payment.REJECTED, Payment.CANCELLED)
PAYMENT_STATES = {
    Payment.NEW: "new",
    Payment.PENDING: "pending",
    Payment.ACCEPTED: "accepted",
    Payment.PROCESSED: "processed",
    Payment.REJECTED: "rejected",
    Payment.CANCELLED: "cancelled",
}


def reference_states(keys: set[str]) -> dict[str, int]:
    return {
        str(pk): state
        for batch in iter_chunks(sorted(keys), BATCH_SIZE)
        for pk, state in Payment.objects.filter(pk__in=batch).values_list("pk", "state")
    }


class HostedAssociationConflict(Exception):
    def __init__(self, reason: str, **identifiers: object) -> None:
        super().__init__(reason)
        self.details = {"error": reason, **identifiers}


class BillingConflict(HostedAssociationConflict):
    """Keep the original API response and expose all conflicts to the private audit."""

    def __init__(self, conflicts: list[Payment], payments: dict[UUID, Payment]) -> None:
        self.conflicts = conflicts
        self.payments = payments
        first = conflicts[0]
        super().__init__(
            "payment_billing_conflict",
            payment_id=str(first.pk),
            payment_billing=first.extra["billing"],
        )


def registration_evidence(billings: list[int]) -> dict[str, str]:
    """Look up website evidence without registering services or granting access."""
    evidence = dict.fromkeys(map(str, billings), "none")
    tags = [*billings, *map(str, billings)]
    for tag, state in (
        Payment.objects.filter(
            extra__billing__in=tags,
            state__in=[
                Payment.NEW,
                Payment.PENDING,
                Payment.ACCEPTED,
                Payment.PROCESSED,
            ],
        )
        .order_by()
        .values_list("extra__billing", "state")
    ):
        key = str(tag)
        if key in evidence:
            if state == Payment.PROCESSED:
                evidence[key] = "history"
            elif evidence[key] == "none":
                evidence[key] = "outstanding"
    for billing in (
        Service.objects.filter(hosted_billing__in=billings)
        .order_by()
        .values_list("hosted_billing", flat=True)
    ):
        evidence[str(billing)] = "linked"
    return evidence


def validate_linked_payments(customer_id: int, references: list[UUID]) -> None:
    conflicts: list[tuple[UUID, int]] = []
    for batch in iter_chunks(references, BATCH_SIZE):
        conflicts.extend(
            Payment.objects.filter(pk__in=batch, state=Payment.PROCESSED)
            .exclude(customer_id=customer_id)
            .order_by()
            .values_list("pk", "customer_id")
        )
    if conflicts:
        raise HostedAssociationConflict(
            "payment_customer_conflict",
            customer_id=customer_id,
            payment_ids=sorted(str(pk) for pk, _payer_id in conflicts),
            payer_ids=sorted({payer_id for _pk, payer_id in conflicts}),
        )


def historical_payments(billing: int, references: list[UUID]) -> dict[UUID, Payment]:
    payments, missing = collect_history({billing}, references)
    if missing:
        raise HostedAssociationConflict(
            "payment_unavailable", payment_ids=sorted(map(str, missing))
        )
    return payments


def collect_history(
    billings: set[int], references: list[UUID]
) -> tuple[dict[UUID, Payment], set[UUID]]:
    """Include all resolved families even when another reference is unavailable."""
    processed = Payment.objects.filter(state=Payment.PROCESSED).order_by()
    tagged = processed.filter(extra__billing__in=[*billings, *map(str, billings)])
    payments = {payment.pk: payment for payment in tagged.iterator()}
    missing = set(references) - payments.keys()
    for reference_batch in iter_chunks(sorted(missing), BATCH_SIZE):
        for payment in Payment.objects.filter(
            pk__in=reference_batch, state__in=[Payment.PROCESSED, *FAILED_ATTEMPTS]
        ):
            missing.remove(payment.pk)
            if payment.state == Payment.PROCESSED:
                payments[payment.pk] = payment
    frontier = list(payments.values())
    while frontier:
        related: dict[UUID, Payment] = {}
        for batch in iter_chunks(frontier, BATCH_SIZE):
            parents = {payment.repeat_id for payment in batch if payment.repeat_id}
            children = [payment.pk for payment in batch]
            related.update(
                (payment.pk, payment)
                for payment in processed.filter(
                    Q(pk__in=parents) | Q(repeat_id__in=children)
                )
            )
        frontier = [payment for pk, payment in related.items() if pk not in payments]
        payments.update(related)
    return payments, set(missing)


MIGRATION_CATEGORIES = (ServiceCategory.DEDICATED, ServiceCategory.SUPPORT)


class RelatedService(TypedDict):
    service: int
    category: str


class HistoricalMigration(TypedDict):
    reason: str
    services: list[RelatedService]


class Association(NamedTuple):
    service: Service | None
    customer: int | None
    migration: HistoricalMigration | None = None


def independent_services(customer_id: int) -> list[RelatedService]:
    return [
        RelatedService(service=service, category=ServiceCategory(category).name)
        for service, category in Subscription.objects.filter(
            service__customer_id=customer_id,
            service__kind=ServiceKind.SERVICE,
            service__hosted_billing__isnull=True,
            package__category__in=MIGRATION_CATEGORIES,
        )
        .values_list("service_id", "package__category")
        .order_by("service_id", "package__category")
        .distinct()
    ]


def validated_history(billing: int, references: list[UUID]) -> dict[UUID, Payment]:
    """Collect processed payment families and reject conflicting billing tags."""
    payments = historical_payments(billing, references)
    validate_payment_tags(payments, {billing})
    return payments


def validate_payment_tags(payments: dict[UUID, Payment], billings: set[int]) -> None:
    allowed = set(map(str, billings))
    conflicts = []
    for payment in payments.values():
        tag = payment.extra.get("billing") if isinstance(payment.extra, dict) else None
        if tag is not None and (type(tag) not in {int, str} or str(tag) not in allowed):
            conflicts.append(payment)
    if conflicts:
        raise BillingConflict(
            sorted(conflicts, key=lambda payment: payment.pk), payments
        )


def historical_service(
    billing: int, references: list[UUID], *, terminated: bool
) -> Association:
    payments = validated_history(billing, references)
    if not payments:
        return Association(None, None)

    customers = {payment.customer_id for payment in payments.values()}
    if len(customers) != 1:
        raise HostedAssociationConflict(
            "multiple_payers",
            customer_ids=sorted(customers),
            payment_ids=sorted(map(str, payments)),
        )
    customer_id = next(iter(customers))

    subscriptions: dict[int, Subscription] = {}
    for batch in iter_chunks(payments, BATCH_SIZE):
        subscriptions.update(
            (subscription.pk, subscription)
            for subscription in Subscription.objects.filter(
                Q(payment_id__in=batch) | Q(past_payments__in=batch)
            )
            .select_related("service", "package")
            .distinct()
        )
    services = {
        subscription.service_id: subscription.service
        for subscription in subscriptions.values()
    }
    categories = {sub.package.category for sub in subscriptions.values()}
    compatible = all(
        service.kind == ServiceKind.SERVICE
        and service.customer_id == customer_id
        and service.hosted_billing is None
        for service in services.values()
    )
    if (
        compatible
        and terminated
        and categories
        and categories.issubset(MIGRATION_CATEGORIES)
    ):
        # A transferred payment still identifies the payer. Its new subscription
        # must never receive the former workspace's Hosted snapshots.
        return Association(
            None,
            customer_id,
            {
                "reason": "service_conflict",
                "services": independent_services(customer_id),
            },
        )
    service = next(iter(services.values()), None)
    if (
        not compatible
        or len(services) > 1
        or categories - {ServiceCategory.SHARED}
        or (
            service
            and service.subscription_set.filter(
                package__category__in=MIGRATION_CATEGORIES
            ).exists()
        )
    ):
        raise HostedAssociationConflict(
            "service_conflict",
            service_ids=sorted(services),
            customer_id=customer_id,
            payment_ids=sorted(map(str, payments)),
        )
    if (
        terminated
        and not Customer.objects.filter(pk=customer_id, origin=HOSTED_ORIGIN).exists()
    ):
        related = independent_services(customer_id)
        if related:
            return Association(
                service, customer_id, {"reason": "customer_origin", "services": related}
            )
    return Association(service, customer_id)
