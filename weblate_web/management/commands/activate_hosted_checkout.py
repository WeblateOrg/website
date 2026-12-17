# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.utils import timezone

from weblate_web.hosted_obligations import REVIEW, customer_obligations
from weblate_web.hosted_purchases import Review
from weblate_web.hosted_reconstruction import check_snapshot
from weblate_web.hosted_services import lock_hosted_sync
from weblate_web.management.commands.reconstruct_hosted_subscriptions import (
    Command as ReconstructionCommand,
)
from weblate_web.models import (
    HostedCheckoutActivation,
    HostedPlanPeriod,
    HostedReconstruction,
    Service,
    Subscription,
    SubscriptionPastPayment,
)
from weblate_web.payments.models import Customer, Payment

if TYPE_CHECKING:
    from argparse import ArgumentParser

    from weblate_web.hosted_purchases import Row
    from weblate_web.hosted_reconstruction import Inventory


class Command(ReconstructionCommand):
    help = "Verify and promote one reserved Hosted workspace for manual checkout."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--hosted-inventory", type=Path, required=True)
        parser.add_argument("--billing", type=int, required=True)
        parser.add_argument("--service", type=int, required=True)
        parser.add_argument("--reason", required=True)
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--format", choices=("text", "json"), default="text")

    def get_mode(self, options: Row) -> str:
        # Only the importer's own "apply" mode can write reconstructed history.
        return "activate" if options["apply"] else "dry_run"

    def handle(self, *args: Any, **options: Any) -> None:
        self.reason = options["reason"].strip()
        self.activate = options["apply"]
        options.update(
            verify=False,
            batch_size=100,
            discount_approvals=None,
            plan_approvals=None,
        )
        super().handle(*args, **options)

    @transaction.atomic
    def reconstruct(self, row: Row, inventory: Inventory, result: Row) -> None:
        billing = row["id"]
        if (
            not self.reason
            or billing in inventory.merged_into
            or billing in inventory.deferred
        ):
            raise Review("ineligible_billing")
        if self.activate:
            lock_hosted_sync()
            list(
                Payment.objects.select_for_update()
                .filter(pk__in=inventory.claims[billing])
                .order_by("pk")
            )
            Customer.objects.select_for_update().get(service__pk=self.target_service)
        service = Service.objects.select_for_update().get(
            pk=self.target_service, hosted_billing=billing
        )
        snapshot = service.hosted_snapshot
        activation = HostedCheckoutActivation.objects.filter(service=service).first()
        if activation:
            if not activation.matches(service):
                raise Review("activation_conflict")
            result.update(status="already_activated", service=service.pk)
            return
        if snapshot.get("website_checkout_service") != service.pk or snapshot.get(
            "historical_migration"
        ):
            raise Review("reservation_required")
        subs = Subscription.objects.filter(service=service)
        ids = list(subs.select_for_update().order_by("pk").values_list("pk", flat=True))
        for model in (HostedPlanPeriod, SubscriptionPastPayment):
            list(
                model.objects.select_for_update()
                .filter(subscription_id__in=ids)
                .order_by("pk")
            )
        record = (
            HostedReconstruction.objects.select_for_update()
            .filter(service=service)
            .first()
        )
        self.now = timezone.now()
        super().reconstruct(row, inventory, result)
        first = result["status"] == "deferred"
        if first:
            check_snapshot(row, service, inventory)
            if ids or record or row["plan"] == "weblate-unlimited":
                raise Review("existing_subscription_conflict")
        elif (
            result["status"] != "synchronized"
            or not record
            or not ids
            or set(ids) != set(result["subscriptions"])
        ):
            raise Review("reconstruction_required")
        if (
            result["findings"]
            or result.get("discount", {}).get("action") == "apply_at_transfer"
        ):
            raise Review("activation_blocked")
        self.check_obligations(service)
        result.update(status="would_activate", first_purchase=first)
        if self.activate:
            HostedCheckoutActivation.objects.create(
                service=service,
                billing=billing,
                customer_id=service.customer_id,
                workspace_id=snapshot["workspace_id"],
                reason=self.reason,
                evidence={
                    "first_purchase": first,
                    "subscriptions": ids,
                    "generated_at": inventory.generated.isoformat(),
                    "snapshot_at": row["snapshot_at"],
                    "plan": row["plan"],
                    "state": row["state"],
                    "entitlement": result.get("entitlement"),
                    "discount": result.get("discount"),
                },
            )
            if record:
                subs.filter(reconstruction=record).update(reconstruction=None)
                service.update_status()
            result["status"] = "activated"

    @staticmethod
    def check_obligations(service: Service) -> None:
        # A customer match alone cannot attribute a pending payment on a mixed account.
        associations = [
            {"service": pk, "billing": billing, "customer": service.customer_id}
            for pk, billing in Service.objects.filter(
                customer_id=service.customer_id, hosted_billing__gt=0
            ).values_list("pk", "hosted_billing")
        ]
        for item in customer_obligations(associations, {service.customer_id}):
            if (
                item["responsibility"] == REVIEW.responsibility
                or item["billing"] == service.hosted_billing
            ):
                raise Review("ambiguous_obligation", obligation=item)
