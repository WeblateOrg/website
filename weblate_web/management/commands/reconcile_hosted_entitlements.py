# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Any

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from weblate_web.hosted_entitlements import (
    Outcome,
    deliver,
    enabled,
    reconciliation_target,
)
from weblate_web.models import HostedEntitlementPublication, Service

if TYPE_CHECKING:
    from argparse import ArgumentParser


def preview(service: Service) -> Outcome:
    if not service.hosted_billing:
        return Outcome("unlinked")
    current = HostedEntitlementPublication.objects.filter(
        billing=service.hosted_billing
    ).first()
    result = reconciliation_target(service, current)
    if isinstance(result, Outcome):
        return result
    status = (
        "changed"
        if not current or current.desired != result.snapshot()
        else current.status
    )
    activation = "enabled" if enabled(service.pk, result.billing) else "disabled"
    return Outcome(status, f"{activation} {result.snapshot()}")


class Command(BaseCommand):
    help = "Reconcile and deliver website-managed Hosted entitlements"

    def add_arguments(self, parser: ArgumentParser) -> None:
        targets = parser.add_mutually_exclusive_group()
        targets.add_argument("--service", type=int)
        targets.add_argument("--billing", type=int)
        parser.add_argument("--batch-size", type=int, default=100)
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--resend", action="store_true")
        parser.add_argument("--pending-only", action="store_true")
        parser.add_argument("--retry-failed", action="store_true")

    def handle(self, *args: Any, **options: Any) -> None:
        size = options["batch_size"]
        if size < 1:
            raise CommandError("Batch size must be positive.")
        services = Service.objects.filter(hosted_billing__gt=0)
        if options["service"] is not None:
            services = services.filter(pk=options["service"])
        if options["billing"] is not None:
            services = services.filter(hosted_billing=options["billing"])
        if options["pending_only"]:
            now = timezone.now()
            pending = HostedEntitlementPublication.objects.filter(
                Q(lease_until__isnull=True) | Q(lease_until__lte=now),
                status="pending",
                next_attempt__lte=now,
            )
            services = services.filter(hosted_billing__in=pending.values("billing"))
        counts: Counter[str] = Counter()
        last = 0
        while batch := list(services.filter(pk__gt=last).order_by("pk")[:size]):
            for service in batch:
                last = service.pk
                if service.hosted_billing is None:
                    continue
                if options["dry_run"]:
                    outcome = preview(service)
                else:
                    outcome = deliver(
                        service.pk,
                        service.hosted_billing,
                        resend=options["resend"],
                        retry_failed=options["retry_failed"],
                    )
                counts[outcome.status] += 1
                if options["dry_run"] or outcome.status not in {
                    "unchanged",
                    "disabled",
                    "pending",
                }:
                    self.stdout.write(
                        f"service={service.pk} billing={service.hosted_billing} {outcome.status} {outcome.detail}".rstrip()
                    )
        self.stdout.write(
            " ".join(f"{key}={value}" for key, value in sorted(counts.items()))
            or "No matching services"
        )
        if counts.keys() & {"failed", "conflict", "unmapped", "ambiguous", "retry"}:
            raise CommandError("Hosted entitlement reconciliation needs attention.")
