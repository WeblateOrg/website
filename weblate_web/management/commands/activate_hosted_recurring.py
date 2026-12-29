# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from django.db import transaction

from weblate_web.hosted_checkout import authority, obligations
from weblate_web.hosted_obligations import blocking_obligation
from weblate_web.hosted_purchases import Review, recurring
from weblate_web.hosted_reconstruction import (
    latest_purchase_payment,
    payment_history,
    resolve_purchases,
)
from weblate_web.hosted_recurring import (
    activity,
    pending_consent,
    pending_generation,
    selected,
    valid_source,
)
from weblate_web.hosted_services import lock_hosted_sync
from weblate_web.management.commands.activate_hosted_checkout import (
    Command as CheckoutCommand,
)
from weblate_web.models import (
    HostedCheckoutActivation,
    HostedNoticeArchive,
    HostedReconstruction,
    HostedRecurringAuthority,
    Service,
    Subscription,
)
from weblate_web.payments.models import Customer, Payment

if TYPE_CHECKING:
    from weblate_web.hosted_purchases import Row
    from weblate_web.hosted_reconstruction import Inventory


def verify_history(
    row: Row, inventory: Inventory, service: Service, result: Row
) -> Payment | None:
    payments = payment_history(row, service, inventory, result)
    record = HostedReconstruction.objects.filter(service=service).first()
    previous = record.evidence if record else {}
    history = (
        resolve_purchases(row, payments, inventory, previous.copy(), result)
        if record or payments or row["invoices"]
        else []
    )
    renewal = recurring(row, payments, history)
    if renewal["status"] == "pending_cancellation":
        raise Review("pending_cancellation")
    if record:
        if (
            previous["purchases"] != [purchase.evidence() for purchase in history]
            or previous["latest_payment"] != latest_purchase_payment(history, payments)
            or previous["recurring"] != renewal
            or sorted(inventory.sources.get(row["id"], []))
            != previous.get("merged_billings", [])
        ):
            raise Review("reconstruction_conflict")
    elif history or payments or renewal["source"]:
        raise Review("reconstruction_required")
    result.update(recurring=renewal, latest_payment=previous.get("latest_payment"))
    if renewal["status"] != "active":
        return None
    return payments[UUID(renewal["source"])]


class Command(CheckoutCommand):
    help = (
        "Transfer one verified external Hosted workspace to website renewal management."
    )

    @transaction.atomic
    def reconstruct(self, row: Row, inventory: Inventory, result: Row) -> None:
        billing = row["id"]
        if not self.reason or any(
            billing in group
            for group in (
                inventory.invalid_merges,
                inventory.conflicts,
                inventory.merged_into,
                inventory.deferred,
            )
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
        activation = HostedCheckoutActivation.objects.get(service=service)
        if (
            not activation.matches(service)
            or row["customer_id"] != service.customer_id
            or row["workspace_id"] != str(activation.workspace_id)
        ):
            raise Review("activation_conflict")
        existing = HostedRecurringAuthority.objects.filter(
            activation=activation
        ).first()
        if existing:
            result.update(
                status="already_activated",
                generation=existing.generation,
                source=str(existing.source_id) if existing.source_id else None,
                disable_at=existing.disable_at.isoformat()
                if existing.disable_at
                else None,
                undelivered_notices=list(
                    existing.hostedrenewalevent_set.filter(
                        delivered=None, superseded=None, evidence__has_key="kind"
                    ).values_list("pk", flat=True)
                ),
                pending_archives=[
                    {
                        "id": archive.pk,
                        "failures": archive.failures,
                        "error": archive.last_error,
                        "retry_at": archive.retry_at.isoformat()
                        if archive.retry_at
                        else None,
                    }
                    for archive in HostedNoticeArchive.objects.filter(
                        event__authority=existing, completed=None
                    )
                ],
                notification_failures=[
                    {
                        "id": event.pk,
                        "failures": event.failures,
                        "error": event.last_error,
                        "retry_at": event.retry_at.isoformat()
                        if event.retry_at
                        else None,
                    }
                    for event in existing.hostedrenewalevent_set.filter(
                        delivered=None, superseded=None, failures__gt=0
                    )
                ],
                attempts=[
                    str(pk)
                    for pk in existing.hostedrenewalattempt_set.exclude(
                        payment__state=Payment.PROCESSED
                    ).values_list("pk", flat=True)
                ],
            )
            return
        if not selected(service):
            raise Review("not_selected")
        list(
            Subscription.objects.select_for_update()
            .filter(service=service)
            .order_by("pk")
        )
        decision = authority(service, financial=True, settling=True)
        sub = decision.subscription
        if (
            decision.state != "external"
            or not sub
            or not sub.enabled
            or not activity(service, sub)
        ):
            raise Review("external_authority_required")
        stamp = service.hosted_snapshot_at
        if (
            not inventory.snapshots_enabled
            or not stamp
            or stamp > inventory.generated
            or any(
                not row[k] or datetime.fromisoformat(row[k]) != stamp
                for k in ("snapshot_at", "acknowledged_at")
            )
        ):
            raise Review("stale_inventory")
        if (
            any(
                row[k] != service.hosted_snapshot.get(k)
                for k in ("payment_mode", "plan", "state", "paid")
            )
            or inventory.plans.get(str(row["plan_id"])) != row["plan"]
        ):
            raise Review("stale_inventory")
        if obligations(service) != (None, None) or blocking_obligation(
            service, include_quotes=True
        ):
            raise Review("outstanding_obligation")
        source = verify_history(row, inventory, service, result)
        generation = pending_generation(service) + 1
        latest = sub.payment
        if latest and latest.extra.get("hosted_checkout") is True:
            if (
                latest.state != Payment.PROCESSED
                or latest.customer_id != service.customer_id
                or latest.extra.get("service") != service.pk
                or latest.extra.get("hosted_billing") != billing
                or latest.repeat_id
            ):
                raise Review("purchase_conflict")
            if latest.created < activation.activated_at:
                raise Review("purchase_conflict")
            source = (
                latest
                if latest.recurring and latest == pending_consent(service)
                else None
            )
        elif source and (
            source != latest or sub.pk not in activation.evidence["subscriptions"]
        ):
            raise Review("subscription_conflict")
        if source and (
            not valid_source(source, service)
            or HostedRecurringAuthority.objects.filter(source=source).exists()
        ):
            raise Review("invalid_authorization")
        result.update(
            status="would_activate",
            initial_generation=generation,
            service=service.pk,
            subscription=sub.pk,
            source=str(source.pk) if source else None,
            snapshot_at=row["snapshot_at"],
            generated_at=inventory.generated.isoformat(),
        )
        if self.activate:
            HostedRecurringAuthority.objects.create(
                activation=activation,
                subscription=sub,
                source=source,
                reason=self.reason,
                generation=generation,
                evidence={**result, "status": "activated"},
            )
            result.update(status="activated")
