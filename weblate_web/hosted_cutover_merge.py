# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Validate a pre-registration migration using the operator's Hosted inventory."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from django.core.management.base import CommandError
from django.db.models import Q
from django.utils import timezone

from weblate_web.hosted_association import (
    MIGRATION_CATEGORIES,
    HostedAssociationConflict,
    independent_services,
    validated_history,
)
from weblate_web.management.commands.recurring_payments import (
    unresolved_thepay_renewals,
)
from weblate_web.models import ExternalSyncState, Service, Subscription
from weblate_web.payments.models import Payment
from weblate_web.utils import HOSTED_ORIGIN

if TYPE_CHECKING:
    from weblate_web.hosted_association import RelatedService
    from weblate_web.payments.models import Customer


@dataclass(frozen=True)
class CutoverMerge:
    billing: int
    inventory: dict[str, Any]

    def billing_row(self, *, apply: bool) -> dict[str, Any]:
        age = timezone.now() - datetime.fromisoformat(self.inventory["generated_at"])
        if not timedelta(0) <= age <= timedelta(minutes=15):
            raise CommandError(
                "Export a fresh Hosted inventory (at most 15 minutes old)."
            )
        if apply and not self.inventory["checkout_paused"]:
            raise CommandError(
                "Pause Hosted checkout and export a fresh inventory before applying."
            )
        rows = [row for row in self.inventory["billings"] if row["id"] == self.billing]
        if len(rows) != 1:
            raise CommandError("Expected exactly one entry for the selected billing.")
        row = rows[0]
        if not isinstance(row["references"], dict) or not isinstance(
            row["received"], list
        ):
            raise CommandError("Invalid Hosted payment evidence.")
        if (
            row["state"] != "terminated"
            or row["terminated"] is not True
            or row["deleted"] is not False
            or row["payment_mode"] != "local"
            or row["customer_id"] is not None
        ):
            raise CommandError(
                "Expected an unregistered, terminated local Hosted billing."
            )
        if row["invalid_sources"] or row.get("acknowledged_at") or row["active_libre"]:
            raise CommandError("Resolve conflicting billing evidence before merging.")
        return row

    def historical_ids(self, references: list[UUID], customers: set[int]) -> set[str]:
        try:
            payments = validated_history(self.billing, references)
        except HostedAssociationConflict as exc:
            raise CommandError(f"Resolve the historical conflict: {exc}") from exc
        if {payment.customer_id for payment in payments.values()} != customers:
            raise CommandError(
                "Source and target must be the only two processed payers for this billing."
            )
        return {str(pk) for pk in payments}

    def check_claims(self, customers: set[int], payments: set[str]) -> None:
        for row in self.inventory["billings"]:
            if row["id"] == self.billing:
                continue
            if (
                row["customer_id"] in customers
                or not payments.isdisjoint(row["references"])
                or not payments.isdisjoint(row["received"])
            ):
                raise CommandError(
                    f"Resolve the competing claim from billing {row['id']}."
                )
        if any(
            item["customer"] in customers or str(item["billing"]) == str(self.billing)
            for item in self.inventory["outstanding"]
        ):
            raise CommandError("Reconcile outstanding Hosted payments before merging.")

    def review(
        self, source: Customer, target: Customer, *, apply: bool
    ) -> list[RelatedService]:
        try:
            row = self.billing_row(apply=apply)
            references = [UUID(key) for key in row["references"]]
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise CommandError(f"Invalid Hosted inventory: {exc}") from exc
        customers = {source.pk, target.pk}
        if apply:
            services = list(
                Service.objects.select_for_update()
                .filter(customer_id__in=customers)
                .order_by("pk")
                .values_list("pk", flat=True)
            )
            list(
                Subscription.objects.select_for_update()
                .filter(service_id__in=services)
                .order_by("pk")
                .values_list("pk", flat=True)
            )
        if (
            Service.objects.filter(
                Q(hosted_billing=self.billing)
                | Q(customer_id__in=customers, hosted_billing__gt=0)
            ).exists()
            or ExternalSyncState.objects.filter(
                key=f"hosted-deleted-{self.billing}"
            ).exists()
        ):
            raise CommandError(
                "A Hosted service link or deletion record already exists."
            )
        related = independent_services(target.pk)
        if not related or independent_services(source.pk):
            raise CommandError(
                "Only the destination may have independent Dedicated or Support services."
            )
        payments = Payment.objects.filter(customer_id__in=customers).order_by("pk")
        if apply:
            payments = payments.select_for_update()
        records = list(payments.values_list("pk", "state", "extra"))
        ids = self.historical_ids(references, customers)
        if set(row["received"]) - ids:
            raise CommandError(
                "Reconcile the successful payment events before merging."
            )
        self.check_claims(customers, {str(pk) for pk, _, _ in records})
        for _, state, extra in records:
            tag = extra.get("billing") if isinstance(extra, dict) else None
            if (
                state == Payment.PROCESSED
                and tag is not None
                and str(tag) != str(self.billing)
            ):
                raise CommandError(
                    f"Resolve the payment linked to billing {tag} before merging."
                )
        if (
            Payment.objects.filter(
                Q(customer_id=source.pk)
                | Q(customer_id=target.pk, customer__origin=HOSTED_ORIGIN)
                | Q(extra__billing__in=[self.billing, str(self.billing)])
            )
            .filter(
                Q(state__in=[Payment.NEW, Payment.PENDING, Payment.ACCEPTED])
                | Q(pk__in=unresolved_thepay_renewals().values("pk"))
            )
            .exists()
        ):
            raise CommandError("Reconcile outstanding payments before merging.")
        if (
            Subscription.objects.filter(
                Q(payment_id__in=ids) | Q(past_payments__pk__in=ids)
            )
            .exclude(
                service_id__in=[item["service"] for item in related],
                package__category__in=MIGRATION_CATEGORIES,
            )
            .exists()
        ):
            raise CommandError("Resolve conflicting subscription links before merging.")
        return related
