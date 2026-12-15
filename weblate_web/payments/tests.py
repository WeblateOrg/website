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

import json
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from email import policy
from email.parser import BytesParser
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import Mock, patch

import fiobank
import responses
from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.storage import FileSystemStorage
from django.test import SimpleTestCase, TestCase
from django.test.utils import override_settings
from django.urls import reverse
from django.utils import timezone
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import JSONDecodeError, Timeout
from vies.types import VATIN

from weblate_web.categories import ServiceCategory
from weblate_web.crm.models import Interaction
from weblate_web.invoices.models import Invoice, InvoiceKind
from weblate_web.tests import (
    THEPAY2_MOCK_SETTINGS,
    cnb_mock_rates,
    mock_vies,
    thepay_mock_create_payment,
    thepay_mock_payment,
)
from weblate_web.utils import FOSDEM_ORIGIN, PAYMENTS_ORIGIN

from .backends import (
    FioBank,
    InvalidState,
    PaymentError,
    PaymentMethodUnavailable,
    ThePay2Card,
    get_backend,
    list_backends,
)
from .forms import CustomerForm
from .models import (
    VAT_ISSUANCE_GRACE_DAYS,
    Customer,
    CustomerFollowUp,
    Payment,
)
from .utils import InvoiceEmailFormat, send_notification
from .validators import validate_vatin

if TYPE_CHECKING:
    from django.core.mail import EmailMultiAlternatives

CUSTOMER = {
    "name": "Michal Čihař",
    "address": "Zdiměřická 1439",
    "city": "Praha 4",
    "postcode": "149 00",
    "country": "CZ",
    "vat": "CZ8003280318",
    "email": "noreply@example.com",
    "user_id": 6,
}
VIES_MS_UNAVAILABLE = "MS_UNAVAILABLE"
VIES_MS_MAX_CONCURRENT_REQ = "MS_MAX_CONCURRENT_REQ"
VIES_TIMEOUT = "TIMEOUT"


FIO_API = "https://fioapi.fio.cz/v1/rest/last/test-token/transactions.json"
FIO_TRASACTIONS = {
    "accountStatement": {
        "info": {
            "dateStart": "2016-08-03+0200",
            "idList": None,
            "idLastDownload": None,
            "closingBalance": 2060.52,
            "bic": "FIOBCZPPXXX",
            "yearList": None,
            "idTo": 10000000001,
            "currency": "EUR",
            "openingBalance": 2543.81,
            "iban": "CZ1220100000001234567890",
            "idFrom": 10000000002,
            "bankId": "2010",
            "dateEnd": "2016-08-03+0200",
            "accountId": "1234567890",
        },
        "transactionList": {
            "transaction": [
                {
                    "column18": None,
                    "column26": None,
                    "column10": None,
                    "column12": None,
                    "column14": {"name": "M\u011bna", "value": "CZK", "id": 14},
                    "column17": {"name": "ID pokynu", "value": 12210748893, "id": 17},
                    "column16": {
                        "name": "Zpr\u00e1va pro p\u0159\u00edjemce",
                        "value": "N\u00e1kup: ORDR, PRAGUE",
                        "id": 16,
                    },
                    "column22": {"name": "ID pohybu", "value": 10000000002, "id": 22},
                    "column9": {"name": "Provedl", "value": "Javorek, Jan", "id": 9},
                    "column8": {"name": "Typ", "value": "Platba kartou", "id": 8},
                    "column25": {
                        "name": "Koment\u00e1\u0159",
                        "value": "N\u00e1kup: ORDR, PRAGUE",
                        "id": 25,
                    },
                    "column5": {"name": "VS", "value": "5678", "id": 5},
                    "column4": None,
                    "column7": {
                        "name": "U\u017eivatelsk\u00e1 identifikace",
                        "value": "N\u00e1kup: ORDR, PRAGUE",
                        "id": 7,
                    },
                    "column6": None,
                    "column1": {"name": "Objem", "value": -130.0, "id": 1},
                    "column0": {"name": "Datum", "value": "2016-08-03+0200", "id": 0},
                    "column3": None,
                    "column2": None,
                },
                {
                    "column18": None,
                    "column26": None,
                    "column10": None,
                    "column12": None,
                    "column14": {"name": "M\u011bna", "value": "CZK", "id": 14},
                    "column17": {"name": "ID pokynu", "value": 12210832097, "id": 17},
                    "column16": {
                        "name": "Zpr\u00e1va pro p\u0159\u00edjemce",
                        "value": "200000000",
                        "id": 16,
                    },
                    "column22": {"name": "ID pohybu", "value": 10000000001, "id": 22},
                    "column9": {"name": "Provedl", "value": "Javorek, Jan", "id": 9},
                    "column8": {"name": "Typ", "value": "Platba kartou", "id": 8},
                    "column25": {
                        "name": "Koment\u00e1\u0159",
                        "value": "N\u00e1kup: Billa Ul. Konevova",
                        "id": 25,
                    },
                    "column5": {"name": "VS", "value": "1234", "id": 5},
                    "column4": None,
                    "column7": {
                        "name": "U\u017eivatelsk\u00e1 identifikace",
                        "value": "N\u00e1kup: Billa Ul. Konevova",
                        "id": 7,
                    },
                    "column6": None,
                    "column1": {"name": "Objem", "value": -353.29, "id": 1},
                    "column0": {"name": "Datum", "value": "2016-08-03+0200", "id": 0},
                    "column3": None,
                    "column2": None,
                },
            ]
        },
    }
}


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    STATIC_ROOT=Path(__file__).resolve().parents[1] / "static",
)
class NotificationEmailTest(SimpleTestCase):
    def test_inline_images(self) -> None:
        previous_ids: set[str] = set()
        for address in ("first@example.com", "second@example.com"):
            outgoing = send_notification("payment_failed", [address])
            message = BytesParser(policy=policy.default).parsebytes(
                outgoing.message().as_bytes()
            )
            self.assertEqual(message["Subject"], outgoing.subject)
            self.assertEqual(message["From"], outgoing.from_email)
            self.assertEqual(message["To"], address)
            self.assertEqual(message.get_content_type(), "multipart/alternative")
            plain, related = message.iter_parts()
            self.assertEqual(plain.get_content_type(), "text/plain")
            self.assertEqual(plain.get_content(), outgoing.body)
            self.assertEqual(related.get_content_type(), "multipart/related")
            self.assertEqual(related.get_param("type"), "text/html")
            html, *images = related.iter_parts()
            self.assertEqual(html.get_content_type(), "text/html")
            self.assertEqual(html.get_content(), outgoing.alternatives[0][0])
            self.assertEqual(len(images), 2)
            content_ids: set[str] = set()
            for name, image in zip(
                ("email-logo.png", "email-logo-footer.png"), images, strict=True
            ):
                self.assertEqual(image.get_content_type(), "image/png")
                self.assertEqual(image.get_content_disposition(), "inline")
                self.assertEqual(image.get_filename(), name)
                self.assertEqual(image["Content-Transfer-Encoding"], "base64")
                self.assertEqual(
                    image.get_payload(decode=True),
                    (Path(settings.STATIC_ROOT) / name).read_bytes(),
                )
                cid = str(image["Content-ID"])
                self.assertTrue(cid.startswith("<") and cid.endswith(">"))
                self.assertIn(f"cid:{cid[1:-1]}", html.get_content())
                self.assertNotIn(f"cid:{name}@cid.weblate.org", html.get_content())
                content_ids.add(cid)
            self.assertEqual(len(content_ids), 2)
            self.assertTrue(content_ids.isdisjoint(previous_ids))
            previous_ids.update(content_ids)
            repeated = outgoing.message()
            self.assertEqual(
                [part.get_content_type() for part in repeated.walk()],
                [part.get_content_type() for part in message.walk()],
            )
            self.assertEqual(
                {part["Content-ID"] for part in repeated.walk() if part["Content-ID"]},
                content_ids,
            )
        self.assertEqual(len(mail.outbox), 2)

    def test_invoice_attachments(self) -> None:
        with TemporaryDirectory() as directory:
            invoice = Mock(spec=Invoice)
            invoice.filename = "invoice.pdf"
            invoice.receipt_filename = "receipt.pdf"
            invoice.path = Path(directory) / invoice.filename
            invoice.receipt_path = Path(directory) / invoice.receipt_filename
            invoice.en_16931_xml_path = Path(directory) / "invoice.einvoice.xml"
            invoice.supports_en_16931 = True
            invoice.path.write_bytes(b"%PDF-1.4 invoice")
            invoice.receipt_path.write_bytes(b"%PDF-1.4 receipt")
            for draft, paid, xml in (
                (True, False, False),
                (False, False, False),
                (False, False, True),
                (False, True, True),
            ):
                with self.subTest(draft=draft, paid=paid, xml=xml):
                    invoice.is_draft = draft
                    invoice.is_paid = paid
                    if xml:
                        invoice.en_16931_xml_path.write_bytes(b"<invoice />")
                    outgoing = send_notification("payment_failed", [], invoice=invoice)
                    message = BytesParser(policy=policy.default).parsebytes(
                        outgoing.message().as_bytes()
                    )
                    if draft:
                        self.assertEqual(
                            message.get_content_type(), "multipart/alternative"
                        )
                        self.assertEqual(list(message.iter_attachments()), [])
                        continue
                    self.assertEqual(message.get_content_type(), "multipart/mixed")
                    alternative, *attachments = message.iter_parts()
                    self.assertEqual(
                        alternative.get_content_type(), "multipart/alternative"
                    )
                    plain, related = alternative.iter_parts()
                    self.assertEqual(plain.get_content_type(), "text/plain")
                    self.assertEqual(related.get_content_type(), "multipart/related")
                    self.assertEqual(
                        [part.get_content_type() for part in related.iter_parts()],
                        ["text/html", "image/png", "image/png"],
                    )
                    paths = [invoice.path]
                    if paid:
                        paths.append(invoice.receipt_path)
                    if xml:
                        paths.append(invoice.en_16931_xml_path)
                    self.assertEqual(len(attachments), len(paths))
                    for attachment, path in zip(attachments, paths, strict=True):
                        self.assertEqual(
                            attachment.get_content_type(),
                            "application/xml"
                            if path.suffix == ".xml"
                            else "application/pdf",
                        )
                        self.assertEqual(
                            attachment.get_content_disposition(), "attachment"
                        )
                        self.assertEqual(attachment.get_filename(), path.name)
                        self.assertEqual(
                            attachment.get_payload(decode=True), path.read_bytes()
                        )
        self.assertEqual(len(mail.outbox), 0)

    def test_unicode_without_recipients(self) -> None:
        subject = "Překlad změněn"
        body = f'<p>{subject}</p><img src="cid:email-logo.png@cid.weblate.org">'
        with patch(
            "weblate_web.payments.utils.render_to_string", side_effect=[subject, body]
        ):
            outgoing = send_notification("payment_failed", [])
        message = BytesParser(policy=policy.default).parsebytes(
            outgoing.message().as_bytes()
        )
        self.assertEqual(message["Subject"], subject)
        plain, related = message.iter_parts()
        html, *_images = related.iter_parts()
        self.assertIn(subject, plain.get_content())
        self.assertIn(subject, html.get_content())
        self.assertEqual(len(mail.outbox), 0)


@override_settings(STATIC_ROOT=Path(__file__).resolve().parents[1] / "static")
class InvoiceEmailPreferenceTest(TestCase):
    def test_conference_guest_can_choose_xml_only(self) -> None:
        customer = Customer.objects.create(
            name="Conference donor",
            email="guest@example.com",
            origin=FOSDEM_ORIGIN,
            user_id=-1,
        )
        form = CustomerForm(
            data={
                "name": customer.name,
                "country": "CZ",
                "email": customer.email,
                "invoice_email_format": InvoiceEmailFormat.XML,
            },
            instance=customer,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIn(
            "contact customer care", form.fields["invoice_email_format"].help_text
        )
        form.save()
        invoice = Invoice.objects.create(
            customer=customer, kind=InvoiceKind.INVOICE, category=ServiceCategory.DONATE
        )
        payment = Payment.objects.create(
            customer=customer, paid_invoice=invoice, amount=1
        )
        with (
            TemporaryDirectory() as directory,
            override_settings(INVOICES_PATH=Path(directory)),
        ):
            path = invoice.en_16931_xml_path
            path.write_bytes(b"<invoice />")
            customer.send_notification(
                "payment_completed", invoice=invoice, payment=payment
            )
        self.assertEqual(
            mail.outbox[-1].attachments,
            [(path.name, b"<invoice />", "application/xml")],
        )

    def test_automatic_invoice_email_respects_customer_format(self) -> None:
        customer = Customer.objects.create(user_id=-1, email="billing@example.com")
        invoice = Invoice.objects.create(
            customer=customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
        )
        payment = Payment.objects.create(
            customer=customer, paid_invoice=invoice, amount=1
        )
        self.assertEqual(customer.invoice_email_format, InvoiceEmailFormat.BOTH)
        with (
            TemporaryDirectory() as directory,
            override_settings(INVOICES_PATH=Path(directory)),
        ):
            pdf = (invoice.filename, b"%PDF-invoice", "application/pdf")
            receipt = (invoice.receipt_filename, b"%PDF-receipt", "application/pdf")
            xml = (invoice.en_16931_xml_path.name, b"<invoice />", "application/xml")
            invoice.path.write_bytes(pdf[1])
            invoice.receipt_path.write_bytes(receipt[1])
            invoice.en_16931_xml_path.write_bytes(xml[1])

            for invoice_format, attachments in (
                (InvoiceEmailFormat.BOTH, [pdf, receipt, xml]),
                (InvoiceEmailFormat.PDF, [pdf, receipt]),
                (InvoiceEmailFormat.XML, [xml]),
            ):
                with self.subTest(invoice_format=invoice_format):
                    customer.invoice_email_format = invoice_format
                    customer.save(update_fields=["invoice_email_format"])
                    customer.refresh_from_db()
                    customer.send_notification(
                        "payment_completed", invoice=invoice, payment=payment
                    )
                    outgoing = mail.outbox[-1]
                    self.assertEqual(outgoing.attachments, attachments)

            invoice.en_16931_xml_path.unlink()
            with self.assertLogs("weblate_web.payments.utils", level="ERROR") as logs:
                customer.send_notification(
                    "payment_completed", invoice=invoice, payment=payment
                )
            outgoing = mail.outbox[-1]
            self.assertEqual(outgoing.attachments, [])
            self.assertIn("The invoice XML could not be attached", outgoing.body)
            self.assertNotIn(
                "You will find an invoice for this payment attached", outgoing.body
            )
            self.assertIn(invoice.number, logs.output[0])

    def test_automatic_invoice_email_sends_readable_attachments(self) -> None:
        customer = Customer.objects.create(user_id=-1, email="billing@example.com")
        invoice = Invoice.objects.create(
            customer=customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
        )
        payment = Payment.objects.create(
            customer=customer, paid_invoice=invoice, amount=1
        )
        with (
            TemporaryDirectory() as directory,
            override_settings(INVOICES_PATH=Path(directory)),
        ):
            pdf, receipt, xml = (
                invoice.path,
                invoice.receipt_path,
                invoice.en_16931_xml_path,
            )
            for unreadable, invoice_format, expected_files in (
                (xml, InvoiceEmailFormat.BOTH, [pdf, receipt]),
                (pdf, InvoiceEmailFormat.BOTH, [receipt, xml]),
                (receipt, InvoiceEmailFormat.BOTH, [pdf, xml]),
                (pdf, InvoiceEmailFormat.PDF, [receipt]),
                (xml, InvoiceEmailFormat.XML, []),
            ):
                with self.subTest(
                    unreadable=unreadable.name, invoice_format=invoice_format
                ):
                    for path in (pdf, receipt, xml):
                        if path == unreadable:
                            path.mkdir()
                        else:
                            path.write_bytes(b"<invoice />" if path == xml else b"%PDF")
                    customer.invoice_email_format = invoice_format
                    with self.assertLogs(
                        "weblate_web.payments.utils", level="ERROR"
                    ) as logs:
                        customer.send_notification(
                            "payment_completed", invoice=invoice, payment=payment
                        )
                    outgoing = mail.outbox[-1]
                    self.assertEqual(
                        [attachment.filename for attachment in outgoing.attachments],
                        [path.name for path in expected_files],
                    )
                    self.assertIn(unreadable.name, logs.output[0])
                    self.assertIn("IsADirectoryError", logs.output[0])
                    if invoice_format == InvoiceEmailFormat.PDF:
                        self.assertIn(
                            "The invoice could not be attached", outgoing.body
                        )
                        self.assertNotIn("You will find an invoice", outgoing.body)
                    if invoice_format == InvoiceEmailFormat.XML:
                        self.assertIn(
                            "The invoice XML could not be attached", outgoing.body
                        )
                    for path in (pdf, receipt, xml):
                        if path == unreadable:
                            path.rmdir()
                        else:
                            path.unlink()


class ModelTest(SimpleTestCase):
    @override_settings(
        FIO_TOKEN="test-token",  # ruff:ignore[hardcoded-password-argument]
    )
    @patch("weblate_web.payments.backends.sentry_sdk.capture_exception")
    @patch("weblate_web.payments.backends.fiobank.FioBank.last_transactions")
    def test_invoice_bank_throttling(
        self, last_transactions, capture_exception
    ) -> None:
        last_transactions.side_effect = fiobank.ThrottlingError("API throttled")

        FioBank.fetch_payments()

        capture_exception.assert_called_once_with()

    def test_vat(self) -> None:
        customer = Customer()
        self.assertTrue(customer.needs_vat)
        self.assertEqual(customer.vat_rate, 21)
        customer = Customer(**CUSTOMER)
        # Czech customer needs VAT
        self.assertTrue(customer.needs_vat)
        self.assertEqual(customer.vat_rate, 21)
        # EU enduser needs VAT
        customer.vat = ""
        self.assertTrue(customer.needs_vat)
        self.assertEqual(customer.vat_rate, 21)
        # EU company does not need VAT
        customer.country = "IE"
        customer.vat = "IE6388047V"
        self.assertFalse(customer.has_valid_vat)
        self.assertTrue(customer.needs_vat)
        self.assertEqual(customer.vat_rate, 21)
        customer.vat_validation_state = Customer.VatValidationState.INVALID
        self.assertFalse(customer.has_valid_vat)
        self.assertTrue(customer.needs_vat)
        self.assertEqual(customer.vat_rate, 21)
        customer.vat_validation_state = Customer.VatValidationState.VALID
        self.assertTrue(customer.has_valid_vat)
        self.assertFalse(customer.needs_vat)
        self.assertEqual(customer.vat_rate, 0)
        # Non EU customer does not need VAT
        customer.vat = ""
        customer.country = "US"
        self.assertFalse(customer.needs_vat)
        self.assertEqual(customer.vat_rate, 0)

    def test_empty(self) -> None:
        customer = Customer(country="CZ")
        self.assertTrue(customer.is_empty)
        customer = Customer(**CUSTOMER)
        self.assertFalse(customer.is_empty)
        customer.vat = None
        self.assertFalse(customer.is_empty)
        customer.postcode = ""
        self.assertTrue(customer.is_empty)

    def test_clean(self) -> None:
        customer = Customer(**CUSTOMER)
        customer.clean()
        customer.country = "IE"
        with self.assertRaises(ValidationError):
            customer.clean()

    def test_clean_vat_country_code_aliases(self) -> None:
        for vat_country_code, country_code in (
            ("CHE", "CH"),
            ("EL", "GR"),
            ("XI", "GB"),
        ):
            with self.subTest(vat_country_code=vat_country_code):
                customer = Customer(
                    **{
                        **CUSTOMER,
                        "country": country_code,
                        "vat": VATIN(vat_country_code, "123456789"),
                    }
                )
                customer.clean()

    def test_vat_calculation(self) -> None:
        customer = Customer(**CUSTOMER)
        payment = Payment(customer=customer, amount=100)
        self.assertEqual(payment.vat_amount, Decimal(121))
        payment = Payment(customer=customer, amount=100, amount_fixed=True)
        self.assertEqual(payment.vat_amount, Decimal(100))
        self.assertAlmostEqual(payment.amount_without_vat, Decimal("82.64"), places=2)

        customer.country = "IE"
        customer.vat = "IE6388047V"
        customer.vat_validation_state = Customer.VatValidationState.VALID
        payment = Payment(customer=customer, amount=100)
        self.assertEqual(payment.vat_amount, Decimal(100))
        payment = Payment(customer=customer, amount=100, amount_fixed=True)
        self.assertEqual(payment.vat_amount, Decimal(100))
        self.assertEqual(payment.amount_without_vat, Decimal(100))

    def test_vat_calculation_rounding(self) -> None:
        customer = Customer(**CUSTOMER)
        payment = Payment(customer=customer, amount=15)
        self.assertEqual(payment.vat_amount, Decimal("18.15"))
        self.assertEqual(payment.vat_amount_minor, 1815)
        payment.amount = Decimal("0.50")
        self.assertEqual(payment.vat_amount, Decimal("0.61"))
        self.assertEqual(payment.vat_amount_minor, 61)

    def test_short_filename(self) -> None:
        customer = Customer()
        customer.name = "Weblate s.r.o."
        self.assertEqual(customer.short_filename, "Weblate_sro")
        customer.name = "Weblate / s.r.o."
        self.assertEqual(customer.short_filename, "Weblate_sro")
        customer.name = " Weblate / s.r.o.\\"
        self.assertEqual(customer.short_filename, "Weblate_sro")
        customer.name = " Weblate - s.r.o.\\"
        self.assertEqual(customer.short_filename, "Weblate")
        customer.name = "Zkouška"
        self.assertEqual(customer.short_filename, "Zkouska")
        customer.name = "Ελληνικά"
        self.assertEqual(customer.short_filename, "Ellenika")
        customer.name = "Русский"
        self.assertEqual(customer.short_filename, "Russkii")
        customer.name = "正體中文"
        self.assertEqual(customer.short_filename, "Zheng_Ti_Zhong_Wen")


class ModelObjectsTestCase(TestCase):
    def test_non_eu_vat_save_and_country_change(self) -> None:
        vat = "CHE-102.321.467 MWST"
        with patch("weblate_web.payments.models.validate_vatin") as validate:
            customer = Customer.objects.create(
                **{**CUSTOMER, "country": "CH", "vat": vat}
            )
            customer.refresh_from_db()
            self.assertEqual(customer.vat, vat)
            self.assertEqual(
                customer.vat_validation_state, Customer.VatValidationState.UNKNOWN
            )
            customer.prepayment_validation(force=True, automated=True)
        validate.assert_not_called()

        with patch("weblate_web.payments.models.validate_vatin") as validate:
            customer.country = "DE"
            customer.vat = "DE136695976"
            customer.save(update_fields={"country", "vat"})
        validate.assert_called_once()
        self.assertTrue(customer.has_valid_vat)

        with patch("weblate_web.payments.models.validate_vatin") as validate:
            customer.country = "CH"
            customer.save(update_fields={"country"})
        validate.assert_not_called()
        customer.refresh_from_db()
        self.assertEqual(
            customer.vat_validation_state, Customer.VatValidationState.UNKNOWN
        )
        self.assertIsNone(customer.vat_validated)
        self.assertEqual(customer.vat_validation_error, {})
        self.assertFalse(customer.needs_vat)

    def create_customer_for_vat_validation(self) -> Customer:
        customer = Customer.objects.create(
            user_id=-1,
            name=cast("str", CUSTOMER["name"]),
            address=cast("str", CUSTOMER["address"]),
            city=cast("str", CUSTOMER["city"]),
            postcode=cast("str", CUSTOMER["postcode"]),
            country=cast("str", CUSTOMER["country"]),
            vat="",
        )
        customer.vat = cast("str", CUSTOMER["vat"])
        customer.vat_validation_state = Customer.VatValidationState.VALID
        return customer

    def create_foreign_eu_customer_for_vat_validation(
        self,
        *,
        state: Customer.VatValidationState = Customer.VatValidationState.VALID,
        age: timedelta = timedelta(days=VAT_ISSUANCE_GRACE_DAYS),
    ) -> Customer:
        customer = self.create_customer_for_vat_validation()
        Customer.objects.filter(pk=customer.pk).update(
            country="DE",
            vat="DE136695976",
            vat_validated=timezone.now() - age,
            vat_validation_state=state,
            vat_validation_error={},
        )
        customer.refresh_from_db()
        return customer

    def test_vat_issuance_accepts_recent_validation(self) -> None:
        customer = self.create_foreign_eu_customer_for_vat_validation(
            age=timedelta(days=1)
        )

        with patch("weblate_web.payments.models.validate_vatin") as validate:
            warning = customer.validate_vat_for_issuance()

        self.assertIsNone(warning)
        validate.assert_not_called()

    def test_vat_issuance_forces_stale_validation(self) -> None:
        customer = self.create_foreign_eu_customer_for_vat_validation(
            age=timedelta(days=8)
        )

        with patch("weblate_web.payments.models.validate_vatin") as validate:
            warning = customer.validate_vat_for_issuance()

        self.assertIsNone(warning)
        self.assertEqual(validate.call_args.kwargs, {"force": True})
        customer.refresh_from_db()
        self.assertTrue(customer.vat_recently_validated)

    def test_vat_issuance_allows_recent_valid_state_during_outage(self) -> None:
        customer = self.create_foreign_eu_customer_for_vat_validation(
            age=timedelta(days=VAT_ISSUANCE_GRACE_DAYS - 1)
        )
        error = ValidationError("Temporary VIES failure", code="MS_UNAVAILABLE")

        with patch(
            "weblate_web.payments.models.validate_vatin", side_effect=error
        ) as validate:
            warning = customer.validate_vat_for_issuance()

        self.assertIs(warning, error)
        self.assertEqual(validate.call_args.kwargs, {"force": True})
        customer.refresh_from_db()
        self.assertEqual(
            customer.vat_validation_state, customer.VatValidationState.VALID
        )

    def test_vat_issuance_blocks_old_valid_state_during_outage(self) -> None:
        customer = self.create_foreign_eu_customer_for_vat_validation(
            age=timedelta(days=VAT_ISSUANCE_GRACE_DAYS + 1)
        )
        error = ValidationError("Temporary VIES failure", code="MS_UNAVAILABLE")

        with (
            patch("weblate_web.payments.models.validate_vatin", side_effect=error),
            self.assertRaises(ValidationError),
        ):
            customer.validate_vat_for_issuance()

    def test_vat_issuance_blocks_unknown_state_during_outage(self) -> None:
        customer = self.create_foreign_eu_customer_for_vat_validation(
            state=Customer.VatValidationState.UNKNOWN,
            age=timedelta(days=1),
        )
        error = ValidationError("Temporary VIES failure", code="MS_UNAVAILABLE")

        with (
            patch("weblate_web.payments.models.validate_vatin", side_effect=error),
            self.assertRaises(ValidationError),
        ):
            customer.validate_vat_for_issuance()

    def test_vat_issuance_blocks_definitively_invalid_vat(self) -> None:
        customer = self.create_foreign_eu_customer_for_vat_validation(
            age=timedelta(days=8)
        )
        error = ValidationError("Invalid VAT", code="Invalid VAT")

        with (
            patch("weblate_web.payments.models.validate_vatin", side_effect=error),
            self.assertRaises(ValidationError),
        ):
            customer.validate_vat_for_issuance()

        customer.refresh_from_db()
        self.assertEqual(
            customer.vat_validation_state, Customer.VatValidationState.INVALID
        )

    def test_merge(self) -> None:
        customer = Customer.objects.create(**CUSTOMER)
        self.assertEqual(0, customer.owners.count())
        Payment.objects.create(customer=customer, amount=100)
        customer2 = Customer.objects.create(**CUSTOMER)
        Payment.objects.create(customer=customer2, amount=100)
        customer.merge(customer2)
        self.assertEqual(2, customer.payment_set.count())
        customer2 = Customer.objects.create(**CUSTOMER)
        customer2.owners.add(User.objects.create())
        customer.merge(customer2)
        self.assertEqual(1, customer.owners.count())

    def test_fixed_payment_is_adjusted_to_compliant_gross(self) -> None:
        customer = Customer.objects.create(**CUSTOMER)
        payment = Payment.objects.create(
            customer=customer,
            amount=4,
            amount_fixed=True,
            description="Donation",
        )

        self.assertEqual(payment.requested_amount, Decimal("4.00"))
        self.assertEqual(payment.amount, Decimal("3.99"))
        self.assertEqual(payment.amount_without_vat, Decimal("3.30"))
        self.assertEqual(payment.vat_amount, Decimal("3.99"))
        self.assertTrue(payment.amount_was_adjusted)

        compatible = Payment.objects.create(
            customer=customer,
            amount=121,
            amount_fixed=True,
            description="Compatible donation",
        )
        self.assertEqual(compatible.amount, Decimal("121.00"))
        self.assertFalse(compatible.amount_was_adjusted)

        refund = Payment.objects.create(
            customer=customer,
            amount=-121,
            amount_fixed=True,
            description="Refund",
        )
        self.assertEqual(refund.amount, Decimal("-121.00"))
        self.assertEqual(refund.amount_without_vat, Decimal("-100.00"))

    def test_fixed_payment_recalculation_uses_requested_amount(self) -> None:
        customer = Customer.objects.create(**CUSTOMER)
        payment = Payment.objects.create(
            customer=customer,
            amount=4,
            amount_fixed=True,
            description="Recurring donation",
            backend="pay",
            recurring="y",
        )
        self.assertEqual(payment.amount, Decimal("3.99"))

        customer.country = "US"
        customer.vat = ""
        customer.save(update_fields=["country", "vat"])
        payment.normalize_fixed_amount()
        payment.save(update_fields=["amount", "requested_amount"])
        self.assertEqual(payment.amount, Decimal("4.00"))

        customer.country = "CZ"
        customer.save(update_fields=["country"])
        repeated = payment.repeat_payment(skip_previous=True)
        self.assertIsInstance(repeated, Payment)
        if not isinstance(repeated, Payment):
            self.fail("Recurring payment was not created")
        self.assertEqual(repeated.requested_amount, Decimal("4.00"))
        self.assertEqual(repeated.amount, Decimal("3.99"))

    def test_btc_amount_keeps_satoshi_representation(self) -> None:
        customer = Customer.objects.create(**CUSTOMER)
        payment = Payment.objects.create(
            customer=customer,
            amount=100_000_000,
            amount_fixed=True,
            currency=Payment.CURRENCY_BTC,
            description="Historical Bitcoin payment",
        )

        self.assertEqual(payment.amount, Decimal(100000000))
        self.assertEqual(payment.get_amount_display(), Decimal(1))

    def test_automated_vies_transient_fault_is_not_logged(self) -> None:
        for code in (
            VIES_MS_UNAVAILABLE,
            f"env:Server: {VIES_MS_UNAVAILABLE}",
            VIES_MS_MAX_CONCURRENT_REQ,
            f"env:Server: {VIES_MS_MAX_CONCURRENT_REQ}",
            VIES_TIMEOUT,
            f"soap:Server: {VIES_TIMEOUT}",
        ):
            with self.subTest(code=code):
                customer = self.create_customer_for_vat_validation()

                with (
                    patch(
                        "weblate_web.payments.models.validate_vatin",
                        side_effect=ValidationError(
                            "The VIES service is unavailable",
                            code=code,
                        ),
                    ),
                    self.assertRaises(ValidationError),
                ):
                    customer.prepayment_validation(automated=True)

                self.assertFalse(Interaction.objects.filter(customer=customer).exists())

    def test_automated_vies_validation_error_is_logged(self) -> None:
        customer = self.create_customer_for_vat_validation()
        code = "INVALID_INPUT"
        message = "The VIES service rejected the VAT ID"

        with (
            patch(
                "weblate_web.payments.models.validate_vatin",
                side_effect=ValidationError(message, code=code),
            ),
            self.assertRaises(ValidationError),
        ):
            customer.prepayment_validation(automated=True)

        interaction = Interaction.objects.get(customer=customer)
        self.assertEqual(interaction.origin, Interaction.Origin.VIES)
        self.assertEqual(interaction.summary, code)
        self.assertEqual(interaction.content, message)
        self.assertEqual(
            interaction.details,
            {
                "automated": True,
                "vat": customer.vat,
                "code": code,
                "message": message,
            },
        )

    def test_automated_recent_invalid_vat_skips_validation(self) -> None:
        customer = self.create_customer_for_vat_validation()
        customer.vat_validated = timezone.now()
        customer.vat_validation_state = Customer.VatValidationState.INVALID
        customer.vat_validation_error = {
            "vat": str(customer.vat),
            "code": "INVALID_INPUT",
            "message": "The VIES service rejected the VAT ID",
        }

        with patch("weblate_web.payments.models.validate_vatin") as validate:
            customer.prepayment_validation(automated=True)

        validate.assert_not_called()


class BackendBaseTestCase(TestCase):
    backend_name: str = ""

    def setUp(self) -> None:
        super().setUp()
        self.customer = Customer.objects.create(**CUSTOMER)
        self.payment = Payment.objects.create(
            customer=self.customer,
            amount=100,
            description="Test Item",
            backend=self.backend_name,
        )

    def check_payment(self, state: int) -> Payment:
        payment = Payment.objects.get(pk=self.payment.pk)
        self.assertEqual(payment.state, state)
        return payment


@override_settings(PAYMENT_DEBUG=True)
class BackendTest(BackendBaseTestCase):
    def create_invoice(self) -> Invoice:
        mock_vies()
        cnb_mock_rates()
        invoice = Invoice.objects.create(
            customer=self.customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            vat_rate=21,
        )
        invoice.invoiceitem_set.create(
            description="Test item",
            unit_price=100,
        )
        invoice.generate_files()
        return invoice

    def mock_fio_payment(  # ruff:ignore[too-many-parameters]
        self,
        invoice: Invoice,
        payment_message: str = "",
        *,
        amount: Decimal | int | None = None,
        currency: str = "EUR",
        sender_account: str | None = None,
        transaction_id: int | None = 12210832097,
        replace: bool = False,
    ) -> None:
        received: dict[str, Any] = deepcopy(FIO_TRASACTIONS)
        received["accountStatement"]["info"]["currency"] = currency
        transaction = received["accountStatement"]["transactionList"]["transaction"]  # type: ignore[index]
        if not payment_message:
            payment_message = invoice.number
        transaction[0]["column16"]["value"] = payment_message
        transaction[1]["column16"]["value"] = payment_message
        transaction[1]["column1"]["value"] = float(
            invoice.total_amount if amount is None else amount
        )
        if sender_account is not None:
            transaction[1]["column2"] = {
                "name": "Protiúčet",
                "value": sender_account,
                "id": 2,
            }
            transaction[1]["column3"] = {
                "name": "Kód banky",
                "value": "0100",
                "id": 3,
            }
        if transaction_id is None:
            transaction[1]["column22"] = None
        else:
            transaction[1]["column22"]["value"] = transaction_id
        if replace:
            responses.replace(responses.GET, FIO_API, body=json.dumps(received))
        else:
            responses.add(responses.GET, FIO_API, body=json.dumps(received))

    def test_pay(self) -> None:
        backend = get_backend("pay")(self.payment)
        self.assertIsNone(backend.initiate(None, "", ""))
        self.check_payment(Payment.PENDING)
        self.assertTrue(backend.complete(None))
        self.check_payment(Payment.ACCEPTED)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Your payment on weblate.org")
        self.assertIn("Thank you for your payment", mail.outbox[0].body)
        self.assertNotIn("You are the heart of Weblate", mail.outbox[0].body)

        outgoing = cast("EmailMultiAlternatives", mail.outbox[0])
        interaction = self.customer.interaction_set.get(origin=Interaction.Origin.EMAIL)
        self.assertEqual(interaction.content, outgoing.alternatives[0][0])
        self.assertIn("Thank you for your payment", interaction.content)
        with interaction.attachment.open("rb") as attachment:
            message = BytesParser(policy=policy.default).parsebytes(attachment.read())
        self.assertEqual(message.get_content_type(), "multipart/mixed")
        alternative, *attachments = message.iter_parts()
        self.assertEqual(alternative.get_content_type(), "multipart/alternative")
        self.assertEqual(
            [part.get_content_type() for part in attachments],
            ["application/pdf", "application/pdf", "application/xml"],
        )
        for part in attachments:
            self.assertEqual(part.get_content_disposition(), "attachment")
        invoice = Payment.objects.get(pk=self.payment.pk).paid_invoice
        assert invoice is not None
        self.assertEqual(
            attachments[-1].get_payload(decode=True),
            invoice.en_16931_xml_path.read_bytes(),
        )
        plain, related = alternative.iter_parts()
        self.assertEqual(plain.get_content_type(), "text/plain")
        self.assertEqual(related.get_content_type(), "multipart/related")
        html, *images = related.iter_parts()
        self.assertEqual(html.get_content(), interaction.content)
        self.assertEqual(len(images), 2)
        self.assertEqual(
            {part["Content-ID"] for part in images},
            {
                part["Content-ID"]
                for part in outgoing.message().walk()
                if part["Content-ID"]
            },
        )
        for image in images:
            self.assertIn(f"cid:{image['Content-ID'][1:-1]}", html.get_content())

    def test_donation_pay(self) -> None:
        self.payment.extra = {"category": "donate"}
        self.payment.save(update_fields=["extra"])
        backend = get_backend("pay")(self.payment)
        self.assertIsNone(backend.initiate(None, "", ""))
        self.check_payment(Payment.PENDING)
        self.assertTrue(backend.complete(None))
        self.check_payment(Payment.ACCEPTED)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Your payment on weblate.org")
        self.assertIn("You are the heart of Weblate", mail.outbox[0].body)
        self.assertNotIn("Thank you for your payment", mail.outbox[0].body)

    def test_fixed_donation_generates_compliant_invoice(self) -> None:
        payment = Payment.objects.create(
            customer=self.customer,
            amount=4,
            amount_fixed=True,
            description="Fixed donation",
            backend="pay",
            extra={"category": "donate"},
        )
        backend = get_backend("pay")(payment)

        self.assertEqual(payment.requested_amount, Decimal("4.00"))
        self.assertEqual(payment.amount, Decimal("3.99"))
        self.assertTrue(backend.success())

        payment.refresh_from_db()
        invoice = cast("Invoice", payment.paid_invoice)
        self.assertEqual(invoice.total_amount_no_vat, Decimal("3.30"))
        self.assertEqual(invoice.total_vat, Decimal("0.69"))
        self.assertEqual(invoice.total_amount, Decimal("3.99"))

    def test_linked_fixed_payment_is_not_renormalized(self) -> None:
        self.customer.country = "US"
        self.customer.vat = ""
        self.customer.save(update_fields=["country", "vat"])
        invoice = Invoice.objects.create(
            customer=self.customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
        )
        invoice.invoiceitem_set.create(description="Fixed invoice", unit_price=4)

        self.customer.country = "CZ"
        self.customer.save(update_fields=["country"])
        payment = invoice.create_payment(backend="pay")
        self.assertEqual(payment.amount, Decimal("4.00"))
        backend = get_backend("pay")(payment)
        self.assertIsNone(backend.initiate(None, "", ""))

        payment.refresh_from_db()
        self.assertEqual(payment.amount, Decimal("4.00"))

    def test_reject(self) -> None:
        backend = get_backend("reject")(self.payment)
        self.assertIsNone(backend.initiate(None, "", ""))
        self.check_payment(Payment.PENDING)
        self.assertFalse(backend.complete(None))
        self.check_payment(Payment.REJECTED)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Your payment on weblate.org failed")

    def test_pending(self) -> None:
        backend = get_backend("pending")(self.payment)
        self.assertIsNotNone(backend.initiate(None, "", ""))
        self.check_payment(Payment.PENDING)
        self.assertTrue(backend.complete(None))
        self.check_payment(Payment.ACCEPTED)

    def test_assertions(self) -> None:
        backend = get_backend("pending")(self.payment)
        backend.payment.state = Payment.PENDING
        with self.assertRaises(InvalidState):
            backend.initiate(None, "", "")
        backend.payment.state = Payment.ACCEPTED
        with self.assertRaises(InvalidState):
            backend.complete(None)

    @responses.activate
    def test_list(self) -> None:
        backends = list_backends()
        self.assertGreater(len(backends), 0)
        self.assertNotIn("manual", {backend.name for backend in backends})

    def test_rejected_bank_transfer_completion(self) -> None:
        invoice = Invoice.objects.create(
            customer=self.customer,
            kind=InvoiceKind.PROFORMA,
            category=ServiceCategory.HOSTING,
        )
        self.payment.draft_invoice = invoice
        self.payment.backend = "fio-bank"
        self.payment.state = Payment.REJECTED
        self.payment.save()

        response = self.client.get(reverse("payment-complete", args=[self.payment.pk]))

        self.assertEqual(response.status_code, 302)
        payment = self.check_payment(Payment.REJECTED)
        self.assertIsNone(payment.paid_invoice_id)
        invoice.refresh_from_db()
        self.assertFalse(invoice.is_paid)
        self.assertEqual(len(mail.outbox), 0)

    def test_manual_backend(self) -> None:
        backend_class = get_backend("manual")
        self.assertEqual(str(backend_class.verbose), "Manual payment")
        self.assertEqual(self.payment.get_payment_description(), "")

        self.payment.backend = "manual"
        self.payment.save(update_fields=["backend"])
        self.assertEqual(self.payment.get_payment_description(), "Manual payment")

        backend = backend_class(self.payment)
        with self.assertRaises(PaymentError):
            backend.initiate(None, "", "")

    @responses.activate
    @override_settings(
        FIO_TOKEN="test-token",  # ruff:ignore[hardcoded-password-argument]
    )
    def test_proforma(self) -> None:
        mock_vies()
        cnb_mock_rates()
        backend = get_backend("fio-bank")(self.payment)
        self.assertIsNotNone(backend.initiate(None, "", "/complete/"))
        self.check_payment(Payment.PENDING)
        self.assertFalse(backend.complete(None))
        self.check_payment(Payment.PENDING)
        responses.add(responses.GET, FIO_API, body=json.dumps(FIO_TRASACTIONS))
        FioBank.fetch_payments()
        self.check_payment(Payment.PENDING)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Your pending payment on weblate.org")
        mail.outbox = []

        received = deepcopy(FIO_TRASACTIONS)
        self.assertIsNotNone(backend.payment.draft_invoice)
        proforma_id = cast("Invoice", backend.payment.draft_invoice).number
        transaction = received["accountStatement"]["transactionList"]["transaction"]  # type: ignore[index]
        transaction[0]["column16"]["value"] = proforma_id
        transaction[1]["column16"]["value"] = proforma_id
        transaction[1]["column1"]["value"] = float(backend.payment.vat_amount)
        responses.replace(responses.GET, FIO_API, body=json.dumps(received))
        FioBank.fetch_payments()
        payment = self.check_payment(Payment.ACCEPTED)
        self.maxDiff = None
        self.assertEqual(
            payment.details["transaction"]["recipient_message"], proforma_id
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Your payment on weblate.org")
        mail.outbox = []

        FioBank.fetch_payments()
        self.assertEqual(len(mail.outbox), 0)

    @responses.activate
    @override_settings(
        FIO_TOKEN="test-token",  # ruff:ignore[hardcoded-password-argument]
    )
    def test_invoice_bank(self, format_string="{}") -> None:
        mock_vies()
        cnb_mock_rates()
        customer = Customer.objects.create(**CUSTOMER)
        invoice = Invoice.objects.create(
            customer=customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            vat_rate=21,
        )
        invoice.invoiceitem_set.create(
            description="Test item",
            unit_price=100,
        )
        invoice.generate_files()

        responses.add(responses.GET, FIO_API, body=json.dumps(FIO_TRASACTIONS))
        FioBank.fetch_payments()
        self.assertFalse(invoice.paid_payment_set.exists())
        self.assertEqual(len(mail.outbox), 0)

        received = deepcopy(FIO_TRASACTIONS)
        transaction = received["accountStatement"]["transactionList"]["transaction"]  # type: ignore[index]
        payment_message = format_string.format(invoice.number)
        transaction[0]["column16"]["value"] = payment_message
        transaction[1]["column16"]["value"] = payment_message
        transaction[1]["column1"]["value"] = float(invoice.total_amount)
        responses.replace(responses.GET, FIO_API, body=json.dumps(received))
        FioBank.fetch_payments()
        self.assertTrue(invoice.paid_payment_set.exists())
        self.assertTrue(invoice.path.exists())
        self.assertTrue(invoice.receipt_path.exists())
        payment = invoice.paid_payment_set.get()
        self.maxDiff = None
        self.assertEqual(
            payment.details["transaction"]["recipient_message"], payment_message
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Your payment on weblate.org")
        mail.outbox = []

        FioBank.fetch_payments()
        self.assertEqual(len(mail.outbox), 0)

    @responses.activate
    @override_settings(
        FIO_TOKEN="test-token",  # ruff:ignore[hardcoded-password-argument]
    )
    def test_invoice_vs(self) -> None:
        # Czech bank notation
        self.test_invoice_bank(format_string="VS{}/SS/KS")

    @responses.activate
    @override_settings(
        FIO_TOKEN="test-token",  # ruff:ignore[hardcoded-password-argument]
    )
    def test_invoice_bank_matches_cent_amount(self) -> None:
        mock_vies()
        cnb_mock_rates()
        invoice = Invoice.objects.create(
            customer=self.customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            vat_rate=21,
        )
        invoice.invoiceitem_set.create(
            description="Cent-bearing item", unit_price=Decimal("50.00")
        )
        invoice.generate_files()

        self.mock_fio_payment(invoice)
        FioBank.fetch_payments()

        payment = invoice.paid_payment_set.get()
        self.assertEqual(payment.amount, Decimal("60.50"))
        self.assertEqual(invoice.total_amount, Decimal("60.50"))

    @responses.activate
    @override_settings(
        FIO_TOKEN="test-token",  # ruff:ignore[hardcoded-password-argument]
    )
    def test_fully_credited_invoice_bank_transfer_needs_reconciliation(self) -> None:
        invoice = self.create_invoice()
        invoice.credited_amount = invoice.total_amount
        invoice.fully_credited = True
        invoice.save(update_fields=["credited_amount", "fully_credited"])
        self.mock_fio_payment(invoice)
        FioBank.fetch_payments()
        self.assertFalse(invoice.paid_payment_set.exists())
        self.assertFalse(invoice.draft_payment_set.exists())
        followup = invoice.customer.followups.get(
            type=CustomerFollowUp.Type.DUPLICATE_PAYMENT
        )
        self.assertEqual(
            Decimal(followup.details["excess_amount"]), invoice.total_amount
        )

    @responses.activate
    @override_settings(
        FIO_TOKEN="test-token",  # ruff:ignore[hardcoded-password-argument]
    )
    def test_invoice_in_text(self) -> None:
        # Czech bank notation
        self.test_invoice_bank(format_string="PROFORMA{}PAYMENT")

    @responses.activate
    @override_settings(
        FIO_TOKEN="test-token",  # ruff:ignore[hardcoded-password-argument]
    )
    def test_invoice_url(self) -> None:
        invoice = self.create_invoice()

        link = invoice.get_payment_url()
        assert link is not None

        response = self.client.get(link, follow=True)
        self.assertContains(response, "Continue to payment")
        self.assertFalse(invoice.draft_payment_set.exists())
        self.client.post(response.request["PATH_INFO"])
        placeholder = invoice.draft_payment_set.get()
        self.assertEqual(placeholder.backend, "")
        self.assertEqual(placeholder.state, Payment.NEW)

        self.mock_fio_payment(invoice)
        FioBank.fetch_payments()
        self.assertTrue(invoice.paid_payment_set.exists())
        payment = invoice.paid_payment_set.get()
        self.maxDiff = None
        self.assertEqual(
            payment.details["transaction"]["recipient_message"], invoice.number
        )
        placeholder.refresh_from_db()
        self.assertEqual(placeholder.backend, "")
        self.assertEqual(placeholder.state, Payment.NEW)
        response = self.client.get(placeholder.get_payment_url())
        self.assertRedirects(response, "/en/", fetch_redirect_response=False)
        response = self.client.post(
            placeholder.get_payment_url(), {"method": "thepay2-card"}
        )
        self.assertRedirects(response, "/en/", fetch_redirect_response=False)
        placeholder.refresh_from_db()
        self.assertEqual(placeholder.backend, "")
        self.assertEqual(placeholder.state, Payment.NEW)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Your payment on weblate.org")
        mail.outbox = []

        FioBank.fetch_payments()
        self.assertEqual(len(mail.outbox), 0)

    @responses.activate
    @override_settings(
        FIO_TOKEN="test-token",  # ruff:ignore[hardcoded-password-argument]
    )
    def test_invoice_bank_ignores_other_draft_backends(self) -> None:
        invoice = self.create_invoice()
        card_payment = invoice.create_payment(backend="thepay2-card")
        card_payment.state = Payment.PENDING
        card_payment.details["pay_url"] = "https://gate.thepay.cz/12345/pay"
        card_payment.save(update_fields=["state", "details"])

        self.mock_fio_payment(invoice)
        FioBank.fetch_payments()

        payment = invoice.paid_payment_set.get()
        self.assertNotEqual(payment.pk, card_payment.pk)
        self.assertEqual(payment.backend, "fio-bank")
        self.assertEqual(payment.state, Payment.ACCEPTED)
        self.assertEqual(
            payment.details["transaction"]["recipient_message"], invoice.number
        )
        card_payment.refresh_from_db()
        self.assertEqual(card_payment.backend, "thepay2-card")
        self.assertEqual(card_payment.state, Payment.PENDING)
        self.assertNotIn("reject_reason", card_payment.details)
        self.assertIsNone(card_payment.paid_invoice)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Your payment on weblate.org")

    @responses.activate
    @override_settings(
        FIO_TOKEN="test-token",  # ruff:ignore[hardcoded-password-argument]
    )
    def test_invoice_bank_reuses_matching_draft_backend(self) -> None:
        invoice = self.create_invoice()
        card_payment = invoice.create_payment(backend="thepay2-card")
        old_fio_payment = invoice.create_payment(backend="fio-bank")
        old_fio_payment.state = Payment.PENDING
        old_fio_payment.save(update_fields=["state"])
        fio_payment = invoice.create_payment(backend="fio-bank")
        fio_payment.state = Payment.PENDING
        fio_payment.save(update_fields=["state"])

        self.mock_fio_payment(invoice)
        FioBank.fetch_payments()

        payment = invoice.paid_payment_set.get()
        self.assertEqual(payment.pk, fio_payment.pk)
        self.assertEqual(payment.backend, "fio-bank")
        card_payment.refresh_from_db()
        self.assertEqual(card_payment.backend, "thepay2-card")
        self.assertEqual(card_payment.state, Payment.NEW)
        self.assertNotIn("reject_reason", card_payment.details)
        self.assertIsNone(card_payment.paid_invoice)
        old_fio_payment.refresh_from_db()
        self.assertEqual(old_fio_payment.state, Payment.PENDING)
        self.assertNotIn("reject_reason", old_fio_payment.details)
        self.assertIsNone(old_fio_payment.paid_invoice)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Your payment on weblate.org")

    @responses.activate
    @override_settings(
        FIO_TOKEN="test-token",  # ruff:ignore[hardcoded-password-argument]
    )
    @override_settings(**THEPAY2_MOCK_SETTINGS)
    def test_late_card_completion_after_bank_payment_records_duplicate(self) -> None:
        invoice = self.create_invoice()
        card_payment = invoice.create_payment(backend="thepay2-card")
        card_payment.state = Payment.PENDING
        card_payment.save(update_fields=["state"])

        self.mock_fio_payment(invoice)
        FioBank.fetch_payments()
        card_payment.refresh_from_db()
        self.assertEqual(card_payment.state, Payment.PENDING)
        self.assertNotIn("reject_reason", card_payment.details)
        self.assertIsNone(card_payment.paid_invoice)
        mail.outbox = []

        thepay_mock_payment(card_payment.pk)
        backend = get_backend("thepay2-card")(card_payment)
        self.assertFalse(backend.complete(None))

        card_payment.refresh_from_db()
        self.assertEqual(card_payment.state, Payment.REJECTED)
        self.assertEqual(card_payment.details["reject_reason"], "Invoice already paid")
        self.assertIsNone(card_payment.paid_invoice)
        self.assertEqual(invoice.paid_payment_set.count(), 1)
        interaction = self.customer.interaction_set.get(
            origin=Interaction.Origin.MANUAL_NOTE
        )
        self.assertEqual(
            interaction.summary,
            f"Duplicate payment for paid invoice {invoice.number}",
        )
        self.assertEqual(
            interaction.details["duplicate_payment_backend"], "thepay2-card"
        )
        self.assertEqual(interaction.details["existing_payment_backend"], "fio-bank")
        followup = self.customer.followups.get()
        self.assertEqual(followup.type, CustomerFollowUp.Type.DUPLICATE_PAYMENT)
        self.assertEqual(
            followup.note,
            f"Duplicate payment for paid invoice {invoice.number}",
        )
        self.assertEqual(len(mail.outbox), 0)

    @responses.activate
    @override_settings(
        FIO_TOKEN="test-token",  # ruff:ignore[hardcoded-password-argument]
    )
    @override_settings(**THEPAY2_MOCK_SETTINGS)
    def test_late_card_failure_after_bank_payment_skips_failed_mail(self) -> None:
        invoice = self.create_invoice()
        card_payment = invoice.create_payment(backend="thepay2-card")
        card_payment.state = Payment.PENDING
        card_payment.save(update_fields=["state"])

        self.mock_fio_payment(invoice)
        FioBank.fetch_payments()
        card_payment.refresh_from_db()
        self.assertEqual(card_payment.state, Payment.PENDING)
        mail.outbox = []

        responses.get(
            f"https://demo.api.thepay.cz/v1/projects/42/payments/{card_payment.pk}?merchant_id=00000000-0000-0000-0000-000000000000",
            json={
                "uid": str(card_payment.pk),
                "project_id": 1,
                "order_id": "CZ12131415",
                "state": "error",
                "events": [
                    {
                        "occured_at": "2021-04-20T11:05:49.000000Z",
                        "type": "payment_cancelled",
                    }
                ],
            },
        )
        backend = get_backend("thepay2-card")(card_payment)
        self.assertFalse(backend.complete(None))

        card_payment.refresh_from_db()
        self.assertEqual(card_payment.state, Payment.REJECTED)
        self.assertEqual(card_payment.details["reject_reason"], "Payment cancelled")
        self.assertIsNone(card_payment.paid_invoice)
        self.assertEqual(invoice.paid_payment_set.count(), 1)
        self.assertFalse(
            self.customer.interaction_set.filter(
                origin=Interaction.Origin.MANUAL_NOTE
            ).exists()
        )
        self.assertEqual(len(mail.outbox), 0)

    @responses.activate
    @override_settings(
        FIO_TOKEN="test-token",  # ruff:ignore[hardcoded-password-argument]
    )
    @override_settings(**THEPAY2_MOCK_SETTINGS)
    def test_late_pending_card_after_bank_payment_hides_payment_link(self) -> None:
        invoice = self.create_invoice()
        card_payment = invoice.create_payment(backend="thepay2-card")
        card_payment.state = Payment.PENDING
        card_payment.details["pay_url"] = "https://gate.thepay.cz/12345/pay"
        card_payment.save(update_fields=["state", "details"])

        self.mock_fio_payment(invoice)
        FioBank.fetch_payments()
        card_payment.refresh_from_db()
        self.assertEqual(card_payment.state, Payment.PENDING)
        mail.outbox = []

        responses.get(
            f"https://demo.api.thepay.cz/v1/projects/42/payments/{card_payment.pk}?merchant_id=00000000-0000-0000-0000-000000000000",
            json={
                "uid": str(card_payment.pk),
                "project_id": 1,
                "order_id": "CZ12131415",
                "state": "waiting_for_payment",
            },
        )
        response = self.client.get(f"/en/payment/{card_payment.pk}/complete/")
        self.assertRedirects(response, "/en/", fetch_redirect_response=False)

        card_payment.refresh_from_db()
        self.assertEqual(card_payment.state, Payment.PENDING)
        self.assertEqual(
            card_payment.details["pay_url"], "https://gate.thepay.cz/12345/pay"
        )
        self.assertIsNone(card_payment.paid_invoice)
        self.assertEqual(invoice.paid_payment_set.count(), 1)
        self.assertEqual(len(mail.outbox), 0)

    @responses.activate
    @override_settings(FIO_TOKEN="test-token")  # ruff: ignore[hardcoded-password-argument]
    def test_invalid_hosted_renewal_bank_match_is_recorded_only_if_unapplied(
        self,
    ) -> None:
        invalid = self.create_invoice()
        invalid.extra = {"hosted_renewal": True, "billing": 42, "period": "y"}
        invalid.save(update_fields=["extra"])
        valid = self.create_invoice()
        self.mock_fio_payment(valid, payment_message=f"{invalid.number} {valid.number}")
        FioBank.fetch_payments()
        self.assertTrue(valid.paid_payment_set.exists())
        self.assertFalse(invalid.draft_payment_set.exists())
        self.assertFalse(
            self.customer.interaction_set.filter(
                summary__startswith="Unapplied bank transfer"
            ).exists()
        )

        self.mock_fio_payment(invalid, transaction_id=12210832098, replace=True)
        for _attempt in range(2):
            FioBank.fetch_payments()
        note = self.customer.interaction_set.get(
            summary__startswith="Unapplied bank transfer"
        )
        self.assertEqual(
            note.details["rejected_invoices"][0]["invoice_id"], str(invalid.pk)
        )
        self.assertFalse(invalid.draft_payment_set.exists())

    @responses.activate
    @override_settings(
        FIO_TOKEN="test-token",  # ruff:ignore[hardcoded-password-argument]
    )
    def test_invoice_bank_defers_duplicate_when_transfer_pays_other_invoice(
        self,
    ) -> None:
        paid_invoice = self.create_invoice()
        card_payment = paid_invoice.create_payment(backend="thepay2-card")
        get_backend("thepay2-card")(card_payment).success()
        unpaid_invoice = self.create_invoice()
        mail.outbox = []

        self.mock_fio_payment(
            unpaid_invoice,
            payment_message=f"{paid_invoice.number} {unpaid_invoice.number}",
        )
        FioBank.fetch_payments()

        self.assertEqual(paid_invoice.paid_payment_set.count(), 1)
        self.assertTrue(unpaid_invoice.paid_payment_set.exists())
        self.assertFalse(
            self.customer.interaction_set.filter(
                origin=Interaction.Origin.MANUAL_NOTE
            ).exists()
        )
        self.assertFalse(self.customer.followups.exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Your payment on weblate.org")

    @responses.activate
    @override_settings(
        FIO_TOKEN="test-token",  # ruff:ignore[hardcoded-password-argument]
    )
    def test_invoice_bank_records_duplicate_payment(self) -> None:
        invoice = self.create_invoice()
        previous_follow_up_at = timezone.now()
        existing_followup = CustomerFollowUp.objects.create(
            customer=self.customer,
            follow_up_at=previous_follow_up_at,
            note="Check renewal",
            type=CustomerFollowUp.Type.MANUAL,
        )
        card_payment = invoice.create_payment(backend="thepay2-card")
        get_backend("thepay2-card")(card_payment).success()
        card_payment.refresh_from_db()
        mail.outbox = []

        self.mock_fio_payment(invoice)
        FioBank.fetch_payments()

        self.assertEqual(invoice.paid_payment_set.count(), 1)
        interaction = self.customer.interaction_set.get(
            origin=Interaction.Origin.MANUAL_NOTE
        )
        self.assertEqual(interaction.origin, Interaction.Origin.MANUAL_NOTE)
        self.assertEqual(
            interaction.summary,
            f"Duplicate bank transfer for paid invoice {invoice.number}",
        )
        self.assertEqual(interaction.details["invoice"], invoice.number)
        self.assertEqual(
            interaction.details["existing_payment_id"], str(card_payment.pk)
        )
        self.assertEqual(
            interaction.details["existing_payment_backend"], "thepay2-card"
        )
        self.assertEqual(
            interaction.details["transaction"]["recipient_message"], invoice.number
        )
        self.assertNotIn("follow_up_at", interaction.details)
        self.assertNotIn("follow_up_note", interaction.details)
        self.assertNotIn("previous_follow_up_at", interaction.details)
        self.assertNotIn("previous_follow_up_note", interaction.details)
        followups = list(self.customer.followups.order_by("type"))
        self.assertEqual(len(followups), 2)
        self.assertEqual(followups[0], existing_followup)
        self.assertEqual(followups[1].type, CustomerFollowUp.Type.DUPLICATE_PAYMENT)
        self.assertLessEqual(followups[1].follow_up_at, timezone.now())
        self.assertEqual(
            followups[1].note,
            f"Duplicate bank transfer for paid invoice {invoice.number}",
        )
        self.assertEqual(len(mail.outbox), 0)

        FioBank.fetch_payments()
        self.assertEqual(
            self.customer.interaction_set.filter(
                origin=Interaction.Origin.MANUAL_NOTE
            ).count(),
            1,
        )
        self.assertEqual(invoice.paid_payment_set.count(), 1)

    @responses.activate
    @override_settings(
        FIO_TOKEN="test-token",  # ruff:ignore[hardcoded-password-argument]
    )
    def test_invoice_bank_skips_duplicate_with_wrong_amount(self) -> None:
        invoice = self.create_invoice()
        card_payment = invoice.create_payment(backend="thepay2-card")
        get_backend("thepay2-card")(card_payment).success()
        mail.outbox = []

        self.mock_fio_payment(invoice, amount=int(invoice.total_amount) - 1)
        FioBank.fetch_payments()

        self.assertEqual(invoice.paid_payment_set.count(), 1)
        self.assertFalse(
            self.customer.interaction_set.filter(
                origin=Interaction.Origin.MANUAL_NOTE
            ).exists()
        )
        self.assertFalse(self.customer.followups.exists())
        self.assertEqual(len(mail.outbox), 0)

    @responses.activate
    @override_settings(
        FIO_TOKEN="test-token",  # ruff:ignore[hardcoded-password-argument]
    )
    def test_invoice_bank_skips_duplicate_with_wrong_currency(self) -> None:
        invoice = self.create_invoice()
        card_payment = invoice.create_payment(backend="thepay2-card")
        get_backend("thepay2-card")(card_payment).success()
        mail.outbox = []

        self.mock_fio_payment(invoice, currency="USD")
        FioBank.fetch_payments()

        self.assertEqual(invoice.paid_payment_set.count(), 1)
        self.assertFalse(
            self.customer.interaction_set.filter(
                origin=Interaction.Origin.MANUAL_NOTE
            ).exists()
        )
        self.assertFalse(self.customer.followups.exists())
        self.assertEqual(len(mail.outbox), 0)

    @responses.activate
    @override_settings(
        FIO_TOKEN="test-token",  # ruff:ignore[hardcoded-password-argument]
    )
    def test_invoice_bank_records_fallback_duplicate_from_different_account(
        self,
    ) -> None:
        invoice = self.create_invoice()
        self.mock_fio_payment(invoice, sender_account="111111", transaction_id=None)
        FioBank.fetch_payments()
        payment = invoice.paid_payment_set.get()
        self.assertEqual(payment.backend, "fio-bank")
        self.assertEqual(payment.details["transaction_currency"], "EUR")
        mail.outbox = []

        self.mock_fio_payment(
            invoice,
            sender_account="222222",
            transaction_id=None,
            replace=True,
        )
        FioBank.fetch_payments()

        self.assertEqual(invoice.paid_payment_set.count(), 1)
        interaction = self.customer.interaction_set.get(
            origin=Interaction.Origin.MANUAL_NOTE
        )
        self.assertEqual(
            interaction.summary,
            f"Duplicate bank transfer for paid invoice {invoice.number}",
        )
        self.assertEqual(interaction.details["account_number"], "222222")
        self.assertEqual(interaction.details["currency"], "EUR")
        self.assertEqual(len(mail.outbox), 0)


@override_settings(
    **THEPAY2_MOCK_SETTINGS,
    LANGUAGE_CODE="en",
    STATIC_ROOT=Path(__file__).resolve().parents[1] / "static",
)
class ThePayFailureNotificationTest(BackendBaseTestCase):
    backend_name = "thepay2-card"

    def setUp(self) -> None:
        super().setUp()
        directory = self.enterContext(TemporaryDirectory())  # pylint: disable=consider-using-with
        self.attachment_directory = Path(directory)
        self.enterContext(
            patch.object(
                Interaction._meta.get_field("attachment"),  # pylint: disable=protected-access
                "storage",
                FileSystemStorage(location=directory),
            )
        )
        self.customer.origin = PAYMENTS_ORIGIN
        self.customer.save(update_fields=["origin"])
        self.payment.state = Payment.PENDING
        self.payment.save(update_fields=["state"])

    def mock_failure(self, reason: str = "error") -> None:
        responses.get(
            f"https://demo.api.thepay.cz/v1/projects/42/payments/{self.payment.pk}"
            "?merchant_id=00000000-0000-0000-0000-000000000000",
            json={"uid": str(self.payment.pk), "state": reason},
        )

    def assert_single_failure_notification(self) -> None:
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Your payment on weblate.org failed")
        interaction = self.customer.interaction_set.get()
        self.assertEqual(interaction.details["notification"], "payment_failed")
        self.assertTrue(
            interaction.attachment.storage.exists(interaction.attachment.name)
        )
        self.assertEqual(len(list(self.attachment_directory.rglob("*.eml"))), 1)

    @responses.activate
    def test_repeated_failed_completion(self) -> None:
        self.mock_failure()
        for _ in range(5):
            backend = self.payment.get_payment_backend()
            self.assertFalse(backend.complete(None))
        self.check_payment(Payment.REJECTED)
        self.assertEqual(len(responses.calls), 5)
        self.assert_single_failure_notification()

    @responses.activate
    def test_anonymous_completion_replays(self) -> None:
        self.mock_failure()
        for _ in range(5):
            response = self.client.get(
                reverse("payment-complete", kwargs={"pk": self.payment.pk})
            )
            self.assertRedirects(
                response,
                f"{reverse('donate-process')}?payment={self.payment.pk}",
                fetch_redirect_response=False,
            )
        self.check_payment(Payment.REJECTED)
        self.assert_single_failure_notification()

    @responses.activate
    def test_already_rejected_updates_details_without_notification(self) -> None:
        self.payment.state = Payment.REJECTED
        self.payment.save(update_fields=["state"])
        for reason in ("error", "cancelled"):
            self.mock_failure(reason)
            backend = self.payment.get_payment_backend()
            self.assertFalse(backend.complete(None))
            payment = self.check_payment(Payment.REJECTED)
            self.assertEqual(payment.details["response"]["state"], reason)
            self.assertEqual(payment.details["reject_reason"], reason)
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(self.customer.interaction_set.exists())

    @responses.activate
    def test_rejected_payment_later_succeeds(self) -> None:
        self.mock_failure()
        self.assertFalse(self.payment.get_payment_backend().complete(None))
        thepay_mock_payment(self.payment.pk)
        self.assertTrue(self.payment.get_payment_backend().complete(None))
        payment = self.check_payment(Payment.ACCEPTED)
        self.assertIsNotNone(payment.paid_invoice_id)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(
            self.customer.interaction_set.filter(
                details__notification="payment_completed"
            ).count(),
            1,
        )

    def test_silent_failure_remains_silent_on_retry(self) -> None:
        self.payment.get_payment_backend().failure(notify=False)
        self.check_payment(Payment.REJECTED)
        self.payment.get_payment_backend().failure()
        self.check_payment(Payment.REJECTED)
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(self.customer.interaction_set.exists())


@override_settings(**THEPAY2_MOCK_SETTINGS)
class ThePayRequestTest(SimpleTestCase):
    base_url = "https://demo.api.thepay.cz"

    def test_transport_errors(self) -> None:
        for error in (Timeout("timed out"), RequestsConnectionError("disconnected")):
            with self.subTest(error=error), responses.RequestsMock() as http:
                http.post(f"{self.base_url}/v1/projects/42/payments", body=error)
                with self.assertRaises(PaymentError) as context:
                    ThePay2Card.request("post", "payments")
                self.assertIs(context.exception.__cause__, error)
                self.assertIsNone(context.exception.status_code)
                self.assertIsNone(context.exception.provider_message)

    def test_http_errors_preserve_provider_details(self) -> None:
        cases = (
            (401, "Invalid signature", "get", "payments/test"),
            (403, "IP address is not allowed", "get", "payments/test"),
            (404, "Payment was not found", "get", "payments/test"),
            (409, "Duplicate payment UID", "post", "payments"),
            (429, "Too Many Requests", "get", "payments/test"),
            (503, "Service Unavailable", "post", "payments"),
        )
        for status, message, method, path in cases:
            with self.subTest(status=status), responses.RequestsMock() as http:
                until = "Sat, 01 Jun 2024 13:00:00 GMT" if status == 503 else None
                headers = {"Unavailable-Until": until} if until else {}
                if status == 429:
                    headers["Retry-After"] = "33"
                http.add(
                    method.upper(),
                    f"{self.base_url}/v1/projects/42/{path}",
                    status=status,
                    json={"message": message},
                    headers=headers,
                )
                with self.assertRaises(PaymentError) as context:
                    ThePay2Card.request(method, path)
                self.assertEqual(context.exception.status_code, status)
                self.assertEqual(context.exception.provider_message, message)
                self.assertEqual(context.exception.unavailable_until, until)
                self.assertEqual(
                    context.exception.retry_after, headers.get("Retry-After")
                )

    def test_invalid_json(self) -> None:
        for status in (200, 503):
            with self.subTest(status=status), responses.RequestsMock() as http:
                http.get(
                    f"{self.base_url}/v1/projects/42/payments/test",
                    status=status,
                    body="<html>Service error</html>",
                    headers={"Unavailable-Until": "Sat, 01 Jun 2024 13:00:00 GMT"},
                )
                with self.assertRaises(PaymentError) as context:
                    ThePay2Card.request("get", "payments/test")
                self.assertEqual(context.exception.status_code, status)
                self.assertEqual(
                    context.exception.unavailable_until, "Sat, 01 Jun 2024 13:00:00 GMT"
                )
                self.assertIsNone(context.exception.provider_message)
                self.assertIsInstance(context.exception.__cause__, JSONDecodeError)

    def test_http_error_with_malformed_message(self) -> None:
        payloads: tuple[list[Any] | dict[str, Any], ...] = (
            [],
            {},
            {"message": ["not a string"]},
            {"message": "  "},
        )
        for payload in payloads:
            with self.subTest(payload=payload), responses.RequestsMock() as http:
                http.get(
                    f"{self.base_url}/v1/projects/42/payments/test",
                    status=403,
                    json=payload,
                )
                with self.assertRaisesMessage(PaymentError, "HTTP 403") as context:
                    ThePay2Card.request("get", "payments/test")
                self.assertIsNone(context.exception.provider_message)

    def test_invalid_success_payload(self) -> None:
        cases: tuple[tuple[str, str, str, list[Any] | dict[str, Any], str], ...] = (
            ("post", "payments", "v1", [], "JSON object"),
            ("post", "payments", "v1", {}, "pay_url"),
            ("post", "payments", "v1", {"pay_url": 123}, "pay_url"),
            ("post", "payments", "v1", {"pay_url": "//example.com/pay"}, "pay_url"),
            ("get", "payments/test", "v1", {}, "state"),
            ("get", "payments/test", "v1", {"state": []}, "state"),
            ("get", "payments/test", "v1", {"state": "  "}, "state"),
            (
                "get",
                "payments/test",
                "v1",
                {"state": "error", "events": [42]},
                "events",
            ),
            (
                "get",
                "payments/test",
                "v1",
                {"state": "paid", "card": {}},
                "card.number",
            ),
            ("post", "payments/test/savedauthorization", "v2", {}, "state"),
            (
                "post",
                "payments/test/savedauthorization",
                "v2",
                {"state": "error", "parent": {"recurring_payments_available": "false"}},
                "parent.recurring_payments_available",
            ),
            (
                "post",
                "payments/test/savedauthorization",
                "v2",
                {"state": "error", "message": {}},
                "message",
            ),
        )
        for method, path, version, payload, diagnostic in cases:
            with (
                self.subTest(path=path, payload=payload),
                responses.RequestsMock() as http,
            ):
                http.add(
                    method.upper(),
                    f"{self.base_url}/{version}/projects/42/{path}",
                    json=payload,
                )
                with self.assertRaisesMessage(PaymentError, diagnostic) as context:
                    ThePay2Card.request(method, path, api_version=version)
                self.assertEqual(context.exception.status_code, 200)

    @responses.activate
    def test_payment_detail_accepts_nullable_fields(self) -> None:
        payload: dict[str, Any] = {
            "state": "paid",
            "card": None,
            "parent": None,
            "events": [],
        }
        responses.get(f"{self.base_url}/v1/projects/42/payments/test", json=payload)
        self.assertEqual(ThePay2Card.request("get", "payments/test"), payload)


@override_settings(**THEPAY2_MOCK_SETTINGS)
class ThePay2Test(BackendBaseTestCase):
    backend_name = "thepay2-card"

    @responses.activate
    def setUp(self) -> None:
        mock_vies()
        super().setUp()
        self.backend = self.payment.get_payment_backend()

    @override_settings(LANGUAGE_CODE="en")
    @responses.activate
    def test_checkout_can_retry_with_another_method(self) -> None:
        mock_vies()
        diagnostic = "Payment method `google_pay` is not available for this payment."
        responses.post(
            "https://demo.api.thepay.cz/v1/projects/42/payments",
            status=403,
            json={"message": diagnostic},
        )
        payment_url = reverse("payment", kwargs={"pk": self.payment.pk})
        with patch("weblate_web.views.sentry_sdk") as sentry:
            response = self.client.post(payment_url, {"method": "thepay2-gpay"})
        self.assertContains(
            response,
            "This payment method is unavailable. Please choose another payment method.",
        )
        self.assertNotContains(response, diagnostic)
        self.assertContains(response, 'id="pay-thepay2-card"')
        sentry.capture_exception.assert_called_once()
        error = sentry.capture_exception.call_args.args[0]
        self.assertIsInstance(error, PaymentMethodUnavailable)
        self.assertEqual(error.provider_message, diagnostic)
        self.assertEqual(error.status_code, 403)
        self.check_payment(Payment.NEW)

        thepay_mock_create_payment()
        response = self.client.post(payment_url, {"method": "thepay2-card"})
        self.assertRedirects(
            response, "https://gate.thepay.cz/12345/pay", fetch_redirect_response=False
        )
        self.assertEqual(self.check_payment(Payment.PENDING).backend, "thepay2-card")

    @override_settings(LANGUAGE_CODE="en")
    def test_checkout_keeps_unrelated_forbidden_errors_generic(self) -> None:
        self.customer.vat = ""
        self.customer.save(update_fields=["vat"])
        for diagnostic in (
            "Merchant IP address is not allowed",
            "Payment method `apple_pay` is not available for this payment.",
        ):
            with (
                self.subTest(diagnostic=diagnostic),
                responses.RequestsMock() as http,
                patch("weblate_web.views.sentry_sdk") as sentry,
            ):
                http.post(
                    "https://demo.api.thepay.cz/v1/projects/42/payments",
                    status=403,
                    json={"message": diagnostic},
                )
                response = self.client.post(
                    reverse("payment", args=[self.payment.pk]),
                    {"method": "thepay2-gpay"},
                )
                self.assertContains(response, "Could not start your payment.")
                self.assertNotContains(response, diagnostic)
                sentry.capture_exception.assert_called_once()
                error = sentry.capture_exception.call_args.args[0]
                self.assertIs(type(error), PaymentError)
                self.assertEqual(error.provider_message, diagnostic)
                self.assertEqual(error.status_code, 403)
                self.check_payment(Payment.NEW)

    @override_settings(LANGUAGE_CODE="en")
    @responses.activate
    def test_bitcoin_is_disabled_for_new_checkout(self) -> None:
        self.customer.vat = ""
        self.customer.save(update_fields=["vat"])
        for currency in (Payment.CURRENCY_EUR, Payment.CURRENCY_CZK):
            with self.subTest(currency=currency):
                self.payment.currency = currency
                self.payment.save(update_fields=["currency"])
                payment_url = reverse("payment", args=[self.payment.pk])
                response = self.client.get(payment_url)
                self.assertNotContains(response, 'id="pay-thepay2-bitcoin"')
                response = self.client.post(payment_url, {"method": "thepay2-bitcoin"})
                self.assertContains(response, "Please choose a payment method.")
                self.check_payment(Payment.NEW)
        self.assertFalse(
            any(
                settings.THEPAY_SERVER in (call.request.url or "")
                for call in responses.calls
            )
        )

    @override_settings(LANGUAGE_CODE="en")
    @responses.activate
    def test_pending_bitcoin_payment_can_complete(self) -> None:
        self.payment.backend = "thepay2-bitcoin"
        self.payment.state = Payment.PENDING
        self.payment.save(update_fields=["backend", "state"])
        thepay_mock_payment(self.payment.pk)
        response = self.client.get(reverse("payment-complete", args=[self.payment.pk]))
        self.assertEqual(response.status_code, 302)
        self.check_payment(Payment.ACCEPTED)

    @override_settings(LANGUAGE_CODE="en", PAYMENT_DEBUG=False)
    def test_checkout_labels_recurrence_only_when_requested(self) -> None:
        self.customer.vat = ""
        self.customer.save(update_fields=["vat"])
        payment_url = reverse("payment", args=[self.payment.pk])
        response = self.client.get(payment_url)
        self.assertNotContains(response, "payment-renewal-option")

        self.payment.recurring = "y"
        self.payment.save(update_fields=["recurring"])
        response = self.client.get(payment_url)
        for name, label, renewal in (
            ("thepay2-card", "Payment card", "Automatic renewal"),
            ("thepay2-gpay", "Google Pay", "One-time payment"),
            ("thepay2-apay", "Apple Pay", "One-time payment"),
            ("fio-bank", "IBAN bank transfer", "One-time payment"),
        ):
            with self.subTest(name=name):
                self.assertContains(
                    response,
                    f'<label class="pay-{name} biglabel payment-renewal-option" '
                    f'for="pay-{name}">{label} <small>{renewal}</small></label>',
                    html=True,
                )

    @override_settings(LANGUAGE_CODE="en")
    def test_checkout_shows_actionable_provider_errors(self) -> None:
        self.customer.vat = ""
        self.customer.save(update_fields=["vat"])
        payment_url = reverse("payment", kwargs={"pk": self.payment.pk})
        cases = (
            (409, "", "Contact us before trying again."),
            (429, "", "Please try again in a few minutes."),
            (
                503,
                "Tue, 01 Jun 2027 13:00:00 GMT",
                "Please try again after June 1, 2027, 1 p.m. UTC.",
            ),
            (503, "Sat, 01 Jun 2024 13:00:00 GMT", "Please try again later."),
            (503, "invalid maintenance time", "Please try again later."),
            (503, "", "Please try again later."),
        )
        with patch(
            "weblate_web.views.timezone.now",
            return_value=datetime(2026, 11, 25, tzinfo=UTC),
        ):
            for status, until, message in cases:
                with (
                    self.subTest(status=status, until=until),
                    responses.RequestsMock() as http,
                ):
                    http.post(
                        "https://demo.api.thepay.cz/v1/projects/42/payments",
                        status=status,
                        json={"message": "Internal provider details"},
                        headers={"Unavailable-Until": until} if until else {},
                    )
                    response = self.client.post(
                        payment_url, {"method": self.backend_name}
                    )
                    self.assertContains(response, message)
                    self.assertNotContains(response, "Internal provider details")
                    if until:
                        self.assertNotContains(response, until)
        self.check_payment(Payment.NEW)

    @responses.activate
    def test_cancelled_payment_late_success(self) -> None:
        invoice = Invoice.objects.create(
            customer=self.customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            fully_credited=True,
        )
        self.payment.draft_invoice = invoice
        self.payment.state = Payment.CANCELLED
        self.payment.save()
        thepay_mock_payment(self.payment.pk)
        backend = self.payment.get_payment_backend()
        with self.assertRaises(InvalidState):
            backend.initiate(None, "", "")
        for _ in range(2):
            self.assertFalse(backend.complete(None))
        payment = self.check_payment(Payment.CANCELLED)
        self.assertIsNone(payment.paid_invoice_id)
        self.assertEqual(self.customer.followups.count(), 1)
        self.assertEqual(len(mail.outbox), 0)
        self.assertIn("response", payment.details)

    @override_settings(LANGUAGE_CODE="en")
    def test_cancelled_payment_incomplete(self) -> None:
        self.payment.state = Payment.CANCELLED
        self.payment.save()
        backend = self.payment.get_payment_backend()
        for status in (False, None):
            with patch.object(backend, "collect", return_value=status):
                self.assertFalse(backend.complete(None))
            self.check_payment(Payment.CANCELLED)
        self.assertFalse(self.customer.followups.exists())
        response = self.client.get(self.payment.get_absolute_url())
        self.assertRedirects(response, reverse("home"))
        for backend_name in ("", "fio-bank", "manual"):
            self.payment.backend = backend_name
            self.payment.save()
            response = self.client.get(self.payment.get_complete_url())
            self.assertRedirects(response, reverse("home"))
            self.check_payment(Payment.CANCELLED)

    @responses.activate
    def test_pay(self) -> None:
        thepay_mock_create_payment()
        thepay_mock_payment(self.payment.pk)
        response = self.backend.initiate(None, "", "")
        self.assertIsNotNone(response)
        self.assertRedirects(
            response,
            "https://gate.thepay.cz/12345/pay",
            fetch_redirect_response=False,
        )
        self.check_payment(Payment.PENDING)
        self.assertTrue(self.backend.complete(None))
        self.check_payment(Payment.ACCEPTED)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Your payment on weblate.org")

    @responses.activate
    def test_cent_amount_is_sent_as_minor_units(self) -> None:
        self.payment.amount = Decimal("0.50")
        self.payment.save(update_fields=["amount"])
        backend = self.payment.get_payment_backend()
        thepay_mock_create_payment()

        backend.initiate(None, "", "")

        payload = json.loads(cast("bytes", responses.calls[0].request.body))
        self.assertEqual(payload["amount"], 61)

    @responses.activate
    def test_recurring_payment_saves_authorization(self) -> None:
        self.payment.recurring = "y"
        self.payment.save(update_fields=["recurring"])
        backend = self.payment.get_payment_backend()
        thepay_mock_create_payment()

        backend.initiate(None, "", "")

        payload = json.loads(cast("bytes", responses.calls[0].request.body))
        self.assertIs(payload["save_authorization"], True)

    @responses.activate
    def test_wallet_checkout_does_not_save_authorization(self) -> None:
        for name, method_code in (
            ("thepay2-gpay", "google_pay"),
            ("thepay2-apay", "apple_pay"),
        ):
            with self.subTest(name=name):
                payment = Payment.objects.create(
                    backend=name, customer=self.customer, amount=100, recurring="y"
                )
                backend = payment.get_payment_backend()
                thepay_mock_create_payment()
                thepay_mock_payment(payment.pk)
                backend.initiate(None, "", "")

                payload = json.loads(cast("bytes", responses.calls[-1].request.body))
                self.assertEqual(payload["payment_method_code"], method_code)
                self.assertIs(payload["save_authorization"], False)
                self.assertTrue(backend.complete(None))
                payment.refresh_from_db()
                self.assertEqual(payment.state, Payment.ACCEPTED)
                self.assertEqual(payment.recurring, "")

    @responses.activate
    def test_fixed_amount_is_renormalized_before_initiation(self) -> None:
        self.customer.country = "US"
        self.customer.vat = ""
        self.customer.save(update_fields=["country", "vat"])
        payment = Payment.objects.create(
            customer=self.customer,
            amount=4,
            amount_fixed=True,
            description="Fixed donation",
            backend="thepay2-card",
            extra={"category": "donate"},
        )
        self.assertEqual(payment.amount, Decimal("4.00"))

        self.customer.country = "CZ"
        self.customer.save(update_fields=["country"])
        backend = payment.get_payment_backend()
        thepay_mock_create_payment()
        cnb_mock_rates()

        backend.initiate(None, "", "")

        payload = json.loads(cast("bytes", responses.calls[0].request.body))
        self.assertEqual(payload["amount"], 399)
        self.assertEqual(backend.payment.amount, Decimal("3.99"))
        self.assertTrue(backend.success())
        invoice = cast("Invoice", backend.payment.paid_invoice)
        self.assertEqual(invoice.total_amount_no_vat, Decimal("3.30"))
        self.assertEqual(invoice.total_vat, Decimal("0.69"))
        self.assertEqual(invoice.total_amount, Decimal("3.99"))

    @responses.activate
    def test_unpaid(self) -> None:
        thepay_mock_create_payment()
        responses.get(
            f"https://demo.api.thepay.cz/v1/projects/42/payments/{self.payment.pk}?merchant_id=00000000-0000-0000-0000-000000000000",
            json={
                "uid": "efd7d8e6-2fa3-3c46-b475-51762331bf56",
                "project_id": 1,
                "order_id": "CZ12131415",
                "state": "waiting_for_payment",
            },
        )
        response = self.backend.initiate(None, "", "")
        self.assertIsNotNone(response)
        self.assertRedirects(
            response,
            "https://gate.thepay.cz/12345/pay",
            fetch_redirect_response=False,
        )
        self.check_payment(Payment.PENDING)
        self.assertFalse(self.backend.complete(None))
        self.check_payment(Payment.PENDING)
        self.assertEqual(len(mail.outbox), 0)

    @responses.activate
    def test_payment_cancelled(self) -> None:
        thepay_mock_create_payment()
        responses.get(
            f"https://demo.api.thepay.cz/v1/projects/42/payments/{self.payment.pk}?merchant_id=00000000-0000-0000-0000-000000000000",
            json={
                "uid": "efd7d8e6-2fa3-3c46-b475-51762331bf56",
                "project_id": 1,
                "order_id": "CZ12131415",
                "state": "error",
                "events": [
                    {
                        "occured_at": "2021-04-20T11:05:49.000000Z",
                        "type": "payment_cancelled",
                    }
                ],
            },
        )
        response = self.backend.initiate(None, "", "")
        self.assertIsNotNone(response)
        self.assertRedirects(
            response,
            "https://gate.thepay.cz/12345/pay",
            fetch_redirect_response=False,
        )
        self.check_payment(Payment.PENDING)
        self.assertFalse(self.backend.complete(None))
        payment = self.check_payment(Payment.REJECTED)
        self.assertEqual(payment.details["reject_reason"], "Payment cancelled")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Your payment on weblate.org failed")

    @responses.activate
    def test_payment_error(self) -> None:
        thepay_mock_create_payment()
        responses.get(
            f"https://demo.api.thepay.cz/v1/projects/42/payments/{self.payment.pk}?merchant_id=00000000-0000-0000-0000-000000000000",
            json={
                "uid": "efd7d8e6-2fa3-3c46-b475-51762331bf56",
                "project_id": 1,
                "order_id": "CZ12131415",
                "state": "error",
            },
        )
        response = self.backend.initiate(None, "", "")
        self.assertIsNotNone(response)
        self.assertRedirects(
            response,
            "https://gate.thepay.cz/12345/pay",
            fetch_redirect_response=False,
        )
        self.check_payment(Payment.PENDING)
        self.assertFalse(self.backend.complete(None))
        payment = self.check_payment(Payment.REJECTED)
        self.assertEqual(payment.details["reject_reason"], "error")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Your payment on weblate.org failed")

    @responses.activate
    def test_error(self) -> None:
        responses.post(
            "https://demo.api.thepay.cz/v1/projects/42/payments",
            status=400,
        )
        with self.assertRaises(PaymentError):
            self.backend.initiate(None, "", "")
        self.check_payment(Payment.NEW)

    @responses.activate
    def test_error_message(self) -> None:
        responses.post(
            "https://demo.api.thepay.cz/v1/projects/42/payments",
            json={
                "message": "Something wrong",
            },
            status=400,
        )
        with self.assertRaises(PaymentError):
            self.backend.initiate(None, "", "")
        self.check_payment(Payment.NEW)

    @responses.activate
    def test_error_no_message(self) -> None:
        responses.post(
            "https://demo.api.thepay.cz/v1/projects/42/payments",
            json={},
            status=400,
        )
        with self.assertRaises(PaymentError):
            self.backend.initiate(None, "", "")
        self.check_payment(Payment.NEW)

    @responses.activate
    def test_error_collect(self) -> None:
        thepay_mock_create_payment()
        responses.get(
            f"https://demo.api.thepay.cz/v1/projects/42/payments/{self.payment.pk}?merchant_id=00000000-0000-0000-0000-000000000000",
            status=401,
        )
        response = self.backend.initiate(None, "", "")
        self.assertIsNotNone(response)
        self.assertRedirects(
            response,
            "https://gate.thepay.cz/12345/pay",
            fetch_redirect_response=False,
        )
        self.check_payment(Payment.PENDING)
        with self.assertRaises(PaymentError):
            self.backend.complete(None)
        self.check_payment(Payment.PENDING)
        self.assertEqual(len(mail.outbox), 0)

    @responses.activate
    def test_pay_recurring(self) -> None:
        # Modify backend payment as it has a copy
        self.backend.payment.repeat = Payment.objects.create(
            customer=self.customer,
            amount=100,
            description="Test Item",
            backend=self.backend_name,
        )
        self.backend.payment.save()
        responses.post(
            f"https://demo.api.thepay.cz/v2/projects/42/payments/{self.backend.payment.repeat.pk}/savedauthorization?merchant_id=00000000-0000-0000-0000-000000000000",
            json={
                "state": "paid",
                "parent": {"recurring_payments_available": True},
            },
        )
        self.assertIsNone(self.backend.initiate(None, "", ""))
        self.check_payment(Payment.PENDING)
        self.assertTrue(self.backend.complete(None))
        self.check_payment(Payment.ACCEPTED)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Your payment on weblate.org")

    @responses.activate
    def test_pay_recurring_error(self) -> None:
        # Modify backend payment as it has a copy
        self.backend.payment.repeat = Payment.objects.create(
            customer=self.customer,
            amount=100,
            description="Test Item",
            recurring="y",
            backend=self.backend_name,
        )
        self.backend.payment.save()
        responses.post(
            f"https://demo.api.thepay.cz/v2/projects/42/payments/{self.backend.payment.repeat.pk}/savedauthorization?merchant_id=00000000-0000-0000-0000-000000000000",
            json={
                "state": "error",
                "message": "Failed card",
                "parent": {"recurring_payments_available": True},
            },
        )
        self.assertIsNone(self.backend.initiate(None, "", ""))
        self.check_payment(Payment.PENDING)
        self.assertFalse(self.backend.complete(None))
        payment = self.check_payment(Payment.REJECTED)
        self.assertEqual(payment.details["reject_reason"], "Failed card")
        self.assertFalse(payment.has_unavailable_recurring_authorization)
        assert payment.repeat is not None
        self.assertEqual(payment.repeat.recurring, "y")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Your payment on weblate.org failed")

    @responses.activate
    def test_pay_recurring_error_blank_message(self) -> None:
        # Modify backend payment as it has a copy
        self.backend.payment.repeat = Payment.objects.create(
            customer=self.customer,
            amount=100,
            description="Test Item",
            recurring="y",
            backend=self.backend_name,
        )
        self.backend.payment.save()
        responses.post(
            f"https://demo.api.thepay.cz/v2/projects/42/payments/{self.backend.payment.repeat.pk}/savedauthorization?merchant_id=00000000-0000-0000-0000-000000000000",
            json={
                "state": "error",
                "message": "",
                "parent": {"recurring_payments_available": False},
            },
        )
        self.assertIsNone(self.backend.initiate(None, "", ""))
        self.check_payment(Payment.PENDING)
        self.assertFalse(self.backend.complete(None))
        payment = self.check_payment(Payment.REJECTED)
        self.assertEqual(
            payment.details["reject_reason"], "Recurring payment is no longer available"
        )
        self.assertTrue(payment.has_unavailable_recurring_authorization)
        assert payment.repeat is not None
        self.assertEqual(payment.repeat.recurring, "")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Your payment on weblate.org failed")

    @responses.activate
    def test_pay_recurring_error_no_message(self) -> None:
        # Modify backend payment as it has a copy
        self.backend.payment.repeat = Payment.objects.create(
            customer=self.customer,
            amount=100,
            description="Test Item",
            recurring="y",
            backend=self.backend_name,
        )
        self.backend.payment.save()
        responses.post(
            f"https://demo.api.thepay.cz/v2/projects/42/payments/{self.backend.payment.repeat.pk}/savedauthorization?merchant_id=00000000-0000-0000-0000-000000000000",
            json={
                "state": "error",
            },
        )
        self.assertIsNone(self.backend.initiate(None, "", ""))
        self.check_payment(Payment.PENDING)
        self.assertFalse(self.backend.complete(None))
        payment = self.check_payment(Payment.REJECTED)
        self.assertEqual(payment.details["reject_reason"], "Recurring payment failed")
        self.assertFalse(payment.has_unavailable_recurring_authorization)
        assert payment.repeat is not None
        self.assertEqual(payment.repeat.recurring, "y")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Your payment on weblate.org failed")


@override_settings(**THEPAY2_MOCK_SETTINGS, LANGUAGE_CODE="en")
class ThePaySettlementTest(BackendBaseTestCase):
    backend_name = "thepay2-card"

    def setUp(self) -> None:
        super().setUp()
        self.invoice = Invoice.objects.create(
            customer=self.customer,
            kind=InvoiceKind.DRAFT,
            category=ServiceCategory.HOSTING,
            vat_rate=21,
        )
        self.invoice.invoiceitem_set.create(description="Hosting", unit_price=100)
        self.payment.draft_invoice = self.invoice
        self.payment.amount = self.invoice.total_amount
        self.payment.amount_fixed = True
        self.payment.state = Payment.PENDING
        self.payment.save()
        self.generate_files = self.enterContext(patch.object(Invoice, "generate_files"))
        self.generate_receipt = self.enterContext(
            patch.object(Invoice, "generate_receipt")
        )
        self.notify = self.enterContext(patch.object(ThePay2Card, "send_notification"))

    def complete_payment(self, **overrides: Any) -> bool:
        response = {
            "state": "paid",
            "amount": 12100,
            "paid_amount": 12100,
            "currency": "EUR",
            **overrides,
        }
        with patch.object(ThePay2Card, "request", return_value=response):
            return self.payment.get_payment_backend().complete(None)

    def mock_payment_detail(self, state: str, **fields: Any) -> None:
        responses.get(
            f"https://demo.api.thepay.cz/v1/projects/42/payments/{self.payment.pk}",
            json={"state": state, **fields},
        )

    def assert_held(self) -> Payment:
        payment = self.check_payment(Payment.PENDING)
        self.assertTrue(payment.is_under_settlement_review)
        self.assertFalse(payment.is_waiting_for_user)
        self.assertIsNone(payment.paid_invoice_id)
        self.assertEqual(Invoice.objects.count(), 1)
        self.generate_files.assert_not_called()
        self.generate_receipt.assert_not_called()
        self.notify.assert_not_called()
        self.assertEqual(self.customer.interaction_set.count(), 1)
        self.assertEqual(self.customer.followups.count(), 1)
        return payment

    def test_exact_payment(self) -> None:
        self.assertTrue(self.complete_payment())
        payment = self.check_payment(Payment.ACCEPTED)
        self.assertIsNotNone(payment.paid_invoice_id)
        self.assertFalse(payment.is_under_settlement_review)
        self.assertFalse(self.customer.followups.exists())
        self.generate_files.assert_called_once()
        self.generate_receipt.assert_called_once()
        self.notify.assert_called_once_with("payment_completed")

    def test_overpayment(self) -> None:
        self.assertTrue(self.complete_payment(paid_amount=13000))
        payment = self.check_payment(Payment.ACCEPTED)
        self.assertEqual(payment.details["response"]["paid_amount"], 13000)
        assert payment.paid_invoice is not None
        self.assertEqual(payment.paid_invoice.total_amount, Decimal(121))
        self.assertFalse(self.customer.followups.exists())

    def test_invalid_settlement(self) -> None:
        cases: list[tuple[dict[str, Any], str]] = [
            ({"paid_amount": 12099}, "underpayment"),
            ({"paid_amount": 0}, "underpayment"),
            ({"currency": "CZK"}, "currency_mismatch"),
            ({"currency": ""}, "currency_mismatch"),
            ({"currency": None}, "invalid_currency"),
            ({"currency": 123}, "invalid_currency"),
            ({"paid_amount": None}, "invalid_paid_amount"),
            ({"paid_amount": "12100"}, "invalid_paid_amount"),
            ({"paid_amount": 12100.0}, "invalid_paid_amount"),
            ({"paid_amount": True}, "invalid_paid_amount"),
            ({"paid_amount": -1}, "invalid_paid_amount"),
        ]
        for fields, reason in cases:
            with self.subTest(fields=fields):
                self.assertFalse(self.complete_payment(**fields))
                payment = self.assert_held()
                self.assertEqual(payment.details["settlement_review"]["reason"], reason)
                followup = self.customer.followups.get()
                self.assertEqual(followup.details["reason"], reason)

    def test_missing_settlement_fields(self) -> None:
        for field in ("currency", "paid_amount"):
            with self.subTest(field=field):
                response = {"state": "paid", "amount": 12100}
                response.update({"paid_amount": 12100, "currency": "EUR"})
                del response[field]
                with patch.object(ThePay2Card, "request", return_value=response):
                    self.assertFalse(self.payment.get_payment_backend().complete(None))
                self.assert_held()

    def test_invoice_is_authoritative_after_customer_change(self) -> None:
        self.customer.country = "US"
        self.customer.vat = ""
        self.customer.save()
        self.payment.amount = 100
        self.payment.save(update_fields=["amount"])
        self.assertFalse(self.complete_payment(paid_amount=10000))
        payment = self.assert_held()
        self.assertEqual(payment.details["settlement_review"]["expected_amount"], 12100)
        self.assertTrue(self.complete_payment())
        payment = self.check_payment(Payment.ACCEPTED)
        assert payment.paid_invoice is not None
        self.assertEqual(payment.paid_invoice.vat_rate, 21)
        self.assertEqual(payment.paid_invoice.total_amount, Decimal(121))

    def test_repeated_hold_and_recovery(self) -> None:
        unrelated = self.customer.followups.create(
            note="Unrelated", follow_up_at=timezone.now()
        )
        for _ in range(3):
            self.assertFalse(self.complete_payment(currency="CZK"))
        self.assertEqual(self.customer.followups.count(), 2)
        self.assertEqual(self.customer.interaction_set.count(), 1)
        self.assertTrue(self.complete_payment())
        payment = self.check_payment(Payment.ACCEPTED)
        self.assertFalse(payment.is_under_settlement_review)
        self.assertEqual(list(self.customer.followups.all()), [unrelated])
        self.assertEqual(self.customer.interaction_set.count(), 1)
        self.generate_receipt.assert_called_once()
        self.notify.assert_called_once_with("payment_completed")
        self.client.get(payment.get_complete_url())
        self.generate_receipt.assert_called_once()
        self.notify.assert_called_once()

    def test_failed_response_keeps_hold(self) -> None:
        self.assertFalse(self.complete_payment(currency="CZK"))
        self.assertFalse(self.complete_payment(state="error"))
        payment = self.assert_held()
        self.assertEqual(payment.details["response"]["state"], "error")

    @responses.activate
    def test_terminal_payment_details(self) -> None:
        cases = (
            ("expired", "The payment expired.", True),
            ("error", "error", True),
            ("cancelled", "cancelled", True),
            ("payment_cancelled", "payment_cancelled", True),
            ("preauth_cancelled", "The payment preauthorization was cancelled.", False),
            ("preauth_expired", "The payment preauthorization expired.", False),
        )
        for state, reason, notify in cases:
            with self.subTest(state=state):
                self.payment.save(update_fields=["state", "details"])
                self.notify.reset_mock()
                self.mock_payment_detail(state)
                for _ in range(2):
                    self.assertFalse(self.payment.get_payment_backend().complete(None))
                    payment = self.check_payment(Payment.REJECTED)
                    self.assertEqual(payment.details["response"]["state"], state)
                    self.assertEqual(payment.get_reject_reason(), reason)
                    self.assertIsNone(payment.paid_invoice_id)
                if notify:
                    self.notify.assert_called_once_with("payment_failed")
                else:
                    self.notify.assert_not_called()

    @responses.activate
    def test_pending_and_unrecognized_states_can_settle(self) -> None:
        with patch("sentry_sdk.capture_message") as report:
            for state in (
                "waiting_for_payment",
                "waiting_for_confirmation",
                "preauthorized",
                "new_provider_state",
                "new_provider_state",
            ):
                with self.subTest(state=state):
                    self.mock_payment_detail(state)
                    self.assertFalse(self.payment.get_payment_backend().complete(None))
                    payment = self.check_payment(Payment.PENDING)
                    self.assertEqual(payment.details["response"]["state"], state)
                    self.assertNotIn("reject_reason", payment.details)
                    self.assertIsNone(payment.paid_invoice_id)
            report.assert_called_once()
        self.notify.assert_not_called()
        self.mock_payment_detail("paid", paid_amount=12100, currency="EUR")
        self.assertTrue(self.payment.get_payment_backend().complete(None))
        self.check_payment(Payment.ACCEPTED)
        self.notify.assert_called_once_with("payment_completed")

    @responses.activate
    def test_refunds_open_one_review_each(self) -> None:
        for state in ("partially_refunded", "refunded"):
            with self.subTest(state=state):
                self.mock_payment_detail(state)
                for _ in range(2):
                    self.assertFalse(self.payment.get_payment_backend().complete(None))
                    payment = self.assert_held()
                    self.assertEqual(
                        payment.details["settlement_review"]["reason"], state
                    )
                    self.assertEqual(payment.details["response"]["state"], state)
                    self.assertNotIn("reject_reason", payment.details)
                self.customer.interaction_set.all().delete()
                self.customer.followups.all().delete()
                self.payment.save(update_fields=["details"])

    @responses.activate
    def test_non_paid_detail_preserves_existing_review(self) -> None:
        self.assertFalse(self.complete_payment(paid_amount=12099))
        for state in ("expired", "preauth_expired", "refunded", "new_provider_state"):
            with self.subTest(state=state):
                self.mock_payment_detail(state)
                self.assertFalse(self.payment.get_payment_backend().complete(None))
                payment = self.assert_held()
                self.assertEqual(
                    payment.details["settlement_review"]["reason"], "underpayment"
                )
                self.assertEqual(payment.details["response"]["state"], state)
        self.assertTrue(self.complete_payment())
        self.assertFalse(
            self.check_payment(Payment.ACCEPTED).is_under_settlement_review
        )

    def test_rejected_payment_can_be_held(self) -> None:
        self.payment.state = Payment.REJECTED
        self.payment.save(update_fields=["state"])
        self.assertFalse(self.complete_payment(paid_amount=10000))
        self.assert_held()

    def test_no_draft_keeps_legacy_behavior(self) -> None:
        self.payment.draft_invoice = None
        self.payment.save(update_fields=["draft_invoice"])
        self.assertTrue(self.complete_payment(paid_amount=0, currency="CZK"))
        self.check_payment(Payment.ACCEPTED)
        self.assertFalse(self.customer.followups.exists())

    def test_cancelled_payment_stays_cancelled(self) -> None:
        self.payment.state = Payment.CANCELLED
        self.payment.save(update_fields=["state"])
        self.assertFalse(self.complete_payment(paid_amount=10000))
        payment = self.check_payment(Payment.CANCELLED)
        self.assertTrue(payment.is_under_settlement_review)
        self.assertFalse(self.complete_payment())
        payment = self.check_payment(Payment.CANCELLED)
        self.assertFalse(payment.is_under_settlement_review)
        self.assertIsNone(payment.paid_invoice_id)
        self.generate_files.assert_not_called()
        self.generate_receipt.assert_not_called()
        self.notify.assert_not_called()

    def test_already_paid_invoice_keeps_duplicate_handling(self) -> None:
        other = self.invoice.create_payment(backend=self.backend_name)
        other.get_payment_backend().success()
        self.generate_receipt.reset_mock()
        self.notify.reset_mock()
        self.assertFalse(self.complete_payment())
        payment = self.check_payment(Payment.REJECTED)
        self.assertEqual(payment.details["reject_reason"], "Invoice already paid")
        self.assertIsNone(payment.paid_invoice_id)
        self.generate_receipt.assert_not_called()
        self.notify.assert_not_called()

    def test_inherited_methods_validate_settlement(self) -> None:
        for name in ("thepay2-gpay", "thepay2-apay", "thepay2-bitcoin"):
            with self.subTest(backend=name):
                self.payment.backend = name
                self.payment.save(update_fields=["backend"])
                self.assertFalse(self.complete_payment(paid_amount=10000))
                self.assert_held()

    def test_review_page(self) -> None:
        self.payment.amount = 100
        self.payment.details["pay_url"] = "https://gate.thepay.cz/12345/pay"
        self.payment.save(update_fields=["amount", "details"])
        with patch.object(
            ThePay2Card,
            "request",
            return_value={"state": "paid", "paid_amount": 10000, "currency": "EUR"},
        ):
            response = self.client.get(self.payment.get_complete_url())
        self.assertContains(
            response, "Your payment requires review. Please do not pay again."
        )
        self.assertContains(response, "€121")
        self.assertNotContains(response, "Waiting for payment to be completed.")
        self.assertNotContains(response, "https://gate.thepay.cz/12345/pay")
        self.assertNotContains(response, "Please follow the provided instructions")
        self.assert_held()

    def prepare_recurring(self) -> None:
        self.payment.repeat = Payment.objects.create(
            customer=self.customer, amount=100, recurring="y", backend=self.backend_name
        )
        self.payment.state = Payment.NEW
        self.payment.save()

    def test_recurring_uses_synchronous_result(self) -> None:
        self.prepare_recurring()
        with (
            patch.object(
                ThePay2Card, "request", return_value={"state": "paid"}
            ) as request,
            patch("weblate_web.models.process_payment") as process,
        ):
            self.payment.trigger_recurring()
        request.assert_called_once()
        self.assertEqual(request.call_args.args[0], "post")
        self.assertEqual(
            request.call_args.kwargs["json"]["value"],
            {"amount": "12100", "currency": "EUR"},
        )
        process.assert_called_once()
        self.check_payment(Payment.ACCEPTED)

    def test_recurring_rejection_uses_synchronous_result(self) -> None:
        self.prepare_recurring()
        with patch.object(
            ThePay2Card,
            "request",
            return_value={"state": "error", "message": "Failed card"},
        ) as request:
            self.payment.trigger_recurring()
        request.assert_called_once()
        self.assertEqual(request.call_args.args[0], "post")
        payment = self.check_payment(Payment.REJECTED)
        self.assertEqual(payment.details["reject_reason"], "Failed card")

    def test_recurring_charge_must_match_invoice(self) -> None:
        self.prepare_recurring()
        for amount, currency in (
            (Decimal(100), Payment.CURRENCY_EUR),
            (self.invoice.total_amount, Payment.CURRENCY_CZK),
        ):
            with self.subTest(amount=amount, currency=currency):
                Payment.objects.filter(pk=self.payment.pk).update(
                    amount=amount, currency=currency
                )
                with (
                    patch.object(ThePay2Card, "request") as request,
                    self.assertRaisesMessage(
                        PaymentError, "Recurring charge does not match the invoice"
                    ),
                ):
                    self.payment.trigger_recurring()
                request.assert_not_called()
                self.check_payment(Payment.NEW)

    def test_recurring_skips_completion_if_callback_already_accepted(self) -> None:
        self.prepare_recurring()
        initiate = ThePay2Card.initiate

        def initiate_and_accept(backend, *args):
            result = initiate(backend, *args)
            Payment.objects.filter(pk=self.payment.pk).update(state=Payment.ACCEPTED)
            return result

        with (
            patch.object(
                ThePay2Card,
                "request",
                return_value={
                    "state": "paid",
                    "parent": {"recurring_payments_available": False},
                },
            ),
            patch.object(ThePay2Card, "initiate", new=initiate_and_accept),
            patch.object(ThePay2Card, "complete") as complete,
            patch("weblate_web.models.process_payment") as process,
        ):
            self.payment.trigger_recurring()
        complete.assert_not_called()
        process.assert_called_once()
        payment = self.check_payment(Payment.ACCEPTED)
        assert payment.repeat is not None
        self.assertEqual(payment.repeat.recurring, "")

    def test_recurring_pending_checks_settlement_on_callback(self) -> None:
        self.prepare_recurring()
        with (
            patch.object(
                ThePay2Card,
                "request",
                return_value={"state": "waiting_for_confirmation"},
            ) as request,
            patch("weblate_web.models.process_payment") as process,
        ):
            self.payment.trigger_recurring()
        request.assert_called_once()
        self.assertEqual(request.call_args.args[0], "post")
        process.assert_not_called()
        payment = self.check_payment(Payment.PENDING)
        self.assertFalse(payment.is_under_settlement_review)

        with patch.object(
            ThePay2Card,
            "request",
            return_value={
                "state": "paid",
                "paid_amount": 10000,
                "currency": "EUR",
                "parent": {"recurring_payments_available": False},
            },
        ) as request:
            self.client.get(payment.get_complete_url())
        request.assert_called_once_with("get", f"payments/{payment.pk}")
        payment = self.check_payment(Payment.PENDING)
        self.assertTrue(payment.is_under_settlement_review)
        self.assertEqual(self.customer.followups.count(), 1)
        self.notify.assert_not_called()
        assert payment.repeat is not None
        self.assertEqual(payment.repeat.recurring, "")
        self.assertFalse(payment.has_unavailable_recurring_authorization)
        with patch.object(
            ThePay2Card,
            "request",
            return_value={"state": "paid", "paid_amount": 12100, "currency": "EUR"},
        ):
            self.client.get(payment.get_complete_url())
        self.check_payment(Payment.ACCEPTED)
        self.notify.assert_called_once_with("payment_completed")

    def test_recurring_callback_rejects_unavailable_authorization_once(self) -> None:
        self.prepare_recurring()
        with patch(
            "weblate_web.payments.backends.ThePay2Card.request",
            side_effect=[
                {"state": "waiting_for_confirmation"},
                {
                    "state": "error",
                    "parent": {"recurring_payments_available": False},
                },
            ],
        ) as request:
            self.payment.trigger_recurring()
            payment = self.check_payment(Payment.PENDING)
            self.client.get(payment.get_complete_url())
            payment = self.check_payment(Payment.REJECTED)
            self.client.get(payment.get_complete_url())
        self.assertEqual(
            [call.args[0] for call in request.call_args_list], ["post", "get"]
        )
        self.assertTrue(payment.has_unavailable_recurring_authorization)
        assert payment.repeat is not None
        self.assertEqual(payment.repeat.recurring, "")
        self.notify.assert_called_once_with("payment_failed")
        self.assertEqual(
            self.customer.interaction_set.filter(
                details__reason=Payment.RECURRING_AUTHORIZATION_FAILURE
            ).count(),
            1,
        )

    @responses.activate
    def test_pending_response_disables_renewals_before_child_fails(self) -> None:
        self.prepare_recurring()
        assert self.payment.repeat_id is not None
        responses.post(
            f"https://demo.api.thepay.cz/v2/projects/42/payments/{self.payment.repeat_id}/savedauthorization",
            status=202,
            json={
                "state": "waiting_for_confirmation",
                "parent": {"recurring_payments_available": False},
            },
        )
        self.payment.trigger_recurring()
        payment = self.check_payment(Payment.PENDING)
        assert payment.repeat is not None
        self.assertEqual(payment.repeat.recurring, "")
        self.assertFalse(payment.has_unavailable_recurring_authorization)
        self.notify.assert_not_called()

        self.mock_payment_detail("error")
        self.client.get(payment.get_complete_url())
        self.client.get(payment.get_complete_url())
        payment = self.check_payment(Payment.REJECTED)
        self.assertTrue(payment.has_unavailable_recurring_authorization)
        self.notify.assert_called_once_with("payment_failed")
        self.assertEqual(self.customer.interaction_set.count(), 1)


class VATTest(SimpleTestCase):
    def test_non_eu_vat_form(self) -> None:
        for country, vat in (
            ("CH", "CHE-102.321.467 MWST"),
            ("CH", "CHE-102.321.467 TVA"),
            ("US", "local tax number 123"),
            ("GB", "GB123456789"),
            ("CH", "CZ12345678"),
        ):
            with self.subTest(country=country, vat=vat):
                form = CustomerForm(data={**CUSTOMER, "country": country, "vat": vat})
                with patch("weblate_web.payments.models.validate_vatin") as validate:
                    self.assertTrue(form.is_valid(), form.errors)
                    form.instance.prepayment_validation(force=True)
                validate.assert_not_called()
                self.assertEqual(form.instance.vat, vat)
                self.assertFalse(form.instance.has_valid_vat)
                self.assertFalse(form.instance.needs_vat)

    def test_eu_vat_form(self) -> None:
        form = CustomerForm(data={**CUSTOMER, "vat": "cz 8003280318"})
        with patch("weblate_web.payments.models.validate_vatin") as validate:
            self.assertTrue(form.is_valid(), form.errors)
        validate.assert_called_once_with("CZ8003280318")
        self.assertEqual(form.instance.vat, "CZ8003280318")

    @responses.activate
    def test_eu_vat_form_rejects_invalid(self) -> None:
        mock_vies(valid=False)
        for vat in ("not a VAT ID", "CZ123456", "CZ8003280317", "CHE102321467"):
            with self.subTest(vat=vat):
                form = CustomerForm(data={**CUSTOMER, "vat": vat})
                self.assertFalse(form.is_valid())
                self.assertIn("vat", form.errors)

    def test_eu_vat_country_must_match(self) -> None:
        form = CustomerForm(data={**CUSTOMER, "country": "DE"})
        with patch("weblate_web.payments.models.validate_vatin"):
            self.assertFalse(form.is_valid())
        self.assertIn("country", form.errors)

    def test_non_eu_validation_state_is_ignored(self) -> None:
        customer = Customer(
            **{**CUSTOMER, "country": "CH"},
            vat_validation_state=Customer.VatValidationState.INVALID,
            vat_validated=timezone.now(),
            vat_validation_error={"vat": CUSTOMER["vat"]},
        )
        self.assertFalse(customer.vat_recently_invalid)
        customer.vat_validation_state = Customer.VatValidationState.VALID
        self.assertFalse(customer.vat_recently_validated)
        self.assertFalse(customer.has_valid_vat)

    @responses.activate
    def test_validation_invalid(self) -> None:
        mock_vies(valid=False)
        with self.assertRaises(ValidationError):
            validate_vatin("XX123456")
        with self.assertRaises(ValidationError):
            validate_vatin("CZ123456")
        with self.assertRaises(ValidationError) as error:
            validate_vatin("CZ8003280317")
        self.assertEqual(error.exception.code, "Invalid VAT")

    @responses.activate
    def test_cache(self) -> None:
        cache.set(
            "VAT-CZ8003280318",
            {
                "countryCode": "CZ",
                "vatNumber": "8003280318",
                "requestDate": date(2020, 3, 20),
                "valid": True,
                "name": "Ing. Michal Čihař",
                "address": "Zdiměřická 1439/8\nPRAHA 11 - CHODOV\n149 00  PRAHA 415",
            },
        )
        validate_vatin("CZ8003280318")

    @responses.activate
    def test_direct(self) -> None:
        mock_vies()
        cache.delete("VAT-CZ8003280318")
        validate_vatin("CZ8003280318")
