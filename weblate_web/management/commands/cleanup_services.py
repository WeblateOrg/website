#
# Copyright © Michal Čihař <michal@weblate.org>
#
# This file is part of Weblate <https://weblate.org/>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#


from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from django.core.management.base import BaseCommand
from django.utils import timezone

from weblate_web.conference_donations import CONFERENCE_DONATIONS_BY_ORIGIN
from weblate_web.models import Service
from weblate_web.payments.cleanup import cleanup_payments
from weblate_web.payments.models import Customer
from weblate_web.utils import PAYMENTS_ORIGIN

if TYPE_CHECKING:
    from argparse import ArgumentParser


class Command(BaseCommand):
    help = "Clean up stale payments, services and customers."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument(
            "--delete",
            default=False,
            action="store_true",
            help="Apply cleanup, including stale payment reconciliation",
        )

        parser.add_argument(
            "--payments-only", action="store_true", help="Only check stale payments"
        )

    def handle(
        self, delete: bool, payments_only: bool, verbosity: int, **kwargs: object
    ) -> None:
        self.stdout.write("Payment cleanup" if delete else "Payment cleanup (dry run)")
        report = cleanup_payments(apply=delete, verbose=verbosity >= 2)
        for line in report.lines():
            self.stdout.write(line)
        if payments_only:
            return

        # Remove services without subscription and report older than 30 days
        for service in Service.objects.filter(
            subscription__isnull=True,
            report__isnull=True,
            hostedcheckoutactivation__isnull=True,
            hostedcheckoutrelease__isnull=True,
            created__lte=timezone.now() - timedelta(days=30),
        ):
            self.stdout.write(f"Removing blank service: {service.pk}")
            if delete:
                service.delete()

        for customer in Customer.objects.filter(
            service__isnull=True,
            owners__isnull=True,
            payment__isnull=True,
            interaction__isnull=True,
            invoice__isnull=True,
            zammad_id=0,
            origin__in={*CONFERENCE_DONATIONS_BY_ORIGIN, PAYMENTS_ORIGIN},
            created__lte=timezone.now() - timedelta(days=365),
        ):
            self.stdout.write(f"Removing unused customer: {customer.pk}")
            if delete:
                customer.delete()
