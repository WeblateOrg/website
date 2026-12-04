from __future__ import annotations

import os
from datetime import date, timedelta
from decimal import Decimal
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, cast
from unittest.mock import patch
from uuid import uuid4

import requests
import responses
from django.apps import apps
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.forms import modelform_factory
from django.test import Client
from django.test.utils import override_settings
from django.urls import reverse
from django.utils.translation import override
from drafthorse.utils import validate_xml  # type: ignore[import-untyped]
from lxml import etree
from pycheval import EN16931Invoice, parse_xml
from pycheval.quantities import QuantityCode
from pycheval.type_codes import DocumentTypeCode, PaymentMeansCode, TaxCategoryCode
from pypdf import PdfReader

from weblate_web.categories import ServiceCategory
from weblate_web.models import Package
from weblate_web.payments.models import Customer, Payment
from weblate_web.pdf import render_pdf_document
from weblate_web.tests import UserTestCase, cnb_mock_rates, mock_vies

from .corrections import issue_correction, set_uncollectible
from .models import (
    Currency,
    Discount,
    Invoice,
    InvoiceCalculationVersion,
    InvoiceKind,
    QuantityUnit,
    QuoteStatus,
)
from .validation import EN16931Validator

if TYPE_CHECKING:
    from pypdf.generic import StreamObject

S3_SCHEMA_PATH = (
    Path(__file__).parent.parent.parent / "schemas" / "money-s3" / "_Document.xsd"
)
S3_SCHEMA = etree.XMLSchema(etree.parse(S3_SCHEMA_PATH))


class InvoiceTestCase(UserTestCase):  # ruff:ignore[too-many-public-methods]
    def setUp(self):
        super().setUp()
        directory = self.enterContext(TemporaryDirectory())  # pylint: disable=consider-using-with
        self.enterContext(override_settings(INVOICES_PATH=Path(directory)))

    @patch.object(Invoice, "generate_files")
    def test_staff_can_add_hidden_package_to_admin_quote(self, _generate_files):
        self.client.force_login(User.objects.create_superuser(username="admin"))
        customer = Customer.objects.create(user_id=-1, name="Test customer")
        package = Package.objects.create(
            name="hosted:medium",
            verbose="Legacy hosting",
            price=680,
            category=ServiceCategory.SHARED,
            hidden=True,
        )
        response = self.client.get(
            reverse("admin:autocomplete"),
            {
                "app_label": "invoices",
                "model_name": "invoiceitem",
                "field_name": "package",
                "term": package.name,
            },
        )
        self.assertEqual(
            response.json()["results"], [{"id": str(package.pk), "text": str(package)}]
        )

        response = self.client.post(
            reverse("admin:invoices_invoice_add"),
            {
                "customer": customer.pk,
                "kind": InvoiceKind.QUOTE,
                "category": ServiceCategory.SHARED,
                "issue_date": "2026-01-15",
                "currency": Currency.EUR,
                "vat_rate": 0,
                "quote_status": QuoteStatus.OPEN,
                "invoiceitem_set-TOTAL_FORMS": 1,
                "invoiceitem_set-INITIAL_FORMS": 0,
                "invoiceitem_set-0-package": package.pk,
                "invoiceitem_set-0-quantity": 1,
                "invoiceitem_set-0-quantity_unit": QuantityUnit.BLANK,
            },
        )
        self.assertRedirects(
            response,
            reverse("admin:invoices_invoice_changelist"),
            fetch_redirect_response=False,
        )
        self.assertEqual(
            Invoice.objects.get(
                customer=customer, kind=InvoiceKind.QUOTE
            ).get_package(),
            package,
        )

    def correction(self, invoice, amount, **kwargs):
        user, _ = User.objects.get_or_create(
            username="corrections", defaults={"is_superuser": True, "is_staff": True}
        )
        data = {
            "invoice": invoice,
            "user": user,
            "amount": Decimal(amount),
            "reason": "price",
            "note": "Service cancelled",
            "issue_date": invoice.issue_date,
            "tax_date": invoice.tax_date,
            "token": uuid4(),
        }
        data.update(kwargs)
        return issue_correction(**data)

    @responses.activate
    def test_partial_corrections_and_xml(self):
        self.mock_requests()
        invoice = self.create_invoice(
            vat_rate=21, prepaid=True, country="CZ", vat="CZ21668027"
        )
        invoice.customer.tax = "21668027"
        invoice.customer.save(update_fields=["tax"])
        expected_rate = invoice.exchange_rate_czk
        # Corrections must not depend on the original XML files.
        for path in (invoice.xml_path, invoice.en_16931_xml_path):
            path.write_text("Not XML", encoding="utf-8")
        first = self.correction(invoice, "30.00")
        second = self.correction(invoice, "91.00")
        self.assertEqual(first.total_amount, Decimal("-30.00"))
        self.assertEqual(second.total_amount, Decimal("-91.00"))
        self.assertEqual(
            first.total_amount_no_vat + second.total_amount_no_vat,
            -invoice.total_amount_no_vat,
        )
        self.assertEqual(first.total_vat + second.total_vat, -invoice.total_vat)
        self.assertFalse(first.prepaid)
        self.assertFalse(first.is_paid)
        self.validate_invoice(first)
        self.validate_invoice(second)
        first.refresh_from_db()
        self.assertEqual(first.exchange_rate_czk, expected_rate)
        self.assertEqual(first.vat_rate, invoice.vat_rate)
        buyer = first.get_en_16931_xml().buyer
        self.assertEqual(buyer.vat_id, invoice.customer.vat)
        self.assertEqual(buyer.legal_id, ("21668027", None))
        self.assertIn("21668027", first.render_html())
        self.assertEqual(
            first.get_en_16931_xml().type_code, DocumentTypeCode.CREDIT_NOTE
        )
        self.assertEqual(
            second.get_en_16931_xml().type_code, DocumentTypeCode.CREDIT_NOTE
        )
        self.assertEqual(invoice.get_en_16931_xml().type_code, DocumentTypeCode.INVOICE)
        self.assertEqual(
            first.get_en_16931_xml().preceding_invoices,
            [(invoice.number, invoice.issue_date)],
        )
        self.assertIn("Credit note", first.render_html())
        self.assertIn(invoice.number, first.render_html())
        invoice.refresh_from_db()
        self.assertTrue(invoice.is_credited)
        self.assertFalse(invoice.is_editable())
        self.assertFalse(first.is_editable())
        with self.assertRaises(ValidationError):
            self.correction(invoice, "0.01")

    @responses.activate
    def test_correction_idempotent(self):
        self.mock_requests()
        invoice = self.create_invoice(vat_rate=21, prepaid=True)
        token = uuid4()
        first = self.correction(invoice, "121", token=token)
        repeated = self.correction(invoice, "121", token=token)
        self.assertEqual(first.pk, repeated.pk)
        self.assertEqual(invoice.corrections.count(), 1)
        self.assertFalse(first.prepaid)
        self.assertFalse(first.can_be_paid())
        self.assertFalse(Payment.objects.exists())
        invoice.refresh_from_db()
        self.assertFalse(invoice.can_be_paid())
        self.assertEqual(invoice.get_payment_qrcode(), "")
        self.assertIsNone(invoice.get_upcoming_payment_url())
        self.validate_invoice(first)

    @responses.activate
    def test_correction_pending_payment_and_permissions(self):
        self.mock_requests()
        invoice = self.create_invoice(vat_rate=21)
        retained = self.create_invoice(vat_rate=21, prepaid=True)
        retained.customer = invoice.customer
        retained.save(update_fields=["customer"])
        data = {"reason": "duplicate", "duplicate": retained}
        user = User.objects.create_user(username="without-corrections")
        with self.assertRaises(PermissionDenied):
            self.correction(invoice, "121", user=user, **data)
        payment = invoice.create_payment()
        for state in (Payment.NEW, Payment.PENDING, Payment.REJECTED):
            with self.subTest(state=state):
                payment.state = state
                payment.save(update_fields=["state"])
                with self.assertRaisesMessage(
                    ValidationError, "Review the related payments"
                ):
                    self.correction(invoice, "121", **data)
        self.assertFalse(invoice.corrections.exists())

    @responses.activate
    def test_duplicate_cancels_payments_atomically(self):
        self.mock_requests()
        invoice = self.create_invoice(vat_rate=21)
        retained = self.create_invoice(vat_rate=21, prepaid=True)
        retained.customer = invoice.customer
        retained.save(update_fields=["customer"])
        payments = []
        for state in (Payment.NEW, Payment.PENDING, Payment.REJECTED):
            payment = invoice.create_payment()
            payment.state = state
            payment.save(update_fields=["state"])
            payments.append(payment)
        retained_payment = Payment.objects.create(
            customer=retained.customer,
            draft_invoice=retained,
            amount=100,
        )
        data = {
            "reason": "duplicate",
            "duplicate": retained,
            "cancel_payments": True,
            "token": uuid4(),
        }
        with (
            patch(
                "weblate_web.invoices.corrections.validate_legacy_rounding",
                side_effect=ValidationError("Invalid rounding"),
            ),
            self.assertRaises(ValidationError),
        ):
            self.correction(invoice, "121", **data)
        for payment in payments:
            previous = payment.state
            payment.refresh_from_db()
            self.assertEqual(payment.state, previous)
        correction = self.correction(invoice, "121", **data)
        self.assertEqual(self.correction(invoice, "121", **data), correction)
        for payment in payments:
            payment.refresh_from_db()
            self.assertEqual(payment.state, Payment.CANCELLED)
            self.assertEqual(payment.draft_invoice, invoice)
        retained_payment.refresh_from_db()
        self.assertEqual(retained_payment.state, Payment.NEW)
        interaction = invoice.customer.interaction_set.get(
            details__correction=correction.number
        )
        self.assertEqual(
            {item["id"] for item in interaction.details["cancelled_payments"]},
            {str(payment.pk) for payment in payments},
        )

    @responses.activate
    def test_correction_of_accepted_payment_requires_refund(self):
        self.mock_requests()
        invoice = self.create_invoice(vat_rate=21)
        payment = invoice.create_payment()
        payment.paid_invoice = invoice
        payment.state = Payment.ACCEPTED
        payment.save()
        correction = self.correction(invoice, "21")
        self.assertFalse(correction.prepaid)
        self.assertFalse(correction.is_paid)

    @responses.activate
    def test_correction_pdf_uses_consistent_zero_vat_reason(self):
        self.mock_requests()
        for country, category in [("DE", "AE"), ("US", "O")]:
            with self.subTest(category=category):
                invoice = self.create_invoice(country=country, prepaid=True)
                correction = self.correction(invoice, "10")
                tax = correction.get_tax_details()
                self.assertEqual(tax.category.value, category)
                html = correction.render_html()
                self.assertEqual(html.count(tax.exemption_reason), 2)
                if category == "AE":
                    self.assertNotIn("place of supply is outside the EU", html)
                else:
                    self.assertNotIn("Reverse charge applies", html)

    @responses.activate
    def test_unpaid_invoice_rejects_price_corrections(self):
        self.mock_requests()
        invoice = self.create_invoice(vat_rate=21)
        for amount in ("21", "121"):
            with (
                self.subTest(amount=amount),
                patch.object(Invoice, "generate_files") as generate_files,
                self.assertRaisesMessage(ValidationError, "Only paid invoices"),
            ):
                self.correction(invoice, amount)
            generate_files.assert_not_called()
        self.assertFalse(invoice.corrections.exists())
        self.assertFalse(invoice.customer.interaction_set.exists())
        invoice.refresh_from_db()
        self.assertEqual(invoice.credited_amount, 0)

    @responses.activate
    def test_correction_item_amount_limit(self):
        self.mock_requests()
        for amount in ("99999.99", "100000.00"):
            with self.subTest(amount=amount):
                invoice = self.create_invoice(unit_price=Decimal(50000), prepaid=True)
                item = invoice.invoiceitem_set.get()
                item.quantity = 2
                item.save()
                if amount == "99999.99":
                    correction = self.correction(invoice, amount)
                    self.assertEqual(correction.invoiceitem_set.count(), 1)
                    self.assertEqual(correction.total_amount, -Decimal(amount))
                    self.validate_invoice(correction)
                else:
                    with (
                        patch.object(Invoice, "generate_files") as generate_files,
                        self.assertRaisesMessage(ValidationError, "cannot exceed"),
                    ):
                        self.correction(invoice, amount)
                    generate_files.assert_not_called()
                    self.assertFalse(invoice.corrections.exists())
                    self.assertFalse(invoice.customer.interaction_set.exists())
                    invoice.refresh_from_db()
                    self.assertEqual(invoice.credited_amount, 0)

    @responses.activate
    def test_duplicate_correction(self):
        self.mock_requests()
        invoice = self.create_invoice(vat_rate=21)
        paid = self.create_invoice(vat_rate=21, prepaid=True)
        with self.assertRaises(ValidationError):
            self.correction(invoice, "121", reason="duplicate", duplicate=paid)
        paid.customer = invoice.customer
        paid.save()
        for unit_price in (0, -100):
            with self.subTest(unit_price=unit_price):
                invalid = self.create_invoice(
                    vat_rate=21, prepaid=True, unit_price=unit_price
                )
                invalid.customer = invoice.customer
                invalid.save(update_fields=["customer"])
                with self.assertRaises(ValidationError):
                    self.correction(
                        invoice, "121", reason="duplicate", duplicate=invalid
                    )
                self.assertFalse(invoice.corrections.exists())
        correction = self.correction(invoice, "121", reason="duplicate", duplicate=paid)
        self.assertEqual(correction.duplicate_of, paid)
        self.assertTrue(correction.prepaid)
        self.assertFalse(Payment.objects.exists())

    @responses.activate
    def test_duplicate_correction_reloads_retained_invoice(self):
        self.mock_requests()
        invoice = self.create_invoice(vat_rate=21)
        retained = self.create_invoice(vat_rate=21, prepaid=True)
        retained.customer = invoice.customer
        retained.save()
        self.correction(retained, "121")
        self.assertFalse(retained.fully_credited)
        with self.assertRaises(ValidationError):
            self.correction(invoice, "121", reason="duplicate", duplicate=retained)
        self.assertFalse(invoice.corrections.exists())

    @responses.activate
    def test_uncollectible_is_not_a_credit_or_payment(self):
        self.mock_requests()
        invoice = self.create_invoice(vat_rate=21)
        user = User.objects.create_user(username="collector", is_superuser=True)
        set_uncollectible(
            invoice=invoice, user=user, note="Customer cannot pay", value=True
        )
        invoice.refresh_from_db()
        self.assertTrue(invoice.uncollectible)
        self.assertEqual(invoice.total_amount, Decimal(121))
        self.assertFalse(invoice.corrections.exists())
        self.assertFalse(Payment.objects.exists())
        self.assertTrue(invoice.can_be_paid())
        self.assertIsNone(invoice.get_upcoming_payment_url())
        self.assertFalse(invoice.customer.get_upcoming_payment_invoices().exists())
        set_uncollectible(
            invoice=invoice, user=user, note="Customer replied", value=False
        )
        invoice.refresh_from_db()
        self.assertFalse(invoice.uncollectible)

    @responses.activate
    def test_legacy_discount_correction_balances(self):
        self.mock_requests()
        discount = Discount.objects.create(description="Discount", percents=15)
        invoice = self.create_invoice(vat_rate=21, discount=discount, prepaid=True)
        invoice.calculation_version = InvoiceCalculationVersion.LEGACY
        invoice.save()
        first = self.correction(invoice, "10")
        invoice.refresh_from_db()
        final = self.correction(invoice, invoice.remaining_amount)
        self.assertEqual(
            first.total_amount_no_vat + final.total_amount_no_vat,
            -invoice.total_amount_no_vat,
        )
        self.assertEqual(first.total_vat + final.total_vat, -invoice.total_vat)
        self.validate_invoice(first)
        self.validate_invoice(final)

    @responses.activate
    def test_legacy_correction_rejects_incompatible_rounding(self):
        self.mock_requests()
        for unit_price, vat_rate, amount, rate in (
            ("1", 0, "1", "25.225"),
            ("2", 0, "1", "25.225"),
            ("1", 21, "1.21", "0.5"),
            ("0.01", 21, "0.01", "1"),
        ):
            with self.subTest(unit_price=unit_price, vat_rate=vat_rate, amount=amount):
                invoice = self.create_invoice(
                    unit_price=Decimal(unit_price), vat_rate=vat_rate, prepaid=True
                )
                invoice.calculation_version = InvoiceCalculationVersion.LEGACY
                invoice.save(update_fields=["calculation_version"])
                with (
                    patch(
                        "weblate_web.invoices.models.ExchangeRates.get",
                        return_value=Decimal(rate),
                    ),
                    patch.object(Invoice, "generate_files") as generate_files,
                    self.assertRaisesMessage(ValidationError, "rounding differs"),
                ):
                    self.correction(invoice, amount)
                generate_files.assert_not_called()
                self.assertFalse(invoice.corrections.exists())
                self.assertFalse(invoice.customer.interaction_set.exists())
                invoice.refresh_from_db()
                self.assertEqual(invoice.credited_amount, 0)

    @responses.activate
    def test_legacy_correction_allows_compatible_rounding(self):
        self.mock_requests()
        invoice = self.create_invoice(unit_price=Decimal(1), prepaid=True)
        invoice.calculation_version = InvoiceCalculationVersion.LEGACY
        invoice.save(update_fields=["calculation_version"])
        with patch(
            "weblate_web.invoices.models.ExchangeRates.get",
            return_value=Decimal("25.235"),
        ):
            correction = self.correction(invoice, "1")
            self.assertEqual(
                correction.calculation_version, InvoiceCalculationVersion.EN_16931
            )
            self.assertEqual(correction.total_amount_czk, -invoice.total_amount_czk)
            self.assertEqual(
                correction.total_amount_no_vat_czk, -invoice.total_amount_no_vat_czk
            )
            self.assertEqual(correction.total_vat_czk, -invoice.total_vat_czk)
            self.validate_invoice(correction)

    @responses.activate
    def test_correction_rounding_and_invalid_amounts(self):
        self.mock_requests()
        invoice = self.create_invoice(vat_rate=21, prepaid=True)
        for amount in ["0", "-1", "121.01", "0.001"]:
            with self.subTest(amount=amount), self.assertRaises(ValidationError):
                self.correction(invoice, amount)
        correction = self.correction(
            invoice, "21", note="Service cancellation and refund. " * 10
        )
        payment = Payment.objects.create(
            customer=invoice.customer,
            paid_invoice=correction,
            amount=Decimal(-21),
            amount_fixed=True,
            state=Payment.PROCESSED,
        )
        self.assertEqual(payment.amount_without_vat, correction.total_amount_no_vat)
        self.assertEqual(correction.total_amount, Decimal(-21))
        self.validate_invoice(correction)
        with self.assertRaises(ValidationError):
            self.correction(correction, "1")

    def create_customer(
        self,
        *,
        vat: str = "",
        contact_point: str = "",
        email: str = "",
        accounting_reference: str = "",
        country: str = "DE",
    ) -> Customer:
        customer = Customer.objects.create(
            name="Zkušební zákazník",
            address="Street 42",
            city="City",
            postcode="424242",
            country=country,
            user_id=-1,
            vat=vat,
            contact_point=contact_point,
            email=email,
            accounting_reference=accounting_reference,
        )
        if vat:
            customer.vat_validation_state = Customer.VatValidationState.VALID
            customer.save(update_fields=["vat_validation_state"])
        return customer

    def create_invoice_base(  # ruff:ignore[too-many-arguments]
        self,
        *,
        discount: Discount | None = None,
        vat_rate: int = 0,
        customer_reference: str = "",
        customer_note: str = "",
        customer_contact_point: str = "",
        customer_email: str = "",
        accounting_reference: str = "",
        country: str = "DE",
        vat: str = "",
        kind: InvoiceKind = InvoiceKind.INVOICE,
        currency: Currency = Currency.EUR,
        tax_date: date | None = None,
        due_date: date | None = None,
        prepaid: bool = False,
    ) -> Invoice:
        if vat_rate == 0 and not vat and country.upper() == "DE":
            # Ensure VAT ID is present for invoices without VAT
            vat = "DE123456789"
        return Invoice.objects.create(
            customer=self.create_customer(
                vat=vat,
                contact_point=customer_contact_point,
                email=customer_email,
                accounting_reference=accounting_reference,
                country=country,
            ),
            discount=discount,
            vat_rate=vat_rate,
            kind=kind,
            customer_note=customer_note,
            category=ServiceCategory.HOSTING,
            customer_reference=customer_reference,
            currency=currency,
            tax_date=cast("date", tax_date),
            due_date=cast("date", due_date),
            prepaid=prepaid,
        )

    def create_invoice_package(
        self,
        *,
        discount: Discount | None = None,
        currency: Currency = Currency.EUR,
    ) -> Invoice:
        invoice = self.create_invoice_base(discount=discount, currency=currency)
        package = Package.objects.create(
            name="hosting",
            verbose="Weblate hosting",
            price=100,
            category=ServiceCategory.DEDICATED,
        )
        invoice.invoiceitem_set.create(package=package)
        return invoice

    def create_invoice(  # ruff:ignore[too-many-arguments]
        self,
        *,
        discount: Discount | None = None,
        vat_rate: int = 0,
        customer_reference: str = "",
        customer_note: str = "",
        customer_contact_point: str = "",
        customer_email: str = "",
        accounting_reference: str = "",
        country: str = "DE",
        vat: str = "",
        kind: InvoiceKind = InvoiceKind.INVOICE,
        tax_date: date | None = None,
        due_date: date | None = None,
        unit_price: int | Decimal = 100,
        prepaid: bool = False,
    ) -> Invoice:
        invoice = self.create_invoice_base(
            discount=discount,
            vat_rate=vat_rate,
            customer_reference=customer_reference,
            customer_note=customer_note,
            customer_contact_point=customer_contact_point,
            customer_email=customer_email,
            accounting_reference=accounting_reference,
            country=country,
            vat=vat,
            kind=kind,
            tax_date=tax_date,
            due_date=due_date,
            prepaid=prepaid,
        )
        invoice.invoiceitem_set.create(
            description="Test item",
            unit_price=unit_price,
        )
        return invoice

    def validate_invoice(self, invoice: Invoice) -> None:
        invoice.generate_files()
        self.assertNotEqual(str(invoice), "")
        if invoice.discount:
            self.assertNotEqual(str(invoice.discount), "")
        for item in invoice.all_items:
            self.assertNotEqual(str(item), "")

        # Validate generated XML
        xml_doc = etree.parse(invoice.xml_path)
        S3_SCHEMA.assertValid(xml_doc)

        # EN 16931 validation
        if invoice.is_final or invoice.is_proforma:
            einvoice = invoice.en_16931_xml_path.read_bytes()

            # Validate using drafthorse
            validate_xml(einvoice, "FACTUR-X_EN16931")

            # Validate calculations
            validator = EN16931Validator()

            is_valid, errors, warnings = validator.validate_bytes(einvoice)
            self.assertTrue(is_valid, errors)
            self.assertEqual(errors, [])
            self.assertEqual(warnings, [])

            # Validate using https://github.com/gflohr/e-invoice-eu-validator
            if validator_url := os.environ.get("EINVOICE_VALIDATOR_URL"):
                # Validate standalone eInvoice
                response = requests.post(
                    f"{validator_url}validate",
                    files={"invoice": einvoice},
                    timeout=20,
                )
                self.assertEqual(response.status_code, 200, response.text)
                # Validate eInvoice included in the PDF
                response = requests.post(
                    f"{validator_url}validate",
                    files={"invoice": invoice.path.read_bytes()},
                    timeout=20,
                )
                self.assertEqual(response.status_code, 200, response.text)

            # Validate using EU eInvoice Validator service
            response = requests.post(
                "https://www.itb.ec.europa.eu/vitb/rest/invoice/api/validate",
                headers={"Accept": "application/json"},
                json={
                    "validationType": "cii",
                    "contentToValidate": einvoice.decode("utf-8"),
                },
                timeout=10,
            )
            self.assertEqual(response.status_code, 200, response.text)
            result = response.json()
            self.assertEqual(result["result"], "SUCCESS", result["reports"])

    def get_einvoice_xml_tree(self, invoice: Invoice) -> etree._Element:
        return etree.fromstring(invoice.get_en_16931_xml_string().encode())

    def get_money_s3_xml_tree(self, invoice: Invoice) -> etree._Element:
        document, invoices = invoice.get_invoice_xml_root()
        invoice.get_money_s3_xml_tree(invoices)
        return document

    def test_initial_vat_rate_is_derived_from_customer(self) -> None:
        cases = (
            ("Czech customer", "CZ", "", Customer.VatValidationState.UNKNOWN, 21),
            ("EU end user", "DE", "", Customer.VatValidationState.UNKNOWN, 21),
            (
                "EU customer with valid VAT",
                "DE",
                "DE123456789",
                Customer.VatValidationState.VALID,
                0,
            ),
            ("non-EU customer", "US", "", Customer.VatValidationState.UNKNOWN, 0),
        )

        for name, country, vat, validation_state, expected_rate in cases:
            with self.subTest(name):
                customer = self.create_customer(country=country, vat=vat)
                customer.vat_validation_state = validation_state
                customer.save(update_fields=["vat_validation_state"])

                invoice = Invoice.objects.create(
                    customer=customer,
                    kind=InvoiceKind.DRAFT,
                    category=ServiceCategory.HOSTING,
                )

                self.assertEqual(invoice.vat_rate, expected_rate)

    def test_initial_vat_rate_rejects_unvalidated_eu_vat(self) -> None:
        for validation_state in (
            Customer.VatValidationState.UNKNOWN,
            Customer.VatValidationState.INVALID,
        ):
            with self.subTest(validation_state=validation_state):
                customer = self.create_customer(country="DE", vat="DE123456789")
                customer.vat_validation_state = validation_state
                customer.save(update_fields=["vat_validation_state"])

                with self.assertRaisesMessage(
                    ValidationError,
                    "EU reverse-charge invoices require a valid buyer VAT ID.",
                ):
                    Invoice.objects.create(
                        customer=customer,
                        kind=InvoiceKind.DRAFT,
                        category=ServiceCategory.HOSTING,
                    )

    def test_initial_positive_vat_rate_is_preserved(self) -> None:
        invoice = Invoice.objects.create(
            customer=self.create_customer(country="DE"),
            kind=InvoiceKind.DRAFT,
            category=ServiceCategory.HOSTING,
            vat_rate=19,
        )

        self.assertEqual(invoice.vat_rate, 19)

        invoice.vat_rate = 7
        invoice.save(update_fields=["vat_rate"])
        invoice.refresh_from_db()
        self.assertEqual(invoice.vat_rate, 7)

    def test_invoice_form_rejects_unvalidated_eu_vat(self) -> None:
        customer = self.create_customer(country="DE", vat="DE123456789")
        customer.vat_validation_state = Customer.VatValidationState.INVALID
        customer.save(update_fields=["vat_validation_state"])
        invoice_form = modelform_factory(
            Invoice,
            fields=("kind", "category", "customer", "vat_rate", "currency"),
        )
        form = invoice_form(
            data={
                "kind": InvoiceKind.INVOICE,
                "category": ServiceCategory.HOSTING,
                "customer": customer.pk,
                "vat_rate": 0,
                "currency": Currency.EUR,
            }
        )

        self.assertFalse(form.is_valid())
        self.assertFormError(
            form,
            "vat_rate",
            "EU reverse-charge invoices require a valid buyer VAT ID.",
        )

    def test_duplicate_preserves_explicit_zero_vat_rate(self) -> None:
        invoice = self.create_invoice(
            country="DE", vat="DE123456789", kind=InvoiceKind.DRAFT
        )
        invoice.customer.vat_validation_state = Customer.VatValidationState.UNKNOWN
        invoice.customer.save(update_fields=["vat_validation_state"])

        duplicate = invoice.duplicate(kind=InvoiceKind.DRAFT)

        self.assertEqual(duplicate.vat_rate, 0)
        self.assertEqual(duplicate.total_amount, invoice.total_amount)

    def test_accounting_export_tax_classifications(self) -> None:
        cases = (
            (
                "Czech standard rate",
                "CZ",
                21,
                "",
                TaxCategoryCode.STANDARD_RATE,
                Decimal(21),
                None,
                "19Ř01,02",
            ),
            (
                "EU reverse charge",
                "DE",
                0,
                "DE123456789",
                TaxCategoryCode.REVERSE_CHARGE,
                Decimal(0),
                "Reverse charge",
                "19Ř21",
            ),
            (
                "outside EU",
                "US",
                0,
                "US123456789",
                TaxCategoryCode.OUT_OF_SCOPE,
                None,
                "Not subject to VAT because the place of supply is outside the EU",
                "19Ř26",
            ),
        )

        for (
            name,
            country,
            vat_rate,
            vat,
            expected_category,
            expected_rate,
            expected_reason,
            expected_money_s3_code,
        ) in cases:
            with self.subTest(name):
                invoice = self.create_invoice(
                    country=country,
                    vat_rate=vat_rate,
                    vat=vat,
                )

                einvoice = invoice.get_en_16931_xml()
                self.assertEqual(einvoice.tax[0].category_code, expected_category)
                self.assertEqual(einvoice.tax[0].rate_percent, expected_rate)
                self.assertEqual(einvoice.tax[0].exemption_reason, expected_reason)
                self.assertEqual(
                    {item.tax_category for item in einvoice.line_items},
                    {expected_category},
                )
                self.assertEqual(
                    {item.tax_rate for item in einvoice.line_items}, {expected_rate}
                )

                money_s3 = self.get_money_s3_xml_tree(invoice)
                S3_SCHEMA.assertValid(money_s3)
                self.assertEqual(
                    money_s3.findtext(".//FaktVyd/KodDPH"), expected_money_s3_code
                )

    def test_outside_eu_en_16931_omits_vat_details(self) -> None:
        invoice = self.create_invoice(
            country="US",
            vat="US123456789",
            discount=Discount.objects.create(
                description="Outside EU discount", percents=10
            ),
        )
        invoice.invoiceitem_set.create(description="Credit", unit_price=-10)

        einvoice = invoice.get_en_16931_xml()
        self.assertEqual(
            {allowance.tax_category for allowance in einvoice.allowances},
            {TaxCategoryCode.OUT_OF_SCOPE},
        )
        self.assertEqual(
            {allowance.tax_rate for allowance in einvoice.allowances}, {None}
        )

        xml = invoice.get_en_16931_xml_string().encode()
        validate_xml(xml, "FACTUR-X_EN16931")
        root = etree.fromstring(xml)
        namespaces = EN16931Validator().namespaces
        categories = root.xpath(
            ".//ram:ApplicableTradeTax/ram:CategoryCode/text() | "
            ".//ram:CategoryTradeTax/ram:CategoryCode/text()",
            namespaces=namespaces,
        )
        self.assertTrue(categories)
        self.assertEqual(set(categories), {TaxCategoryCode.OUT_OF_SCOPE})
        self.assertEqual(
            root.xpath(".//ram:RateApplicablePercent", namespaces=namespaces), []
        )
        self.assertEqual(
            root.xpath(
                ".//ram:SpecifiedTaxRegistration/ram:ID[@schemeID='VA']",
                namespaces=namespaces,
            ),
            [],
        )
        self.assertEqual(root.xpath(".//ram:TaxTotalAmount", namespaces=namespaces), [])
        self.assertEqual(
            root.xpath(".//ram:ExemptionReason/text()", namespaces=namespaces),
            ["Not subject to VAT because the place of supply is outside the EU"],
        )
        self.assertEqual(
            root.xpath(".//ram:CalculatedAmount/text()", namespaces=namespaces),
            ["0.00"],
        )

    def test_invalid_zero_vat_states_are_rejected_before_generation(self) -> None:
        cases = (
            ("CZ", "CZ21668027", Customer.VatValidationState.VALID),
            ("DE", "", Customer.VatValidationState.UNKNOWN),
            ("DE", "DE123456789", Customer.VatValidationState.UNKNOWN),
            ("DE", "DE123456789", Customer.VatValidationState.INVALID),
        )
        for country, vat, validation_state in cases:
            with (
                self.subTest(
                    country=country, vat=vat, validation_state=validation_state
                ),
                TemporaryDirectory() as temp_dir,
                override_settings(INVOICES_PATH=Path(temp_dir)),
            ):
                invoice = self.create_invoice(country=country, vat=vat)
                invoice.customer.vat_validation_state = validation_state
                invoice.customer.save(update_fields=["vat_validation_state"])
                invoice.vat_rate = 0
                invoice.save(update_fields=["vat_rate"])

                with self.assertRaises(ValidationError):
                    invoice.full_clean()
                with self.assertRaises(ValidationError):
                    invoice.generate_files()

                self.assertFalse(invoice.xml_path.exists())
                self.assertFalse(invoice.en_16931_xml_path.exists())
                self.assertFalse(invoice.path.exists())

    def test_draft_validation_allows_incomplete_tax_state(self) -> None:
        invoice = self.create_invoice(
            country="CZ", vat="CZ21668027", kind=InvoiceKind.DRAFT
        )
        invoice.vat_rate = 0
        invoice.save(update_fields=["vat_rate"])

        invoice.full_clean()
        with self.assertRaises(ValidationError):
            invoice.generate_files()

    def test_quote_validation_rejects_incomplete_tax_state(self) -> None:
        invoice = self.create_invoice(country="FR", kind=InvoiceKind.QUOTE)
        invoice.vat_rate = 0
        invoice.save(update_fields=["vat_rate"])

        with self.assertRaises(ValidationError):
            invoice.full_clean()
        with self.assertRaises(ValidationError):
            invoice.generate_files()

    def test_validation_without_customer_reports_field_error(self) -> None:
        invoice_form = modelform_factory(
            Invoice,
            fields=("kind", "category", "customer", "vat_rate", "currency"),
        )
        form = invoice_form(
            data={
                "kind": InvoiceKind.INVOICE,
                "category": ServiceCategory.HOSTING,
                "customer": "",
                "vat_rate": 0,
                "currency": Currency.EUR,
            }
        )

        self.assertFalse(form.is_valid())
        self.assertIn("customer", form.errors)

    def test_tax_point_date_is_exported_only_for_final_invoice(self) -> None:
        tax_date = date(2025, 6, 30)
        final_invoice = self.create_invoice(vat_rate=21, tax_date=tax_date)
        proforma = self.create_invoice(
            vat_rate=21, tax_date=tax_date, kind=InvoiceKind.PROFORMA
        )
        namespaces = EN16931Validator().namespaces

        final_root = self.get_einvoice_xml_tree(final_invoice)
        self.assertEqual(
            final_root.xpath(
                ".//ram:TaxPointDate/udt:DateString/text()",
                namespaces=namespaces,
            ),
            ["20250630"],
        )
        proforma_root = self.get_einvoice_xml_tree(proforma)
        self.assertEqual(
            proforma_root.xpath(".//ram:TaxPointDate", namespaces=namespaces), []
        )

    def test_prepaid_card_payment_means(self) -> None:
        for backend in ("thepay2-card", "thepay2-gpay", "thepay2-apay"):
            for state in (Payment.ACCEPTED, Payment.PROCESSED):
                with self.subTest(backend=backend, state=state):
                    invoice = self.create_invoice(prepaid=True)
                    Payment.objects.create(
                        customer=invoice.customer,
                        amount=invoice.total_amount,
                        paid_invoice=invoice,
                        backend=backend,
                        state=state,
                    )

                    einvoice = invoice.get_en_16931_xml()
                    self.assertEqual(
                        [means.type_code for means in einvoice.payment_means],
                        [PaymentMeansCode.BANK_CARD],
                    )
                    self.assertIsNone(einvoice.payment_means[0].card)
                    self.assertIsNone(einvoice.payment_means[0].payee_account)
                    self.assertEqual(
                        einvoice.prepaid_amount, einvoice.grand_total_amount
                    )
                    self.assertEqual(einvoice.due_payable_amount.amount, 0)
                    self.assertIsNone(einvoice.payment_reference)
                    self.assertIsNone(einvoice.payment_terms)
                    xml = invoice.get_en_16931_xml_string().encode()
                    validate_xml(xml, "FACTUR-X_EN16931")
                    valid, errors, warnings = EN16931Validator().validate_bytes(xml)
                    self.assertTrue(valid, errors)
                    self.assertEqual(warnings, [])
                    root = etree.fromstring(xml)
                    self.assertEqual(
                        root.xpath(
                            ".//ram:SpecifiedTradeSettlementPaymentMeans/ram:TypeCode/text()",
                            namespaces=EN16931Validator().namespaces,
                        ),
                        ["48"],
                    )

    def test_prepaid_payment_means_requires_consistent_successful_cards(self) -> None:
        cases: tuple[tuple[str, list[tuple[str, int]]], ...] = (
            ("no payment", []),
            ("bank payment", [("fio-bank", Payment.PROCESSED)]),
            ("manual payment", [("manual", Payment.PROCESSED)]),
            ("unknown payment", [("unknown", Payment.ACCEPTED)]),
            ("crypto payment", [("thepay2-bitcoin", Payment.PROCESSED)]),
            ("pending card", [("thepay2-card", Payment.PENDING)]),
            ("rejected card", [("thepay2-card", Payment.REJECTED)]),
            ("cancelled card", [("thepay2-card", Payment.CANCELLED)]),
            (
                "mixed methods",
                [("thepay2-card", Payment.PROCESSED), ("fio-bank", Payment.PROCESSED)],
            ),
            (
                "failed card and successful bank",
                [("thepay2-card", Payment.REJECTED), ("fio-bank", Payment.PROCESSED)],
            ),
        )
        for name, payments in cases:
            with self.subTest(name):
                invoice = self.create_invoice(prepaid=True)
                for backend, state in payments:
                    Payment.objects.create(
                        customer=invoice.customer,
                        amount=invoice.total_amount,
                        paid_invoice=invoice,
                        backend=backend,
                        state=state,
                    )
                self.assertEqual(invoice.get_en_16931_xml().payment_means, [])

    def test_failed_attempt_does_not_override_successful_card(self) -> None:
        invoice = self.create_invoice(prepaid=True)
        for backend, state in (
            ("unknown", Payment.REJECTED),
            ("thepay2-card", Payment.ACCEPTED),
            ("thepay2-gpay", Payment.PROCESSED),
        ):
            Payment.objects.create(
                customer=invoice.customer,
                amount=invoice.total_amount,
                paid_invoice=invoice,
                backend=backend,
                state=state,
            )
        self.assertEqual(
            [means.type_code for means in invoice.get_en_16931_xml().payment_means],
            [PaymentMeansCode.BANK_CARD],
        )

    def test_card_attempt_keeps_unpaid_bank_instructions(self) -> None:
        for kind in (InvoiceKind.INVOICE, InvoiceKind.PROFORMA):
            with self.subTest(kind=kind):
                invoice = self.create_invoice(kind=kind)
                Payment.objects.create(
                    customer=invoice.customer,
                    amount=invoice.total_amount,
                    draft_invoice=invoice,
                    backend="thepay2-card",
                )
                einvoice = invoice.get_en_16931_xml()
                self.assertEqual(
                    [means.type_code for means in einvoice.payment_means],
                    [PaymentMeansCode.BANK_PAYMENT],
                )
                self.assertIsNotNone(einvoice.payment_means[0].payee_account)
                self.assertEqual(
                    einvoice.due_payable_amount, einvoice.grand_total_amount
                )
                self.assertEqual(einvoice.payment_reference, invoice.number)
                self.assertIsNotNone(einvoice.payment_terms)

    @responses.activate
    def test_export_round_trip_preserves_dates_and_allowances(self) -> None:
        self.mock_requests()
        invoice = self.create_invoice(
            vat_rate=21,
            tax_date=date(2016, 7, 29),
            discount=Discount.objects.create(description="Discount", percents=10),
            prepaid=True,
        )
        invoice.invoiceitem_set.create(description="Credit", unit_price=-10)
        parsed = parse_xml(invoice.get_en_16931_xml_string())
        self.assertIsInstance(parsed, EN16931Invoice)
        assert isinstance(parsed, EN16931Invoice)
        self.assertEqual(parsed.tax[0].tax_point_date, date(2016, 7, 29))
        self.assertEqual(
            [
                (allowance.reason, allowance.actual_amount.amount)
                for allowance in parsed.allowances
            ],
            [("Credit", Decimal(10)), ("Discount", Decimal(10))],
        )
        # Use an exact VAT allocation to isolate the preceding-date parser.
        correction = self.correction(invoice, "12.10")
        parsed_correction = parse_xml(correction.get_en_16931_xml_string())
        assert isinstance(parsed_correction, EN16931Invoice)
        self.assertEqual(
            parsed_correction.preceding_invoices, [(invoice.number, invoice.issue_date)]
        )
        self.assertEqual(parsed_correction.tax[0].tax_point_date, correction.tax_date)
        self.assertEqual(
            parsed_correction.payment_means[0].type_code, PaymentMeansCode.BANK_PAYMENT
        )
        # A completed refund must not be annotated as a new card payment.
        correction.prepaid = True
        Payment.objects.create(
            customer=correction.customer,
            amount=correction.total_amount,
            paid_invoice=correction,
            backend="thepay2-card",
            state=Payment.PROCESSED,
        )
        self.assertEqual(correction.get_en_16931_xml().payment_means, [])

    def test_export_email_addresses_have_one_mailto_prefix(self) -> None:
        for prefix in ("", "mailto:"):
            with (
                self.subTest(prefix=prefix),
                patch(
                    "weblate_web.invoices.models.COMPANY_SALES_EMAIL",
                    f"{prefix}sales@example.test",
                ),
            ):
                invoice = self.create_invoice(
                    customer_email=f"{prefix}billing@example.test"
                )
                root = self.get_einvoice_xml_tree(invoice)
                namespaces = EN16931Validator().namespaces
                for party, expected in (
                    ("SellerTradeParty", "mailto:sales@example.test"),
                    ("BuyerTradeParty", "mailto:billing@example.test"),
                ):
                    self.assertEqual(
                        root.xpath(
                            f".//ram:{party}/ram:URIUniversalCommunication/ram:URIID/text()",
                            namespaces=namespaces,
                        ),
                        [expected],
                    )
                self.assertEqual(
                    root.xpath(
                        ".//ram:DefinedTradeContact/ram:EmailURIUniversalCommunication/ram:URIID/text()",
                        namespaces=namespaces,
                    ),
                    ["mailto:billing@example.test"],
                )
                parsed = parse_xml(invoice.get_en_16931_xml_string())
                self.assertEqual(parsed.seller.email, "sales@example.test")
                self.assertEqual(parsed.buyer.email, "billing@example.test")

    @responses.activate
    def test_card_payment_is_linked_before_initial_invoice_export(self) -> None:
        self.mock_requests()
        proforma = self.create_invoice(kind=InvoiceKind.PROFORMA)
        payment = Payment.objects.create(
            customer=proforma.customer,
            amount=proforma.total_amount,
            draft_invoice=proforma,
            backend="thepay2-card",
            state=Payment.ACCEPTED,
        )
        exports: list[EN16931Invoice] = []

        def capture_export(invoice: Invoice) -> None:
            exports.append(invoice.get_en_16931_xml())

        with (
            patch.object(
                Invoice, "generate_files", autospec=True, side_effect=capture_export
            ),
            patch.object(Invoice, "generate_receipt"),
        ):
            payment.get_payment_backend().generate_invoice()

        self.assertEqual(len(exports), 1)
        self.assertEqual(
            [means.type_code for means in exports[0].payment_means],
            [PaymentMeansCode.BANK_CARD],
        )

    @responses.activate
    def test_facturx_pdf_metadata_and_attachment(self) -> None:
        self.mock_requests()
        invoice = self.create_invoice(prepaid=True)
        Payment.objects.create(
            customer=invoice.customer,
            amount=invoice.total_amount,
            paid_invoice=invoice,
            backend="thepay2-card",
            state=Payment.ACCEPTED,
        )
        invoice.generate_en_16931_xml()
        invoice.generate_pdf()
        reader = PdfReader(invoice.path)
        self.assertEqual(
            reader.attachments["factur-x.xml"], [invoice.en_16931_xml_path.read_bytes()]
        )
        metadata_stream = cast("StreamObject", reader.root_object["/Metadata"])
        metadata = etree.fromstring(metadata_stream.get_data())
        namespaces = {
            "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
            "pdfaid": "http://www.aiim.org/pdfa/ns/id/",
            "pdfaExtension": "http://www.aiim.org/pdfa/ns/extension/",
            "pdfaSchema": "http://www.aiim.org/pdfa/ns/schema#",
            "fx": "urn:factur-x:pdfa:CrossIndustryDocument:invoice:1p0#",
        }
        self.assertEqual(
            len(
                metadata.xpath(
                    ".//rdf:Description[@rdf:about='']/pdfaExtension:schemas",
                    namespaces=namespaces,
                )
            ),
            1,
        )
        self.assertEqual(
            metadata.xpath(".//pdfaSchema:namespaceURI/text()", namespaces=namespaces),
            [namespaces["fx"]],
        )
        for xpath, expected in (
            (".//rdf:Description/@pdfaid:part", "3"),
            (".//rdf:Description/@pdfaid:conformance", "B"),
            (".//fx:DocumentFileName/text()", "factur-x.xml"),
            (".//fx:DocumentType/text()", "INVOICE"),
            (".//fx:Version/text()", "1.0"),
            (".//fx:ConformanceLevel/text()", "EN 16931"),
        ):
            with self.subTest(xpath=xpath):
                self.assertEqual(
                    metadata.xpath(xpath, namespaces=namespaces), [expected]
                )

    def test_validator_rejects_three_decimal_monetary_amounts(self) -> None:
        root = self.get_einvoice_xml_tree(self.create_invoice(vat_rate=21))
        namespaces = EN16931Validator().namespaces
        mutations = (
            (
                (
                    ".//ram:SpecifiedTradeSettlementLineMonetarySummation/"
                    "ram:LineTotalAmount"
                ),
                "BR-DEC-23",
            ),
            (
                (
                    ".//ram:SpecifiedTradeSettlementHeaderMonetarySummation/"
                    "ram:LineTotalAmount"
                ),
                "BR-DEC-09",
            ),
            (
                (
                    ".//ram:SpecifiedTradeSettlementHeaderMonetarySummation/"
                    "ram:TaxBasisTotalAmount"
                ),
                "BR-DEC-12",
            ),
        )
        for xpath, expected_rule in mutations:
            with self.subTest(rule=expected_rule):
                mutated = etree.fromstring(etree.tostring(root))
                element = mutated.find(xpath, namespaces)
                self.assertIsNotNone(element)
                if element is None:
                    self.fail(f"Missing test element for {expected_rule}")
                element.text = "100.001"

                is_valid, errors, _warnings = EN16931Validator().validate_bytes(
                    etree.tostring(mutated)
                )

                self.assertFalse(is_valid)
                self.assertIn(expected_rule, {error.rule for error in errors})

    def test_validator_rejects_incomplete_reverse_charge(self) -> None:
        invoice = self.create_invoice(
            discount=Discount.objects.create(
                description="Reverse charge discount", percents=10
            )
        )
        root = self.get_einvoice_xml_tree(invoice)
        namespaces = EN16931Validator().namespaces
        buyer_vat = root.find(
            ".//ram:BuyerTradeParty/ram:SpecifiedTaxRegistration/"
            "ram:ID[@schemeID='VA']",
            namespaces,
        )
        exemption_reason = root.find(
            ".//ram:ApplicableHeaderTradeSettlement/ram:ApplicableTradeTax/"
            "ram:ExemptionReason",
            namespaces,
        )
        self.assertIsNotNone(buyer_vat)
        self.assertIsNotNone(exemption_reason)
        if buyer_vat is None or exemption_reason is None:
            self.fail("Generated reverse-charge test data is incomplete")
        buyer_vat_parent = buyer_vat.getparent()
        exemption_reason_parent = exemption_reason.getparent()
        if buyer_vat_parent is None or exemption_reason_parent is None:
            self.fail("Generated reverse-charge elements have no parent")
        buyer_vat_parent.remove(buyer_vat)
        exemption_reason_parent.remove(exemption_reason)

        is_valid, errors, _warnings = EN16931Validator().validate_bytes(
            etree.tostring(root)
        )

        self.assertFalse(is_valid)
        rules = {error.rule for error in errors}
        required_rules = {"BR-AE-02", "BR-AE-03", "BR-AE-04"}
        self.assertSetEqual(required_rules & rules, required_rules)
        self.assertIn("BR-AE-10", rules)

    def test_customer_reference_is_buyer_order_reference(self) -> None:
        invoice = self.create_invoice(customer_reference="PO123456")
        root = self.get_einvoice_xml_tree(invoice)

        buyer_order = root.find(
            ".//ram:ApplicableHeaderTradeAgreement/"
            "ram:BuyerOrderReferencedDocument/ram:IssuerAssignedID",
            EN16931Validator().namespaces,
        )

        self.assertIsNotNone(buyer_order)
        if buyer_order is None:
            self.fail("Buyer order reference is missing")
        self.assertEqual(buyer_order.text, "PO123456")

    def test_empty_customer_reference_omits_buyer_order_reference(self) -> None:
        invoice = self.create_invoice()
        root = self.get_einvoice_xml_tree(invoice)

        buyer_order = root.find(
            ".//ram:ApplicableHeaderTradeAgreement/ram:BuyerOrderReferencedDocument",
            EN16931Validator().namespaces,
        )

        self.assertIsNone(buyer_order)

    def test_customer_contact_is_buyer_trade_contact(self) -> None:
        invoice = self.create_invoice(
            customer_contact_point="Finance approvals",
            customer_email="finance@example.test",
        )
        root = self.get_einvoice_xml_tree(invoice)

        contact_name = root.find(
            ".//ram:ApplicableHeaderTradeAgreement/ram:BuyerTradeParty/"
            "ram:DefinedTradeContact/ram:PersonName",
            EN16931Validator().namespaces,
        )
        contact_email = root.find(
            ".//ram:ApplicableHeaderTradeAgreement/ram:BuyerTradeParty/"
            "ram:DefinedTradeContact/ram:EmailURIUniversalCommunication/ram:URIID",
            EN16931Validator().namespaces,
        )

        self.assertIsNotNone(contact_name)
        self.assertIsNotNone(contact_email)
        if contact_name is None or contact_email is None:
            self.fail("Buyer trade contact is missing")
        self.assertEqual(contact_name.text, "Finance approvals")
        self.assertEqual(contact_email.text, "mailto:finance@example.test")

    def test_customer_email_is_buyer_trade_contact_email(self) -> None:
        invoice = self.create_invoice(customer_email="billing@example.test")
        root = self.get_einvoice_xml_tree(invoice)

        contact_email = root.find(
            ".//ram:ApplicableHeaderTradeAgreement/ram:BuyerTradeParty/"
            "ram:DefinedTradeContact/ram:EmailURIUniversalCommunication/ram:URIID",
            EN16931Validator().namespaces,
        )

        self.assertIsNotNone(contact_email)
        if contact_email is None:
            self.fail("Buyer trade contact e-mail is missing")
        self.assertEqual(contact_email.text, "mailto:billing@example.test")

    def test_empty_customer_contact_omits_buyer_trade_contact(self) -> None:
        invoice = self.create_invoice()
        root = self.get_einvoice_xml_tree(invoice)

        contact = root.find(
            ".//ram:ApplicableHeaderTradeAgreement/ram:BuyerTradeParty/"
            "ram:DefinedTradeContact",
            EN16931Validator().namespaces,
        )

        self.assertIsNone(contact)

    def test_customer_accounting_reference_is_line_trade_account(self) -> None:
        invoice = self.create_invoice(accounting_reference="COST-42")
        invoice.invoiceitem_set.create(description="Other item", unit_price=1000)
        root = self.get_einvoice_xml_tree(invoice)

        trade_accounts = root.findall(
            ".//ram:SpecifiedLineTradeSettlement/"
            "ram:ReceivableSpecifiedTradeAccountingAccount/ram:ID",
            EN16931Validator().namespaces,
        )

        self.assertEqual([account.text for account in trade_accounts], ["COST-42"] * 2)

    def test_empty_accounting_reference_omits_line_trade_account(self) -> None:
        invoice = self.create_invoice()
        root = self.get_einvoice_xml_tree(invoice)

        trade_account = root.find(
            ".//ram:SpecifiedLineTradeSettlement/"
            "ram:ReceivableSpecifiedTradeAccountingAccount",
            EN16931Validator().namespaces,
        )

        self.assertIsNone(trade_account)

    def test_customer_contact_point_is_rendered_on_invoice(self) -> None:
        invoice = self.create_invoice(customer_contact_point="Finance approvals")

        html = invoice.render_html()

        self.assertIn("Contact: Finance approvals", html)

    def test_pdf_addresses_wrap_without_overflow(self) -> None:
        """Keep issuer lines intact with both older and newer Pango versions."""
        invoice = self.create_invoice(kind=InvoiceKind.QUOTE, vat="DE123456789")
        cases = (
            ("name", "Example GmbH"),
            ("address", "42 Fictional Innovation Park, Example Road"),
            ("name", "International localization services " * 5),
            ("name", "W" * 200),
            ("address", "W" * 200),
            ("tax", "W" * 200),
        )
        for field, value in cases:
            with self.subTest(field=field, value=value):
                invoice.customer.name = "Example GmbH"
                invoice.customer.address = "Example street 42"
                invoice.customer.postcode = "424242"
                invoice.customer.city = "Example City"
                invoice.customer.tax = "HRB 123456"
                setattr(invoice.customer, field, value)

                document = render_pdf_document(html=invoice.render_html())

                self.assertEqual(len(document.pages), 1)
                contacts = next(
                    box
                    for box in document.pages[0]._page_box.descendants()  # pylint: disable=protected-access
                    if type(box).__name__ == "FlexBox"
                    and box.element.get("id") == "contacts"
                )
                customer, issuer = contacts.children
                self.assertLess(customer.position_x + customer.width, issuer.position_x)
                issuer_lines = [
                    box
                    for box in issuer.descendants()
                    if type(box).__name__ == "LineBox"
                ]
                self.assertEqual(len(issuer_lines), 6)
                self.assertIn(
                    "VAT ID: CZ21668027",
                    "".join(
                        getattr(box, "text", "")
                        for box in issuer_lines[-1].descendants()
                    ),
                )
                for address in (customer, issuer):
                    for box in address.descendants():
                        if type(box).__name__ == "LineBox":
                            self.assertGreaterEqual(box.position_x, address.position_x)
                            self.assertLessEqual(
                                box.position_x + box.width,
                                address.position_x + address.width + 0.1,
                            )

    @responses.activate
    def test_pdf_page_marker_is_added_only_for_multi_page_invoice(self) -> None:
        self.mock_requests()
        invoice = self.create_invoice(kind=InvoiceKind.QUOTE)

        with (
            patch(
                "weblate_web.invoices.models.count_pdf_pages",
                side_effect=[1, 2],
            ) as count_pdf_pages,
            patch("weblate_web.invoices.models.render_pdf") as render_pdf,
        ):
            invoice.generate_pdf()
            single_page_html = render_pdf.call_args.kwargs["html"]

            render_pdf.reset_mock()
            invoice.generate_pdf()
            multi_page_html = render_pdf.call_args.kwargs["html"]

        self.assertEqual(count_pdf_pages.call_count, 2)
        self.assertNotIn("with-page-marker", single_page_html)
        self.assertIn("with-page-marker", multi_page_html)

    def mock_requests(self) -> None:
        mock_vies()
        cnb_mock_rates()
        responses.add_passthru(
            "https://www.itb.ec.europa.eu/vitb/rest/invoice/api/validate"
        )
        if validator_url := os.environ.get("EINVOICE_VALIDATOR_URL"):
            responses.add_passthru(f"{validator_url}validate")

    @responses.activate
    def test_dates(self) -> None:
        self.mock_requests()
        invoice = self.create_invoice(vat="CZ8003280318")
        self.assertEqual(invoice.tax_date, invoice.issue_date)
        self.assertEqual(invoice.due_date, invoice.issue_date + timedelta(days=14))
        tax_date = date(2020, 10, 10)
        due_date = date(3030, 10, 10)
        invoice = self.create_invoice(
            vat="CZ8003280318", tax_date=tax_date, due_date=due_date
        )
        self.assertEqual(invoice.tax_date, tax_date)
        self.assertEqual(invoice.due_date, due_date)

    @responses.activate
    def test_total(self) -> None:
        self.mock_requests()
        invoice = self.create_invoice(vat="DE123456789")
        self.assertEqual(invoice.total_amount, 100)
        self.validate_invoice(invoice)

    @responses.activate
    def test_total_vat(self) -> None:
        self.mock_requests()
        invoice = self.create_invoice(vat_rate=21, customer_reference="PO123456")
        self.assertEqual(invoice.total_amount, 121)
        self.validate_invoice(invoice)

    def test_amounts_are_calculated_once(self) -> None:
        invoice = self.create_invoice(vat_rate=21)

        with patch.object(
            invoice,
            "_get_en_16931_amounts",
            wraps=invoice._get_en_16931_amounts,  # pylint: disable=protected-access
        ) as calculate_amounts:
            self.assertEqual(invoice.total_amount_no_vat, 100)
            self.assertEqual(invoice.total_vat, 21)
            self.assertEqual(invoice.total_amount, 121)

        calculate_amounts.assert_called_once_with()

    def test_half_up_vat_rounding_is_shared_by_all_formats(self) -> None:
        invoice = self.create_invoice(vat_rate=21, unit_price=Decimal("0.50"))

        self.assertEqual(invoice.total_amount_no_vat, Decimal("0.50"))
        self.assertEqual(invoice.total_vat, Decimal("0.11"))
        self.assertEqual(invoice.total_amount, Decimal("0.61"))
        self.assertIn("€0.11", invoice.render_html())

        einvoice = invoice.get_en_16931_xml()
        self.assertEqual(einvoice.tax_basis_total_amount.amount, Decimal("0.50"))
        self.assertEqual(einvoice.tax_total_amounts[0].amount, Decimal("0.11"))
        self.assertEqual(einvoice.grand_total_amount.amount, Decimal("0.61"))

        money_s3 = self.get_money_s3_xml_tree(invoice)
        self.assertEqual(money_s3.findtext(".//Valuty/SouhrnDPH/Zaklad22"), "0.50")
        self.assertEqual(money_s3.findtext(".//Valuty/SouhrnDPH/DPH22"), "0.11")
        self.assertEqual(money_s3.findtext(".//Valuty/Celkem"), "0.61")

    def test_linked_payment_does_not_change_invoice_amounts(self) -> None:
        invoice = self.create_invoice(
            vat_rate=21, unit_price=Decimal("50.00"), prepaid=True
        )
        Payment.objects.create(
            amount=60,
            amount_fixed=True,
            customer=invoice.customer,
            currency=Payment.CURRENCY_EUR,
            description="Legacy truncated payment",
            paid_invoice=invoice,
            state=Payment.PROCESSED,
        )

        self.assertEqual(invoice.total_amount_no_vat, Decimal("50.00"))
        self.assertEqual(invoice.total_vat, Decimal("10.50"))
        self.assertEqual(invoice.total_amount, Decimal("60.50"))
        xml = invoice.get_en_16931_xml_string().encode()
        validate_xml(xml, "FACTUR-X_EN16931")
        is_valid, errors, warnings = EN16931Validator().validate_bytes(xml)
        self.assertTrue(is_valid, errors)
        self.assertEqual(warnings, [])

    @responses.activate
    def test_total_vat_note(self) -> None:
        self.mock_requests()
        invoice = self.create_invoice(
            vat_rate=21, customer_reference="PO123456", customer_note="Test note\n" * 3
        )
        self.assertEqual(invoice.total_amount, 121)
        self.validate_invoice(invoice)

    @responses.activate
    def test_total_items(self) -> None:
        self.mock_requests()
        invoice = self.create_invoice()
        invoice.invoiceitem_set.create(
            description="Other item", unit_price=1000, quantity=4
        )
        self.assertEqual(invoice.total_amount, 4100)
        self.validate_invoice(invoice)

    @responses.activate
    def test_total_items_hours(self) -> None:
        self.mock_requests()
        invoice = self.create_invoice()
        invoice.invoiceitem_set.create(
            description="Other item",
            unit_price=1000,
            quantity=4,
            quantity_unit=QuantityUnit.HOURS,
        )
        self.assertEqual(invoice.total_amount, 4100)
        self.assertEqual(
            invoice.get_en_16931_xml().line_items[-1].billed_quantity[1],
            QuantityCode.HOUR,
        )
        self.validate_invoice(invoice)

    @responses.activate
    def test_total_items_hour(self) -> None:
        self.mock_requests()
        invoice = self.create_invoice()
        invoice.invoiceitem_set.create(
            description="Other item",
            unit_price=1000,
            quantity=1,
            quantity_unit=QuantityUnit.HOURS,
        )
        self.assertEqual(invoice.total_amount, 1100)
        self.validate_invoice(invoice)

    @responses.activate
    def test_discount(self) -> None:
        self.mock_requests()
        invoice = self.create_invoice(
            discount=Discount.objects.create(description="Test discount", percents=50)
        )
        self.assertEqual(invoice.total_amount, 50)
        self.validate_invoice(invoice)

    def test_legacy_discount_rounding_is_preserved(self) -> None:
        discount = Discount.objects.create(description="Legacy discount", percents=50)
        invoice = self.create_invoice(discount=discount, unit_price=Decimal(101))
        self.assertEqual(invoice.total_amount, Decimal("50.50"))

        invoice.calculation_version = InvoiceCalculationVersion.LEGACY
        invoice.save(update_fields=["calculation_version"])
        self.assertEqual(invoice.total_discount, Decimal(-50))
        self.assertEqual(invoice.total_amount_no_vat, Decimal(51))
        self.assertEqual(invoice.total_amount, Decimal(51))

        einvoice = invoice.get_en_16931_xml()
        allowance_total = einvoice.allowance_total_amount
        if allowance_total is None:
            self.fail("Legacy discount invoice has no allowance total")
        self.assertEqual(allowance_total.amount, Decimal(50))
        self.assertEqual(einvoice.tax_basis_total_amount.amount, Decimal(51))
        self.assertEqual(einvoice.grand_total_amount.amount, Decimal(51))

    def test_draft_migration_preserves_in_flight_calculation(self) -> None:
        in_flight = self.create_invoice(kind=InvoiceKind.DRAFT)
        convertible = self.create_invoice(kind=InvoiceKind.DRAFT)
        Invoice.objects.filter(pk__in=(in_flight.pk, convertible.pk)).update(
            calculation_version=InvoiceCalculationVersion.LEGACY
        )
        Payment.objects.create(
            amount=100,
            customer=in_flight.customer,
            description="In-flight draft",
            draft_invoice=in_flight,
            state=Payment.PENDING,
        )

        migration = import_module(
            "weblate_web.invoices.migrations.0003_invoice_calculation_version"
        )
        migration.use_current_calculation_for_drafts(apps, None)

        in_flight.refresh_from_db()
        convertible.refresh_from_db()
        self.assertEqual(
            in_flight.calculation_version, InvoiceCalculationVersion.LEGACY
        )
        self.assertEqual(
            convertible.calculation_version, InvoiceCalculationVersion.EN_16931
        )

    def test_duplicate_preserves_calculation_version(self) -> None:
        discount = Discount.objects.create(description="Proforma discount", percents=50)
        proforma = self.create_invoice(
            discount=discount,
            kind=InvoiceKind.PROFORMA,
            unit_price=Decimal(101),
        )
        proforma.calculation_version = InvoiceCalculationVersion.LEGACY
        proforma.save(update_fields=["calculation_version"])

        invoice = proforma.duplicate(
            kind=InvoiceKind.INVOICE,
            tax_date=proforma.tax_date,
        )

        self.assertEqual(invoice.calculation_version, InvoiceCalculationVersion.LEGACY)
        self.assertEqual(invoice.total_amount, Decimal(51))

    @responses.activate
    def test_discount_negative(self) -> None:
        self.mock_requests()
        invoice = self.create_invoice(
            discount=Discount.objects.create(description="Test discount", percents=50),
        )
        invoice.invoiceitem_set.create(description="Prepaid amount", unit_price=-10)
        self.assertEqual(invoice.total_amount, 40)
        self.validate_invoice(invoice)

    @responses.activate
    def test_discount_vat(self) -> None:
        self.mock_requests()
        invoice = self.create_invoice(
            discount=Discount.objects.create(description="Test discount", percents=50),
            vat_rate=21,
        )
        self.assertEqual(invoice.total_amount, Decimal("60.50"))
        self.validate_invoice(invoice)

    @responses.activate
    def test_refund(self) -> None:
        self.mock_requests()
        invoice = self.create_invoice(vat_rate=21, unit_price=-100, prepaid=True)
        self.assertEqual(invoice.total_amount, Decimal(-121))
        self.validate_invoice(invoice)

    @responses.activate
    def test_package(self) -> None:
        self.mock_requests()
        invoice = self.create_invoice_package()
        self.assertEqual(invoice.total_amount, Decimal(100))
        self.validate_invoice(invoice)

    @responses.activate
    def test_package_usd(self) -> None:
        self.mock_requests()
        invoice = self.create_invoice_package(currency=Currency.USD)
        self.assertEqual(
            invoice.total_amount,
            round(Decimal(100) * invoice.exchange_rate_eur * Decimal("1.1"), 0),
        )
        self.validate_invoice(invoice)

    @responses.activate
    def test_invoice_kinds(self) -> None:
        self.mock_requests()
        for kind in InvoiceKind.values:
            invoice = self.create_invoice(kind=InvoiceKind(kind))
            self.validate_invoice(invoice)

    @override("en")
    @override_settings(PAYMENT_DEBUG=True)
    @responses.activate
    def test_final_invoice_payment_skips_customer_revalidation(self) -> None:
        self.mock_requests()
        invoice = self.create_invoice_package()

        with patch.object(
            Customer,
            "prepayment_validation",
            side_effect=ValidationError("VIES unavailable"),
        ) as prepayment_validation:
            url = reverse("invoice-pay", kwargs={"pk": invoice.pk})
            response = self.client.post(url, follow=True)

        self.assertContains(response, "Payment Summary")
        self.assertContains(response, 'name="method"')
        prepayment_validation.assert_not_called()

    @override("en")
    @override_settings(PAYMENT_DEBUG=True)
    @responses.activate
    def test_pay_link(self) -> None:
        self.mock_requests()
        invoice = self.create_invoice(vat_rate=21)
        invoice.generate_files()
        link = invoice.get_payment_url()
        assert link is not None
        self.assertIn(f'href="{link}"', invoice.render_html())
        url = reverse("invoice-pay", kwargs={"pk": invoice.pk})

        client = Client(enforce_csrf_checks=True)
        response = client.get(link, follow=True)
        self.assertContains(response, "Continue to payment")
        self.assertContains(response, invoice.number)
        self.assertContains(response, "(including VAT)")
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        self.assertNotContains(response, "Billing information")
        self.assertFalse(invoice.draft_payment_set.exists())

        response = client.head(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"")
        self.assertEqual(client.options(url).status_code, 405)
        self.assertEqual(client.post(url).status_code, 403)
        self.assertFalse(invoice.draft_payment_set.exists())

        # Unauthenticated users can confirm and open a manually issued invoice payment.
        response = client.post(
            url, follow=True, HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value
        )
        self.assertContains(response, "Payment Summary")
        # Unauthenticated user should see note about terms
        self.assertContains(response, "By performing the payment, you accept our")
        self.assertNotContains(response, "Billing information")
        self.assertEqual(invoice.draft_payment_set.count(), 1)

        # The invoice payment capability does not permit editing its customer.
        payment = invoice.draft_payment_set.get()
        self.assertEqual(payment.state, Payment.NEW)
        self.assertEqual(payment.amount, invoice.total_amount)
        self.assertEqual(payment.extra["exclude_backends"], ["fio-bank"])
        self.assertRedirects(
            client.post(url, HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value),
            payment.get_absolute_url(),
            fetch_redirect_response=False,
        )
        with override("en"):
            customer_url = reverse("payment-customer", kwargs={"pk": payment.pk})
        original_name = invoice.customer.name
        self.assertEqual(self.client.get(customer_url).status_code, 404)
        self.assertEqual(
            self.client.post(
                customer_url,
                {
                    "name": "Unauthorized Customer",
                    "address": "Unauthorized address",
                    "city": "Unauthorized city",
                    "postcode": "12345",
                    "country": "CZ",
                },
            ).status_code,
            404,
        )
        invoice.customer.refresh_from_db()
        self.assertEqual(invoice.customer.name, original_name)

        # Signed-in payers can use the same payment.
        self.login()
        response = self.client.post(url, follow=True)
        self.assertContains(response, "Payment Summary")
        # Logged-in user should not see this
        self.assertNotContains(response, "By performing the payment, you accept our")
        self.assertNotContains(response, "Billing information")
        self.assertEqual(invoice.draft_payment_set.count(), 1)

        # Pay
        payment_url = payment.get_payment_url()
        self.client.post(payment_url, {"method": "pay"})

        # Ensure there is only a single invoice object now
        self.assertEqual(Invoice.objects.count(), 1)

    @override("en")
    @responses.activate
    def test_invoice_paid_after_opening_confirmation(self) -> None:
        self.mock_requests()
        invoice = self.create_invoice_package()
        url = reverse("invoice-pay", kwargs={"pk": invoice.pk})
        self.assertContains(self.client.get(url), "Continue to payment")

        payment = invoice.create_payment()
        payment.paid_invoice = invoice
        payment.state = Payment.ACCEPTED
        payment.save(update_fields=["paid_invoice", "state"])

        response = self.client.post(url, follow=True)
        self.assertRedirects(response, reverse("home"))
        self.assertContains(response, "This invoice has already been paid.")
        self.assertEqual(invoice.draft_payment_set.get().pk, payment.pk)
