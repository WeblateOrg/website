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

import fcntl
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import partial
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from unittest.mock import patch

import httpx2
from django.conf import settings
from django.core.management import CommandError, call_command
from django.db import transaction
from django.test import TestCase, override_settings
from lxml import etree

from weblate_web.categories import ServiceCategory
from weblate_web.invoices.models import (
    Currency,
    Invoice,
    InvoiceKind,
    PendingInvoiceUpload,
)
from weblate_web.payments.models import Customer

if TYPE_CHECKING:
    from collections.abc import Callable


@override_settings(
    INVOICES_WEBDAV_URL="https://archive.example/dav/files/archive",
    INVOICES_WEBDAV_USERNAME="archive",
    INVOICES_WEBDAV_PASSWORD="app-password",  # ruff:ignore[hardcoded-password-argument]
)
class InvoiceArchiveTest(TestCase):
    def setUp(self) -> None:
        super().setUp()
        directory = self.enterContext(TemporaryDirectory())  # pylint: disable=consider-using-with
        self.enterContext(override_settings(INVOICES_PATH=Path(directory)))
        self.customer = Customer.objects.create(
            user_id=-1, name="Customer", country="US"
        )

    def create_invoice(self, kind: InvoiceKind = InvoiceKind.INVOICE) -> Invoice:
        invoice = Invoice.objects.create(
            customer=self.customer,
            kind=kind,
            category=ServiceCategory.HOSTING,
            issue_date=date(2026, 1, 15),
            currency=Currency.CZK,
        )
        invoice.invoiceitem_set.create(description="Hosting", unit_price=Decimal(100))
        return invoice

    def mock_webdav(self, handler: Callable[[httpx2.Request], httpx2.Response]) -> None:
        self.enterContext(
            patch(
                "weblate_web.invoices.webdav.httpx2.Client",
                side_effect=partial(
                    httpx2.Client, transport=httpx2.MockTransport(handler)
                ),
            )
        )

    def test_generation_queues_only_archive_documents(self) -> None:
        invoice = self.create_invoice()
        with patch("weblate_web.invoices.webdav.httpx2.Client") as client:
            invoice.generate_files()
        client.assert_not_called()
        self.assertTrue(invoice.en_16931_xml_path.exists())
        self.assertEqual(
            dict(PendingInvoiceUpload.objects.values_list("destination", "content")),
            {
                f"2026/01/{path.name}": path.read_bytes()
                for path in (invoice.path, invoice.xml_path)
            },
        )

    def test_other_kinds_and_disabled_archive(self) -> None:
        for kind in (InvoiceKind.DRAFT, InvoiceKind.PROFORMA, InvoiceKind.QUOTE):
            self.create_invoice(kind).generate_files()
        with override_settings(INVOICES_WEBDAV_URL=""):
            self.create_invoice().generate_files()
            call_command("upload_invoices")
        self.assertFalse(PendingInvoiceUpload.objects.exists())

    def test_queue_rolls_back_with_invoice(self) -> None:
        with transaction.atomic():
            self.create_invoice().generate_files()
            self.assertEqual(PendingInvoiceUpload.objects.count(), 2)
            transaction.set_rollback(True)
        self.assertFalse(PendingInvoiceUpload.objects.exists())
        self.assertFalse(Invoice.objects.exists())

    def test_partial_upload_retries_only_the_failed_file(self) -> None:
        pdf = PendingInvoiceUpload.objects.create(
            destination="2026/01/test.pdf", content=b"pdf"
        )
        xml = PendingInvoiceUpload.objects.create(
            destination="2026/01/test.xml", content=b"xml"
        )
        requests: list[httpx2.Request] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            requests.append(request)
            if request.method == "MKCOL":
                return httpx2.Response(
                    405 if request.url.path.endswith("/2026/") else 201
                )
            if request.url.path.endswith("test.xml") and len(requests) == 4:
                return httpx2.Response(500)
            return httpx2.Response(204)

        self.mock_webdav(handler)
        output = StringIO()
        errors = StringIO()
        with self.assertRaisesMessage(CommandError, "Failed to upload 1"):
            call_command("upload_invoices", stdout=output, stderr=errors)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("HTTP 500", errors.getvalue())
        self.assertFalse(PendingInvoiceUpload.objects.filter(pk=pdf.pk).exists())
        self.assertTrue(PendingInvoiceUpload.objects.filter(pk=xml.pk).exists())

        call_command("upload_invoices", stdout=output, verbosity=2)
        self.assertEqual(output.getvalue(), "Uploaded 1 invoice file(s).\n")

        root = "/dav/files/archive/2026/"
        self.assertEqual(
            [(request.method, request.url.path) for request in requests],
            [
                ("MKCOL", root),
                ("MKCOL", f"{root}01/"),
                ("PUT", f"{root}01/test.pdf"),
                ("PUT", f"{root}01/test.xml"),
                ("MKCOL", root),
                ("MKCOL", f"{root}01/"),
                ("PUT", f"{root}01/test.xml"),
            ],
        )
        self.assertEqual(requests[2].content, b"pdf")
        self.assertEqual(requests[2].headers["Content-Type"], "application/pdf")
        self.assertEqual(requests[-1].content, b"xml")
        self.assertEqual(requests[-1].headers["Content-Type"], "application/xml")
        self.assertTrue(
            all(
                request.headers["Authorization"].startswith("Basic ")
                for request in requests
            )
        )
        self.assertFalse(PendingInvoiceUpload.objects.exists())

    def test_new_revision_stays_queued(self) -> None:
        upload = PendingInvoiceUpload.objects.create(
            destination="2026/01/test.pdf", content=b"old"
        )

        def handler(request: httpx2.Request) -> httpx2.Response:
            if request.method == "PUT":
                self.assertEqual(request.content, b"old")
                PendingInvoiceUpload.objects.filter(pk=upload.pk).update(
                    content=b"new", revision=uuid.uuid4()
                )
            return httpx2.Response(201)

        self.mock_webdav(handler)
        output = StringIO()
        call_command("upload_invoices", stdout=output)
        self.assertEqual(output.getvalue(), "")
        upload.refresh_from_db()
        self.assertEqual(bytes(upload.content), b"new")

    def test_redirect_keeps_file_pending(self) -> None:
        upload = PendingInvoiceUpload.objects.create(
            destination="2026/01/test.pdf", content=b"pdf"
        )

        def handler(request: httpx2.Request) -> httpx2.Response:
            if request.method == "MKCOL":
                return httpx2.Response(201)
            self.assertEqual(request.url.host, "archive.example")
            return httpx2.Response(307, headers={"Location": "https://other.example/"})

        self.mock_webdav(handler)
        errors = StringIO()
        with self.assertRaises(CommandError):
            call_command("upload_invoices", stdout=StringIO(), stderr=errors)
        self.assertIn("HTTP 307", errors.getvalue())
        self.assertTrue(PendingInvoiceUpload.objects.filter(pk=upload.pk).exists())

    def test_overlapping_worker_skips_run(self) -> None:
        path = settings.INVOICES_PATH / ".webdav-upload.lock"
        with (
            path.open("a") as lock,
            patch("weblate_web.invoices.webdav.httpx2.Client") as client,
        ):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            call_command("upload_invoices")
            client.assert_not_called()

    @override_settings(INVOICES_WEBDAV_URL="https://archive.example/dav/\udcff")
    def test_malformed_url_reports_configuration_error(self) -> None:
        with self.assertRaisesMessage(CommandError, "Invalid invoice WebDAV URL"):
            call_command("upload_invoices")

    def test_monthly_xml_upload(self) -> None:
        invoice = self.create_invoice()

        def handler(request: httpx2.Request) -> httpx2.Response:
            if request.method == "PUT":
                self.assertEqual(
                    request.url.path, "/dav/files/archive/2026/01/faktury.xml"
                )
                self.assertEqual(
                    etree.fromstring(request.content).findtext(".//Doklad"),
                    invoice.number,
                )
            return httpx2.Response(201)

        self.mock_webdav(handler)
        with patch(
            "weblate_web.invoices.management.commands.invoices_xml.now",
            return_value=datetime(2026, 2, 1, tzinfo=UTC),
        ):
            call_command("invoices_xml", stdout=StringIO())
        self.assertFalse(PendingInvoiceUpload.objects.exists())

    def test_monthly_upload_failure_keeps_refreshed_files_queued(self) -> None:
        invoice = self.create_invoice()
        invoice.path.write_bytes(b"pdf")

        def handler(request: httpx2.Request) -> httpx2.Response:
            if request.method == "PUT":
                raise httpx2.WriteTimeout("private connection details", request=request)
            return httpx2.Response(201)

        self.mock_webdav(handler)
        with (
            patch(
                "weblate_web.invoices.management.commands.invoices_xml.now",
                return_value=datetime(2026, 2, 1, tzinfo=UTC),
            ),
            self.assertRaisesMessage(
                CommandError, "PUT failed for 2026/01/faktury.xml (WriteTimeout)"
            ),
        ):
            call_command("invoices_xml", "--refresh", stdout=StringIO())

        self.assertEqual(
            dict(PendingInvoiceUpload.objects.values_list("destination", "content")),
            {
                f"2026/01/{path.name}": path.read_bytes()
                for path in (invoice.path, invoice.xml_path)
            },
        )
