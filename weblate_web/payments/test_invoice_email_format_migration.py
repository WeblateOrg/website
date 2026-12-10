# Copyright © Michal Čihař <michal@weblate.org>
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from .models import Customer
from .utils import InvoiceEmailFormat


class InvoiceEmailFormatMigrationTest(TransactionTestCase):
    @staticmethod
    def restore_latest_migrations() -> None:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_existing_customer_gets_pdf_and_xml(self) -> None:
        previous = ("payments", "0013_revoke_legacy_owner_invitations")
        self.addCleanup(self.restore_latest_migrations)
        executor = MigrationExecutor(connection)
        executor.migrate([previous])
        historical = executor.loader.project_state([previous]).apps
        legacy_customer = historical.get_model("payments", "Customer")
        customer = legacy_customer.objects.create(name="Existing customer", user_id=-1)

        self.restore_latest_migrations()

        self.assertEqual(
            Customer.objects.get(pk=customer.pk).invoice_email_format,
            InvoiceEmailFormat.BOTH,
        )
        inserted = legacy_customer.objects.create(name="Hosted customer", user_id=-1)
        self.assertEqual(
            Customer.objects.get(pk=inserted.pk).invoice_email_format,
            InvoiceEmailFormat.BOTH,
        )
