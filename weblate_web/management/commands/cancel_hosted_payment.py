# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Close one manually investigated historical Hosted payment."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from django.core.management import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from weblate_web.payments.cleanup import manual_candidate, with_cleanup_evidence
from weblate_web.payments.cleanup_report import with_diagnostics
from weblate_web.payments.models import Payment

if TYPE_CHECKING:
    from argparse import ArgumentParser


class Command(BaseCommand):
    help = "Cancel one reviewed historical Hosted payment with no recorded backend."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("payment", type=UUID)
        parser.add_argument(
            "--reason",
            required=True,
            help="Reason for cancellation, retained on the payment",
        )
        parser.add_argument(
            "--apply", action="store_true", help="Apply the cancellation"
        )

    @transaction.atomic
    def handle(self, payment: UUID, reason: str, apply: bool, **options: object) -> str:
        if not reason.strip():
            raise CommandError("A review reason is required.")
        # Lock both rows before reading diagnostics. The customer lock serializes
        # new follow-up FK checks, and existing follow-ups can be edited in place.
        try:
            locked = (
                Payment.objects.select_related("customer")
                .select_for_update()
                .get(pk=payment)
            )
        except Payment.DoesNotExist as error:
            raise CommandError("Payment not found.") from error
        list(
            locked.customer.followups.select_for_update()
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        attempt = with_diagnostics(with_cleanup_evidence()).get(pk=payment)
        now = timezone.now()
        if not manual_candidate(attempt, now):
            raise CommandError("Payment is not eligible for manual cancellation.")
        if not apply:
            return f"Dry run: would cancel historical Hosted payment {payment}."
        attempt.details["manual_cancellation"] = {
            "reason": reason.strip(),
            "at": now.isoformat(),
        }
        attempt.state = Payment.CANCELLED
        attempt.save(update_fields=["state", "details"])
        return f"Cancelled historical Hosted payment {payment}."
