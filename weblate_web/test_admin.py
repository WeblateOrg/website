from __future__ import annotations

from typing import cast
from unittest.mock import Mock, patch

from django.contrib import admin
from django.contrib.auth.models import Permission, User
from django.core.exceptions import ValidationError
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from weblate_web.admin import (
    PostAdmin,
    SubscriptionAdmin,
    SubscriptionPastPaymentAdmin,
    SubscriptionPastPaymentInline,
)
from weblate_web.admin_app import CustomAdminConfig
from weblate_web.admin_site import UserAutocompleteJsonView
from weblate_web.categories import ServiceCategory
from weblate_web.crm.models import Interaction
from weblate_web.invoices.admin import InvoiceAdmin
from weblate_web.invoices.forms import InvoiceAdminForm
from weblate_web.invoices.models import (
    Currency,
    Invoice,
    InvoiceItem,
    InvoiceKind,
)
from weblate_web.models import Post, Subscription, SubscriptionPastPayment
from weblate_web.payments.models import Customer, Payment


class AdminSiteTestCase(TestCase):
    """Tests for CustomAdminSite and UserAutocompleteJsonView."""

    def test_custom_admin_site_default_site(self) -> None:
        self.assertEqual(
            CustomAdminConfig.default_site,
            "weblate_web.admin_site.CustomAdminSite",
        )

    def test_user_autocomplete_serialize_user(self) -> None:
        user = User.objects.create_user(
            username="autocomplete_test",
            email="auto@example.com",
            first_name="John",
            last_name="Doe",
        )
        view = UserAutocompleteJsonView()
        result = view.serialize_result(user, "pk")
        self.assertEqual(result["text"], "John Doe <auto@example.com>")

    def test_user_autocomplete_serialize_non_user(self) -> None:
        customer = Customer.objects.create(
            name="Test Customer",
            address="Street 1",
            city="City",
            postcode="12345",
            country="cz",
            user_id=-1,
        )
        view = UserAutocompleteJsonView()
        result = view.serialize_result(customer, "pk")
        # Non-User objects should use default text (str representation)
        self.assertEqual(result["text"], str(customer))

    def test_custom_admin_site_autocomplete_view(self) -> None:
        User.objects.create_superuser(username="admin", email="admin@example.com")
        self.client.force_login(User.objects.get(username="admin"))
        response = self.client.get(
            "/admin/autocomplete/",
            {
                "app_label": "payments",
                "model_name": "customer",
                "field_name": "owners",
                "term": "admin",
            },
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        results = data.get("results", [])
        # Check that User results use the custom format
        self.assertGreater(len(results), 0)
        self.assertIn("<", results[0]["text"])

    def test_subscription_past_payment_admin_is_manageable(self) -> None:
        subscription_admin = admin.site._registry[Subscription]  # pylint: disable=protected-access
        past_payment_admin = admin.site._registry[SubscriptionPastPayment]  # pylint: disable=protected-access

        self.assertIsInstance(subscription_admin, SubscriptionAdmin)
        self.assertNotIn("past_payments", subscription_admin.autocomplete_fields)
        self.assertIn(SubscriptionPastPaymentInline, subscription_admin.inlines)
        self.assertIsInstance(past_payment_admin, SubscriptionPastPaymentAdmin)
        self.assertEqual(
            past_payment_admin.autocomplete_fields,
            ("subscription", "payment"),
        )


class PaymentAdminTestCase(TestCase):
    def setUp(self) -> None:
        self.client.force_login(User.objects.create_superuser(username="admin"))
        customer = Customer.objects.create(
            name="Test Customer",
            address="Street 1",
            city="City",
            postcode="12345",
            country="cz",
            user_id=-1,
        )
        self.previous = Payment.objects.create(
            customer=customer, description="Original payment", amount=10
        )
        self.payment = Payment.objects.create(
            customer=customer,
            description="Recurring payment",
            amount=10,
            repeat=self.previous,
        )

    def test_change_form_renders_only_selected_repeat(self) -> None:
        response = self.client.get(
            reverse("admin:payments_payment_change", args=[self.payment.pk])
        )
        self.assertContains(response, 'data-field-name="repeat"')
        self.assertContains(
            response,
            f'<option value="{self.previous.pk}" selected>{self.previous}</option>',
            html=True,
        )
        self.assertNotContains(response, f'<option value="{self.payment.pk}"')

    def test_repeat_autocomplete_search(self) -> None:
        for term in (str(self.previous.pk), self.previous.description):
            with self.subTest(term=term):
                response = self.client.get(
                    reverse("admin:autocomplete"),
                    {
                        "app_label": "payments",
                        "model_name": "payment",
                        "field_name": "repeat",
                        "term": term,
                    },
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.json()["results"],
                    [{"id": str(self.previous.pk), "text": str(self.previous)}],
                )


class PostAdminTestCase(TestCase):
    """Tests for PostAdmin.save_model() custom behavior."""

    def setUp(self) -> None:
        self.user = User.objects.create_superuser(
            username="admin", email="admin@example.com"
        )
        self.client.force_login(self.user)
        self.factory = RequestFactory()

    def test_save_model_auto_assigns_author(self) -> None:
        """When author is None, save_model should assign request.user."""
        post = Post(
            title="Test Post",
            slug="test-post",
            body="Test body",
            timestamp=timezone.now(),
        )
        request = self.factory.get("/")
        request.user = self.user

        post_admin = PostAdmin(Post, admin.site)
        post_admin.save_model(request, post, form=None, change=False)

        self.assertEqual(post.author, self.user)
        self.assertIsNotNone(post.pk)

    def test_save_model_preserves_existing_author(self) -> None:
        """When author is already set, save_model should not change it."""
        other_user = User.objects.create_user(
            username="other", email="other@example.com"
        )
        post = Post(
            title="Test Post 2",
            slug="test-post-2",
            body="Test body",
            timestamp=timezone.now(),
            author=other_user,
        )
        request = self.factory.get("/")
        request.user = self.user

        post_admin = PostAdmin(Post, admin.site)
        post_admin.save_model(request, post, form=None, change=True)

        self.assertEqual(post.author, other_user)


class InvoiceAdminTestCase(TestCase):
    """Tests for InvoiceAdmin custom methods."""

    def setUp(self) -> None:
        self.user = User.objects.create_superuser(
            username="admin", email="admin@example.com"
        )
        self.client.force_login(self.user)
        self.factory = RequestFactory()
        self.invoice_admin = InvoiceAdmin(Invoice, admin.site)

    def create_customer(self) -> Customer:
        return Customer.objects.create(
            name="Test Customer",
            address="Street 42",
            city="City",
            postcode="424242",
            country="cz",
            user_id=-1,
        )

    def create_invoice(
        self, kind: InvoiceKind = InvoiceKind.INVOICE, **kwargs
    ) -> Invoice:
        return Invoice.objects.create(
            customer=self.create_customer(),
            kind=kind,
            category=ServiceCategory.HOSTING,
            **kwargs,
        )

    def make_mock_form(self, invoice: Invoice):
        form = Mock()
        form.instance = invoice
        form.vat_validation_warning = None
        form.save_m2m = lambda: None
        return form

    def get_form_data(self, customer: Customer) -> dict[str, object]:
        return {
            "issue_date": timezone.localdate(),
            "kind": InvoiceKind.INVOICE,
            "category": ServiceCategory.HOSTING,
            "customer": customer.pk,
            "quote_status": 0,
            "vat_rate": 21,
            "currency": 0,
            "extra": "{}",
        }

    def test_add_form_blocks_failed_vat_validation(self) -> None:
        customer = self.create_customer()
        with patch.object(
            Customer,
            "validate_vat_for_issuance",
            side_effect=ValidationError("Invalid VAT"),
        ):
            form = InvoiceAdminForm(data=self.get_form_data(customer))
            is_valid = form.is_valid()

        self.assertFalse(is_valid)
        self.assertIn("customer", form.errors)

    def test_add_form_preserves_vat_outage_warning(self) -> None:
        customer = self.create_customer()
        warning = ValidationError("VIES unavailable", code="MS_UNAVAILABLE")
        with patch.object(Customer, "validate_vat_for_issuance", return_value=warning):
            form = InvoiceAdminForm(data=self.get_form_data(customer))
            is_valid = form.is_valid()

        self.assertTrue(is_valid, form.errors)
        self.assertIs(form.vat_validation_warning, warning)

    def login_staff(self, *permissions: str) -> User:
        user = User.objects.create_user(
            username="staff-" + "-".join(permissions), is_staff=True
        )
        for codename in permissions:
            user.user_permissions.add(
                Permission.objects.get(
                    content_type__app_label="invoices", codename=codename
                )
            )
        self.client.force_login(user)
        return user

    def change_data(self, item: InvoiceItem, price: int) -> dict[str, object]:
        return {
            **self.get_form_data(item.invoice.customer),
            "currency": Currency.USD,
            "invoiceitem_set-TOTAL_FORMS": 1,
            "invoiceitem_set-INITIAL_FORMS": 1,
            "invoiceitem_set-0-id": item.pk,
            "invoiceitem_set-0-description": item.description,
            "invoiceitem_set-0-quantity": item.quantity,
            "invoiceitem_set-0-quantity_unit": item.quantity_unit,
            "invoiceitem_set-0-unit_price": price,
        }

    @patch.object(Invoice, "generate_files")
    def test_invoice_change_requires_permission(self, generate_files: Mock) -> None:
        invoice = self.create_invoice()
        item = invoice.invoiceitem_set.create(description="Service", unit_price=100)
        url = reverse("admin:invoices_invoice_change", args=[invoice.pk])
        for permissions, status in (
            ((), 403),
            (("add_invoice",), 403),
            (("view_invoice",), 200),
            (("view_invoice", "change_invoiceitem"), 200),
        ):
            with self.subTest(permissions=permissions):
                self.login_staff(*permissions)
                response = self.client.get(url)
                self.assertEqual(response.status_code, status)
                if status == 200:
                    self.assertNotContains(response, 'name="_save"')
                    self.assertNotContains(response, 'name="currency"')
                response = self.client.post(url, self.change_data(item, 120))
                self.assertEqual(response.status_code, 403)
                invoice.refresh_from_db()
                item.refresh_from_db()
                self.assertEqual(invoice.currency, Currency.EUR)
                self.assertEqual(item.unit_price, 100)
                generate_files.assert_not_called()

    @patch.object(Invoice, "generate_files")
    def test_invoice_editor_can_save(self, generate_files: Mock) -> None:
        self.login_staff("change_invoice")
        invoice = self.create_invoice()
        url = reverse("admin:invoices_invoice_change", args=[invoice.pk])
        self.assertContains(self.client.get(url), 'name="_save"')
        data = self.get_form_data(invoice.customer)
        data["currency"] = Currency.USD
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        invoice.refresh_from_db()
        self.assertEqual(invoice.currency, Currency.USD)
        generate_files.assert_called_once()

    @patch.object(Invoice, "generate_files")
    def test_negative_invoice_requires_correction_permission(
        self, generate_files: Mock
    ) -> None:
        invoice = self.create_invoice()
        item = invoice.invoiceitem_set.create(description="Service", unit_price=100)
        url = reverse("admin:invoices_invoice_change", args=[invoice.pk])
        data = self.change_data(item, -100)
        self.login_staff("change_invoice", "change_invoiceitem")
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 403)
        invoice.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(invoice.currency, Currency.EUR)
        self.assertEqual(item.unit_price, 100)
        self.assertFalse(invoice.prepaid)
        generate_files.assert_not_called()

        self.login_staff(
            "change_invoice", "change_invoiceitem", "manage_invoice_corrections"
        )
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        invoice.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(invoice.currency, Currency.USD)
        self.assertEqual(item.unit_price, -100)
        self.assertTrue(invoice.prepaid)
        generate_files.assert_called_once()

    def test_invoice_editors_respect_lifecycle(self) -> None:
        credited = self.create_invoice(credited_amount=100)
        correction = self.create_invoice(correction_of=credited)
        quote = self.create_invoice(kind=InvoiceKind.QUOTE)
        self.create_invoice(parent=quote)
        editable = self.create_invoice(kind=InvoiceKind.DRAFT)
        request = self.factory.get("/")
        for user in (
            self.user,
            self.login_staff("view_invoice", "change_invoice", "delete_invoice"),
        ):
            with self.subTest(user=user):
                request.user = user
                self.assertTrue(
                    self.invoice_admin.has_change_permission(request, editable)
                )
                self.assertFalse(
                    self.invoice_admin.has_delete_permission(request, editable)
                )
                for invoice in (credited, correction, quote):
                    self.assertFalse(
                        self.invoice_admin.has_change_permission(request, invoice)
                    )

    def test_has_delete_permission_always_false(self) -> None:
        request = self.factory.get("/")
        request.user = self.user
        invoice = self.create_invoice()
        self.assertFalse(self.invoice_admin.has_delete_permission(request, invoice))
        self.assertFalse(self.invoice_admin.has_delete_permission(request))

    def test_has_change_permission_no_obj(self) -> None:
        request = self.factory.get("/")
        request.user = self.user
        self.assertFalse(self.invoice_admin.has_change_permission(request, obj=None))

    def test_has_change_permission_editable(self) -> None:
        request = self.factory.get("/")
        request.user = self.user
        invoice = self.create_invoice()
        # A current-month invoice should be editable
        self.assertEqual(
            self.invoice_admin.has_change_permission(request, invoice),
            invoice.is_editable(),
        )

    def test_has_change_permission_draft(self) -> None:
        request = self.factory.get("/")
        request.user = self.user
        invoice = self.create_invoice(kind=InvoiceKind.DRAFT)
        # A draft with no children should be editable
        self.assertTrue(self.invoice_admin.has_change_permission(request, invoice))

    def test_get_readonly_fields_no_obj(self) -> None:
        request = self.factory.get("/")
        request.user = self.user
        fields = self.invoice_admin.get_readonly_fields(request, obj=None)
        self.assertIn("number", fields)
        self.assertIn("prepaid", fields)
        self.assertNotIn("kind", fields)
        self.assertNotIn("issue_date", fields)

    def test_get_readonly_fields_with_obj(self) -> None:
        request = self.factory.get("/")
        request.user = self.user
        invoice = self.create_invoice()
        fields = self.invoice_admin.get_readonly_fields(request, obj=invoice)
        self.assertIn("number", fields)
        self.assertIn("prepaid", fields)
        self.assertIn("kind", fields)
        self.assertIn("issue_date", fields)

    def test_view_on_site_invoice(self) -> None:
        invoice = self.create_invoice(kind=InvoiceKind.INVOICE)
        url = self.invoice_admin.view_on_site(invoice)
        self.assertIsNotNone(url)
        self.assertIn(str(invoice.pk), cast("str", url))

    def test_view_on_site_draft(self) -> None:
        invoice = self.create_invoice(kind=InvoiceKind.DRAFT)
        url = self.invoice_admin.view_on_site(invoice)
        # Draft invoices have no PDF, so no download URL
        self.assertIsNone(url)

    @patch.object(Invoice, "generate_files")
    def test_save_related_non_draft(self, mock_generate) -> None:
        """save_related should call generate_files for non-draft invoices."""
        invoice = self.create_invoice(kind=InvoiceKind.INVOICE)
        invoice.invoiceitem_set.create(description="Test item", unit_price=100)

        request = self.factory.get("/")
        request.user = self.user

        form = self.make_mock_form(invoice)
        self.invoice_admin.save_related(request, form, formsets=[], change=True)

        mock_generate.assert_called_once()

    @patch.object(Invoice, "generate_files")
    def test_save_related_draft(self, mock_generate) -> None:
        """save_related should NOT call generate_files for draft invoices."""
        invoice = self.create_invoice(kind=InvoiceKind.DRAFT)
        invoice.invoiceitem_set.create(description="Test item", unit_price=100)

        request = self.factory.get("/")
        request.user = self.user

        form = self.make_mock_form(invoice)
        self.invoice_admin.save_related(request, form, formsets=[], change=True)

        mock_generate.assert_not_called()

    @patch.object(Invoice, "generate_files")
    def test_save_related_negative_amount_sets_prepaid(self, mock_generate) -> None:
        """save_related should set prepaid=True for negative amounts (refunds)."""
        invoice = self.create_invoice(kind=InvoiceKind.INVOICE)
        invoice.invoiceitem_set.create(description="Refund", unit_price=-100)

        request = self.factory.get("/")
        request.user = self.user

        form = self.make_mock_form(invoice)
        self.invoice_admin.save_related(request, form, formsets=[], change=True)

        invoice.refresh_from_db()
        self.assertTrue(invoice.prepaid)
        mock_generate.assert_called_once()

    @patch.object(Invoice, "generate_files")
    def test_save_related_positive_amount_no_prepaid(self, mock_generate) -> None:
        """save_related should not set prepaid for positive amounts."""
        invoice = self.create_invoice(kind=InvoiceKind.INVOICE)
        invoice.invoiceitem_set.create(description="Service", unit_price=100)

        request = self.factory.get("/")
        request.user = self.user

        form = self.make_mock_form(invoice)
        self.invoice_admin.save_related(request, form, formsets=[], change=True)

        invoice.refresh_from_db()
        self.assertFalse(invoice.prepaid)
        mock_generate.assert_called_once()

    @patch.object(Invoice, "generate_files")
    def test_save_related_records_vat_outage(self, mock_generate) -> None:
        invoice = self.create_invoice(kind=InvoiceKind.INVOICE)
        invoice.invoiceitem_set.create(description="Service", unit_price=100)
        invoice.customer.vat = "DE136695976"
        invoice.customer.vat_validated = timezone.now()

        request = self.factory.get("/")
        request.user = self.user
        form = self.make_mock_form(invoice)
        form.vat_validation_warning = ValidationError(
            "VIES unavailable", code="MS_UNAVAILABLE"
        )

        with patch.object(self.invoice_admin, "message_user") as message_user:
            self.invoice_admin.save_related(request, form, formsets=[], change=False)

        interaction = Interaction.objects.get(customer=invoice.customer)
        self.assertEqual(interaction.origin, Interaction.Origin.VIES)
        self.assertEqual(interaction.summary, Interaction.VIES_OUTAGE_INVOICE_ISSUED)
        self.assertEqual(interaction.content, "")
        self.assertEqual(interaction.details["invoice"], invoice.number)
        self.assertEqual(interaction.details["vat"], "DE136695976")
        self.assertTrue(interaction.details["stale_validation_used"])
        self.assertNotIn("message", interaction.details)
        self.assertEqual(interaction.user, self.user)
        message_user.assert_called_once()
        mock_generate.assert_called_once()
