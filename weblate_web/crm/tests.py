from collections import UserList
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from smtplib import SMTPRecipientsRefused
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree  # ruff:ignore[suspicious-xml-etree-import]

import requests
import responses
from django.conf import settings
from django.contrib.auth.models import Permission, User
from django.contrib.messages import get_messages
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import SuspiciousFileOperation, ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.core.management.base import OutputWrapper
from django.core.signing import dumps, loads
from django.db import DatabaseError
from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase
from django.test.utils import override_settings
from django.urls import reverse
from django.utils import formats, timezone
from django.views.debug import ExceptionReporter

from weblate_web.categories import ServiceCategory
from weblate_web.crm.hosted import USER_ENSURE_RESPONSE_SALT, USER_ENSURE_SALT
from weblate_web.crm.models import Interaction, ZammadSyncLog
from weblate_web.crm.renewals import reconcile_renewal_follow_ups
from weblate_web.crm.views import IncomeView, ServiceListView
from weblate_web.crm.workqueue import get_unpaid_invoice_queryset
from weblate_web.exchange_rates import ExchangeRates
from weblate_web.invoices.models import (
    Currency,
    Discount,
    HostedRenewalValidationError,
    Invoice,
    InvoiceKind,
    QuoteStatus,
)
from weblate_web.management.commands.zammad_sync import Command as ZammadSyncCommand
from weblate_web.management.commands.zammad_sync import InvalidSubscriptionError
from weblate_web.models import (
    HostedIdentity,
    Package,
    Service,
    ServiceKind,
    get_donation_package,
)
from weblate_web.payments.backends import DebugPay, FioBank, PaymentMethodUnavailable
from weblate_web.payments.models import (
    Customer,
    CustomerFollowUp,
    CustomerOwnerInvitation,
    Payment,
)
from weblate_web.payments.utils import InvoiceEmailFormat
from weblate_web.tests import TEST_CUSTOMER, cnb_mock_rates
from weblate_web.utils import HOSTED_ORIGIN
from weblate_web.zammad import create_dedicated_hosting_ticket, get_zammad_client

TEST_PAYMENT_SECRET = "secret"  # ruff:ignore[hardcoded-password-string]
TEST_ZAMMAD_TOKEN = "test-token"  # ruff:ignore[hardcoded-password-string]


class BaseCRMTestCase(TestCase):
    def create_customer(
        self, name: str = "TEST CUSTOMER", end_client: str = ""
    ) -> Customer:
        return Customer.objects.create(
            user_id=-1,
            name=name,
            end_client=end_client,
            address=TEST_CUSTOMER["address"],
            city=TEST_CUSTOMER["city"],
            postcode=TEST_CUSTOMER["postcode"],
            # Use non-EU country to avoid VAT on generated invoices
            country="US",
        )

    @staticmethod
    def create_followup(
        customer: Customer,
        *,
        follow_up_at=None,
        note: str = "",
        followup_type: CustomerFollowUp.Type = CustomerFollowUp.Type.MANUAL,
    ) -> CustomerFollowUp:
        if follow_up_at is None:
            follow_up_at = timezone.now()
        return CustomerFollowUp.objects.create(
            customer=customer,
            follow_up_at=follow_up_at,
            note=note,
            type=followup_type,
        )

    def create_readonly_customer_user(self) -> User:
        user = User.objects.create_user(
            username="readonly", email="readonly@example.com", is_staff=True
        )
        user.user_permissions.add(
            Permission.objects.get(
                codename="view_customer",
                content_type__app_label="payments",
                content_type__model="customer",
            )
        )
        self.assertTrue(user.has_perm("payments.view_customer"))
        self.assertFalse(user.has_perm("payments.change_customer"))
        return user


class CRMInvoiceDeliveryTestCase(BaseCRMTestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_superuser(username="delivery-admin")
        self.client.force_login(self.user)

    def test_staff_with_view_permission_cannot_send_invoice(self) -> None:
        user = User.objects.create_user(username="invoice-viewer", is_staff=True)
        user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="invoices", codename="view_invoice"
            )
        )
        self.client.force_login(user)
        invoice = Invoice.objects.create(
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            customer=self.create_customer(),
        )
        url = invoice.get_absolute_url()
        self.assertNotContains(self.client.get(url), 'name="send_invoice"')
        response = self.client.post(
            url,
            {"send_invoice": "1", "recipient": "ap@example.com", "attachment": "pdf"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(mail.outbox, [])

    @override_settings(STATIC_ROOT=Path(__file__).resolve().parents[1] / "static")
    def test_invoice_delivery_sends_only_the_selected_attachment(self) -> None:
        invoice = Invoice.objects.create(
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            customer=self.create_customer(),
        )
        url = invoice.get_absolute_url()
        recipient = "invoice-intake@straße.example"
        smtp_recipient = "invoice-intake@xn--strae-oqa.example"
        with (
            TemporaryDirectory() as directory,
            override_settings(INVOICES_PATH=Path(directory)),
        ):
            invoice.path.write_bytes(b"%PDF-invoice")
            invoice.en_16931_xml_path.write_bytes(b"<invoice />")
            response = self.client.get(url)
            self.assertContains(
                response, reverse("invoice-xml", kwargs={"pk": invoice.pk})
            )
            self.assertContains(response, "This form sends invoices by email only.")
            form = response.context["delivery_form"]
            self.assertEqual(form["attachment"].value(), InvoiceEmailFormat.BOTH)
            invoice.customer.invoice_email_format = InvoiceEmailFormat.XML
            invoice.customer.save(update_fields=["invoice_email_format"])
            form = self.client.get(url).context["delivery_form"]
            self.assertEqual(form["attachment"].value(), InvoiceEmailFormat.XML)
            pdf = (invoice.filename, invoice.path.read_bytes(), "application/pdf")
            xml = (
                invoice.en_16931_xml_path.name,
                invoice.en_16931_xml_path.read_bytes(),
                "application/xml",
            )
            for file_format, attachments in (
                (InvoiceEmailFormat.PDF, [pdf]),
                (InvoiceEmailFormat.XML, [xml]),
                (InvoiceEmailFormat.BOTH, [pdf, xml]),
            ):
                with self.subTest(file_format=file_format):
                    response = self.client.post(
                        url,
                        {
                            "send_invoice": "1",
                            "recipient": recipient,
                            "attachment": file_format,
                        },
                    )
                    self.assertRedirects(response, url, fetch_redirect_response=False)
                    message = mail.outbox[-1]
                    self.assertEqual(message.to, [smtp_recipient])
                    self.assertEqual(message.attachments, attachments)
            invoice.customer.refresh_from_db()
            self.assertEqual(
                invoice.customer.invoice_email_format, InvoiceEmailFormat.XML
            )
            invoice.en_16931_xml_path.unlink()
            response = self.client.get(url)
            self.assertContains(response, "XML is unavailable for this invoice.")
            self.assertEqual(
                response.context["delivery_form"]["attachment"].value(), ""
            )
            response = self.client.post(
                url, {"send_invoice": "1", "recipient": recipient, "attachment": "xml"}
            )
            self.assertContains(response, "Select a valid choice")
            self.assertEqual(len(mail.outbox), 3)

        self.assertEqual(
            invoice.customer.interaction_set.filter(user=self.user).count(), 3
        )

    @override_settings(STATIC_ROOT=Path(__file__).resolve().parents[1] / "static")
    def test_invoice_delivery_errors_do_not_send_or_log_recipient(self) -> None:
        invoice = Invoice.objects.create(
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            customer=self.create_customer(),
        )
        url = invoice.get_absolute_url()
        recipient = "invoice-intake@example.com"
        data = {"send_invoice": "1", "recipient": recipient, "attachment": "both"}
        with (
            TemporaryDirectory() as directory,
            override_settings(INVOICES_PATH=Path(directory)),
        ):
            invoice.path.write_bytes(b"%PDF-invoice")
            invoice.en_16931_xml_path.write_bytes(b"<invoice />")
            read_bytes = Path.read_bytes
            for unreadable in (invoice.path, invoice.en_16931_xml_path):

                def read_attachment(path: Path, unreadable: Path = unreadable) -> bytes:
                    if path == unreadable:
                        raise PermissionError
                    return read_bytes(path)

                with (
                    self.subTest(unreadable=unreadable.name),
                    patch.object(Path, "read_bytes", read_attachment),
                    self.assertLogs("weblate_web.crm.views", level="ERROR") as logs,
                ):
                    response = self.client.post(url, data, follow=True)
                    self.assertContains(
                        response, "Could not confirm that the email was sent"
                    )
                    self.assertIn("PermissionError", logs.output[0])

            error = SMTPRecipientsRefused({recipient: (550, b"Mailbox rejected")})
            with (
                patch(
                    "weblate_web.payments.utils.NotificationEmail.send",
                    side_effect=error,
                ),
                self.assertLogs("weblate_web.crm.views", level="ERROR") as logs,
            ):
                response = self.client.post(url, data, follow=True)
            self.assertContains(response, "Could not confirm that the email was sent")
            self.assertIn("SMTPRecipientsRefused", logs.output[0])
            self.assertNotIn(recipient, logs.output[0])
            self.assertIsNone(logs.records[0].exc_info)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(invoice.customer.interaction_set.exists())

    @override_settings(
        ADMINS=[("Admin", "admin@example.invalid")],
        COMPRESS_ENABLED=False,
        DEBUG=False,
        STATIC_ROOT=Path(__file__).resolve().parents[1] / "static",
    )
    def test_invoice_delivery_redacts_recipient_in_django_error_reports(self) -> None:
        invoice = Invoice.objects.create(
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            customer=self.create_customer(),
        )
        recipient = "invoice-intake@straße.example"
        smtp_recipient = "invoice-intake@xn--strae-oqa.example"
        self.client.raise_request_exception = False
        with (
            TemporaryDirectory() as directory,
            override_settings(INVOICES_PATH=Path(directory)),
            patch.object(
                Interaction,
                "save",
                autospec=True,
                side_effect=DatabaseError("Could not save invoice interaction"),
            ),
        ):
            invoice.path.write_bytes(b"%PDF-invoice")
            response = self.client.post(
                invoice.get_absolute_url(),
                {"send_invoice": "1", "recipient": recipient, "attachment": "pdf"},
            )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(mail.outbox[0].to, [smtp_recipient])
        admin_reports = [
            message.body
            for message in mail.outbox
            if message.to == ["admin@example.invalid"]
        ]
        self.assertTrue(admin_reports)
        for report in admin_reports:
            self.assertIn("Could not save invoice interaction", report)
        exc_info = getattr(response, "exc_info", None)
        assert exc_info is not None
        reporter = ExceptionReporter(response.wsgi_request, *exc_info)
        html_report = reporter.get_traceback_html()
        self.assertIn("notification_recipients", html_report)
        for report in (*admin_reports, html_report):
            self.assertNotIn(recipient, report)
            self.assertNotIn(smtp_recipient, report)


class CRMInvoiceSearchTestCase(BaseCRMTestCase):
    user: User

    def setUp(self):
        self.user = User.objects.create_superuser(
            username="admin", email="admin@example.com"
        )
        self.client.force_login(self.user)

    def create_search_invoice(
        self,
        *,
        customer_name: str,
        description: str,
        customer_email: str = "",
        kind: InvoiceKind = InvoiceKind.INVOICE,
        issue_date: date | None = None,
    ) -> Invoice:
        customer = self.create_customer(customer_name)
        if customer_email:
            customer.email = customer_email
            customer.save(update_fields=["email"])
        invoice = Invoice(
            kind=kind,
            category=ServiceCategory.HOSTING,
            customer=customer,
            currency=Currency.EUR,
        )
        if issue_date is not None:
            invoice.issue_date = issue_date
        invoice.save()
        invoice.invoiceitem_set.create(
            description=description, quantity=1, unit_price=Decimal(100)
        )
        invoice.refresh_from_db()
        return invoice

    def test_list_filter_tabs(self):
        groups = {
            "customer": ("all", "active", "followups"),
            "invoice": ("invoice", "unpaid", "quote", "stale", "all"),
            "service": (
                "all",
                "expired",
                "hosted",
                "dedicated",
                "basic",
                "extended",
                "premium",
            ),
        }
        for group, kinds in groups.items():
            for kind in kinds:
                with self.subTest(group=group, kind=kind):
                    response = self.client.get(
                        reverse(f"crm:{group}-list", kwargs={"kind": kind})
                    )
                    tabs = response.context["filter_tabs"]
                    self.assertEqual(len(tabs), len(kinds))
                    self.assertEqual(sum(tab["active"] for tab in tabs), 1)
                    self.assertContains(response, 'aria-current="page"', count=1)
                    for tab, target in zip(tabs, kinds, strict=True):
                        self.assertEqual(
                            tab["url"],
                            reverse(f"crm:{group}-list", kwargs={"kind": target}),
                        )
                        self.assertEqual(tab["active"], target == kind)

    def test_filter_tabs_preserve_search_and_reset_page(self):
        query = "Acme & partners + / café"
        for group in ("customer", "invoice"):
            with self.subTest(group=group):
                response = self.client.get(
                    reverse(f"crm:{group}-list", kwargs={"kind": "all"}),
                    {"q": query, "page": "1"},
                )
                for tab in response.context["filter_tabs"]:
                    self.assertEqual(
                        parse_qs(urlsplit(tab["url"]).query), {"q": [query]}
                    )
                    target = self.client.get(tab["url"])
                    self.assertEqual(target.context["query"], query)
                    self.assertEqual(list(target.context["object_list"]), [])

    def test_dashboard_filter_shortcuts_and_permissions(self):
        shortcuts = (
            ("customer", "followups"),
            ("invoice", "stale"),
            ("invoice", "all"),
        )
        response = self.client.get(reverse("crm:index"))
        for group, kind in shortcuts:
            self.assertContains(
                response, reverse(f"crm:{group}-list", kwargs={"kind": kind})
            )
        self.client.force_login(self.create_readonly_customer_user())
        response = self.client.get(reverse("crm:index"))
        self.assertContains(
            response, reverse("crm:customer-list", kwargs={"kind": "followups"})
        )
        for kind in ("stale", "all"):
            url = reverse("crm:invoice-list", kwargs={"kind": kind})
            self.assertNotContains(response, url)
            self.assertEqual(self.client.get(url).status_code, 403)

    def test_stale_quote_list(self):
        cutoff = timezone.localdate() - timedelta(days=14)
        quotes = []
        for days, status, converted in (
            (0, QuoteStatus.OPEN, False),
            (-1, QuoteStatus.OPEN, False),
            (1, QuoteStatus.OPEN, False),
            (0, QuoteStatus.ARCHIVED, False),
            (0, QuoteStatus.OPEN, True),
        ):
            quote = self.create_search_invoice(
                customer_name="Stale quote customer",
                description="Renewal offer",
                kind=InvoiceKind.QUOTE,
                issue_date=cutoff + timedelta(days=days),
            )
            if status != QuoteStatus.OPEN:
                quote.quote_status = status
                quote.save(update_fields=["quote_status"])
            if converted:
                Invoice.objects.create(
                    customer=quote.customer,
                    parent=quote,
                    kind=InvoiceKind.INVOICE,
                    category=ServiceCategory.HOSTING,
                    currency=Currency.EUR,
                )
            quotes.append(quote)
        url = reverse("crm:invoice-list", kwargs={"kind": "stale"})
        response = self.client.get(url, {"q": "Renewal offer"})
        self.assertEqual(set(response.context["object_list"]), set(quotes[:2]))
        self.assertTrue(
            all(
                not quote.has_child_invoice for quote in response.context["object_list"]
            )
        )
        response = self.client.get(url, {"q": "unrelated"})
        self.assertEqual(list(response.context["object_list"]), [])

    def test_invoice_search(self):
        invoice = self.create_search_invoice(
            customer_name="Acme Search Customer",
            customer_email="billing-search@example.com",
            description="Hosted invoice search item",
        )
        other_invoice = self.create_search_invoice(
            customer_name="Other Customer",
            customer_email="other@example.com",
            description="Consulting invoice item",
        )

        list_url = reverse("crm:invoice-list", kwargs={"kind": "all"})
        response = self.client.get(list_url)
        self.assertContains(response, invoice.number)
        self.assertContains(response, other_invoice.number)
        self.assertContains(response, 'type="search"')

        searches = (
            invoice.number,
            "acme search",
            "billing-search@example.com",
            "hosted invoice search",
        )
        for query in searches:
            with self.subTest(query=query):
                response = self.client.get(list_url, {"q": query})

                self.assertEqual(response.context["query"], query)
                self.assertContains(response, invoice.number)
                self.assertNotContains(response, other_invoice.number)

    def test_invoice_search_deduplicates_line_item_matches(self):
        invoice = self.create_search_invoice(
            customer_name="Repeated Item Customer",
            description="Repeated support item",
        )
        invoice.invoiceitem_set.create(
            description="Repeated support item follow-up",
            quantity=1,
            unit_price=Decimal(50),
        )

        response = self.client.get(
            reverse("crm:invoice-list", kwargs={"kind": "all"}),
            {"q": "Repeated support item"},
        )

        self.assertContains(response, invoice.number, count=1)

    def test_invoice_search_keeps_kind_filter(self):
        invoice = self.create_search_invoice(
            customer_name="Shared Search Customer",
            description="Shared search invoice",
        )
        quote = self.create_search_invoice(
            customer_name="Shared Search Customer",
            description="Shared search quote",
            kind=InvoiceKind.QUOTE,
        )

        response = self.client.get(
            reverse("crm:invoice-list", kwargs={"kind": "quote"}),
            {"q": "Shared Search Customer"},
        )

        self.assertContains(response, quote.number)
        self.assertNotContains(response, invoice.number)

        response = self.client.get(
            reverse("crm:invoice-list", kwargs={"kind": "invoice"}),
            {"q": "Shared Search Customer"},
        )

        self.assertContains(response, invoice.number)
        self.assertNotContains(response, quote.number)

    def test_invoice_list_shows_quote_status_badges(self):
        open_quote = self.create_search_invoice(
            customer_name="Open Quote Customer",
            description="Open quote badge",
            kind=InvoiceKind.QUOTE,
        )
        closed_quote = self.create_search_invoice(
            customer_name="Closed Quote Customer",
            description="Closed quote badge",
            kind=InvoiceKind.QUOTE,
        )
        closed_quote.quote_status = QuoteStatus.SUPERSEDED
        closed_quote.save(update_fields=["quote_status"])
        converted_quote = self.create_search_invoice(
            customer_name="Converted Quote Customer",
            description="Converted quote badge",
            kind=InvoiceKind.QUOTE,
        )
        converted_invoice = Invoice.objects.create(
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            customer=converted_quote.customer,
            currency=Currency.EUR,
            parent=converted_quote,
        )
        converted_invoice.invoiceitem_set.create(
            description="Converted quote invoice", quantity=1, unit_price=Decimal(100)
        )

        response = self.client.get(
            reverse("crm:invoice-list", kwargs={"kind": "quote"})
        )

        self.assertContains(response, open_quote.number)
        self.assertContains(response, closed_quote.number)
        self.assertContains(response, converted_quote.number)
        self.assertContains(
            response,
            '<span class="crm-badge crm-badge--warning">Open</span>',
            html=True,
        )
        self.assertContains(
            response,
            '<span class="crm-badge crm-badge--muted">Superseded</span>',
            html=True,
        )
        self.assertContains(
            response,
            '<span class="crm-badge crm-badge--success">Converted</span>',
            html=True,
        )

    def test_invoice_status_badge_reuses_payment_lookup(self):
        invoice = self.create_search_invoice(
            customer_name="Badge Query Customer",
            description="Invoice badge query",
        )

        with self.assertNumQueries(1):
            self.assertEqual(invoice.status_badge_label, "Unpaid")
            self.assertEqual(invoice.status_badge_class, "warning")
            self.assertTrue(invoice.show_status_due_date)


class CRMFollowUpTestCase(BaseCRMTestCase):
    user: User

    def setUp(self):
        self.user = User.objects.create_superuser(
            username="admin", email="admin@example.com"
        )
        self.client.force_login(self.user)

    def test_customer_follow_up_querysets(self):
        due = self.create_customer("DUE CUSTOMER")
        upcoming = self.create_customer("UPCOMING CUSTOMER")
        without_follow_up = self.create_customer("NO FOLLOW-UP CUSTOMER")
        due_followup = self.create_followup(
            due, follow_up_at=timezone.now() - timedelta(hours=1)
        )
        upcoming_followup = self.create_followup(
            upcoming, follow_up_at=timezone.now() + timedelta(days=1)
        )

        self.assertEqual(
            list(CustomerFollowUp.objects.order()), [due_followup, upcoming_followup]
        )
        self.assertEqual(list(CustomerFollowUp.objects.due()), [due_followup])
        self.assertEqual(list(CustomerFollowUp.objects.upcoming()), [upcoming_followup])
        self.assertFalse(without_follow_up.followups.exists())

    def test_customer_merge_carries_source_follow_up(self):
        target = self.create_customer("TARGET CUSTOMER")
        source = self.create_customer("SOURCE CUSTOMER")
        source_followup = self.create_followup(
            source,
            follow_up_at=timezone.now() + timedelta(days=1),
            note="Send renewal quote",
        )

        target.merge(source, user=self.user)

        target.refresh_from_db()
        self.assertFalse(Customer.objects.filter(pk=source.pk).exists())
        followup = target.followups.get(pk=source_followup.pk)
        self.assertEqual(followup.note, "Send renewal quote")
        self.assertEqual(list(CustomerFollowUp.objects.order()), [followup])

    def test_customer_merge_carries_all_follow_ups(self):
        target = self.create_customer("TARGET CUSTOMER")
        source = self.create_customer("SOURCE CUSTOMER")
        target_followup = self.create_followup(
            target,
            follow_up_at=timezone.now() + timedelta(hours=1),
            note="Call accounting",
        )
        source_followup = self.create_followup(
            source,
            follow_up_at=timezone.now() + timedelta(days=1),
            note="Send renewal quote",
        )

        target.merge(source, user=self.user)

        target.refresh_from_db()
        self.assertEqual(
            set(target.followups.values_list("pk", flat=True)),
            {target_followup.pk, source_followup.pk},
        )

    def test_customer_follow_up_list(self):
        due = self.create_customer("DUE CUSTOMER")
        upcoming = self.create_customer("UPCOMING CUSTOMER")
        without_follow_up = self.create_customer("NO FOLLOW-UP CUSTOMER")
        self.create_followup(
            due,
            follow_up_at=timezone.now() - timedelta(hours=1),
            note="Send renewal quote",
        )
        self.create_followup(
            upcoming,
            follow_up_at=timezone.now() + timedelta(days=1),
            note="Check payment",
        )

        response = self.client.get(
            reverse("crm:customer-list", kwargs={"kind": "followups"})
        )

        self.assertContains(response, due.name)
        self.assertContains(response, upcoming.name)
        self.assertContains(response, "Send renewal quote")
        self.assertContains(response, "Check payment")
        self.assertNotContains(response, without_follow_up.name)

    def test_dashboard_shows_customer_follow_ups(self):
        due = self.create_customer("DUE CUSTOMER")
        self.create_followup(
            due,
            follow_up_at=timezone.now() - timedelta(hours=1),
            note="Send renewal quote",
        )

        response = self.client.get(reverse("crm:index"))

        self.assertContains(response, "Today")
        self.assertContains(response, due.name)
        self.assertContains(response, "Send renewal quote")

    def test_customer_detail_renders_follow_up_form(self):
        customer = self.create_customer()

        response = self.client.get(customer.get_absolute_url())

        self.assertContains(response, 'name="follow_up_at"')
        self.assertContains(response, "Save follow-up")

    def test_customer_detail_hides_follow_up_form_for_readonly_staff(self):
        customer = self.create_customer()
        self.client.force_login(self.create_readonly_customer_user())

        response = self.client.get(customer.get_absolute_url())

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="set_follow_up"')

    def test_customer_detail_rejects_follow_up_for_readonly_staff(self):
        customer = self.create_customer()
        self.client.force_login(self.create_readonly_customer_user())

        response = self.client.post(
            customer.get_absolute_url(),
            {
                "set_follow_up": "1",
                "follow_up_at": "2026-07-06T10:00",
                "follow_up_note": "Send quote",
            },
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(customer.followups.exists())

    def test_customer_detail_rejects_clear_follow_up_for_readonly_staff(self):
        customer = self.create_customer()
        followup = self.create_followup(customer)
        self.client.force_login(self.create_readonly_customer_user())

        response = self.client.post(
            customer.get_absolute_url(),
            {"clear_follow_up": "1", "follow_up": followup.pk},
        )

        self.assertEqual(response.status_code, 403)
        self.assertTrue(CustomerFollowUp.objects.filter(pk=followup.pk).exists())
        self.assertFalse(Interaction.objects.filter(customer=customer).exists())

    def test_customer_detail_sets_follow_up(self):
        customer = self.create_customer()
        follow_up_at = (timezone.now() + timedelta(days=1)).replace(
            second=0, microsecond=0
        )
        form_value = timezone.localtime(follow_up_at).strftime("%Y-%m-%dT%H:%M")

        response = self.client.post(
            customer.get_absolute_url(),
            {
                "set_follow_up": "1",
                "follow_up_at": form_value,
                "follow_up_note": "Send renewal quote",
            },
        )

        self.assertRedirects(response, customer.get_absolute_url())
        followup = customer.followups.get()
        self.assertEqual(followup.follow_up_at, follow_up_at)
        self.assertEqual(followup.note, "Send renewal quote")
        self.assertEqual(followup.type, CustomerFollowUp.Type.MANUAL)
        interaction = Interaction.objects.get(customer=customer)
        self.assertEqual(interaction.origin, Interaction.Origin.MANUAL_NOTE)
        self.assertEqual(interaction.summary, "Follow-up set")
        self.assertEqual(interaction.user, self.user)
        self.assertEqual(interaction.details["follow_up_note"], "Send renewal quote")
        self.assertEqual(interaction.details["follow_up_id"], followup.pk)

    @patch("weblate_web.payments.models.validate_vatin")
    def test_customer_detail_sets_follow_up_without_vat_validation(
        self, mock_validate_vatin
    ):
        customer = self.create_customer()
        Customer.objects.filter(pk=customer.pk).update(vat="CZ12345678")
        follow_up_at = (timezone.now() + timedelta(days=1)).replace(
            second=0, microsecond=0
        )
        form_value = timezone.localtime(follow_up_at).strftime("%Y-%m-%dT%H:%M")

        response = self.client.post(
            customer.get_absolute_url(),
            {
                "set_follow_up": "1",
                "follow_up_at": form_value,
                "follow_up_note": "Send renewal quote",
            },
        )

        self.assertRedirects(response, customer.get_absolute_url())
        mock_validate_vatin.assert_not_called()
        followup = customer.followups.get()
        self.assertEqual(followup.follow_up_at, follow_up_at)
        self.assertEqual(followup.note, "Send renewal quote")

    def test_customer_detail_rejects_empty_follow_up_date(self):
        customer = self.create_customer()

        response = self.client.post(
            customer.get_absolute_url(),
            {
                "set_follow_up": "1",
                "follow_up_at": "",
                "follow_up_note": "Send renewal quote",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Interaction.objects.exists())
        self.assertFalse(customer.followups.exists())
        self.assertContains(response, "This field is required")

    def test_customer_detail_clears_follow_up(self):
        customer = self.create_customer()
        followup = self.create_followup(
            customer,
            follow_up_at=timezone.now() + timedelta(days=1),
            note="Send renewal quote",
        )

        response = self.client.post(
            customer.get_absolute_url(),
            {"clear_follow_up": "1", "follow_up": followup.pk},
        )

        self.assertRedirects(response, customer.get_absolute_url())
        self.assertFalse(customer.followups.exists())
        interaction = Interaction.objects.get(customer=customer)
        self.assertEqual(interaction.origin, Interaction.Origin.MANUAL_NOTE)
        self.assertEqual(interaction.summary, "Follow-up cleared")
        self.assertEqual(interaction.details["follow_up_note"], "Send renewal quote")


class CRMRenewalFollowUpTestCase(BaseCRMTestCase):
    now = datetime(2026, 7, 15, 12, tzinfo=UTC)

    def setUp(self) -> None:
        self.enterContext(patch.object(timezone, "now", return_value=self.now))
        Package.objects.get_or_create(name="community", defaults={"price": 0})
        self.package = Package.objects.create(
            name="basic", verbose="Basic support", price=300
        )
        self.customer = self.create_customer()
        self.service = Service.objects.create(
            customer=self.customer, site_title="Translation service"
        )

    def test_hosted_link_removes_existing_renewal_follow_up(self) -> None:
        self.service.subscription_set.create(
            package=self.package, expires=self.now + timedelta(days=10)
        )
        reconcile_renewal_follow_ups()
        self.assertTrue(self.customer.followups.exists())
        self.service.hosted_billing = 42
        self.service.save(update_fields=["hosted_billing"])

        for _attempt in range(2):
            reconcile_renewal_follow_ups()
            self.assertFalse(self.customer.followups.exists())

    def test_command_creates_follow_up_at_boundary_and_catches_up(self) -> None:
        subscription = self.service.subscription_set.create(
            package=self.package,
            expires=self.now + timedelta(days=31, seconds=1),
        )
        call_command("recurring_payments")
        self.assertFalse(self.customer.followups.exists())

        due = self.now + timedelta(seconds=1)
        with patch.object(timezone, "now", return_value=due):
            call_command("recurring_payments")
            followup = self.customer.followups.get()
            self.assertEqual(followup.type, CustomerFollowUp.Type.SERVICE_RENEWAL)
            self.assertEqual(followup.subscription, subscription)
            self.assertEqual(followup.service, self.service)
            self.assertEqual(followup.follow_up_at, due)
            call_command("recurring_payments")
            self.assertEqual(self.customer.followups.get().pk, followup.pk)

        backup = Package.objects.create(name="backup", verbose="Backup", price=100)
        payment = Payment.objects.create(
            customer=self.customer, amount=100, backend="thepay2-card"
        )
        second = self.service.subscription_set.create(
            package=backup, expires=self.now + timedelta(days=29), payment=payment
        )
        with patch.object(timezone, "now", return_value=due):
            reconcile_renewal_follow_ups()
        self.assertEqual(self.customer.followups.count(), 2)
        self.assertEqual(
            second.renewal_follow_up.follow_up_at, self.now - timedelta(days=2)
        )

    def test_skips_ineligible_subscriptions(self) -> None:
        expiry = self.now + timedelta(days=30)
        monthly = Package.objects.create(
            name="hosted-test-m", price=100, category=ServiceCategory.SHARED
        )
        automatic = Payment.objects.create(
            customer=self.customer, amount=100, recurring="y"
        )
        for values in (
            {"package": monthly},
            {"enabled": False},
            {"expires": self.now},
            {"payment": automatic},
        ):
            service = Service.objects.create(customer=self.customer)
            service.subscription_set.create(
                **({"package": self.package, "expires": expiry} | values)
            )
        donation = Service.objects.create(
            customer=self.customer, kind=ServiceKind.DONATION
        )
        donation.subscription_set.create(
            package=get_donation_package(0), expires=expiry
        )
        self.service.subscription_set.create(package=self.package, expires=expiry)
        self.service.subscription_set.create(
            package=self.package, expires=self.now + timedelta(days=90)
        )

        reconcile_renewal_follow_ups()

        self.assertFalse(self.customer.followups.exists())

    def test_hands_off_existing_renewal_to_invoice_workflow(self) -> None:
        payment = Payment.objects.create(customer=self.customer, amount=300)
        subscription = self.service.subscription_set.create(
            package=self.package, expires=self.now + timedelta(days=30), payment=payment
        )
        reconcile_renewal_follow_ups()
        self.assertTrue(self.customer.followups.exists())

        with patch.object(ExchangeRates, "get", return_value=Decimal(25)):
            subscription.create_invoice(kind=InvoiceKind.INVOICE)
        reconcile_renewal_follow_ups()
        self.assertFalse(self.customer.followups.exists())
        reconcile_renewal_follow_ups()
        self.assertFalse(self.customer.followups.exists())

    def test_clear_keeps_current_cycle_dismissed_and_allows_next_cycle(self) -> None:
        self.client.force_login(
            User.objects.create_superuser(username="admin", email="admin@example.com")
        )
        subscription = self.service.subscription_set.create(
            package=self.package, expires=self.now + timedelta(days=30)
        )
        reconcile_renewal_follow_ups()
        followup = self.customer.followups.get()
        url = self.customer.get_absolute_url()
        for page in (url, reverse("crm:work-queue")):
            response = self.client.get(page)
            self.assertContains(response, "Service renewal")
            self.assertContains(response, followup.display_note)

        response = self.client.post(
            url, {"clear_follow_up": "1", "follow_up": followup.pk}
        )
        self.assertRedirects(response, url)
        reconcile_renewal_follow_ups()
        self.assertFalse(self.customer.followups.exists())

        subscription.expires += timedelta(days=365)
        subscription.save(update_fields=["expires"])
        with patch.object(timezone, "now", return_value=self.now + timedelta(days=365)):
            reconcile_renewal_follow_ups()
        self.assertEqual(
            self.customer.followups.get().renewal_expires_at, subscription.expires
        )

        reconcile_renewal_follow_ups()
        self.assertFalse(self.customer.followups.exists())


class CRMWorkQueueTestCase(BaseCRMTestCase):
    user: User

    def setUp(self):
        self.user = User.objects.create_superuser(
            username="admin", email="admin@example.com"
        )
        self.client.force_login(self.user)

    @staticmethod
    def add_permission(
        user: User, *, app_label: str, model: str, codename: str
    ) -> None:
        user.user_permissions.add(
            Permission.objects.get(
                codename=codename,
                content_type__app_label=app_label,
                content_type__model=model,
            )
        )

    def create_queue_invoice(
        self,
        customer_name: str,
        *,
        age_days: int,
        kind: InvoiceKind = InvoiceKind.INVOICE,
        paid: bool = False,
        converted: bool = False,
    ) -> Invoice:
        issue_date = timezone.localdate() - timedelta(days=age_days)
        customer = self.create_customer(customer_name)
        invoice = Invoice.objects.create(
            kind=kind,
            category=ServiceCategory.HOSTING,
            customer=customer,
            currency=Currency.EUR,
            issue_date=issue_date,
            due_date=issue_date + timedelta(days=14),
            tax_date=issue_date,
        )
        invoice.invoiceitem_set.create(
            description="Queue invoice item", quantity=1, unit_price=Decimal(100)
        )
        invoice.refresh_from_db()
        if paid:
            Payment.objects.create(
                customer=customer,
                amount=100,
                description="Processed invoice payment",
                paid_invoice=invoice,
                state=Payment.PROCESSED,
            )
        if converted:
            child_invoice = Invoice.objects.create(
                kind=InvoiceKind.INVOICE,
                category=ServiceCategory.HOSTING,
                customer=customer,
                currency=Currency.EUR,
                parent=invoice,
            )
            child_invoice.invoiceitem_set.create(
                description="Converted quote item",
                quantity=1,
                unit_price=Decimal(100),
            )
        return invoice

    def create_queue_service(self, customer_name: str, *, expires) -> Service:
        Package.objects.get_or_create(name="community", defaults={"price": 0})
        package, _ = Package.objects.get_or_create(
            name="basic",
            defaults={
                "verbose": "Basic support",
                "price": 300,
                "category": ServiceCategory.SUPPORT,
            },
        )
        customer = self.create_customer(customer_name)
        payment = Payment.objects.create(customer=customer, amount=1)
        service = Service.objects.create(customer=customer)
        service.subscription_set.create(
            package=package,
            expires=expires,
            payment=payment,
        )
        return service

    def test_work_queue_shows_manual_followups(self):
        due = self.create_customer("DUE QUEUE CUSTOMER")
        upcoming = self.create_customer("UPCOMING QUEUE CUSTOMER")
        self.create_followup(
            due,
            follow_up_at=timezone.now() - timedelta(hours=1),
            note="Send renewal quote",
        )
        self.create_followup(
            upcoming,
            follow_up_at=timezone.now() + timedelta(days=1),
            note="Check payment",
        )

        response = self.client.get(reverse("crm:work-queue"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Follow-ups")
        self.assertContains(response, due.name)
        self.assertContains(response, "Manual follow-up")
        self.assertContains(response, "Send renewal quote")
        self.assertContains(response, upcoming.name)
        self.assertContains(response, "Upcoming follow-up")
        self.assertContains(response, "Check payment")

    @override_settings(
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
    )
    def test_work_queue_shows_over_limit_followup(self):
        customer = self.create_customer("OVER LIMIT CUSTOMER")
        service = Service.objects.create(customer=customer)
        CustomerFollowUp.objects.create(
            customer=customer,
            service=service,
            follow_up_at=timezone.now(),
            type=CustomerFollowUp.Type.OVER_LIMIT,
        )

        response = self.client.get(reverse("crm:work-queue"))

        self.assertContains(response, "Over limits")
        self.assertContains(
            response, "Review usage and upgrade the dedicated instance."
        )
        self.assertContains(response, customer.get_absolute_url())

    @override_settings(
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
    )
    def test_work_queue_shows_expired_dedicated_followup(self):
        customer = self.create_customer("EXPIRED DEDICATED CUSTOMER")
        service = Service.objects.create(customer=customer)
        CustomerFollowUp.objects.create(
            customer=customer,
            service=service,
            follow_up_at=timezone.now(),
            type=CustomerFollowUp.Type.EXPIRED_DEDICATED,
        )

        response = self.client.get(reverse("crm:work-queue"))

        self.assertContains(response, "Stop server")
        self.assertContains(
            response,
            "Stop the dedicated instance because its support contract expired over "
            "two months ago.",
        )
        self.assertContains(response, customer.get_absolute_url())

    def test_work_queue_suggests_unpaid_old_invoices_only(self):
        old_invoice = self.create_queue_invoice("OLD INVOICE CUSTOMER", age_days=8)
        fresh_invoice = self.create_queue_invoice("FRESH INVOICE CUSTOMER", age_days=6)
        paid_invoice = self.create_queue_invoice(
            "PAID INVOICE CUSTOMER", age_days=8, paid=True
        )
        paid_retry_invoice = self.create_queue_invoice(
            "PAID RETRY INVOICE CUSTOMER", age_days=8
        )
        Payment.objects.create(
            customer=paid_retry_invoice.customer,
            amount=100,
            description="Pending payment attempt",
            paid_invoice=paid_retry_invoice,
            state=Payment.PENDING,
        )
        Payment.objects.create(
            customer=paid_retry_invoice.customer,
            amount=100,
            description="Processed payment attempt",
            paid_invoice=paid_retry_invoice,
            state=Payment.PROCESSED,
        )

        response = self.client.get(reverse("crm:work-queue"))

        self.assertContains(response, f"Invoice {old_invoice.number}")
        self.assertContains(response, "OLD INVOICE CUSTOMER")
        self.assertNotContains(response, fresh_invoice.number)
        self.assertNotContains(response, paid_invoice.number)
        self.assertNotContains(response, paid_retry_invoice.number)

    def test_work_queue_suggests_stale_unconverted_quotes_only(self):
        stale_quote = self.create_queue_invoice(
            "STALE QUOTE CUSTOMER", age_days=15, kind=InvoiceKind.QUOTE
        )
        fresh_quote = self.create_queue_invoice(
            "FRESH QUOTE CUSTOMER", age_days=13, kind=InvoiceKind.QUOTE
        )
        converted_quote = self.create_queue_invoice(
            "CONVERTED QUOTE CUSTOMER",
            age_days=15,
            kind=InvoiceKind.QUOTE,
            converted=True,
        )
        closed_quotes = []
        for quote_status in (
            QuoteStatus.LOST,
            QuoteStatus.SUPERSEDED,
            QuoteStatus.ACCEPTED_ELSEWHERE,
            QuoteStatus.ARCHIVED,
        ):
            closed_quote = self.create_queue_invoice(
                f"CLOSED QUOTE CUSTOMER {quote_status.label}",
                age_days=15,
                kind=InvoiceKind.QUOTE,
            )
            closed_quote.quote_status = quote_status
            closed_quote.save(update_fields=["quote_status"])
            closed_quotes.append(closed_quote)

        response = self.client.get(reverse("crm:work-queue"))

        self.assertContains(response, f"Quote {stale_quote.number}")
        self.assertContains(response, "STALE QUOTE CUSTOMER")
        self.assertNotContains(response, fresh_quote.number)
        self.assertNotContains(response, converted_quote.number)
        for closed_quote in closed_quotes:
            self.assertNotContains(response, closed_quote.number)

    def test_work_queue_suggests_expired_services_only(self):
        expired_service = self.create_queue_service(
            "EXPIRED SERVICE CUSTOMER", expires=timezone.now() - timedelta(days=1)
        )
        active_service = self.create_queue_service(
            "ACTIVE SERVICE CUSTOMER", expires=timezone.now() + timedelta(days=1)
        )

        response = self.client.get(reverse("crm:work-queue"))

        self.assertContains(response, "Expired service")
        self.assertContains(response, expired_service.customer.name)
        self.assertNotContains(response, active_service.customer.name)

        response = self.client.get(
            reverse("crm:service-list", kwargs={"kind": "expired"})
        )

        self.assertContains(response, expired_service.customer.name)
        self.assertNotContains(response, active_service.customer.name)

    def test_work_queue_service_items_require_detail_permission(self):
        service = self.create_queue_service(
            "SERVICE VIEW-ONLY CUSTOMER", expires=timezone.now() - timedelta(days=1)
        )
        view_user = User.objects.create_user(
            username="service-viewer",
            email="service-viewer@example.com",
            is_staff=True,
        )
        self.add_permission(
            view_user,
            app_label="weblate_web",
            model="service",
            codename="view_service",
        )
        self.client.force_login(view_user)

        response = self.client.get(reverse("crm:work-queue"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, service.customer.name)

        change_user = User.objects.create_user(
            username="service-changer",
            email="service-changer@example.com",
            is_staff=True,
        )
        self.add_permission(
            change_user,
            app_label="weblate_web",
            model="service",
            codename="change_service",
        )
        self.client.force_login(change_user)

        response = self.client.get(reverse("crm:work-queue"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, service.customer.name)

        response = self.client.get(reverse("crm:index"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Today")
        self.assertContains(response, reverse("crm:work-queue"))
        self.assertContains(response, service.customer.name)

    def test_work_queue_filters_items_by_permission(self):
        due = self.create_customer("PERMISSION FOLLOWUP CUSTOMER")
        self.create_followup(due, follow_up_at=timezone.now() - timedelta(hours=1))
        invoice = self.create_queue_invoice("PERMISSION INVOICE CUSTOMER", age_days=8)
        service = self.create_queue_service(
            "PERMISSION SERVICE CUSTOMER", expires=timezone.now() - timedelta(days=1)
        )
        readonly_user = User.objects.create_user(
            username="invoice-viewer",
            email="invoice-viewer@example.com",
            is_staff=True,
        )
        self.add_permission(
            readonly_user,
            app_label="invoices",
            model="invoice",
            codename="view_invoice",
        )
        self.client.force_login(readonly_user)

        response = self.client.get(reverse("crm:work-queue"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, invoice.number)
        self.assertNotContains(response, due.name)
        self.assertNotContains(response, service.customer.name)

    def test_dashboard_limits_items_and_links_full_queue(self):
        now = timezone.now()
        customers = []
        for index in range(11):
            customer = self.create_customer(f"QUEUE CUSTOMER {index:02d}")
            self.create_followup(
                customer, follow_up_at=now - timedelta(days=11 - index)
            )
            customers.append(customer)

        response = self.client.get(reverse("crm:index"))

        self.assertContains(response, "Full work queue")
        self.assertContains(response, "1 more item needs attention.")
        for customer in customers[:10]:
            self.assertContains(response, customer.name)
        self.assertNotContains(response, customers[10].name)

        response = self.client.get(reverse("crm:work-queue"))

        self.assertContains(response, customers[10].name)


class CRMQuoteStatusTestCase(BaseCRMTestCase):
    user: User

    def setUp(self):
        self.user = User.objects.create_superuser(
            username="admin", email="admin@example.com"
        )
        self.client.force_login(self.user)

    @staticmethod
    def add_invoice_permission(user: User, codename: str) -> None:
        user.user_permissions.add(
            Permission.objects.get(
                codename=codename,
                content_type__app_label="invoices",
                content_type__model="invoice",
            )
        )

    def create_invoice(
        self, amount: Decimal, kind: InvoiceKind = InvoiceKind.INVOICE
    ) -> Invoice:
        invoice = Invoice.objects.create(
            kind=kind,
            category=ServiceCategory.HOSTING,
            customer=self.create_customer(),
            currency=Currency.EUR,
        )
        invoice.invoiceitem_set.create(description="Quote status", unit_price=amount)
        return invoice

    def test_quote_conversion_requires_confirmation(self):
        quote = self.create_invoice(Decimal(42), kind=InvoiceKind.QUOTE)

        response = self.client.post(quote.get_absolute_url(), follow=True)

        self.assertEqual(quote.invoice_set.count(), 0)
        self.assertContains(
            response, "Please confirm that you want to issue a final invoice."
        )

    @patch.object(Invoice, "generate_files")
    def test_quote_conversion_requires_add_permission(self, mock_generate_files):
        quote = self.create_invoice(Decimal(42), kind=InvoiceKind.QUOTE)
        readonly_user = User.objects.create_user(
            username="invoice-viewer",
            email="invoice-viewer@example.com",
            is_staff=True,
        )
        self.add_invoice_permission(readonly_user, "view_invoice")
        self.assertTrue(readonly_user.has_perm("invoices.view_invoice"))
        self.assertFalse(readonly_user.has_perm("invoices.add_invoice"))
        self.assertFalse(readonly_user.has_perm("invoices.change_invoice"))
        self.client.force_login(readonly_user)

        response = self.client.get(quote.get_absolute_url())

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Issue invoice from quote")

        response = self.client.post(
            quote.get_absolute_url(),
            {"confirm_invoice": "1", "invoice": "1"},
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(quote.invoice_set.exists())
        mock_generate_files.assert_not_called()

    @patch.object(Invoice, "generate_files")
    def test_quote_conversion_with_add_permission(self, mock_generate_files):
        quote = self.create_invoice(Decimal(42), kind=InvoiceKind.QUOTE)
        invoice_user = User.objects.create_user(
            username="invoice-creator",
            email="invoice-creator@example.com",
            is_staff=True,
        )
        self.add_invoice_permission(invoice_user, "view_invoice")
        self.add_invoice_permission(invoice_user, "add_invoice")
        self.assertFalse(invoice_user.has_perm("invoices.change_invoice"))
        self.client.force_login(invoice_user)

        response = self.client.get(quote.get_absolute_url())

        self.assertContains(response, "Issue invoice from quote")

        response = self.client.post(
            quote.get_absolute_url(),
            {
                "confirm_invoice": "1",
                "invoice": "1",
                "customer_reference": "PO-42",
                "customer_note": "Approved quote",
            },
        )

        invoice = quote.invoice_set.get()
        self.assertRedirects(
            response, invoice.get_absolute_url(), fetch_redirect_response=False
        )
        self.assertEqual(invoice.kind, InvoiceKind.INVOICE)
        self.assertEqual(invoice.customer_reference, "PO-42")
        self.assertEqual(invoice.customer_note, "Approved quote")
        mock_generate_files.assert_called_once_with()

    @patch.object(Invoice, "generate_files")
    def test_quote_conversion_blocks_failed_vat_validation(self, mock_generate_files):
        quote = self.create_invoice(Decimal(42), kind=InvoiceKind.QUOTE)

        with patch.object(
            Customer,
            "validate_vat_for_issuance",
            side_effect=ValidationError("Invalid VAT"),
        ):
            response = self.client.post(
                quote.get_absolute_url(),
                {"confirm_invoice": "1", "invoice": "1"},
                follow=True,
            )

        self.assertFalse(quote.invoice_set.exists())
        self.assertContains(response, "VAT ID could not be validated")
        mock_generate_files.assert_not_called()

    @patch.object(Invoice, "generate_files")
    def test_quote_conversion_records_vat_outage(self, mock_generate_files):
        quote = self.create_invoice(Decimal(42), kind=InvoiceKind.QUOTE)
        Customer.objects.filter(pk=quote.customer.pk).update(
            vat="DE136695976", vat_validated=timezone.now()
        )
        quote.customer.refresh_from_db()
        warning = ValidationError(
            '<a href="https://example.com/status">Localized VIES warning</a>',
            code="MS_UNAVAILABLE",
        )

        with patch.object(Customer, "validate_vat_for_issuance", return_value=warning):
            response = self.client.post(
                quote.get_absolute_url(),
                {"confirm_invoice": "1", "invoice": "1"},
                follow=True,
            )

        invoice = quote.invoice_set.get()
        interaction = Interaction.objects.get(customer=quote.customer)
        self.assertEqual(interaction.summary, Interaction.VIES_OUTAGE_INVOICE_ISSUED)
        self.assertEqual(interaction.content, "")
        self.assertEqual(interaction.details["invoice"], invoice.number)
        self.assertTrue(interaction.details["stale_validation_used"])
        self.assertNotIn("message", interaction.details)
        self.assertIn("Invoice issued during VIES outage", str(interaction))
        self.assertNotIn(Interaction.VIES_OUTAGE_INVOICE_ISSUED, str(interaction))
        detail_rows = {
            str(row.label): (str(row.value), row.url) for row in interaction.detail_rows
        }
        self.assertEqual(detail_rows["Automated"][0], "No")
        self.assertEqual(
            detail_rows["Invoice"],
            (invoice.number, invoice.get_absolute_url()),
        )
        self.assertEqual(detail_rows["VAT ID"][0], "DE136695976")
        self.assertEqual(detail_rows["Stale validation used"][0], "Yes")
        self.assertEqual(detail_rows["Error code"][0], "MS_UNAVAILABLE")
        self.assertEqual(
            detail_rows["Error message"][0], "VIES was temporarily unavailable."
        )
        self.assertContains(response, "VIES is temporarily unavailable")
        mock_generate_files.assert_called_once_with()

        response = self.client.get(
            quote.customer.get_absolute_url(), {"tab": "interactions"}
        )
        self.assertContains(response, "Invoice issued during VIES outage")
        self.assertContains(response, "VIES was temporarily unavailable")
        self.assertNotContains(response, Interaction.VIES_OUTAGE_INVOICE_ISSUED)
        self.assertNotContains(response, "Localized VIES warning")

        response = self.client.get(
            reverse("crm:interaction-detail", kwargs={"pk": interaction.pk})
        )
        self.assertContains(response, "Invoice issued during VIES outage")
        self.assertContains(response, "VIES was temporarily unavailable.")
        self.assertNotContains(response, Interaction.VIES_OUTAGE_INVOICE_ISSUED)
        self.assertNotContains(response, "Localized VIES warning")

    def test_invoice_detail_breadcrumb_links_to_kind_list(self):
        quote = self.create_invoice(Decimal(42), kind=InvoiceKind.QUOTE)
        invoice = self.create_invoice(Decimal(42), kind=InvoiceKind.INVOICE)

        response = self.client.get(quote.get_absolute_url())

        self.assertContains(
            response,
            f'<a href="{reverse("crm:invoice-list", kwargs={"kind": "quote"})}">'
            "Quotes</a>",
            html=True,
        )

        response = self.client.get(invoice.get_absolute_url())

        self.assertContains(
            response,
            f'<a href="{reverse("crm:invoice-list", kwargs={"kind": "invoice"})}">'
            "Invoices</a>",
            html=True,
        )

    def test_converted_quote_detail_shows_converted_status(self):
        quote = self.create_invoice(Decimal(42), kind=InvoiceKind.QUOTE)
        invoice = Invoice.objects.create(
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            customer=quote.customer,
            currency=Currency.EUR,
            parent=quote,
        )
        invoice.invoiceitem_set.create(
            description="Converted quote item", quantity=1, unit_price=Decimal(42)
        )

        response = self.client.get(quote.get_absolute_url())

        self.assertContains(response, "Quote status")
        self.assertContains(response, "Converted")
        self.assertContains(
            response,
            '<span class="crm-badge crm-badge--success">Converted</span>',
            html=True,
        )
        self.assertNotContains(response, "Close quote")
        self.assertNotContains(response, "Issue invoice from quote")

    def test_quote_detail_closes_and_reopens_quote(self):
        quote = self.create_invoice(Decimal(42), kind=InvoiceKind.QUOTE)

        response = self.client.get(quote.get_absolute_url())

        self.assertContains(response, "Quote status")
        self.assertContains(response, "Open")
        self.assertContains(
            response,
            '<span class="crm-badge crm-badge--warning">Open</span>',
            html=True,
        )
        self.assertContains(response, "Close quote")
        self.assertContains(response, "Issue invoice from quote")

        response = self.client.post(
            quote.get_absolute_url(),
            {
                "close_quote": "1",
                "quote_status": QuoteStatus.SUPERSEDED,
                "quote_status_note": "Customer accepted a different quote.",
            },
            follow=True,
        )

        quote.refresh_from_db()
        self.assertEqual(quote.quote_status, QuoteStatus.SUPERSEDED)
        self.assertEqual(
            quote.quote_status_note, "Customer accepted a different quote."
        )
        self.assertContains(response, "Superseded")
        self.assertContains(
            response,
            '<span class="crm-badge crm-badge--muted">Superseded</span>',
            html=True,
        )
        self.assertContains(response, "Customer accepted a different quote.")
        self.assertContains(response, "Reopen quote")
        self.assertNotContains(response, "Issue invoice from quote")
        interaction = Interaction.objects.get(customer=quote.customer)
        self.assertEqual(interaction.origin, Interaction.Origin.QUOTE_STATUS)
        self.assertEqual(
            interaction.summary, f"Quote {quote.number} marked as Superseded"
        )
        self.assertEqual(
            interaction.details["quote_status_note"],
            "Customer accepted a different quote.",
        )

        response = self.client.post(
            quote.get_absolute_url(), {"reopen_quote": "1"}, follow=True
        )

        quote.refresh_from_db()
        self.assertEqual(quote.quote_status, QuoteStatus.OPEN)
        self.assertEqual(quote.quote_status_note, "")
        self.assertContains(response, "Open")
        self.assertContains(response, "Close quote")
        self.assertContains(response, "Issue invoice from quote")
        interactions = list(Interaction.objects.filter(customer=quote.customer))
        self.assertEqual(len(interactions), 2)
        reopen_interaction = interactions[0]
        self.assertEqual(reopen_interaction.origin, Interaction.Origin.QUOTE_STATUS)
        self.assertEqual(
            reopen_interaction.summary, f"Quote {quote.number} marked as Open"
        )
        self.assertEqual(reopen_interaction.details["quote_status"], "Open")
        self.assertEqual(
            reopen_interaction.details["previous_quote_status"], "Superseded"
        )
        self.assertEqual(
            reopen_interaction.details["previous_quote_status_note"],
            "Customer accepted a different quote.",
        )

    def test_quote_detail_status_requires_change_permission(self):
        quote = self.create_invoice(Decimal(42), kind=InvoiceKind.QUOTE)
        readonly_user = User.objects.create_user(
            username="invoice-viewer",
            email="invoice-viewer@example.com",
            is_staff=True,
        )
        self.add_invoice_permission(readonly_user, "view_invoice")
        self.client.force_login(readonly_user)

        response = self.client.get(quote.get_absolute_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Quote status")
        self.assertContains(response, "Open")
        self.assertNotContains(response, "Close quote")

        response = self.client.post(
            quote.get_absolute_url(),
            {
                "close_quote": "1",
                "quote_status": QuoteStatus.LOST,
                "quote_status_note": "No budget.",
            },
        )

        self.assertEqual(response.status_code, 403)
        quote.refresh_from_db()
        self.assertEqual(quote.quote_status, QuoteStatus.OPEN)
        self.assertEqual(quote.quote_status_note, "")

    def test_invoice_detail_hides_quote_status_controls_for_invoices(self):
        invoice = self.create_invoice(Decimal(42), kind=InvoiceKind.INVOICE)

        response = self.client.get(invoice.get_absolute_url())

        self.assertNotContains(response, "Close quote")
        self.assertNotContains(response, "Reopen quote")

    def test_invoice_detail_lists_discount_as_an_item(self):
        invoice = self.create_invoice(Decimal(101))
        invoice.discount = Discount.objects.create(
            description="Hosting discount", percents=50
        )
        invoice.save(update_fields=["discount"])

        response = self.client.get(invoice.get_absolute_url())

        self.assertContains(
            response,
            """
            <tr>
              <th scope="row">Hosting discount</th>
              <td></td>
              <td class="crm-number">50%</td>
              <td class="crm-number">€-50.50</td>
            </tr>
            """,
            html=True,
        )


class CustomerMergeInvitationTestCase(BaseCRMTestCase):
    def test_customer_merge_carries_owner_invitations(self):
        user = User.objects.create_superuser(
            username="admin", email="admin@example.com"
        )
        source = self.create_customer("SOURCE CUSTOMER")
        target = self.create_customer("TARGET CUSTOMER")
        invitation = CustomerOwnerInvitation.objects.create(
            customer=source,
            email="invitee@example.com",
            invited_by=user,
            expires_at=timezone.now() + timedelta(days=7),
        )

        target.merge(source, user=user)

        invitation.refresh_from_db()
        self.assertEqual(invitation.customer, target)
        self.assertFalse(Customer.objects.filter(pk=source.pk).exists())

    def test_customer_merge_fulfills_invitations_for_owners(self):
        user = User.objects.create_superuser(
            username="admin", email="admin@example.com"
        )
        owner = User.objects.create_user(username="owner", email="owner@example.com")
        source = self.create_customer("SOURCE CUSTOMER")
        target = self.create_customer("TARGET CUSTOMER")
        target.owners.add(owner)
        invitation = CustomerOwnerInvitation.objects.create(
            customer=source,
            email="owner@EXAMPLE.COM",
            invited_by=user,
            expires_at=timezone.now() + timedelta(days=7),
        )

        target.merge(source, user=user)

        invitation.refresh_from_db()
        self.assertEqual(
            invitation.status,
            CustomerOwnerInvitation.Status.FULFILLED_BY_STAFF,
        )
        interaction = target.interaction_set.get(
            details__action="reconcile_invitations_after_merge"
        )
        self.assertIn(str(invitation.pk), interaction.details["fulfilled_invitations"])

    def test_customer_merge_deduplicates_pending_invitations(self):
        user = User.objects.create_superuser(
            username="admin", email="admin@example.com"
        )
        source = self.create_customer("SOURCE CUSTOMER")
        target = self.create_customer("TARGET CUSTOMER")
        superseded = CustomerOwnerInvitation.objects.create(
            customer=target,
            email="invitee@example.com",
            invited_by=user,
            expires_at=timezone.now() + timedelta(days=3),
        )
        retained = CustomerOwnerInvitation.objects.create(
            customer=source,
            email="invitee@EXAMPLE.COM",
            invited_by=user,
            expires_at=timezone.now() + timedelta(days=7),
        )

        separate = CustomerOwnerInvitation.objects.create(
            customer=source,
            email="INVITEE@example.com",
            invited_by=user,
            expires_at=timezone.now() + timedelta(days=7),
        )

        target.merge(source, user=user)

        separate.refresh_from_db()
        self.assertEqual(separate.status, CustomerOwnerInvitation.Status.PENDING)
        superseded.refresh_from_db()
        retained.refresh_from_db()
        self.assertEqual(superseded.status, CustomerOwnerInvitation.Status.REVOKED)
        self.assertEqual(retained.status, CustomerOwnerInvitation.Status.PENDING)
        self.assertEqual(retained.customer, target)


class InteractionDisplayTestCase(BaseCRMTestCase):
    def test_account_administrator_interaction_display(self) -> None:
        self.client.force_login(
            User.objects.create_superuser(username="admin", email="admin@example.com")
        )
        interaction = self.create_customer().interaction_set.create(
            origin=Interaction.Origin.CUSTOMER_OWNER,
            summary="Added customer owner",
            content="Original audit message",
            details={
                "action": "add",
                "email": "admin@example.com",
                "hosted_created": False,
            },
        )

        response = self.client.get(reverse("admin:CRM_interaction_changelist"))
        self.assertContains(response, "Added account administrator")
        self.assertNotContains(response, interaction.summary)

        response = self.client.get(
            reverse("crm:interaction-detail", args=[interaction.pk])
        )
        self.assertContains(
            response, "Linked an existing Hosted Weblate user for admin@example.com."
        )
        self.assertNotContains(response, interaction.content)


class CRMTestCase(BaseCRMTestCase):
    user: User

    def setUp(self):
        self.user = User.objects.create_superuser(
            username="admin", email="admin@example.com"
        )
        self.client.force_login(self.user)

    def create_extended_service(
        self,
        *,
        enabled: bool = True,
        expires=None,
        maintenance_window: str = "",
    ) -> Service:
        Package.objects.get_or_create(name="community", defaults={"price": 0})
        package, _ = Package.objects.get_or_create(
            name="extended",
            defaults={
                "verbose": "Extended support",
                "price": 600,
                "category": ServiceCategory.SUPPORT,
            },
        )
        customer = self.create_customer()
        payment = Payment.objects.create(customer=customer, amount=1)
        service = Service.objects.create(
            customer=customer, maintenance_window=maintenance_window
        )
        service.subscription_set.create(
            package=package,
            expires=expires or timezone.now() + timedelta(days=30),
            enabled=enabled,
            payment=payment,
        )
        return service

    def test_customer_merge(self):
        customer1 = self.create_customer("TEST CUSTOMER 1")
        customer2 = self.create_customer("TEST CUSTOMER 2")
        merge_url = reverse("crm:customer-merge", kwargs={"pk": customer1.pk})

        response = self.client.get(merge_url, follow=True)
        self.assertRedirects(response, customer1.get_absolute_url())
        self.assertContains(response, "Error in parameter merge")
        self.assertTrue(Customer.objects.filter(pk=customer1.pk).exists())
        self.assertTrue(Customer.objects.filter(pk=customer2.pk).exists())

        response = self.client.post(merge_url, {"merge": 999999}, follow=True)
        self.assertRedirects(response, customer1.get_absolute_url())
        self.assertContains(response, "Select a valid customer to merge into.")
        self.assertTrue(Customer.objects.filter(pk=customer1.pk).exists())
        self.assertTrue(Customer.objects.filter(pk=customer2.pk).exists())

        response = self.client.post(merge_url, {"merge": customer1.pk}, follow=True)
        self.assertRedirects(response, customer1.get_absolute_url())
        self.assertContains(response, "A customer can not be merged into itself.")
        self.assertTrue(Customer.objects.filter(pk=customer1.pk).exists())
        self.assertTrue(Customer.objects.filter(pk=customer2.pk).exists())

        response = self.client.get(customer1.get_absolute_url())
        self.assertContains(response, "TEST CUSTOMER 1")
        response = self.client.get(customer2.get_absolute_url())
        self.assertContains(response, "TEST CUSTOMER 2")

        response = self.client.get(merge_url, {"merge": customer2.pk})
        self.assertContains(response, "TEST CUSTOMER 1")
        self.assertContains(response, "TEST CUSTOMER 2")

        response = self.client.post(merge_url, {"merge": customer2.pk})
        self.assertRedirects(response, customer2.get_absolute_url())
        self.assertFalse(Customer.objects.filter(pk=customer1.pk).exists())

    def test_customer_merge_rejects_readonly_staff(self):
        source = self.create_customer("SOURCE CUSTOMER")
        target = self.create_customer("TARGET CUSTOMER")
        self.client.force_login(self.create_readonly_customer_user())

        response = self.client.get(
            reverse("crm:customer-merge", kwargs={"pk": source.pk}),
            {"merge": target.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="merge"')

        response = self.client.post(
            reverse("crm:customer-merge", kwargs={"pk": source.pk}),
            {"merge": target.pk},
        )

        self.assertEqual(response.status_code, 403)
        self.assertTrue(Customer.objects.filter(pk=source.pk).exists())
        self.assertTrue(Customer.objects.filter(pk=target.pk).exists())

    def test_customer_search(self):
        customer1 = self.create_customer("TEST CUSTOMER 1")
        customer2 = self.create_customer("TEST CUSTOMER 2", end_client="END")

        list_url = reverse("crm:customer-list", kwargs={"kind": "all"})
        response = self.client.get(list_url)
        self.assertContains(response, "TEST CUSTOMER 1")
        self.assertContains(response, "TEST CUSTOMER 2")
        response = self.client.get(list_url, {"q": "test customer"})
        self.assertContains(response, "TEST CUSTOMER 1")
        self.assertContains(response, "TEST CUSTOMER 2")
        response = self.client.get(list_url, {"q": "end"})
        self.assertNotContains(response, "TEST CUSTOMER 1")
        self.assertContains(response, "TEST CUSTOMER 2")

        customer1.email = "billing@example.com"
        customer1.save(update_fields=["email"])
        user = User.objects.create_user(
            username="customer-user", email="user@example.com"
        )
        customer2.owners.add(user)

        response = self.client.get(list_url, {"q": "billing@example.com"})

        self.assertContains(response, "TEST CUSTOMER 1")
        self.assertNotContains(response, "TEST CUSTOMER 2")

        response = self.client.get(list_url, {"q": "user@example.com"})

        self.assertNotContains(response, "TEST CUSTOMER 1")
        self.assertContains(response, "TEST CUSTOMER 2")

    def test_customer_detail_renders_manual_note_form(self):
        customer = self.create_customer()

        response = self.client.get(customer.get_absolute_url())

        self.assertContains(response, 'name="note"')
        self.assertContains(response, "Add note")

    def test_customer_detail_uses_stable_related_ordering(self):
        customer = self.create_customer()
        customer.email = "billing@example.com"
        customer.save(update_fields=["email"])
        user_b = User.objects.create_user(username="user-b", email="b@example.com")
        user_a = User.objects.create_user(username="user-a", email="a@example.com")
        customer.owners.add(user_b, user_a)

        timestamp = timezone.now()
        beta_interaction = customer.interaction_set.create(
            origin=Interaction.Origin.MANUAL_NOTE,
            summary="Beta note",
            content="Beta note",
            timestamp=timestamp,
            user=self.user,
        )
        alpha_interaction = customer.interaction_set.create(
            origin=Interaction.Origin.MANUAL_NOTE,
            summary="Alpha note",
            content="Alpha note",
            timestamp=timestamp,
            user=self.user,
        )
        beta_payment = Payment.objects.create(
            customer=customer, amount=1, description="Beta payment"
        )
        alpha_payment = Payment.objects.create(
            customer=customer, amount=1, description="Alpha payment"
        )
        Payment.objects.filter(pk__in=(beta_payment.pk, alpha_payment.pk)).update(
            created=timestamp
        )

        response = self.client.get(customer.get_absolute_url())

        self.assertEqual(
            customer.get_notify_emails(),
            ["a@example.com", "b@example.com", "billing@example.com"],
        )
        self.assertEqual(
            [user.email for user in response.context["customer_owners"]],
            ["a@example.com", "b@example.com"],
        )
        self.assertEqual(
            list(customer.interaction_set.order()),
            [alpha_interaction, beta_interaction],
        )
        self.assertEqual(
            list(customer.payment_set.order()),
            [alpha_payment, beta_payment],
        )
        response = self.client.get(customer.get_absolute_url(), {"tab": "interactions"})
        content = response.content.decode()
        self.assertLess(content.index("Alpha note"), content.index("Beta note"))

        response = self.client.get(customer.get_absolute_url(), {"tab": "payments"})
        content = response.content.decode()
        self.assertLess(content.index("Alpha payment"), content.index("Beta payment"))

    def test_customer_detail_hides_actions_for_readonly_staff(self):
        customer = self.create_customer()
        self.client.force_login(self.create_readonly_customer_user())

        response = self.client.get(customer.get_absolute_url())

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="add_customer_owner"')
        self.assertNotContains(response, 'name="add_manual_note"')
        self.assertNotContains(response, "Merge customer")
        self.assertNotContains(response, "New service purchase")

    def test_customer_detail_rejects_add_customer_owner_for_readonly_staff(self):
        customer = self.create_customer()
        self.client.force_login(self.create_readonly_customer_user())

        response = self.client.post(
            customer.get_absolute_url(),
            {
                "add_customer_owner": "1",
                "email": "new@example.com",
                "full_name": "New User",
            },
        )

        self.assertEqual(response.status_code, 403)

    def test_customer_detail_rejects_manual_note_for_readonly_staff(self):
        customer = self.create_customer()
        self.client.force_login(self.create_readonly_customer_user())

        response = self.client.post(
            customer.get_absolute_url(),
            {"add_manual_note": "1", "note": "Unauthorized note"},
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(Interaction.objects.filter(customer=customer).exists())

    def test_customer_detail_rejects_quote_for_readonly_staff(self):
        customer = self.create_customer()
        package = Package.objects.create(name="x1", verbose="pkg1", price=42)
        self.client.force_login(self.create_readonly_customer_user())

        response = self.client.post(
            customer.get_absolute_url(),
            {
                "package": package.pk,
                "currency": Currency.EUR,
                "kind": InvoiceKind.QUOTE,
            },
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(Invoice.objects.filter(customer=customer).exists())

    def test_customer_detail_adds_manual_note(self):
        customer = self.create_customer()
        note = (
            "Updated the invoice with correct PO# and sent it to customer.\n"
            "Waiting for payment confirmation."
        )

        response = self.client.post(
            customer.get_absolute_url(),
            {"add_manual_note": "1", "note": note},
        )

        self.assertRedirects(
            response,
            f"{customer.get_absolute_url()}?tab=interactions",
        )
        interaction = Interaction.objects.get(customer=customer)
        self.assertEqual(interaction.origin, Interaction.Origin.MANUAL_NOTE)
        self.assertEqual(interaction.user, self.user)
        self.assertEqual(
            interaction.summary,
            "Updated the invoice with correct PO# and sent it to customer.",
        )
        self.assertEqual(interaction.content, note)

        response = self.client.get(customer.get_absolute_url(), {"tab": "interactions"})
        self.assertContains(response, "Manual note")
        self.assertContains(
            response, "Updated the invoice with correct PO# and sent it to customer."
        )

    def test_customer_detail_rejects_empty_manual_note(self):
        customer = self.create_customer()

        response = self.client.post(
            customer.get_absolute_url(),
            {"add_manual_note": "1", "note": ""},
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Interaction.objects.exists())
        self.assertContains(response, "This field is required")

    @override_settings(
        HOSTED_USER_CREATE_API="https://hosted.example/users/ensure/",
        PAYMENT_SECRET=TEST_PAYMENT_SECRET,
    )
    @responses.activate
    def test_customer_detail_adds_hosted_user(self):
        customer = self.create_customer()
        responses.add(
            responses.POST,
            "https://hosted.example/users/ensure/",
            json={
                "payload": dumps(
                    {
                        "created": True,
                        "user": {
                            "provider": settings.HOSTED_IDENTITY_PROVIDER,
                            "external_id": "42",
                            "profile": {
                                "username": "new-user",
                                "last_name": "New User",
                                "email": "new@example.com",
                            },
                        },
                    },
                    key=TEST_PAYMENT_SECRET,
                    salt=USER_ENSURE_RESPONSE_SALT,
                )
            },
        )

        response = self.client.post(
            customer.get_absolute_url(),
            {
                "add_customer_owner": "1",
                "email": "new@example.com",
                "full_name": "New User",
            },
        )

        self.assertRedirects(response, f"{customer.get_absolute_url()}?tab=owners")
        user = User.objects.get(email="new@example.com")
        self.assertEqual(user.last_name, "New User")
        self.assertTrue(
            HostedIdentity.objects.filter(user=user, external_id="42").exists()
        )
        self.assertIn(user, customer.owners.all())
        interaction = Interaction.objects.get(
            customer=customer, origin=Interaction.Origin.CUSTOMER_OWNER
        )
        self.assertEqual(interaction.origin, Interaction.Origin.CUSTOMER_OWNER)
        self.assertEqual(interaction.summary, "Added account administrator")
        self.assertEqual(interaction.display_summary, "Added account administrator")
        self.assertEqual(
            interaction.primary_content,
            f"Created a Hosted Weblate user for {user.email}.",
        )
        self.assertEqual(interaction.details["action"], "add")
        self.assertEqual(interaction.details["owner"], user.pk)
        self.assertTrue(interaction.details["hosted_created"])
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [user.email])
        self.assertIn("You are now an account administrator", mail.outbox[0].subject)
        self.assertIn(customer.verbose_name, mail.outbox[0].body)

        request_body = responses.calls[0].request.body
        if isinstance(request_body, bytes):
            request_body = request_body.decode()
        self.assertIsInstance(request_body, str)
        request_payload = loads(
            parse_qs(request_body)["payload"][0],
            key=TEST_PAYMENT_SECRET,
            salt=USER_ENSURE_SALT,
        )
        self.assertEqual(
            request_payload,
            {"email": "new@example.com", "full_name": "New User"},
        )

    @override_settings(
        HOSTED_USER_CREATE_API="https://hosted.example/users/ensure/",
        PAYMENT_SECRET=TEST_PAYMENT_SECRET,
    )
    @responses.activate
    def test_customer_detail_adds_existing_hosted_user(self):
        customer = self.create_customer()
        existing = User.objects.create_user(
            username="existing", email="existing@example.com"
        )
        HostedIdentity.objects.create(
            provider=settings.HOSTED_IDENTITY_PROVIDER,
            external_id="43",
            user=existing,
        )
        invitation = CustomerOwnerInvitation.objects.create(
            customer=customer,
            email="existing@EXAMPLE.COM",
            invited_by=self.user,
            expires_at=timezone.now() + timedelta(days=7),
        )
        other_invitation = CustomerOwnerInvitation.objects.create(
            customer=customer,
            email="EXISTING@example.com",
            invited_by=self.user,
            expires_at=invitation.expires_at,
        )
        responses.add(
            responses.POST,
            "https://hosted.example/users/ensure/",
            json={
                "payload": dumps(
                    {
                        "created": False,
                        "user": {
                            "provider": settings.HOSTED_IDENTITY_PROVIDER,
                            "external_id": "43",
                            "profile": {
                                "username": "hosted-existing",
                                "last_name": "Existing User",
                                "email": "existing@example.com",
                            },
                        },
                    },
                    key=TEST_PAYMENT_SECRET,
                    salt=USER_ENSURE_RESPONSE_SALT,
                )
            },
        )

        response = self.client.post(
            customer.get_absolute_url(),
            {
                "add_customer_owner": "1",
                "email": "existing@example.com",
                "full_name": "Existing User",
            },
        )

        self.assertRedirects(response, f"{customer.get_absolute_url()}?tab=owners")
        self.assertIn(existing, customer.owners.all())
        self.assertTrue(
            HostedIdentity.objects.filter(user=existing, external_id="43").exists()
        )
        self.assertFalse(
            Interaction.objects.get(
                customer=customer, summary="Added account administrator"
            ).details["hosted_created"]
        )
        self.assertTrue(
            Interaction.objects.filter(
                customer=customer,
                summary="Account administrator invitation fulfilled by staff",
            ).exists()
        )
        invitation.refresh_from_db()
        self.assertEqual(
            invitation.status, CustomerOwnerInvitation.Status.FULFILLED_BY_STAFF
        )
        other_invitation.refresh_from_db()
        self.assertEqual(
            other_invitation.status, CustomerOwnerInvitation.Status.PENDING
        )

    @override_settings(
        HOSTED_USER_CREATE_API="https://hosted.example/users/ensure/",
        PAYMENT_SECRET=TEST_PAYMENT_SECRET,
    )
    @responses.activate
    def test_customer_detail_does_not_log_duplicate_customer_owner(self):
        customer = self.create_customer()
        existing = User.objects.create_user(
            username="existing", email="existing@example.com"
        )
        HostedIdentity.objects.create(
            provider=settings.HOSTED_IDENTITY_PROVIDER,
            external_id="43",
            user=existing,
        )
        customer.owners.add(existing)
        responses.add(
            responses.POST,
            "https://hosted.example/users/ensure/",
            json={
                "payload": dumps(
                    {
                        "created": False,
                        "user": {
                            "provider": settings.HOSTED_IDENTITY_PROVIDER,
                            "external_id": "43",
                            "profile": {
                                "username": "hosted-existing",
                                "last_name": "Existing User",
                                "email": "existing@example.com",
                            },
                        },
                    },
                    key=TEST_PAYMENT_SECRET,
                    salt=USER_ENSURE_RESPONSE_SALT,
                )
            },
        )

        response = self.client.post(
            customer.get_absolute_url(),
            {
                "add_customer_owner": "1",
                "email": "existing@example.com",
                "full_name": "Existing User",
            },
        )

        self.assertRedirects(response, f"{customer.get_absolute_url()}?tab=owners")
        self.assertEqual(customer.owners.count(), 1)
        self.assertTrue(
            HostedIdentity.objects.filter(user=existing, external_id="43").exists()
        )
        self.assertFalse(Interaction.objects.filter(customer=customer).exists())

    @override_settings(
        HOSTED_USER_CREATE_API="https://hosted.example/users/ensure/",
        PAYMENT_SECRET=TEST_PAYMENT_SECRET,
    )
    @responses.activate
    def test_customer_detail_rejects_duplicate_local_users(self):
        customer = self.create_customer()
        User.objects.create_user(username="first", email="dup@example.com")
        User.objects.create_user(username="second", email="dup@example.com")

        response = self.client.post(
            customer.get_absolute_url(),
            {
                "add_customer_owner": "1",
                "email": "dup@example.com",
                "full_name": "Duplicate User",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            any(
                call.request.method == "POST"
                and call.request.url == settings.HOSTED_USER_CREATE_API
                for call in responses.calls
            )
        )
        self.assertFalse(customer.owners.exists())
        self.assertContains(response, "Multiple local users use this e-mail address")

    @override_settings(
        HOSTED_USER_CREATE_API="https://hosted.example/users/ensure/",
        PAYMENT_SECRET=TEST_PAYMENT_SECRET,
    )
    @responses.activate
    def test_customer_detail_rejects_username_only_hosted_match(self):
        customer = self.create_customer()
        existing = User.objects.create_user(
            username="collision", email="other@example.com"
        )
        responses.add(
            responses.POST,
            "https://hosted.example/users/ensure/",
            json={
                "payload": dumps(
                    {
                        "created": False,
                        "user": {
                            "provider": settings.HOSTED_IDENTITY_PROVIDER,
                            "external_id": "44",
                            "profile": {
                                "username": "collision",
                                "last_name": "Invited User",
                                "email": "invited@example.com",
                            },
                        },
                    },
                    key=TEST_PAYMENT_SECRET,
                    salt=USER_ENSURE_RESPONSE_SALT,
                )
            },
        )

        response = self.client.post(
            customer.get_absolute_url(),
            {
                "add_customer_owner": "1",
                "email": "invited@example.com",
                "full_name": "Invited User",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(customer.owners.exists())
        self.assertFalse(HostedIdentity.objects.filter(external_id="44").exists())
        existing.refresh_from_db()
        self.assertEqual(existing.email, "other@example.com")
        self.assertContains(
            response, "Hosted username matches a local user with a different e-mail."
        )

    @override_settings(
        HOSTED_USER_CREATE_API="https://hosted.example/users/ensure/",
        PAYMENT_SECRET=TEST_PAYMENT_SECRET,
    )
    @responses.activate
    def test_customer_detail_rejects_case_insensitive_username_only_hosted_match(self):
        customer = self.create_customer()
        existing = User.objects.create_user(
            username="Collision", email="other@example.com"
        )
        responses.add(
            responses.POST,
            "https://hosted.example/users/ensure/",
            json={
                "payload": dumps(
                    {
                        "created": False,
                        "user": {
                            "provider": settings.HOSTED_IDENTITY_PROVIDER,
                            "external_id": "45",
                            "profile": {
                                "username": "collision",
                                "last_name": "Invited User",
                                "email": "invited@example.com",
                            },
                        },
                    },
                    key=TEST_PAYMENT_SECRET,
                    salt=USER_ENSURE_RESPONSE_SALT,
                )
            },
        )

        response = self.client.post(
            customer.get_absolute_url(),
            {
                "add_customer_owner": "1",
                "email": "invited@example.com",
                "full_name": "Invited User",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(customer.owners.exists())
        self.assertFalse(HostedIdentity.objects.filter(external_id="45").exists())
        existing.refresh_from_db()
        self.assertEqual(existing.email, "other@example.com")
        self.assertContains(
            response, "Hosted username matches a local user with a different e-mail."
        )

    @override_settings(
        HOSTED_USER_CREATE_API="https://hosted.example/users/ensure/",
        PAYMENT_SECRET=TEST_PAYMENT_SECRET,
    )
    @responses.activate
    def test_customer_detail_uses_default_provider_for_hosted_identity(self):
        customer = self.create_customer()
        existing = User.objects.create_user(
            username="collision", email="other@example.com"
        )
        HostedIdentity.objects.create(
            provider=settings.HOSTED_IDENTITY_PROVIDER,
            external_id="46",
            user=existing,
        )
        responses.add(
            responses.POST,
            "https://hosted.example/users/ensure/",
            json={
                "payload": dumps(
                    {
                        "created": False,
                        "user": {
                            "external_id": "46",
                            "profile": {
                                "username": "collision",
                                "last_name": "Invited User",
                                "email": "invited@example.com",
                            },
                        },
                    },
                    key=TEST_PAYMENT_SECRET,
                    salt=USER_ENSURE_RESPONSE_SALT,
                )
            },
        )

        response = self.client.post(
            customer.get_absolute_url(),
            {
                "add_customer_owner": "1",
                "email": "invited@example.com",
                "full_name": "Invited User",
            },
        )

        self.assertRedirects(response, f"{customer.get_absolute_url()}?tab=owners")
        self.assertIn(existing, customer.owners.all())
        existing.refresh_from_db()
        self.assertEqual(existing.email, "invited@example.com")

    @override_settings(
        HOSTED_USER_CREATE_API="https://hosted.example/users/ensure/",
        PAYMENT_SECRET=TEST_PAYMENT_SECRET,
    )
    @responses.activate
    def test_customer_detail_keeps_customer_on_hosted_error(self):
        customer = self.create_customer()
        responses.add(
            responses.POST,
            "https://hosted.example/users/ensure/",
            status=400,
        )

        response = self.client.post(
            customer.get_absolute_url(),
            {
                "add_customer_owner": "1",
                "email": "broken@example.com",
                "full_name": "Broken User",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(customer.owners.exists())
        self.assertFalse(User.objects.filter(email="broken@example.com").exists())
        self.assertContains(response, "Could not add account administrator")

    @override_settings(
        HOSTED_USER_CREATE_API="https://hosted.example/users/ensure/",
        PAYMENT_SECRET=TEST_PAYMENT_SECRET,
    )
    @responses.activate
    def test_customer_detail_keeps_customer_on_hosted_connection_error(self):
        customer = self.create_customer()
        responses.add(
            responses.POST,
            "https://hosted.example/users/ensure/",
            body=requests.ConnectionError("connection failed"),
        )

        response = self.client.post(
            customer.get_absolute_url(),
            {
                "add_customer_owner": "1",
                "email": "broken@example.com",
                "full_name": "Broken User",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(customer.owners.exists())
        self.assertFalse(User.objects.filter(email="broken@example.com").exists())
        self.assertContains(response, "Could not add account administrator")

    def test_service(self):
        Package.objects.create(name="community", price=0)
        customer = self.create_customer()
        payment = Payment.objects.create(customer=customer, amount=1)
        service = Service.objects.create(customer=customer)
        expires = timezone.now() + timedelta(days=1)
        subscription1 = service.subscription_set.create(
            package=Package.objects.create(
                name="x1",
                verbose="pkg1",
                price=42,
                category=ServiceCategory.SHARED,
            ),
            expires=expires,
            payment=payment,
        )
        subscription2 = service.subscription_set.create(
            package=Package.objects.create(
                name="x2",
                verbose="pkg2",
                price=99,
                category=ServiceCategory.SHARED,
            ),
            expires=expires,
            payment=payment,
        )
        self.assertTrue(subscription1.enabled)
        self.assertTrue(subscription2.enabled)
        response = self.client.get(service.get_absolute_url())
        self.assertContains(response, "pkg1")
        self.assertContains(response, "pkg2")

        # Test renewal quote
        response = self.client.post(
            service.get_absolute_url(),
            {
                "action": "renewal",
                "kind": InvoiceKind.QUOTE,
                "subscription": subscription1.pk,
            },
            follow=True,
        )
        invoice = Invoice.objects.get()
        self.assertEqual(invoice.kind, InvoiceKind.QUOTE)
        self.assertEqual(invoice.total_amount, 42)
        self.assertEqual(
            invoice.all_items[0].start_date,
            timezone.localdate(expires) + timedelta(days=1),
        )
        self.assertRedirects(response, invoice.get_absolute_url())
        self.assertContains(response, f"Quote {invoice.number}")
        self.assertNotContains(response, "Followup as")
        self.assertContains(response, "Issue invoice")

        # Convert to invoice
        response = self.client.post(
            invoice.get_absolute_url(),
            {"confirm_invoice": "1", "invoice": "1"},
            follow=True,
        )
        children = invoice.invoice_set.all()
        self.assertEqual(len(children), 1)
        child = children[0]
        self.assertEqual(child.kind, InvoiceKind.INVOICE)
        self.assertEqual(child.total_amount, 42)
        self.assertEqual(
            child.all_items[0].start_date,
            timezone.localdate(expires) + timedelta(days=1),
        )
        self.assertContains(response, f"Invoice {child.number}")
        self.assertNotContains(response, "Issue invoice")

        response = self.client.get(invoice.get_absolute_url())
        self.assertContains(response, "Followup as")
        self.assertNotContains(response, "Issue invoice")

        # Second conversion should fail
        response = self.client.post(invoice.get_absolute_url())
        self.assertContains(response, f"Quote {invoice.number}")

        # Test renewal invoices
        response = self.client.post(
            service.get_absolute_url(),
            {
                "action": "renewal",
                "kind": InvoiceKind.INVOICE,
                "subscription": subscription2.pk,
                "customer_reference": "PO1234",
                "customer_note": "Custom note",
                "confirm_invoice": "1",
            },
            follow=True,
        )
        invoice = Invoice.objects.exclude(pk__in={invoice.pk, child.pk}).get()
        self.assertEqual(invoice.customer_reference, "PO1234")
        self.assertEqual(invoice.customer_note, "Custom note")
        self.assertEqual(invoice.kind, InvoiceKind.INVOICE)
        self.assertEqual(invoice.total_amount, 99)
        self.assertEqual(
            invoice.all_items[0].start_date,
            timezone.localdate(expires) + timedelta(days=1),
        )
        self.assertRedirects(response, invoice.get_absolute_url())
        self.assertContains(response, f"Invoice {invoice.number}")
        self.assertNotContains(response, "Followup as")
        self.assertNotContains(response, "Issue invoice")

        # Test disabling
        response = self.client.post(
            service.get_absolute_url(), {"disable": 1, "subscription": subscription1.pk}
        )
        self.assertRedirects(response, service.get_absolute_url())
        subscription1.refresh_from_db()
        self.assertFalse(subscription1.enabled)

    def test_service_invoice_requires_confirmation(self):
        service = self.create_extended_service()
        subscription = service.subscription_set.get()

        response = self.client.post(
            service.get_absolute_url(),
            {
                "action": "renewal",
                "kind": InvoiceKind.INVOICE,
                "subscription": subscription.pk,
                "customer_reference": "PO1234",
                "customer_note": "Custom note",
            },
            follow=True,
        )

        self.assertRedirects(response, service.get_absolute_url())
        self.assertEqual(Invoice.objects.count(), 0)
        self.assertContains(
            response, "Please confirm that you want to issue a final invoice."
        )

        response = self.client.post(
            service.get_absolute_url(),
            {
                "action": "renewal",
                "kind": InvoiceKind.QUOTE,
                "subscription": 999999,
            },
            follow=True,
        )

        self.assertRedirects(response, service.get_absolute_url())
        self.assertEqual(Invoice.objects.count(), 0)
        self.assertContains(response, "Error in parameter subscription")

    def test_service_maintenance_window(self):
        service = self.create_extended_service()

        response = self.client.get(service.get_absolute_url())
        self.assertContains(response, 'name="maintenance_window"')
        self.assertContains(response, "Update maintenance window")

        response = self.client.post(
            service.get_absolute_url(),
            {
                "update_maintenance_window": 1,
                "maintenance_window": "Sundays 02:00 UTC",
            },
        )
        self.assertRedirects(response, service.get_absolute_url())

        service.refresh_from_db()
        self.assertEqual(service.maintenance_window, "Sundays 02:00 UTC")

        interaction = Interaction.objects.get(customer=service.customer)
        self.assertEqual(interaction.origin, Interaction.Origin.MAINTENANCE_WINDOW)
        self.assertEqual(interaction.user, self.user)
        self.assertEqual(
            interaction.summary, f"Maintenance window updated for service {service.pk}"
        )
        self.assertEqual(interaction.content, "Sundays 02:00 UTC")
        self.assertEqual(
            interaction.details,
            {
                "service_id": service.pk,
                "service_title": service.site_title,
                "service_url": service.site_url,
                "old_value": "",
                "new_value": "Sundays 02:00 UTC",
            },
        )

        response = self.client.post(
            service.get_absolute_url(),
            {
                "update_maintenance_window": 1,
                "maintenance_window": "Sundays 02:00 UTC",
            },
        )
        self.assertRedirects(response, service.get_absolute_url())
        self.assertEqual(
            Interaction.objects.filter(customer=service.customer).count(), 1
        )

    def test_service_maintenance_window_requires_active_extended_support(self):
        Package.objects.create(name="community", price=0)
        basic = Package.objects.create(
            name="basic",
            verbose="Basic support",
            price=300,
            category=ServiceCategory.SUPPORT,
        )
        customer = self.create_customer()
        payment = Payment.objects.create(customer=customer, amount=1)
        basic_service = Service.objects.create(customer=customer)
        basic_service.subscription_set.create(
            package=basic,
            expires=timezone.now() + timedelta(days=30),
            payment=payment,
        )
        expired_service = self.create_extended_service(
            expires=timezone.now() - timedelta(days=1)
        )
        disabled_service = self.create_extended_service(enabled=False)

        for service in (basic_service, expired_service, disabled_service):
            response = self.client.get(service.get_absolute_url())
            self.assertNotContains(response, "Update maintenance window")

            response = self.client.post(
                service.get_absolute_url(),
                {
                    "update_maintenance_window": 1,
                    "maintenance_window": "Sundays 02:00 UTC",
                },
            )
            self.assertEqual(response.status_code, 403)
            service.refresh_from_db()
            self.assertEqual(service.maintenance_window, "")

        self.assertFalse(Interaction.objects.exists())

    def test_service_maintenance_window_requires_change_service_permission(self):
        service = self.create_extended_service()
        readonly_user = User.objects.create_user(
            username="readonly", email="readonly@example.com", is_staff=True
        )
        self.client.force_login(readonly_user)

        response = self.client.get(service.get_absolute_url())
        self.assertEqual(response.status_code, 403)

        response = self.client.post(
            service.get_absolute_url(),
            {
                "update_maintenance_window": 1,
                "maintenance_window": "Sundays 02:00 UTC",
            },
        )
        self.assertEqual(response.status_code, 403)

        service.refresh_from_db()
        self.assertEqual(service.maintenance_window, "")
        self.assertFalse(Interaction.objects.exists())

    def test_extended_service_list_shows_maintenance_window(self):
        self.create_extended_service(maintenance_window="Sundays 02:00 UTC")

        response = self.client.get(
            reverse("crm:service-list", kwargs={"kind": "extended"})
        )

        self.assertContains(response, "Extended support services")
        self.assertContains(response, "Sundays 02:00 UTC")

    @responses.activate
    def test_customer_quote(self):
        cnb_mock_rates()
        Package.objects.create(name="community", price=0)
        package = Package.objects.create(name="x1", verbose="pkg1", price=42)
        customer = self.create_customer()

        response = self.client.get(customer.get_absolute_url())
        self.assertContains(response, "New service purchase")
        self.assertContains(response, "Quote")
        self.assertContains(response, "Invoice")

        response = self.client.post(
            customer.get_absolute_url(),
            {
                "package": package.id,
                "customer_reference": "PO123456",
                "currency": 1,
                "kind": InvoiceKind.QUOTE,
            },
        )
        invoice = Invoice.objects.get()
        self.assertEqual(invoice.total_amount, 1027)
        self.assertRedirects(response, invoice.get_absolute_url())

        customer.discount = Discount.objects.create(
            description="Libre discount", percents=50
        )
        customer.save()

        response = self.client.post(
            customer.get_absolute_url(),
            {
                "package": package.id,
                "customer_reference": "PO123456",
                "currency": 1,
                "kind": InvoiceKind.QUOTE,
            },
        )
        invoice = Invoice.objects.exclude(pk=invoice.pk).get()
        self.assertEqual(invoice.total_amount, Decimal("513.50"))
        self.assertRedirects(response, invoice.get_absolute_url())

        response = self.client.post(
            customer.get_absolute_url(),
            {
                "package": package.id,
                "customer_reference": "PO123456",
                "currency": 1,
                "kind": InvoiceKind.INVOICE,
            },
        )
        self.assertEqual(Invoice.objects.count(), 2)
        self.assertContains(
            response, "Please confirm that you want to issue a final invoice."
        )

        existing_invoices = set(Invoice.objects.values_list("pk", flat=True))
        response = self.client.post(
            customer.get_absolute_url(),
            {
                "package": package.id,
                "customer_reference": "PO123456",
                "currency": 1,
                "kind": InvoiceKind.INVOICE,
                "confirm_invoice": "1",
            },
        )
        invoice = Invoice.objects.exclude(pk__in=existing_invoices).get()
        self.assertEqual(invoice.kind, InvoiceKind.INVOICE)
        self.assertRedirects(response, invoice.get_absolute_url())

    def test_service_invalid_customer_reference(self):
        Package.objects.create(name="community", price=0)
        customer = self.create_customer()
        payment = Payment.objects.create(customer=customer, amount=1)
        service = Service.objects.create(customer=customer)
        expires = timezone.now() + timedelta(days=1)
        subscription = service.subscription_set.create(
            package=Package.objects.create(
                name="x1",
                verbose="pkg1",
                price=42,
                category=ServiceCategory.SHARED,
            ),
            expires=expires,
            payment=payment,
        )

        response = self.client.post(
            service.get_absolute_url(),
            {
                "action": "renewal",
                "kind": InvoiceKind.INVOICE,
                "subscription": subscription.pk,
                "customer_reference": "x" * 101,
            },
            follow=True,
        )

        self.assertRedirects(response, service.get_absolute_url())
        self.assertEqual(Invoice.objects.count(), 0)
        self.assertContains(response, "Error in parameter customer_reference")

    def create_invoice(
        self, amount: Decimal, kind: InvoiceKind = InvoiceKind.INVOICE
    ) -> Invoice:
        invoice = Invoice.objects.create(
            kind=kind,
            category=ServiceCategory.HOSTING,
            customer=self.create_customer(),
            currency=Currency.EUR,
        )
        invoice.invoiceitem_set.create(description="Refund", unit_price=amount)
        return invoice

    def test_refund_confirmation_form_visibility(self):
        negative_invoice = self.create_invoice(Decimal(-100))
        response = self.client.get(negative_invoice.get_absolute_url())
        self.assertContains(response, "Confirm refund done")

        positive_invoice = self.create_invoice(Decimal(100))
        response = self.client.get(positive_invoice.get_absolute_url())
        self.assertNotContains(response, "Confirm refund done")

        quote = self.create_invoice(Decimal(-100), kind=InvoiceKind.QUOTE)
        response = self.client.get(quote.get_absolute_url())
        self.assertNotContains(response, "Confirm refund done")

        paid_invoice = self.create_invoice(Decimal(-100))
        Payment.objects.create(
            customer=paid_invoice.customer,
            amount=-100,
            description="Manual refund",
            paid_invoice=paid_invoice,
            state=Payment.PROCESSED,
        )
        response = self.client.get(paid_invoice.get_absolute_url())
        self.assertNotContains(response, "Confirm refund done")

    @patch.object(Invoice, "generate_receipt")
    def test_confirm_negative_invoice_refund(self, mock_generate_receipt):
        invoice = self.create_invoice(Decimal(-100))
        description = "Refunded by bank transfer"

        response = self.client.post(
            invoice.get_absolute_url(),
            {"confirm_refund": "1", "description": description},
        )

        self.assertRedirects(response, invoice.get_absolute_url())
        payment = Payment.objects.get()
        self.assertEqual(payment.state, Payment.PROCESSED)
        self.assertEqual(payment.backend, "manual")
        self.assertEqual(payment.customer, invoice.customer)
        self.assertEqual(payment.amount, -100)
        self.assertEqual(payment.description, description)
        self.assertEqual(payment.extra["source"], "crm")
        self.assertEqual(payment.extra["action"], "refund-confirmed")
        self.assertEqual(payment.extra["invoice"], invoice.number)
        self.assertEqual(payment.extra["description"], description)
        self.assertEqual(payment.paid_invoice, invoice)
        mock_generate_receipt.assert_called_once()

        invoice.refresh_from_db()
        self.assertTrue(invoice.is_paid)
        interaction = Interaction.objects.get(customer=invoice.customer)
        self.assertEqual(interaction.origin, Interaction.Origin.MANUAL_PAYMENT)
        self.assertEqual(interaction.user, self.user)
        self.assertIn(description, interaction.summary)
        self.assertEqual(interaction.content, description)
        self.assertEqual(interaction.details["description"], description)
        self.assertEqual(interaction.details["payment_id"], str(payment.pk))
        self.assertEqual(interaction.details["invoice"], invoice.number)

        response = self.client.get(
            invoice.customer.get_absolute_url(), {"tab": "interactions"}
        )
        self.assertContains(response, description)

    @patch.object(Invoice, "generate_receipt")
    def test_confirm_negative_invoice_refund_requires_correction_permission(
        self, mock_generate_receipt
    ):
        invoice = self.create_invoice(Decimal(-100))
        readonly_user = User.objects.create_user(
            username="readonly", email="readonly@example.com", is_staff=True
        )
        view_invoice_permission = Permission.objects.get(
            codename="view_invoice", content_type__app_label="invoices"
        )
        readonly_user.user_permissions.add(view_invoice_permission)
        self.client.force_login(readonly_user)

        response = self.client.get(invoice.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Confirm refund done")

        response = self.client.post(invoice.get_absolute_url(), {"confirm_refund": "1"})

        self.assertEqual(response.status_code, 403)
        self.assertEqual(Payment.objects.count(), 0)
        self.assertEqual(Interaction.objects.count(), 0)
        mock_generate_receipt.assert_not_called()

    @patch.object(Invoice, "generate_receipt")
    def test_confirm_negative_invoice_refund_without_description(
        self, mock_generate_receipt
    ):
        invoice = self.create_invoice(Decimal(-100))

        response = self.client.post(invoice.get_absolute_url(), {"confirm_refund": "1"})

        self.assertRedirects(response, invoice.get_absolute_url())
        payment = Payment.objects.get()
        self.assertEqual(payment.description, f"Refund for invoice {invoice.number}")
        self.assertNotIn("description", payment.extra)
        mock_generate_receipt.assert_called_once()

    @patch.object(Invoice, "generate_receipt")
    def test_confirm_negative_invoice_refund_repeated_post(self, mock_generate_receipt):
        invoice = self.create_invoice(Decimal(-100))

        self.client.post(invoice.get_absolute_url(), {"confirm_refund": "1"})
        response = self.client.post(invoice.get_absolute_url(), {"confirm_refund": "1"})

        self.assertRedirects(response, invoice.get_absolute_url())
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(Interaction.objects.count(), 1)
        mock_generate_receipt.assert_called_once()

    @patch.object(Invoice, "generate_receipt")
    def test_confirm_negative_invoice_refund_invalid_description(
        self, mock_generate_receipt
    ):
        invoice = self.create_invoice(Decimal(-100))

        response = self.client.post(
            invoice.get_absolute_url(),
            {"confirm_refund": "1", "description": "x" * 201},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Payment.objects.count(), 0)
        self.assertEqual(Interaction.objects.count(), 0)
        mock_generate_receipt.assert_not_called()
        self.assertContains(response, "Error in parameter description")

    def test_interaction_detail_renders_email_content(self):
        customer = self.create_customer()
        interaction = customer.interaction_set.create(
            origin=Interaction.Origin.EMAIL,
            summary="Payment completed",
            content="<strong>HTML body</strong>",
            details={
                "subject": "Payment completed",
                "notification": "payment_completed",
                "recipients": ["billing@example.com"],
            },
        )

        response = self.client.get(
            reverse("crm:interaction-detail", kwargs={"pk": interaction.pk})
        )

        self.assertContains(response, "Payment completed")
        self.assertContains(response, "payment_completed")
        self.assertContains(response, "billing@example.com")
        self.assertContains(response, "HTML body")

    def test_customer_detail_keeps_interaction_details_on_interactions_tab(self):
        customer = self.create_customer()
        interaction = customer.interaction_set.create(
            origin=Interaction.Origin.ZAMMAD_ATTACHMENT,
            summary="contract.pdf",
            content="contract.pdf",
            remote_id=500,
            details={
                "ticket_id": 10,
                "article_id": 100,
                "attachment_id": 500,
                "filename": "contract.pdf",
            },
        )
        interaction.attachment.save("contract.pdf", ContentFile(b"PDF content"))

        response = self.client.get(customer.get_absolute_url(), {"tab": "interactions"})

        self.assertContains(response, "contract.pdf")
        self.assertNotContains(response, "Ticket ID")
        self.assertContains(response, interaction.attachment_download_url)
        self.assertContains(response, "Download")

        response = self.client.get(
            reverse("crm:interaction-detail", kwargs={"pk": interaction.pk})
        )

        self.assertContains(response, "Ticket ID")
        self.assertContains(response, "10")
        self.assertContains(response, "Article ID")
        self.assertContains(response, "100")

    def test_interaction_detail_renders_old_rows_without_details(self):
        customer = self.create_customer()
        interaction = customer.interaction_set.create(
            origin=Interaction.Origin.MANUAL_PAYMENT,
            summary="Legacy manual payment",
            content="Invoice: 2024-0001\nPayment: 123",
        )

        response = self.client.get(
            reverse("crm:interaction-detail", kwargs={"pk": interaction.pk})
        )

        self.assertContains(response, "Legacy manual payment")
        self.assertContains(response, "Invoice: 2024-0001\nPayment: 123")

    def test_interaction_download_missing_attachment(self):
        customer = self.create_customer()
        interaction = customer.interaction_set.create(
            origin=Interaction.Origin.MANUAL_PAYMENT,
            summary="No attachment",
            content="No attachment",
        )

        response = self.client.get(
            reverse("crm:interaction-download", kwargs={"pk": interaction.pk})
        )

        self.assertEqual(response.status_code, 404)


class CRMIssuancePermissionTestCase(BaseCRMTestCase):
    def setUp(self) -> None:
        Package.objects.create(name="community", price=0)
        self.package = Package.objects.create(
            name="basic", verbose="Basic", price=100, category=ServiceCategory.SUPPORT
        )
        self.target = Package.objects.create(
            name="extended",
            verbose="Extended",
            price=600,
            category=ServiceCategory.SUPPORT,
        )
        self.customer = self.create_customer()
        self.service = Service.objects.create(customer=self.create_customer("Service"))
        self.subscription = self.service.subscription_set.create(
            package=self.package,
            payment=Payment.objects.create(customer=self.service.customer, amount=100),
            expires=timezone.now() + timedelta(days=30),
        )

    def login_staff(self, *permissions: str) -> None:
        user = User.objects.create_user(
            username=str(User.objects.count()), is_staff=True
        )
        for permission in permissions:
            app, codename = permission.split(".")
            user.user_permissions.add(
                Permission.objects.get(content_type__app_label=app, codename=codename)
            )
        self.client.force_login(user)

    def issuance_requests(self):
        yield self.customer, {"package": self.package.pk, "currency": Currency.EUR}
        yield self.service, {"subscription": self.subscription.pk, "action": "renewal"}
        yield (
            self.service,
            {
                "subscription": self.subscription.pk,
                "action": "upgrade",
                "package": self.target.name,
            },
        )

    @patch.object(Invoice, "generate_files")
    def test_editors_without_add_permission(self, generate_files):
        for permissions in (
            (),
            ("invoices.view_invoice",),
            ("invoices.view_invoice", "invoices.change_invoice"),
        ):
            self.login_staff(
                "payments.view_customer",
                "payments.change_customer",
                "weblate_web.change_service",
                *permissions,
            )
            for source, data in self.issuance_requests():
                url = source.get_absolute_url()
                with self.subTest(permissions=permissions, data=data):
                    response = self.client.get(url)
                    self.assertNotContains(response, "data-crm-invoice-confirm")
                    self.assertNotContains(response, "Upgrade to Extended")
                    for kind in (InvoiceKind.QUOTE, InvoiceKind.INVOICE):
                        response = self.client.post(
                            url, {**data, "kind": kind, "confirm_invoice": "1"}
                        )
                        self.assertEqual(response.status_code, 403)
        self.assertFalse(Invoice.objects.exists())
        generate_files.assert_not_called()
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.package, self.package)

    def test_add_permission_requires_source_edit_permission(self):
        self.login_staff("payments.view_customer", "invoices.add_invoice")
        self.assertNotContains(
            self.client.get(self.customer.get_absolute_url()), "New service purchase"
        )
        for source, data in self.issuance_requests():
            response = self.client.post(
                source.get_absolute_url(), {**data, "kind": InvoiceKind.QUOTE}
            )
            self.assertEqual(response.status_code, 403)
        self.assertFalse(Invoice.objects.exists())

    @patch.object(Invoice, "generate_files")
    def test_editors_with_add_permission(self, _generate_files):
        for permissions in ((), ("invoices.view_invoice",)):
            self.login_staff(
                "payments.view_customer",
                "payments.change_customer",
                "weblate_web.change_service",
                "invoices.add_invoice",
                *permissions,
            )
            for source, data in self.issuance_requests():
                url = source.get_absolute_url()
                self.assertContains(self.client.get(url), "data-crm-invoice-confirm")
                for kind in (InvoiceKind.QUOTE, InvoiceKind.INVOICE):
                    with self.subTest(permissions=permissions, data=data, kind=kind):
                        existing = set(Invoice.objects.values_list("pk", flat=True))
                        response = self.client.post(
                            url, {**data, "kind": kind, "confirm_invoice": "1"}
                        )
                        invoice = Invoice.objects.exclude(pk__in=existing).get()
                        self.assertEqual(invoice.kind, kind)
                        self.assertRedirects(
                            response,
                            invoice.get_absolute_url() if permissions else url,
                            fetch_redirect_response=False,
                        )

    def test_upgrade_without_payment_requires_add_permission(self):
        self.login_staff("weblate_web.change_service")
        self.target.price = 105
        self.target.save(update_fields=["price"])
        url = self.service.get_absolute_url()
        response = self.client.get(url)
        self.assertNotContains(response, "Upgrade to Extended")
        data = {
            "action": "upgrade",
            "package": self.target.name,
            "subscription": self.subscription.pk,
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 403)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.package, self.package)

        self.login_staff("weblate_web.change_service", "invoices.add_invoice")
        self.assertContains(self.client.get(url), "Upgrade to Extended")
        response = self.client.post(url, data)
        self.assertRedirects(response, url)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.package, self.target)
        self.assertFalse(Invoice.objects.exists())


class CRMVATIssuanceTestCase(BaseCRMTestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(
            username="admin", email="admin@example.com"
        )
        self.client.force_login(self.user)

    @patch.object(Invoice, "generate_files")
    def test_staff_documents_for_hidden_packages(self, _generate_files):
        customer = self.create_customer()
        customer.origin = HOSTED_ORIGIN
        customer.save(update_fields=["origin"])
        Service.objects.create(customer=customer, hosted_billing=42)
        call_command("sync_packages", stdout=StringIO())
        legacy = Package.objects.get(name="hosted:medium")
        hidden_support = Package.objects.create(
            name="private-support",
            verbose="Private support",
            price=42,
            category=ServiceCategory.SUPPORT,
            hidden=True,
        )
        url = customer.get_absolute_url()
        response = self.client.get(url)
        self.assertContains(response, f'<option value="{legacy.pk}">{legacy}</option>')
        self.assertContains(
            response, f'<option value="{hidden_support.pk}">{hidden_support}</option>'
        )
        self.assertContains(response, 'id="crm-invoice-confirm-dialog"')

        for package in (legacy, hidden_support):
            for kind in (InvoiceKind.QUOTE, InvoiceKind.INVOICE):
                with self.subTest(package=package.name, kind=kind):
                    response = self.client.post(
                        url,
                        {
                            "package": package.pk,
                            "currency": Currency.EUR,
                            "kind": kind,
                            "confirm_invoice": "1",
                        },
                    )
                    document = Invoice.objects.get(
                        customer=customer, kind=kind, invoiceitem__package=package
                    )
                    self.assertRedirects(
                        response,
                        document.get_absolute_url(),
                        fetch_redirect_response=False,
                    )
                    self.assertEqual(document.get_package(), package)
                    self.assertNotIn("hosted_renewal", document.extra)

    def test_service_invoice_blocks_failed_vat_validation(self):
        Package.objects.create(name="community", price=0)
        package = Package.objects.create(name="x1", verbose="pkg1", price=42)
        customer = self.create_customer()
        payment = Payment.objects.create(customer=customer, amount=1)
        service = Service.objects.create(customer=customer)
        subscription = service.subscription_set.create(
            package=package,
            expires=timezone.now() + timedelta(days=30),
            payment=payment,
        )

        with patch.object(
            Customer,
            "validate_vat_for_issuance",
            side_effect=ValidationError("Invalid VAT"),
        ):
            response = self.client.post(
                service.get_absolute_url(),
                {
                    "action": "renewal",
                    "kind": InvoiceKind.INVOICE,
                    "subscription": subscription.pk,
                    "confirm_invoice": "1",
                },
                follow=True,
            )

        self.assertFalse(Invoice.objects.exists())
        self.assertContains(response, "VAT ID could not be validated")

    def test_customer_invoice_blocks_failed_vat_validation(self):
        package = Package.objects.create(name="x1", verbose="pkg1", price=42)
        customer = self.create_customer()

        with patch.object(
            Customer,
            "validate_vat_for_issuance",
            side_effect=ValidationError("Invalid VAT"),
        ):
            response = self.client.post(
                customer.get_absolute_url(),
                {
                    "package": package.pk,
                    "currency": Currency.EUR,
                    "kind": InvoiceKind.INVOICE,
                    "confirm_invoice": "1",
                },
                follow=True,
            )

        self.assertFalse(Invoice.objects.exists())
        self.assertContains(response, "VAT ID could not be validated")

    @patch.object(Invoice, "generate_files")
    def test_service_invoice_records_vat_outage(self, generate_files):
        Package.objects.create(name="community", price=0)
        package = Package.objects.create(
            name="x1",
            verbose="pkg1",
            price=42,
            category=ServiceCategory.SHARED,
        )
        customer = self.create_customer()
        Customer.objects.filter(pk=customer.pk).update(
            vat="DE136695976", vat_validated=timezone.now()
        )
        customer.refresh_from_db()
        payment = Payment.objects.create(customer=customer, amount=1)
        service = Service.objects.create(customer=customer)
        subscription = service.subscription_set.create(
            package=package,
            expires=timezone.now() + timedelta(days=30),
            payment=payment,
        )
        warning = ValidationError("VIES unavailable", code="MS_UNAVAILABLE")

        with patch.object(Customer, "validate_vat_for_issuance", return_value=warning):
            response = self.client.post(
                service.get_absolute_url(),
                {
                    "action": "renewal",
                    "kind": InvoiceKind.INVOICE,
                    "subscription": subscription.pk,
                    "confirm_invoice": "1",
                },
                follow=True,
            )

        invoice = Invoice.objects.get()
        interaction = Interaction.objects.get(customer=customer)
        self.assertRedirects(response, invoice.get_absolute_url())
        self.assertContains(response, "VIES is temporarily unavailable")
        self.assertEqual(interaction.details["invoice"], invoice.number)
        self.assertEqual(interaction.details["code"], "MS_UNAVAILABLE")
        generate_files.assert_called_once_with()


@override_settings(  # ruff:ignore[too-many-public-methods]
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        }
    }
)
class IncomeTrackingTestCase(BaseCRMTestCase):
    user: User
    customer: Customer

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_superuser(
            username="admin", email="admin@example.com"
        )
        # Add the view_income permission
        permission = Permission.objects.get(
            codename="view_income", content_type__app_label="invoices"
        )
        self.user.user_permissions.add(permission)
        self.client.force_login(self.user)

        # Create test customer
        self.customer = self.create_customer()

    def create_test_invoice(self, year, month, category, amount):
        """Create a test income record with the specified parameters."""
        # Mock exchange rates
        cnb_mock_rates()

        issue_date = date(year, month, 15)
        invoice = Invoice.objects.create(
            kind=InvoiceKind.INVOICE,
            category=category,
            customer=self.customer,
            issue_date=issue_date,
            currency=Currency.EUR,
        )
        invoice.invoiceitem_set.create(
            description="Test item", quantity=1, unit_price=amount
        )
        if issue_date < IncomeView.INVOICE_DATA_START:
            payment = Payment.objects.create(
                amount=int(amount),
                currency=Payment.CURRENCY_EUR,
                customer=self.customer,
                description="Historical test payment",
                paid_invoice=invoice,
                state=Payment.PROCESSED,
            )
            Payment.objects.filter(pk=payment.pk).update(
                created=timezone.make_aware(
                    datetime.combine(issue_date, datetime.min.time())
                )
            )
        return invoice

    def create_historical_payment(  # ruff:ignore[too-many-parameters]
        self,
        payment_date: date,
        amount: int,
        *,
        currency: int = Payment.CURRENCY_EUR,
        extra: dict | None = None,
        paid_invoice: Invoice | None = None,
        state: int = Payment.PROCESSED,
    ) -> Payment:
        payment = Payment.objects.create(
            amount=amount,
            currency=currency,
            customer=self.customer,
            description="Historical test payment",
            extra=extra or {},
            paid_invoice=paid_invoice,
            state=state,
        )
        Payment.objects.filter(pk=payment.pk).update(
            created=timezone.make_aware(
                datetime.combine(payment_date, datetime.min.time())
            )
        )
        payment.refresh_from_db()
        return payment

    def test_income_permission_required(self):
        """Test that income view requires permission."""
        # Create a regular user without permission
        regular_user = User.objects.create_user(
            username="regular", email="regular@example.com", is_staff=True
        )
        self.client.force_login(regular_user)

        response = self.client.get(reverse("crm:income"))
        self.assertEqual(response.status_code, 403)

    @responses.activate
    def test_annual_categories_reconcile_across_income_sources(self):
        self.create_historical_payment(date(2023, 6, 1), 100, extra={"plan": 1})
        self.create_test_invoice(2024, 10, ServiceCategory.DEDICATED, Decimal(200))
        invoice = self.create_test_invoice(
            2024, 11, ServiceCategory.SUPPORT, Decimal(300)
        )
        self.create_historical_payment(date(2024, 10, 1), 999, paid_invoice=invoice)
        original = self.create_test_invoice(
            2025, 5, ServiceCategory.SHARED, Decimal(100)
        )
        correction = self.create_test_invoice(
            2025, 6, ServiceCategory.SHARED, Decimal(-40)
        )
        correction.correction_of = original
        correction.save(update_fields=["correction_of"])
        self.create_test_invoice(2025, 12, ServiceCategory.SHARED, Decimal(900))

        rows = IncomeView().get_annual_trend_rows(
            [2023, 2024, 2025, 2026], date(2025, 6, 30)
        )

        self.assertEqual([row["year"] for row in rows], [2023, 2024, 2025])
        self.assertEqual(rows[0]["categories"][ServiceCategory.SHARED], 100)
        self.assertEqual(rows[1]["categories"][ServiceCategory.DEDICATED], 200)
        self.assertEqual(rows[1]["categories"][ServiceCategory.SUPPORT], 300)
        self.assertEqual(rows[2]["categories"][ServiceCategory.SHARED], 60)
        self.assertTrue(rows[2]["is_ytd"])
        for row, expected in zip(rows, (100, 500, 60), strict=True):
            self.assertEqual(row["amount"], expected)
            self.assertEqual(sum(row["categories"].values()), expected)

    @responses.activate
    def test_annual_category_chart_preserves_offsetting_and_negative_income(self):
        self.create_test_invoice(2024, 11, ServiceCategory.SUPPORT, Decimal(-100))
        self.create_test_invoice(2024, 12, ServiceCategory.DONATE, Decimal(100))
        self.create_test_invoice(2025, 5, ServiceCategory.SHARED, Decimal(50))
        view = IncomeView()
        rows = view.get_annual_trend_rows([2023, 2024, 2025], date(2025, 6, 30))
        self.assertEqual([row["year"] for row in rows], [2024, 2025])
        self.assertEqual(rows[0]["amount"], 0)

        chart = ElementTree.fromstring(  # ruff:ignore[suspicious-xml-element-tree-usage]
            view.generate_svg_annual_category_chart(rows)
        )
        namespace = {"svg": "http://www.w3.org/2000/svg"}
        zero_y = float(chart.findall("svg:line", namespace)[-1].attrib["y1"])
        circles = chart.findall("svg:circle", namespace)
        self.assertEqual(len(circles), 6)
        negative = next(
            circle for circle in circles if "€-100" in "".join(circle.itertext())
        )
        self.assertGreater(float(negative.attrib["cy"]), zero_y)
        self.assertTrue(
            all(60 <= float(circle.attrib["cy"]) <= 340 for circle in circles)
        )
        self.assertIn("YTD", "".join(chart.itertext()))
        self.assertNotIn("Dedicated hosting", "".join(chart.itertext()))
        self.assertEqual(view.generate_svg_annual_category_chart([]), "")

    @responses.activate
    def test_annual_categories_share_queries_and_cache(self):
        for category in IncomeView.INCOME_CATEGORIES:
            self.create_test_invoice(2025, 1, category or 0, Decimal(100))
        view = IncomeView()
        with self.assertNumQueries(1):
            rows = view.get_annual_trend_rows([2025], date(2025, 6, 30))
        with self.assertNumQueries(0):
            cached_rows = view.get_annual_trend_rows([2025], date(2025, 6, 30))
        self.assertEqual(rows, cached_rows)
        self.assertEqual(rows[0]["amount"], 700)
        self.assertTrue(all(amount == 100 for amount in rows[0]["categories"].values()))

    @responses.activate
    def test_annual_category_chart_handles_single_negative_year(self):
        self.create_test_invoice(2025, 5, ServiceCategory.SUPPORT, Decimal(-100))
        view = IncomeView()
        rows = view.get_annual_trend_rows([2025], date(2025, 6, 30))
        chart = ElementTree.fromstring(  # ruff:ignore[suspicious-xml-element-tree-usage]
            view.generate_svg_annual_category_chart(rows)
        )
        circle = chart.find("{http://www.w3.org/2000/svg}circle")
        assert circle is not None
        self.assertEqual(float(circle.attrib["cx"]), 400)
        self.assertGreater(float(circle.attrib["cy"]), 60)

    @responses.activate
    def test_category_rolling_trends_share_windows_and_reconcile(self):
        for year, month, category, amount in (
            (2024, 1, ServiceCategory.SHARED, 100),
            (2024, 6, ServiceCategory.DEDICATED, 200),
            (2024, 12, ServiceCategory.SUPPORT, -50),
            (2025, 1, ServiceCategory.SHARED, 150),
            (2025, 2, ServiceCategory.DEDICATED, 300),
            (2025, 3, ServiceCategory.SHARED, -150),
            (2025, 6, ServiceCategory.SUPPORT, -20),
            (2025, 11, ServiceCategory.DONATE, 30),
            (2025, 12, ServiceCategory.UNCATEGORIZED, 40),
        ):
            self.create_test_invoice(year, month, category, Decimal(amount))

        for name, kwargs in (
            ("crm:income-year", {"year": 2025}),
            ("crm:income-month", {"year": 2025, "month": 12}),
        ):
            with (
                self.subTest(view=name),
                patch.object(
                    IncomeView, "_get_current_date", return_value=date(2026, 4, 15)
                ),
            ):
                response = self.client.get(reverse(name, kwargs=kwargs))
            trend = response.context["rolling_trend"]
            self.assertEqual(trend["window_months"], 12)
            self.assertEqual(trend["period_month"], 12)
            categories = {
                row["category"]: row
                for row in response.context["category_rolling_rows"]
            }
            self.assertEqual(categories[ServiceCategory.SHARED]["rolling_total"], 0)
            self.assertEqual(categories[ServiceCategory.SHARED]["change_percent"], -100)
            self.assertEqual(
                categories[ServiceCategory.DEDICATED]["change_percent"], 50
            )
            self.assertEqual(categories[ServiceCategory.SUPPORT]["previous_total"], -50)
            self.assertFalse(categories[ServiceCategory.SUPPORT]["has_change_percent"])
            self.assertFalse(categories[ServiceCategory.DONATE]["has_change_percent"])
            self.assertEqual(categories[None]["rolling_total"], 40)
            for key in ("rolling_total", "previous_total", "change_amount"):
                self.assertEqual(
                    sum(row[key] for row in categories.values()), trend[key]
                )
            self.assertContains(response, "Rolling trends by category")

    @responses.activate
    def test_category_rolling_trends_use_common_partial_windows_without_extra_queries(
        self,
    ):
        self.create_test_invoice(2025, 1, ServiceCategory.SUPPORT, Decimal(100))
        self.create_test_invoice(2025, 6, ServiceCategory.DEDICATED, Decimal(200))
        view = IncomeView()
        with (
            self.assertNumQueries(2),
            patch.object(
                IncomeView, "_get_current_date", return_value=date(2026, 1, 15)
            ),
        ):
            trend = view.get_rolling_window_summary(2025, 6)
        assert trend is not None
        self.assertEqual(trend["window_months"], 3)
        categories = {row["category"]: row for row in trend["categories"]}
        self.assertEqual(categories[ServiceCategory.DEDICATED]["previous_total"], 0)
        self.assertEqual(categories[ServiceCategory.DEDICATED]["rolling_total"], 200)
        self.assertEqual(categories[ServiceCategory.SUPPORT]["previous_total"], 100)
        self.assertEqual(categories[ServiceCategory.SUPPORT]["rolling_total"], 0)
        self.assertEqual(categories[ServiceCategory.HOSTING]["change_amount"], 0)

    @responses.activate
    def test_income_yearly_view(self):
        """Test yearly income view."""
        cnb_mock_rates()
        current_year = timezone.localdate().year

        # Create test invoices
        self.create_test_invoice(
            current_year, 1, ServiceCategory.HOSTING, Decimal(1000)
        )
        self.create_test_invoice(
            current_year, 2, ServiceCategory.SUPPORT, Decimal(2000)
        )
        self.create_test_invoice(
            current_year, 3, ServiceCategory.HOSTING, Decimal(1500)
        )

        response = self.client.get(reverse("crm:income"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Income Tracking")
        self.assertContains(response, str(current_year))

    @responses.activate
    def test_income_yearly_view_shows_annual_trend_with_ytd(self):
        self.create_historical_payment(date(2023, 6, 1), 100)
        self.create_test_invoice(2025, 5, ServiceCategory.HOSTING, Decimal(300))
        self.create_test_invoice(2025, 12, ServiceCategory.HOSTING, Decimal(900))

        with patch.object(
            IncomeView, "_get_current_date", return_value=date(2025, 6, 30)
        ):
            response = self.client.get(
                reverse("crm:income-year", kwargs={"year": 2025})
            )

        trend_rows = {row["year"]: row for row in response.context["annual_trend_rows"]}
        self.assertEqual(trend_rows[2023]["amount"], Decimal(100))
        self.assertEqual(trend_rows[2025]["amount"], Decimal(300))
        self.assertTrue(trend_rows[2025]["is_ytd"])
        chart = ElementTree.fromstring(  # ruff:ignore[suspicious-xml-element-tree-usage]
            response.context["annual_trend_chart_svg"]
        )
        self.assertEqual(chart.attrib["class"], "annual-income-chart")
        self.assertContains(response, "Annual income trend")
        self.assertContains(response, "annual-income-chart")
        self.assertContains(response, "YTD")

    @responses.activate
    def test_annual_income_trend_uses_bounded_queries_and_cache(self):
        self.create_historical_payment(date(2023, 6, 1), 100)
        self.create_test_invoice(2025, 5, ServiceCategory.HOSTING, Decimal(300))
        view = IncomeView()
        years = [2023, 2024, 2025]
        current_date = date(2025, 6, 30)

        with self.assertNumQueries(4):
            rows = view.get_annual_trend_rows(years, current_date)
        with self.assertNumQueries(0):
            cached_rows = view.get_annual_trend_rows(years, current_date)

        self.assertEqual(rows, cached_rows)
        self.assertEqual([row["year"] for row in rows], years)

    def test_income_uses_hybrid_cutoff_without_duplicates(self):
        historical_invoice = Invoice.objects.create(
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            customer=self.customer,
            issue_date=date(2024, 10, 31),
            currency=Currency.EUR,
        )
        historical_invoice.invoiceitem_set.create(
            description="Ignored historical invoice",
            quantity=1,
            unit_price=Decimal(900),
        )
        self.create_historical_payment(
            date(2024, 10, 31),
            100,
            paid_invoice=historical_invoice,
        )

        cutoff_invoice = Invoice.objects.create(
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.SUPPORT,
            customer=self.customer,
            issue_date=IncomeView.INVOICE_DATA_START,
            currency=Currency.EUR,
        )
        cutoff_invoice.invoiceitem_set.create(
            description="Authoritative cutoff invoice",
            quantity=1,
            unit_price=Decimal(200),
        )
        self.create_historical_payment(
            date(2024, 10, 31),
            700,
            paid_invoice=cutoff_invoice,
        )

        response = self.client.get(reverse("crm:income-year", kwargs={"year": 2024}))

        self.assertEqual(response.context["total_income"], Decimal(300))
        self.assertEqual(response.context["monthly_data"]["10"], Decimal(100))
        self.assertEqual(response.context["monthly_data"]["11"], Decimal(200))

    def test_invoice_summary_rounding_stays_in_single_query(self) -> None:
        issue_date = IncomeView.INVOICE_DATA_START
        discount = Discount.objects.create(description="Half price", percents=50)
        rounded_line = Invoice.objects.create(
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            customer=self.customer,
            issue_date=issue_date,
            currency=Currency.EUR,
        )
        rounded_line.invoiceitem_set.create(
            description="Fractional-cent line", unit_price=Decimal("0.005")
        )
        discounted = Invoice.objects.create(
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            customer=self.customer,
            issue_date=issue_date,
            currency=Currency.EUR,
            discount=discount,
        )
        discounted.invoiceitem_set.create(description="Discounted", unit_price=101)
        with self.assertNumQueries(1):
            rows = IncomeView()._get_invoice_summary_rows(  # pylint: disable=protected-access
                year=issue_date.year,
                month=issue_date.month,
                period="month",
            )

        totals = {row["pk"]: row["total_no_vat"] for row in rows}
        self.assertEqual(totals[rounded_line.pk], Decimal("0.01"))
        self.assertEqual(totals[discounted.pk], Decimal("50.50"))

    def test_income_includes_only_processed_historical_payments(self):
        self.create_historical_payment(date(2023, 1, 1), 100)
        for state in (
            Payment.NEW,
            Payment.PENDING,
            Payment.REJECTED,
            Payment.ACCEPTED,
        ):
            self.create_historical_payment(date(2023, 1, 1), 1000, state=state)

        response = self.client.get(reverse("crm:income-year", kwargs={"year": 2023}))

        self.assertEqual(response.context["total_income"], Decimal(100))

    def test_income_uses_historical_payment_amount_without_vat(self):
        customer = self.create_customer()
        customer.country = "CZ"
        customer.save(update_fields=["country"])
        payment = Payment.objects.create(
            amount=121,
            amount_fixed=True,
            customer=customer,
            description="Historical VAT payment",
            state=Payment.PROCESSED,
        )
        Payment.objects.filter(pk=payment.pk).update(
            created=timezone.make_aware(
                datetime.combine(date(2023, 1, 1), datetime.min.time())
            )
        )

        response = self.client.get(reverse("crm:income-year", kwargs={"year": 2023}))

        self.assertEqual(response.context["total_income"], Decimal(100))

    @responses.activate
    def test_income_separates_hosting_types_and_combines_uncategorized(self):
        cnb_mock_rates()
        for category, amount in (
            (ServiceCategory.SHARED, 100),
            (ServiceCategory.DEDICATED, 200),
            (ServiceCategory.HOSTING, 300),
            (ServiceCategory.UNCATEGORIZED, 400),
        ):
            self.create_test_invoice(2025, 1, category, Decimal(amount))
        response = self.client.get(reverse("crm:income-year", kwargs={"year": 2025}))
        income = response.context["income_data"]
        self.assertEqual(income["Shared hosting"], Decimal(100))
        self.assertEqual(income["Dedicated hosting"], Decimal(200))
        self.assertEqual(income["Hosting"], Decimal(300))
        self.assertEqual(income["Uncategorized"], Decimal(400))
        self.assertEqual(response.context["total_income"], Decimal(1000))
        self.assertIn("Shared hosting", response.context["pie_chart_svg"])
        self.assertIn("Dedicated hosting", response.context["pie_chart_svg"])

    def test_income_infers_historical_categories_and_keeps_unknown(self):
        support_package = Package.objects.create(
            name="historical-support",
            verbose="Historical support",
            price=100,
            category=ServiceCategory.SUPPORT,
        )
        self.create_historical_payment(
            date(2023, 1, 1),
            100,
            extra={"reward": 1},
        )
        self.create_historical_payment(
            date(2023, 1, 2),
            200,
            extra={"plan": 1},
        )
        self.create_historical_payment(
            date(2023, 1, 3),
            300,
            extra={"subscription": support_package.name},
        )
        self.create_historical_payment(date(2023, 1, 4), 400)

        response = self.client.get(reverse("crm:income-year", kwargs={"year": 2023}))

        self.assertEqual(response.context["income_data"]["Donation"], Decimal(100))
        self.assertEqual(
            response.context["income_data"]["Shared hosting"], Decimal(200)
        )
        self.assertEqual(response.context["income_data"]["Support"], Decimal(300))
        self.assertEqual(response.context["income_data"]["Uncategorized"], Decimal(400))

    def test_income_identifies_hosted_billing_with_unchanged_plan(self):
        self.create_historical_payment(
            date(2023, 1, 1),
            200,
            extra={"plan": None, "period": "y", "billing": 9730},
        )

        response = self.client.get(reverse("crm:income-year", kwargs={"year": 2023}))

        self.assertEqual(
            response.context["income_data"]["Shared hosting"], Decimal(200)
        )
        self.assertEqual(response.context["income_data"]["Hosting"], Decimal(0))

    def test_income_converts_historical_fiat_payments_to_eur(self):
        payment_date = date(2023, 2, 1)
        ExchangeRates.datacache[payment_date.isoformat()] = {
            "EUR": Decimal(25),
            "USD": Decimal(20),
            "GBP": Decimal(30),
        }
        self.create_historical_payment(
            payment_date,
            100,
            currency=Payment.CURRENCY_CZK,
        )
        self.create_historical_payment(
            payment_date,
            100,
            currency=Payment.CURRENCY_USD,
        )
        self.create_historical_payment(
            payment_date,
            100,
            currency=Payment.CURRENCY_GBP,
        )

        response = self.client.get(reverse("crm:income-year", kwargs={"year": 2023}))

        self.assertEqual(response.context["total_income"], Decimal(204))
        rows = {row["year"]: row for row in response.context["annual_trend_rows"]}
        self.assertEqual(rows[2023]["categories"][None], Decimal(204))

    def test_income_converts_non_eur_invoice_to_eur(self):
        invoice_date = date(2025, 2, 1)
        ExchangeRates.datacache[invoice_date.isoformat()] = {
            "EUR": Decimal(25),
            "USD": Decimal(20),
        }
        invoice = Invoice.objects.create(
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            customer=self.customer,
            issue_date=invoice_date,
            currency=Currency.USD,
        )
        invoice.invoiceitem_set.create(
            description="USD invoice",
            quantity=1,
            unit_price=Decimal(100),
        )

        response = self.client.get(reverse("crm:income-year", kwargs={"year": 2025}))

        self.assertEqual(response.context["total_income"], Decimal(80))
        rows = {row["year"]: row for row in response.context["annual_trend_rows"]}
        self.assertEqual(rows[2025]["categories"][ServiceCategory.HOSTING], Decimal(80))

    def test_income_converts_historical_btc_payments_to_eur(self):
        payment_date = date(2023, 3, 1)
        ExchangeRates.datacache[payment_date.isoformat()] = {
            "EUR": Decimal(25),
        }
        ExchangeRates.btc_datacache[payment_date.isoformat()] = Decimal(1_000_000)
        self.create_historical_payment(
            payment_date,
            100_000_000,
            currency=Payment.CURRENCY_BTC,
        )

        response = self.client.get(reverse("crm:income-year", kwargs={"year": 2023}))

        self.assertEqual(response.context["total_income"], Decimal(40_000))

    @responses.activate
    def test_income_monthly_view(self):
        """Test monthly income view."""
        cnb_mock_rates()
        current_year = timezone.localdate().year

        # Create test invoices for different categories
        self.create_test_invoice(
            current_year, 3, ServiceCategory.HOSTING, Decimal(1000)
        )
        self.create_test_invoice(
            current_year, 3, ServiceCategory.SUPPORT, Decimal(2000)
        )
        self.create_test_invoice(current_year, 3, ServiceCategory.DEVEL, Decimal(3000))

        response = self.client.get(
            reverse("crm:income-month", kwargs={"year": current_year, "month": 3})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Income by Category")
        self.assertContains(response, "Hosting")
        self.assertContains(response, "Support")
        self.assertContains(response, "Development / Consultations")

    @responses.activate
    def test_income_monthly_view_shows_rolling_trend(self):
        """Test monthly income view exposes rolling 12-month trend data."""
        cnb_mock_rates()
        selected_year = timezone.localdate().year - 1

        self.create_test_invoice(
            selected_year - 1, 1, ServiceCategory.HOSTING, Decimal(100)
        )
        self.create_test_invoice(
            selected_year - 1, 6, ServiceCategory.HOSTING, Decimal(400)
        )
        self.create_test_invoice(
            selected_year, 4, ServiceCategory.HOSTING, Decimal(500)
        )
        self.create_test_invoice(
            selected_year, 12, ServiceCategory.HOSTING, Decimal(600)
        )

        response = self.client.get(
            reverse("crm:income-month", kwargs={"year": selected_year, "month": 12})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Rolling trend")

        trend = response.context["rolling_trend"]
        self.assertEqual(trend["rolling_total"], Decimal(1100))
        self.assertEqual(trend["previous_total"], Decimal(500))
        self.assertEqual(trend["change_amount"], Decimal(600))
        self.assertEqual(trend["change_percent"], Decimal(120))
        self.assertEqual(trend["period_year"], selected_year)
        self.assertEqual(trend["period_month"], 12)
        self.assertEqual(trend["window_months"], 12)

    @responses.activate
    def test_income_monthly_view_uses_partial_windows_for_limited_history(self):
        """Test rolling trend uses shorter comparable windows for limited history."""
        cnb_mock_rates()
        selected_year = timezone.localdate().year - 1

        self.create_test_invoice(
            selected_year - 1, 6, ServiceCategory.HOSTING, Decimal(100)
        )
        self.create_test_invoice(
            selected_year - 1, 7, ServiceCategory.HOSTING, Decimal(200)
        )
        self.create_test_invoice(
            selected_year - 1, 8, ServiceCategory.HOSTING, Decimal(300)
        )
        self.create_test_invoice(
            selected_year - 1, 9, ServiceCategory.HOSTING, Decimal(400)
        )
        self.create_test_invoice(
            selected_year - 1, 10, ServiceCategory.HOSTING, Decimal(500)
        )
        self.create_test_invoice(
            selected_year - 1, 11, ServiceCategory.HOSTING, Decimal(600)
        )
        self.create_test_invoice(
            selected_year - 1, 12, ServiceCategory.HOSTING, Decimal(700)
        )
        self.create_test_invoice(
            selected_year, 1, ServiceCategory.HOSTING, Decimal(800)
        )
        self.create_test_invoice(
            selected_year, 2, ServiceCategory.HOSTING, Decimal(900)
        )
        self.create_test_invoice(
            selected_year, 3, ServiceCategory.HOSTING, Decimal(1000)
        )

        response = self.client.get(
            reverse("crm:income-month", kwargs={"year": selected_year, "month": 3})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Rolling trend")

        trend = response.context["rolling_trend"]
        self.assertEqual(trend["window_months"], 5)
        self.assertEqual(trend["rolling_total"], Decimal(4000))
        self.assertEqual(trend["previous_total"], Decimal(1500))
        self.assertEqual(trend["change_amount"], Decimal(2500))

    def test_income_monthly_view_handles_boundary_year(self):
        """Test monthly income view does not fail for boundary years."""
        response = self.client.get(
            reverse("crm:income-month", kwargs={"year": 1, "month": 12})
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["rolling_trend"])

    @responses.activate
    def test_income_monthly_view_excludes_current_month_from_rolling_trend(self):
        """Test monthly rolling trend skips the current incomplete month."""
        cnb_mock_rates()
        selected_year = 2026

        self.create_test_invoice(2024, 4, ServiceCategory.HOSTING, Decimal(100))
        self.create_test_invoice(2024, 9, ServiceCategory.HOSTING, Decimal(400))
        self.create_test_invoice(2025, 5, ServiceCategory.HOSTING, Decimal(500))
        self.create_test_invoice(
            selected_year, 4, ServiceCategory.HOSTING, Decimal(600)
        )

        with patch.object(
            IncomeView, "_get_current_date", return_value=date(2026, 4, 15)
        ):
            response = self.client.get(
                reverse("crm:income-month", kwargs={"year": selected_year, "month": 4})
            )

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["rolling_trend"])
        self.assertNotContains(response, "Rolling trend")

    @responses.activate
    def test_income_filters_only_invoices(self):
        """Test that income view only shows INVOICE kind, not quotes."""
        cnb_mock_rates()
        current_year = timezone.localdate().year

        # Create invoice
        invoice = Invoice.objects.create(
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            customer=self.customer,
            issue_date=date(current_year, 1, 15),
            currency=Currency.EUR,
        )
        invoice.invoiceitem_set.create(
            description="Invoice item", quantity=1, unit_price=Decimal(1000)
        )

        # Create quote (should not be counted)
        quote = Invoice.objects.create(
            kind=InvoiceKind.QUOTE,
            category=ServiceCategory.HOSTING,
            customer=self.customer,
            issue_date=date(current_year, 1, 15),
            currency=Currency.EUR,
        )
        quote.invoiceitem_set.create(
            description="Quote item", quantity=1, unit_price=Decimal(5000)
        )

        response = self.client.get(
            reverse("crm:income-year", kwargs={"year": current_year})
        )
        self.assertEqual(response.status_code, 200)

        # Check that total income only includes the invoice, not the quote
        # The income should be 1000 (invoice) in EUR
        self.assertContains(response, "EUR")

    @responses.activate
    def test_income_uses_amount_without_vat(self):
        """Test that income report totals stay VAT-exclusive."""
        cnb_mock_rates()
        current_year = timezone.localdate().year
        customer = self.create_customer()
        customer.country = "CZ"
        customer.save(update_fields=["country"])

        invoice = Invoice.objects.create(
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            customer=customer,
            issue_date=date(current_year, 1, 15),
            currency=Currency.EUR,
            vat_rate=21,
        )
        invoice.invoiceitem_set.create(
            description="Invoice item",
            quantity=1,
            unit_price=Decimal(100),
        )

        response = self.client.get(
            reverse("crm:income-year", kwargs={"year": current_year})
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total_income"], Decimal(100))

    @responses.activate
    def test_income_counts_duplicate_invoice_totals(self):
        """Test that identical invoices in one bucket are both counted."""
        cnb_mock_rates()
        current_year = timezone.localdate().year

        self.create_test_invoice(current_year, 1, ServiceCategory.HOSTING, Decimal(100))
        self.create_test_invoice(current_year, 1, ServiceCategory.HOSTING, Decimal(100))

        response = self.client.get(
            reverse("crm:income-year", kwargs={"year": current_year})
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total_income"], Decimal(200))
        self.assertEqual(response.context["income_data"]["Hosting"], Decimal(200))
        self.assertEqual(response.context["monthly_data"]["01"], Decimal(200))

    @responses.activate
    def test_income_monthly_data_keeps_duplicate_invoices(self):
        """Test monthly data counts duplicate invoices with equal totals."""
        cnb_mock_rates()
        current_year = timezone.localdate().year

        self.create_test_invoice(current_year, 1, ServiceCategory.HOSTING, Decimal(100))
        self.create_test_invoice(current_year, 1, ServiceCategory.HOSTING, Decimal(100))

        monthly_data, monthly_category_data = IncomeView().get_monthly_data(
            current_year
        )
        self.assertEqual(monthly_data["01"], Decimal(200))
        self.assertEqual(
            monthly_category_data["01"][ServiceCategory.HOSTING], Decimal(200)
        )

    def test_income_year_navigation(self):
        """Test year navigation."""
        current_year = timezone.localdate().year
        self.create_historical_payment(date(2018, 1, 1), 100)

        response = self.client.get(
            reverse("crm:income-year", kwargs={"year": current_year})
        )
        self.assertEqual(response.status_code, 200)

        # Check for year links
        self.assertContains(response, str(current_year - 1))
        self.assertContains(response, str(current_year))
        self.assertContains(response, str(current_year + 1))
        self.assertIn(2018, response.context["years"])

    def test_income_yearly_view_handles_low_boundary_year(self):
        """Test yearly income view does not fail for low boundary years."""
        response = self.client.get(reverse("crm:income-year", kwargs={"year": 2}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["monthly_breakdown_rows"]), 12)

    def test_income_yearly_view_handles_max_year(self):
        """Test yearly income view does not fail for the max supported year."""
        response = self.client.get(reverse("crm:income-year", kwargs={"year": 9999}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["monthly_breakdown_rows"]), 12)

    @responses.activate
    def test_income_svg_chart_generation(self):
        """Test that SVG charts are generated."""
        cnb_mock_rates()
        current_year = timezone.localdate().year

        self.create_test_invoice(
            current_year, 1, ServiceCategory.HOSTING, Decimal(1000)
        )

        response = self.client.get(
            reverse("crm:income-year", kwargs={"year": current_year})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<svg")
        self.assertContains(response, "</svg>")

    def test_income_monthly_svg_chart_uses_full_width(self):
        """Test that daily income bars do not leave unused horizontal space."""
        days = [str(day) for day in range(1, 32)]
        daily_data = {day: Decimal(0) for day in days}
        daily_category_data = {
            day: {category: Decimal(0) for category in IncomeView.INCOME_CATEGORIES}
            for day in days
        }
        daily_data["31"] = Decimal(100)
        daily_category_data["31"][ServiceCategory.HOSTING] = Decimal(100)

        svg = IncomeView().generate_svg_stacked_bar_chart(
            daily_data, daily_category_data, 2026, 1
        )
        tree = ElementTree.fromstring(svg)  # ruff:ignore[suspicious-xml-element-tree-usage]
        width = float(tree.attrib["viewBox"].split()[2])
        label_positions = [
            float(element.attrib["x"])
            for element in tree.iter()
            if element.tag.endswith("text")
        ]

        self.assertGreater(max(label_positions), width * 0.9)

    def test_income_yearly_svg_chart_uses_plain_month_numbers(self):
        """Test that yearly income chart labels months without leading zeroes."""
        month_keys = [f"{month:02d}" for month in range(1, 13)]
        monthly_data = {month: Decimal(0) for month in month_keys}
        monthly_category_data = {
            month: {category: Decimal(0) for category in IncomeView.INCOME_CATEGORIES}
            for month in month_keys
        }
        monthly_data["12"] = Decimal(100)
        monthly_category_data["12"][ServiceCategory.HOSTING] = Decimal(100)

        svg = IncomeView().generate_svg_stacked_bar_chart(
            monthly_data, monthly_category_data, 2026
        )
        tree = ElementTree.fromstring(svg)  # ruff:ignore[suspicious-xml-element-tree-usage]
        labels = [
            element.text for element in tree.iter() if element.tag.endswith("text")
        ]

        self.assertIn("monthly-income-chart", tree.attrib["class"])
        self.assertEqual(labels, [str(month) for month in range(1, 13)])

    def test_income_pie_chart_labels_slices_without_legend(self):
        """Test that the pie chart uses the SVG area without an external legend."""
        view = IncomeView()
        svg = view.generate_svg_pie_chart(
            {
                ServiceCategory.HOSTING: Decimal(100),
                ServiceCategory.SUPPORT: Decimal(200),
                ServiceCategory.DEVEL: Decimal(300),
                ServiceCategory.DONATE: Decimal(400),
            }
        )
        tree = ElementTree.fromstring(svg)  # ruff:ignore[suspicious-xml-element-tree-usage]
        width, height = (float(value) for value in tree.attrib["viewBox"].split()[2:])
        paths = [element for element in tree.iter() if element.tag.endswith("path")]
        legend_markers = [
            element for element in tree.iter() if element.tag.endswith("rect")
        ]
        slice_labels = [
            element
            for element in tree.iter()
            if element.attrib.get("class") == "pie-chart-label"
        ]
        expected_radius = min(width, height) / 2 - view.PIE_CHART_MARGIN

        self.assertEqual(width, height)
        self.assertIn(f"A{expected_radius},{expected_radius}", paths[0].attrib["d"])
        self.assertEqual(legend_markers, [])
        self.assertEqual(len(slice_labels), 4)
        self.assertEqual(slice_labels[0].attrib["stroke-width"], "1.2")
        self.assertEqual(slice_labels[0].attrib["stroke-opacity"], ".6")

    @responses.activate
    def test_income_category_breakdown(self):
        """Test category breakdown in yearly view."""
        cnb_mock_rates()
        current_year = timezone.localdate().year

        # Create invoices in different categories
        self.create_test_invoice(
            current_year, 1, ServiceCategory.HOSTING, Decimal(1000)
        )
        self.create_test_invoice(
            current_year, 2, ServiceCategory.SUPPORT, Decimal(2000)
        )
        self.create_test_invoice(current_year, 3, ServiceCategory.DEVEL, Decimal(3000))
        self.create_test_invoice(current_year, 4, ServiceCategory.DONATE, Decimal(500))

        response = self.client.get(
            reverse("crm:income-year", kwargs={"year": current_year})
        )
        self.assertEqual(response.status_code, 200)

        # All categories should be shown
        self.assertContains(response, "Hosting")
        self.assertContains(response, "Support")
        self.assertContains(response, "Development / Consultations")
        self.assertContains(response, "Donation")

    @responses.activate
    def test_income_yearly_view_shows_rolling_trend_rows(self):
        """Test yearly view exposes rolling 12-month trend data."""
        cnb_mock_rates()
        selected_year = timezone.localdate().year - 1

        self.create_test_invoice(
            selected_year - 1, 1, ServiceCategory.HOSTING, Decimal(100)
        )
        self.create_test_invoice(
            selected_year - 1, 6, ServiceCategory.HOSTING, Decimal(400)
        )
        self.create_test_invoice(
            selected_year, 4, ServiceCategory.HOSTING, Decimal(500)
        )
        self.create_test_invoice(
            selected_year, 12, ServiceCategory.HOSTING, Decimal(600)
        )

        response = self.client.get(
            reverse("crm:income-year", kwargs={"year": selected_year})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Rolling window")

        trend = response.context["rolling_trend"]
        self.assertEqual(trend["rolling_total"], Decimal(1100))
        self.assertEqual(trend["previous_total"], Decimal(500))
        self.assertEqual(trend["change_amount"], Decimal(600))
        self.assertEqual(trend["change_percent"], Decimal(120))
        self.assertEqual(trend["period_year"], selected_year)
        self.assertEqual(trend["period_month"], 12)
        self.assertEqual(trend["window_months"], 12)

        december_row = response.context["monthly_breakdown_rows"][11]
        self.assertEqual(december_row["month"], "12")
        self.assertEqual(december_row["amount"], Decimal(600))
        self.assertEqual(december_row["window_months"], 12)
        self.assertEqual(december_row["rolling_total"], Decimal(1100))
        self.assertEqual(december_row["previous_total"], Decimal(500))
        self.assertEqual(december_row["change_amount"], Decimal(600))

    @responses.activate
    def test_income_yearly_view_early_month_trend_uses_full_lookback(self):
        """Test early-month rolling trend includes the full 24-month lookback."""
        cnb_mock_rates()
        selected_year = timezone.localdate().year - 1

        self.create_test_invoice(
            selected_year - 2, 2, ServiceCategory.HOSTING, Decimal(50)
        )
        self.create_test_invoice(
            selected_year - 2, 3, ServiceCategory.HOSTING, Decimal(250)
        )
        self.create_test_invoice(
            selected_year - 2, 12, ServiceCategory.HOSTING, Decimal(150)
        )
        self.create_test_invoice(
            selected_year - 1, 1, ServiceCategory.HOSTING, Decimal(200)
        )
        self.create_test_invoice(
            selected_year - 1, 2, ServiceCategory.HOSTING, Decimal(100)
        )
        self.create_test_invoice(
            selected_year - 1, 12, ServiceCategory.HOSTING, Decimal(400)
        )
        self.create_test_invoice(
            selected_year, 1, ServiceCategory.HOSTING, Decimal(300)
        )

        response = self.client.get(
            reverse("crm:income-year", kwargs={"year": selected_year})
        )
        self.assertEqual(response.status_code, 200)

        january_row = response.context["monthly_breakdown_rows"][0]
        self.assertEqual(january_row["month"], "01")
        self.assertEqual(january_row["amount"], Decimal(300))
        self.assertEqual(january_row["window_months"], 12)
        self.assertEqual(january_row["rolling_total"], Decimal(800))
        self.assertEqual(january_row["previous_total"], Decimal(650))
        self.assertEqual(january_row["change_amount"], Decimal(150))

    @responses.activate
    def test_income_yearly_view_uses_local_year_for_trend_month(self):
        """Test yearly rolling trend follows the local date at New Year."""
        cnb_mock_rates()
        selected_year = 2025

        self.create_test_invoice(
            selected_year - 1, 1, ServiceCategory.HOSTING, Decimal(100)
        )
        self.create_test_invoice(
            selected_year - 1, 6, ServiceCategory.HOSTING, Decimal(400)
        )
        self.create_test_invoice(
            selected_year, 4, ServiceCategory.HOSTING, Decimal(500)
        )
        self.create_test_invoice(
            selected_year, 12, ServiceCategory.HOSTING, Decimal(600)
        )

        with patch.object(
            IncomeView, "_get_current_date", return_value=date(2026, 1, 1)
        ):
            response = self.client.get(
                reverse("crm:income-year", kwargs={"year": selected_year})
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["rolling_trend"]["period_month"], 12)

    @responses.activate
    def test_income_yearly_view_excludes_current_month_from_rolling_trend(self):
        """Test yearly rolling trend ends at the last complete month."""
        cnb_mock_rates()
        selected_year = 2026

        self.create_test_invoice(2024, 4, ServiceCategory.HOSTING, Decimal(100))
        self.create_test_invoice(2024, 9, ServiceCategory.HOSTING, Decimal(400))
        self.create_test_invoice(2025, 5, ServiceCategory.HOSTING, Decimal(500))
        self.create_test_invoice(
            selected_year, 3, ServiceCategory.HOSTING, Decimal(600)
        )
        self.create_test_invoice(
            selected_year, 4, ServiceCategory.HOSTING, Decimal(700)
        )

        with patch.object(
            IncomeView, "_get_current_date", return_value=date(2026, 4, 15)
        ):
            response = self.client.get(
                reverse("crm:income-year", kwargs={"year": selected_year})
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["rolling_trend"]["period_month"], 3)
        self.assertEqual(
            response.context["rolling_trend"]["rolling_total"], Decimal(1100)
        )
        self.assertEqual(
            response.context["rolling_trend"]["previous_total"], Decimal(500)
        )

        march_row = response.context["monthly_breakdown_rows"][2]
        self.assertTrue(march_row["trend_available"])
        self.assertEqual(march_row["rolling_total"], Decimal(1100))

        april_row = response.context["monthly_breakdown_rows"][3]
        self.assertEqual(april_row["amount"], Decimal(700))
        self.assertFalse(april_row["trend_available"])

    @responses.activate
    def test_income_yearly_breakdown_trend_uses_bounded_queries(self):
        """Test yearly trend breakdown uses one query per income source."""
        cnb_mock_rates()
        selected_year = timezone.localdate().year - 1

        self.create_test_invoice(
            selected_year - 1, 12, ServiceCategory.HOSTING, Decimal(100)
        )
        self.create_test_invoice(
            selected_year, 12, ServiceCategory.HOSTING, Decimal(200)
        )

        view = IncomeView()
        monthly_data, _ = view.get_monthly_data(selected_year)

        with self.assertNumQueries(2):
            rows = view.get_yearly_breakdown_rows(selected_year, monthly_data)

        self.assertEqual(len(rows), 12)
        self.assertEqual(rows[11]["rolling_total"], Decimal(200))

    @responses.activate
    def test_income_yearly_context_reuses_breakdown_trend_data(self):
        """Test yearly context does not repeat the trend aggregation query."""
        cnb_mock_rates()
        selected_year = timezone.localdate().year - 1

        self.create_test_invoice(
            selected_year - 1, 12, ServiceCategory.HOSTING, Decimal(100)
        )
        self.create_test_invoice(
            selected_year, 12, ServiceCategory.HOSTING, Decimal(200)
        )

        view = IncomeView()
        view.kwargs = {"year": selected_year}

        with self.assertNumQueries(7):
            context = view.get_context_data()

        self.assertEqual(context["rolling_trend"]["rolling_total"], Decimal(200))

    def test_income_future_year_skips_rolling_trend_aggregation(self):
        """Test future yearly view skips unused rolling trend aggregation."""
        future_year = timezone.localdate().year + 1
        view = IncomeView()
        view.kwargs = {"year": future_year}

        with self.assertNumQueries(5):
            context = view.get_context_data()

        self.assertIsNone(context["rolling_trend"])
        self.assertEqual(context["category_rolling_rows"], [])
        self.assertTrue(
            all(not row["trend_available"] for row in context["monthly_breakdown_rows"])
        )

    def test_hosted_snapshot_labels(self):
        service = Service.objects.create(
            customer=self.create_customer(),
            hosted_billing=42,
            hosted_snapshot_at=timezone.now(),
        )
        for metadata, labels in (
            ({"state": "active", "payment_mode": "local"}, ("Active", "Local")),
            ({"state": "trial", "payment_mode": "external"}, ("Trial", "External")),
            (
                {"state": "terminated", "payment_mode": "invalid-mode"},
                ("Terminated", "Unknown payment mode"),
            ),
            (
                {"state": "invalid-state"},
                ("Unknown billing state", "Unknown payment mode"),
            ),
            ({}, ("Unknown billing state", "Unknown payment mode")),
        ):
            with self.subTest(metadata=metadata):
                service.hosted_snapshot = metadata
                service.save(update_fields=["hosted_snapshot"])
                response = self.client.get(service.get_absolute_url())
                for label in labels:
                    self.assertContains(response, label)
                self.assertNotContains(response, "invalid-mode")
                self.assertNotContains(response, "invalid-state")
                service.refresh_from_db()
                self.assertEqual(service.hosted_snapshot, metadata)

    def test_hosted_service_without_subscription(self):
        customer = self.create_customer()
        service = Service.objects.create(customer=customer, hosted_billing=42)
        Service.objects.create(customer=customer)
        for kind in ("all", "hosted"):
            response = self.client.get(
                reverse("crm:service-list", kwargs={"kind": kind})
            )
            self.assertContains(response, "Hosted billing #42")
            self.assertContains(response, "No support subscription")
        self.assertEqual(list(response.context["object_list"]), [service])
        response = self.client.get(service.get_absolute_url())
        self.assertContains(response, "Last Hosted synchronization")
        self.assertContains(response, "Never synchronized")

    def test_service_list_views(self):
        """Test various service list views."""
        # Community package is required by the Service.update_status() method
        Package.objects.create(name="community", price=0)
        customer = self.create_customer()
        payment = Payment.objects.create(customer=customer, amount=1)

        # Create services with different types of packages
        dedicated_service = Service.objects.create(customer=customer)
        dedicated_service.subscription_set.create(
            package=Package.objects.create(
                name="dedicated:160k",
                verbose="Dedicated 160k",
                price=100,
                category=ServiceCategory.DEDICATED,
            ),
            expires=timezone.now() + timedelta(days=30),
            payment=payment,
        )

        shared_service = Service.objects.create(customer=customer)
        shared_service.subscription_set.create(
            package=Package.objects.create(
                name="hosted:10k",
                verbose="Hosted 10k",
                price=50,
                category=ServiceCategory.SHARED,
            ),
            expires=timezone.now() + timedelta(days=30),
            payment=payment,
        )

        support_service = Service.objects.create(customer=customer)
        support_service.subscription_set.create(
            package=Package.objects.create(
                name="basic",
                verbose="Basic Support",
                price=600,
                category=ServiceCategory.SUPPORT,
            ),
            expires=timezone.now() + timedelta(days=30),
            payment=payment,
        )

        # Test "all" services view - should show all services grouped by package_kind
        response = self.client.get(reverse("crm:service-list", kwargs={"kind": "all"}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "All services")
        # Check that all package types are present
        self.assertContains(response, "Dedicated 160k")
        self.assertContains(response, "Hosted 10k")
        self.assertContains(response, "Basic Support")
        # Check grouping headers
        self.assertContains(response, "Dedicated service")
        self.assertContains(response, "Hosted service")
        self.assertContains(response, "Support")

        # Test "dedicated" services view - should only show dedicated hosting services
        response = self.client.get(
            reverse("crm:service-list", kwargs={"kind": "dedicated"})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Dedicated hosting services")
        self.assertContains(response, "Dedicated 160k")
        self.assertNotContains(response, "Hosted 10k")
        self.assertNotContains(response, "Basic Support")

    def test_basic_service_list(self):
        Package.objects.create(name="community", price=0)
        basic = Package.objects.create(name="basic", verbose="Basic support", price=100)
        extended = Package.objects.create(name="extended", price=200)
        now = timezone.now()
        active_service = Service.objects.create(
            customer=self.customer, site_title="Basic support customer"
        )
        for days in (1, 2):
            active_service.subscription_set.create(
                package=basic, expires=now + timedelta(days=days)
            )

        for package, days, enabled in (
            (basic, -1, True),
            (basic, 1, False),
            (extended, 1, True),
        ):
            service = Service.objects.create(customer=self.customer)
            service.subscription_set.create(
                package=package, expires=now + timedelta(days=days), enabled=enabled
            )

        basic_url = reverse("crm:service-list", kwargs={"kind": "basic"})
        response = self.client.get(basic_url)
        self.assertContains(response, "Basic support services")
        self.assertContains(
            response,
            f'<a href="{basic_url}" class="is-active" aria-current="page">'
            "Basic support</a>",
            html=True,
        )
        self.assertContains(response, "Basic support customer", count=1)
        self.assertEqual(list(response.context["object_list"]), [active_service])

    def test_service_list_uses_enabled_packages(self):
        Package.objects.create(name="community", price=0)
        customer = self.create_customer()
        payment = Payment.objects.create(customer=customer, amount=100)
        basic = Package.objects.create(name="basic", verbose="Basic Support", price=100)
        backup = Package.objects.create(name="backup", verbose="Backup", price=100)
        community = Service.objects.create(customer=customer, site_title="Community")
        services = []
        for title, basic_enabled, backup_enabled in (
            ("Support only", True, False),
            ("Backup only", False, True),
            ("Terminated", False, False),
            ("Both enabled", True, True),
        ):
            service = Service.objects.create(customer=customer, site_title=title)
            for package, enabled in ((basic, basic_enabled), (backup, backup_enabled)):
                service.subscription_set.create(
                    package=package,
                    enabled=enabled,
                    expires=timezone.now() - timedelta(days=1),
                    payment=payment,
                )
            services.append(service)

        response = self.client.get(reverse("crm:service-list", kwargs={"kind": "all"}))

        self.assertEqual(
            {
                service.pk: service.package_kind
                for service in response.context["object_list"]
            },
            {
                community.pk: "Community support",
                services[0].pk: "Support",
                services[1].pk: "Backup",
                services[3].pk: "Support",
            },
        )
        self.assertEqual(len(response.context["object_list"]), 4)
        self.assertNotContains(response, "Terminated")
        self.assertContains(
            response,
            '<span class="crm-badge crm-badge--muted">Community</span>',
            count=1,
            html=True,
        )
        self.assertContains(response, "No discoverable services.")
        response = self.client.get(
            reverse("crm:service-list", kwargs={"kind": "expired"})
        )
        self.assertIn(services[0], response.context["object_list"])
        self.assertNotIn(services[2], response.context["object_list"])

    def test_service_list_keeps_disabled_unexpired_packages(self):
        Package.objects.create(name="community", price=0)
        customer = self.create_customer()
        payment = Payment.objects.create(customer=customer, amount=100)
        backup = Package.objects.create(name="backup", verbose="Backup", price=100)
        service = Service.objects.create(customer=customer, site_title="Paid backup")
        subscription = service.subscription_set.create(
            package=backup,
            enabled=False,
            expires=timezone.now() + timedelta(days=1),
            payment=payment,
        )
        self.assertEqual(service.package_kind, "Backup")
        self.assertEqual(service.listed_subscriptions, [subscription])
        response = self.client.get(reverse("crm:service-list", kwargs={"kind": "all"}))
        self.assertEqual(list(response.context["object_list"]), [service])
        self.assertEqual(response.context["object_list"][0].package_kind, "Backup")
        self.assertContains(
            response, '<span class="crm-token">Backup</span>', html=True
        )

        subscription.expires = timezone.now() - timedelta(days=1)
        subscription.save(update_fields=["expires"])
        response = self.client.get(reverse("crm:service-list", kwargs={"kind": "all"}))
        self.assertEqual(list(response.context["object_list"]), [])
        self.assertNotContains(response, "Paid backup")

    def test_service_list_support_dates(self):
        Package.objects.create(name="community", price=0)
        basic = Package.objects.create(name="basic", price=100)
        hosted = Package.objects.create(
            name="hosted:10k", category=ServiceCategory.SHARED, price=100
        )
        backup = Package.objects.create(name="backup", price=100)
        customer = self.create_customer()
        now = datetime(2026, 1, 15, 23, 30, tzinfo=UTC)
        tomorrow = now + timedelta(days=1)

        for title, subscriptions in (
            ("Expires now", [(basic, True, now)]),
            ("Disabled support", [(basic, False, tomorrow)]),
            (
                "Support and hosting",
                [
                    (basic, True, now - timedelta(days=1)),
                    (hosted, True, now + timedelta(days=2)),
                    (backup, True, now + timedelta(days=3)),
                ],
            ),
        ):
            service = Service.objects.create(customer=customer, site_title=title)
            for package, enabled, expires in subscriptions:
                service.subscription_set.create(
                    package=package, enabled=enabled, expires=expires
                )

        for url in (
            reverse("crm:service-list", kwargs={"kind": "all"}),
            customer.get_absolute_url(),
        ):
            with (
                self.subTest(url=url),
                timezone.override("Europe/Prague"),
                patch.object(timezone, "now", return_value=now),
            ):
                response = self.client.get(url)
                for day in (16, 17, 18):
                    expiry = formats.date_format(date(2026, 1, day), "DATE_FORMAT")
                    self.assertContains(response, f"Active until {expiry}", count=1)
                self.assertNotContains(response, "Expired since")

    def test_service_list_prefetches_rendered_packages_and_support_dates(self):
        Package.objects.create(name="community", price=0)
        customer = self.create_customer()
        payment = Payment.objects.create(customer=customer, amount=100)
        basic = Package.objects.create(name="basic", verbose="Basic Support", price=100)
        backup = Package.objects.create(name="backup", verbose="Backup", price=100)
        expired = timezone.now() - timedelta(days=1)
        for index in range(3):
            service = Service.objects.create(
                customer=customer, site_title=f"Discoverable {index}", discoverable=True
            )
            for package, enabled, expires in (
                (basic, False, expired),
                (backup, False, expired + timedelta(days=2)),
                (backup, True, expired),
            ):
                service.subscription_set.create(
                    package=package,
                    enabled=enabled,
                    expires=expires,
                    payment=payment,
                )

        view = ServiceListView()
        view.setup(RequestFactory().get("/crm/services/all/"), kind="all")
        with self.assertNumQueries(2):
            view.object_list = view.get_queryset()
        with self.assertNumQueries(2):
            context = view.get_context_data()
            discoverable = list(context["discoverable_services"])
        customer_response = self.client.get(customer.get_absolute_url())
        for services in (
            view.object_list,
            discoverable,
            customer_response.context["services"],
        ):
            with self.assertNumQueries(0):
                self.assertEqual(
                    [service.package_kind for service in services], ["Backup"] * 3
                )
                rendered = render_to_string(
                    "weblate_web/service_list_content.html",
                    {**context, "object_list": services},
                )
            self.assertEqual(rendered.count('<span class="crm-token">Backup</span>'), 6)
            self.assertNotIn("Basic Support", rendered)
            expiry = formats.date_format(timezone.localtime(expired), "DATE_FORMAT")
            self.assertEqual(rendered.count(f"Expired since {expiry}"), 3)

    def test_discoverable_service_list(self):
        Package.objects.create(name="community", price=0)
        customer = self.create_customer()
        payment = Payment.objects.create(customer=customer, amount=100)
        backup = Package.objects.create(name="backup", verbose="Backup", price=100)
        terminated = Service.objects.create(
            customer=customer, site_title="Terminated discoverable", discoverable=True
        )
        terminated.subscription_set.create(
            package=backup,
            enabled=False,
            expires=timezone.now() - timedelta(days=1),
            payment=payment,
        )
        Service.objects.create(
            customer=customer, kind=ServiceKind.DONATION, discoverable=True
        )
        response = self.client.get(reverse("crm:service-list", kwargs={"kind": "all"}))
        self.assertEqual(list(response.context["object_list"]), [])
        self.assertEqual(list(response.context["discoverable_services"]), [terminated])
        self.assertContains(response, "Terminated discoverable")
        self.assertContains(response, "Discoverable services")

        community = Service.objects.create(
            customer=customer, site_title="A community", discoverable=True
        )
        active = Service.objects.create(
            customer=customer, site_title="B active", discoverable=True
        )
        active.subscription_set.create(
            package=backup,
            expires=timezone.now() + timedelta(days=30),
            payment=payment,
        )
        Service.objects.create(customer=customer, site_title="Not discoverable")
        response = self.client.get(reverse("crm:service-list", kwargs={"kind": "all"}))
        self.assertEqual(
            list(response.context["discoverable_services"]),
            [community, active, terminated],
        )
        self.assertIn(active, response.context["object_list"])
        self.assertContains(response, ">B active</a>", count=2)
        self.assertContains(
            response,
            '<span class="crm-badge crm-badge--muted">Community</span>',
            count=6,
            html=True,
        )
        response = self.client.get(
            reverse("crm:service-list", kwargs={"kind": "expired"})
        )
        self.assertNotIn("discoverable_services", response.context)
        self.assertNotContains(response, "Discoverable services")

    def test_hosted_renewal_invoice_and_upgrade_rejection(self):
        Package.objects.create(name="community", price=0)
        customer = self.create_customer()
        customer.origin = HOSTED_ORIGIN
        customer.save(update_fields=["origin"])
        service = Service.objects.create(customer=customer, hosted_billing=42)
        original = Payment.objects.create(customer=customer, amount=100)
        for name, period in (("hosted:10k-m", "m"), ("hosted:10k", "y")):
            with self.subTest(period=period):
                package = Package.objects.create(
                    name=name, verbose=name, price=100, category=ServiceCategory.SHARED
                )
                subscription = service.subscription_set.create(
                    package=package,
                    expires=timezone.now() + timedelta(days=30),
                    payment=original,
                )
                data = {
                    "subscription": subscription.pk,
                    "action": "renewal",
                    "kind": InvoiceKind.INVOICE,
                    "confirm_invoice": "1",
                }
                with patch.object(Invoice, "generate_files"):
                    response = self.client.post(service.get_absolute_url(), data)
                invoice = Invoice.objects.get(extra__period=period)
                self.assertRedirects(
                    response, invoice.get_absolute_url(), fetch_redirect_response=False
                )
                self.assertEqual(invoice.extra["billing"], 42)
                self.assertEqual(invoice.extra["period"], period)
                self.assertTrue(invoice.extra["hosted_renewal"])
                self.assertNotIn("subscription", invoice.extra)
                self.assertNotIn("plan", invoice.extra)
                pay_url = reverse("invoice-pay", args=[invoice.pk])
                self.assertContains(self.client.get(pay_url), "Continue to payment")
                self.assertFalse(invoice.draft_payment_set.exists())
                for _request in range(2):
                    response = self.client.post(pay_url)
                    payment = invoice.draft_payment_set.get()
                    self.assertRedirects(
                        response,
                        payment.get_absolute_url(),
                        fetch_redirect_response=False,
                    )
                    self.assertEqual(payment.recurring, period)
                    self.assertEqual(payment.extra["billing"], 42)
                payment.state = Payment.ACCEPTED
                payment.save(update_fields=["state"])
                call_command("process_payments")
                payment.refresh_from_db()
                self.assertEqual(payment.state, Payment.ACCEPTED)

                invoice_count = Invoice.objects.count()
                response = self.client.post(
                    service.get_absolute_url(),
                    {**data, "action": "upgrade"},
                    follow=True,
                )
                self.assertRedirects(
                    response, service.get_absolute_url(), fetch_redirect_response=False
                )
                self.assertContains(
                    response, "Upgrade this subscription on Hosted Weblate."
                )
                self.assertEqual(Invoice.objects.count(), invoice_count)
                subscription.refresh_from_db()
                self.assertEqual(subscription.package, package)

    def hosted_renewal_subscription(self):
        Package.objects.create(name="community", price=0)
        customer = self.create_customer()
        customer.origin = HOSTED_ORIGIN
        customer.save(update_fields=["origin"])
        service = Service.objects.create(customer=customer, hosted_billing=42)
        package = Package.objects.create(
            name="hosted:10k-m", price=100, category=ServiceCategory.SHARED
        )
        return service.subscription_set.create(
            package=package,
            expires=timezone.now() + timedelta(days=30),
            payment=Payment.objects.create(customer=customer, amount=100),
        )

    @override_settings(PAYMENT_DEBUG=True)
    def test_hosted_renewal_card_return_after_conversion(self) -> None:
        subscription = self.hosted_renewal_subscription()
        service = subscription.service
        with patch.object(Invoice, "generate_files"):
            invoice = subscription.create_invoice(
                kind=InvoiceKind.INVOICE, hosted_renewal=True
            )
        payment = invoice.create_payment()
        DebugPay(payment).initiate(None, "", payment.get_complete_url())
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.PENDING)
        service.hosted_snapshot = {"payment_mode": "external"}
        service.save(update_fields=["hosted_snapshot"])
        response = self.client.get(payment.get_complete_url())
        self.assertIn(
            "Payment received. Your Hosted renewal requires manual review.",
            [str(message) for message in get_messages(response.wsgi_request)],
        )
        call_command("process_payments")
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.ACCEPTED)
        self.assertEqual(service.subscription_set.get().expires, subscription.expires)

    def test_hosted_renewal_settlement_after_conversion(self) -> None:
        subscription = self.hosted_renewal_subscription()
        service = subscription.service
        with patch.object(Invoice, "generate_files"):
            invoice = subscription.create_invoice(
                kind=InvoiceKind.INVOICE, hosted_renewal=True
            )
        payment = invoice.create_payment()
        FioBank(payment).initiate(None, "", payment.get_complete_url())
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.PENDING)
        service.hosted_snapshot = {"payment_mode": "external"}
        service.save(update_fields=["hosted_snapshot"])
        received = FioBank.get_invoice_payment(invoice)
        self.assertEqual(received.pk, payment.pk)
        received.get_payment_backend().success()
        call_command("process_payments")
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.ACCEPTED)
        self.assertEqual(invoice.draft_payment_set.count(), 1)
        self.assertEqual(service.subscription_set.get().expires, subscription.expires)

    def test_invalid_hosted_quote_ids(self) -> None:
        subscription = self.hosted_renewal_subscription()
        with patch.object(Invoice, "generate_files"):
            quote = subscription.create_invoice(
                kind=InvoiceKind.QUOTE, hosted_renewal=True
            )
        extra = quote.extra
        for key in ("billing", "service"):
            for value in (True, False, 0, -1):
                quote.extra = {**extra, key: value}
                with self.assertRaises(HostedRenewalValidationError):
                    quote.duplicate(kind=InvoiceKind.INVOICE)
                with self.assertRaises(HostedRenewalValidationError):
                    quote.get_hosted_renewal_period()

    @override_settings(PAYMENT_DEBUG=True)
    def test_external_hosted_renewal(self) -> None:
        subscription = self.hosted_renewal_subscription()
        service = subscription.service
        customer = service.customer
        with patch.object(Invoice, "generate_files"):
            quote = subscription.create_invoice(
                kind=InvoiceKind.QUOTE, hosted_renewal=True
            )
            invoice = subscription.create_invoice(
                kind=InvoiceKind.INVOICE, hosted_renewal=True
            )
        payment = invoice.create_payment()
        Service.objects.filter(pk=service.pk).update(
            hosted_snapshot={"payment_mode": "external"}
        )
        blocked = "Legacy Hosted renewals are unavailable for this service."
        service.subscription_set.create(
            package=subscription.package, expires=subscription.expires
        )
        with patch(
            "weblate_web.hosted_entitlements.legacy_renewal_blocked", return_value=True
        ) as check:
            self.assertContains(self.client.get(service.get_absolute_url()), blocked)
        check.assert_called_once_with(service.pk, 42)
        response = self.client.post(
            service.get_absolute_url(),
            {
                "subscription": subscription.pk,
                "action": "upgrade",
                "kind": InvoiceKind.INVOICE,
                "confirm_invoice": "1",
            },
            follow=True,
        )
        self.assertContains(response, "Upgrade this subscription on Hosted Weblate.")
        for kind in (InvoiceKind.QUOTE, InvoiceKind.INVOICE):
            with self.assertRaisesMessage(ValueError, "Invalid Hosted renewal"):
                subscription.create_invoice(kind=kind, hosted_renewal=True)
            self.client.post(
                service.get_absolute_url(),
                {
                    "subscription": subscription.pk,
                    "action": "renewal",
                    "kind": kind,
                    "confirm_invoice": "1",
                },
            )
        with self.assertRaises(HostedRenewalValidationError):
            quote.duplicate(kind=InvoiceKind.INVOICE)
        response = self.client.post(quote.get_absolute_url(), {"confirm_invoice": "1"})
        self.assertContains(response, blocked)
        self.assertNotIn("convert_form", response.context)
        self.assertEqual(customer.invoice_set.count(), 2)

        owner = User.objects.create_user(username="renewal-owner")
        customer.owners.add(owner)
        self.client.force_login(owner)
        for url in (
            reverse("invoice-pay", args=[invoice.pk]),
            payment.get_absolute_url(),
        ):
            for response in (
                self.client.get(url),
                self.client.post(url, {"method": "pay"}),
            ):
                self.assertRedirects(
                    response, reverse("home"), fetch_redirect_response=False
                )
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.NEW)
        payment.extra.pop("hosted_renewal")
        payment.save(update_fields=["extra"])
        response = self.client.post(payment.get_absolute_url(), {"method": "pay"})
        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)
        with self.assertRaises(PaymentMethodUnavailable):
            FioBank(payment).initiate(None, "", "")
        with self.assertRaises(HostedRenewalValidationError):
            invoice.create_payment()
        self.assertEqual(invoice.draft_payment_set.count(), 1)

        # An unsolicited transfer can also arrive without a prior Fio attempt.
        received = FioBank.get_invoice_payment(invoice)
        received.get_payment_backend().success()
        received.refresh_from_db()
        self.assertEqual(received.state, Payment.ACCEPTED)
        response = self.client.get(received.get_complete_url())
        self.assertIn(
            "Payment received. Your Hosted renewal requires manual review.",
            [str(message) for message in get_messages(response.wsgi_request)],
        )

    @override_settings(PAYMENT_DEBUG=True)
    def test_owner_can_pay_crm_hosted_renewal_invoice(self) -> None:
        subscription = self.hosted_renewal_subscription()
        service = subscription.service
        customer = service.customer
        with patch.object(Invoice, "generate_files"):
            response = self.client.post(
                service.get_absolute_url(),
                {
                    "subscription": subscription.pk,
                    "action": "renewal",
                    "kind": InvoiceKind.INVOICE,
                    "confirm_invoice": "1",
                },
            )
        invoice = customer.invoice_set.get()
        self.assertRedirects(
            response, invoice.get_absolute_url(), fetch_redirect_response=False
        )
        self.assertTrue(invoice.is_final)
        issued_amount = invoice.total_amount
        self.assertGreater(issued_amount, 0)

        owner = User.objects.create_user(username="renewal-owner")
        customer.owners.add(owner)
        self.client.force_login(owner)
        response = self.client.post(reverse("invoice-pay", args=[invoice.pk]))
        payment = invoice.draft_payment_set.get()
        self.assertRedirects(response, payment.get_absolute_url())
        self.assertTrue(payment.amount_fixed)
        self.assertEqual(payment.amount, issued_amount)
        customer_url = reverse("payment-customer", args=[payment.pk])
        self.assertEqual(self.client.get(customer_url).status_code, 404)
        response = self.client.post(customer_url, {**TEST_CUSTOMER, "name": "Changed"})
        self.assertEqual(response.status_code, 404)
        customer.refresh_from_db()
        self.assertEqual(customer.name, "TEST CUSTOMER")

        response = self.client.post(payment.get_absolute_url(), {"method": "pay"})
        self.assertRedirects(response, reverse("user"), fetch_redirect_response=False)
        self.assertIn(
            "Payment received. Hosted Weblate is processing your renewal.",
            [str(message) for message in get_messages(response.wsgi_request)],
        )
        call_command("process_payments")
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.ACCEPTED)
        self.assertEqual(payment.amount, issued_amount)
        self.assertEqual(payment.requested_amount, issued_amount)

    def test_service_detail_upgrade_invoice(self):
        Package.objects.create(name="community", price=0)
        current = Package.objects.create(
            name="dedicated:160k",
            verbose="Dedicated 160k",
            price=100,
            category=ServiceCategory.DEDICATED,
        )
        target = Package.objects.create(
            name="dedicated:640k",
            verbose="Dedicated 640k",
            price=220,
            category=ServiceCategory.DEDICATED,
        )
        customer = self.create_customer()
        payment = Payment.objects.create(customer=customer, amount=100)
        backup_repository = "git@backup.example.com:weblate/service.git"
        service = Service.objects.create(
            customer=customer,
            backup_repository=backup_repository,
            backup_directory="/backups/service",
            backup_size=4096,
        )
        subscription = service.subscription_set.create(
            package=current,
            expires=timezone.now() + timedelta(days=30),
            payment=payment,
        )

        response = self.client.get(
            reverse("crm:service-detail", kwargs={"pk": service.pk})
        )
        self.assertContains(response, "Upgrade to Dedicated 640k")
        self.assertContains(response, "For the rest of the current period.")
        self.assertContains(response, "Invoice")
        self.assertContains(response, "Copy activation key")
        self.assertContains(response, f'data-crm-copy-text="{service.secret}"')
        self.assertContains(response, "Copy backup SSH URL")
        self.assertContains(response, f'data-crm-copy-text="{backup_repository}"')
        response = self.client.post(
            reverse("crm:service-detail", kwargs={"pk": service.pk}),
            {
                "subscription": subscription.pk,
                "action": "upgrade",
                "kind": InvoiceKind.QUOTE,
                "customer_reference": "PO-42",
                "customer_note": "Upgrade approved",
            },
            follow=True,
        )

        invoice = Invoice.objects.get()
        self.assertRedirects(response, invoice.get_absolute_url())
        self.assertEqual(invoice.kind, InvoiceKind.QUOTE)
        self.assertEqual(invoice.customer_reference, "PO-42")
        self.assertEqual(invoice.customer_note, "Upgrade approved")
        self.assertEqual(invoice.extra["subscription_upgrade"], subscription.pk)
        self.assertEqual(invoice.extra["package"], target.name)
        item = invoice.all_items[0]
        self.assertEqual(item.package, target)
        self.assertEqual(item.unit_price, subscription.get_upgrade_price(target))

        response = self.client.post(
            reverse("crm:service-detail", kwargs={"pk": service.pk}),
            {
                "subscription": subscription.pk,
                "package": target.name,
                "action": "upgrade",
                "kind": InvoiceKind.INVOICE,
                "customer_reference": "PO-43",
                "customer_note": "Upgrade invoice approved",
            },
            follow=True,
        )
        self.assertRedirects(response, service.get_absolute_url())
        self.assertEqual(Invoice.objects.count(), 1)
        self.assertContains(
            response, "Please confirm that you want to issue a final invoice."
        )

        response = self.client.post(
            reverse("crm:service-detail", kwargs={"pk": service.pk}),
            {
                "subscription": subscription.pk,
                "package": target.name,
                "action": "upgrade",
                "kind": InvoiceKind.INVOICE,
                "customer_reference": "PO-43",
                "customer_note": "Upgrade invoice approved",
                "confirm_invoice": "1",
            },
            follow=True,
        )
        upgrade_invoice = Invoice.objects.exclude(pk=invoice.pk).get()
        self.assertRedirects(response, upgrade_invoice.get_absolute_url())
        self.assertEqual(upgrade_invoice.kind, InvoiceKind.INVOICE)
        self.assertEqual(upgrade_invoice.customer_reference, "PO-43")
        self.assertEqual(upgrade_invoice.customer_note, "Upgrade invoice approved")
        self.assertEqual(upgrade_invoice.extra["subscription_upgrade"], subscription.pk)
        self.assertEqual(upgrade_invoice.extra["package"], target.name)

    def test_service_detail_activity_chart(self):
        service = Service.objects.create(customer=self.customer)
        url = reverse("crm:service-detail", kwargs={"pk": service.pk})
        response = self.client.get(url)
        self.assertNotContains(response, "Instance activity")

        service.activity.create(month=date(2025, 3, 1), changes=0)
        service.activity.create(month=date(2025, 1, 1), changes=120)
        response = self.client.get(url)
        self.assertContains(response, "Instance activity")
        self.assertContains(response, "120 changes")
        self.assertContains(response, "0 changes")
        rows = response.context["activity_chart_rows"]
        self.assertEqual(
            [row["month"] for row in rows], [date(2025, 1, 1), date(2025, 3, 1)]
        )
        self.assertEqual([row["height"] for row in rows], [200, 0])

        service.activity.update(changes=1)
        response = self.client.get(url)
        self.assertContains(response, ": 1 change</title>", count=2)

        service.activity.update(changes=0)
        response = self.client.get(url)
        self.assertContains(response, "Instance activity")
        self.assertEqual(
            [row["height"] for row in response.context["activity_chart_rows"]],
            [0, 0],
        )

    def test_service_detail_activity_chart_latest_months(self):
        service = Service.objects.create(customer=self.customer)
        for year in (2023, 2024, 2025):
            for month in range(1, 13):
                service.activity.create(month=date(year, month, 1), changes=month)
        response = self.client.get(
            reverse("crm:service-detail", kwargs={"pk": service.pk})
        )
        rows = response.context["activity_chart_rows"]
        self.assertEqual(len(rows), 24)
        self.assertEqual(rows[0]["month"], date(2024, 1, 1))
        self.assertEqual(rows[-1]["month"], date(2025, 12, 1))

    def test_service_detail_shows_dedicated_limit_usage(self):
        Package.objects.create(name="community", price=0)
        package = Package.objects.create(
            name="dedicated:limits",
            verbose="Dedicated limits",
            price=100,
            category=ServiceCategory.DEDICATED,
            limit_projects=10,
            limit_hosted_strings=1_000,
        )
        payment = Payment.objects.create(customer=self.customer, amount=100)
        service = Service.objects.create(customer=self.customer)
        service.subscription_set.create(
            package=package,
            expires=timezone.now() + timedelta(days=30),
            payment=payment,
        )
        service.update_status()
        service.report_set.create(
            site_url="https://limits.example.com",
            site_title="Over limit service",
            projects=10,
            hosted_strings=1_001,
        )

        response = self.client.get(
            reverse("crm:service-detail", kwargs={"pk": service.pk})
        )

        self.assertContains(response, "Service limits")
        self.assertContains(response, "Over limits")
        self.assertContains(response, "Over limit")
        self.assertContains(response, "Within limit")
        self.assertContains(response, "1001")
        self.assertContains(response, "1000")
        self.assertEqual(service.followups.get().type, CustomerFollowUp.Type.OVER_LIMIT)

    def test_service_detail_support_upgrade_invoice(self):
        Package.objects.create(name="community", price=0)
        current = Package.objects.create(
            name="basic",
            verbose="Basic support",
            price=100,
            category=ServiceCategory.SUPPORT,
        )
        Package.objects.create(
            name="extended",
            verbose="Extended support",
            price=200,
            category=ServiceCategory.SUPPORT,
        )
        target = Package.objects.create(
            name="premium",
            verbose="Premium support",
            price=400,
            category=ServiceCategory.SUPPORT,
        )
        customer = self.create_customer()
        payment = Payment.objects.create(customer=customer, amount=100)
        service = Service.objects.create(customer=customer)
        subscription = service.subscription_set.create(
            package=current,
            expires=timezone.now() + timedelta(days=30),
            payment=payment,
        )

        response = self.client.get(
            reverse("crm:service-detail", kwargs={"pk": service.pk})
        )
        self.assertContains(response, "Extended support")
        self.assertContains(response, "Premium support")
        response = self.client.post(
            reverse("crm:service-detail", kwargs={"pk": service.pk}),
            {
                "subscription": subscription.pk,
                "package": target.name,
                "action": "upgrade",
                "kind": InvoiceKind.QUOTE,
                "customer_reference": "",
                "customer_note": "",
            },
            follow=True,
        )

        invoice = Invoice.objects.get()
        self.assertRedirects(response, invoice.get_absolute_url())
        self.assertEqual(invoice.extra["subscription_upgrade"], subscription.pk)
        self.assertEqual(invoice.extra["package"], target.name)
        item = invoice.all_items[0]
        self.assertEqual(item.package, target)
        self.assertEqual(item.unit_price, subscription.get_upgrade_price(target))

    def test_service_detail_upgrade_below_invoice_minimum(self):
        Package.objects.create(name="community", price=0)
        current = Package.objects.create(
            name="basic",
            verbose="Basic support",
            price=100,
            category=ServiceCategory.SUPPORT,
        )
        target = Package.objects.create(
            name="extended",
            verbose="Extended support",
            price=105,
            category=ServiceCategory.SUPPORT,
        )
        customer = self.create_customer()
        payment = Payment.objects.create(customer=customer, amount=100)
        service = Service.objects.create(customer=customer)
        subscription = service.subscription_set.create(
            package=current,
            expires=timezone.now() + timedelta(days=30),
            payment=payment,
        )
        self.assertLess(subscription.get_upgrade_price(target), Decimal(5))

        response = self.client.post(
            reverse("crm:service-detail", kwargs={"pk": service.pk}),
            {
                "subscription": subscription.pk,
                "package": target.name,
                "action": "upgrade",
                "kind": InvoiceKind.INVOICE,
                "customer_reference": "",
                "customer_note": "",
            },
            follow=True,
        )

        self.assertRedirects(response, service.get_absolute_url())
        self.assertContains(
            response, "Please confirm that you want to issue a final invoice."
        )
        subscription.refresh_from_db()
        self.assertEqual(subscription.package, current)
        self.assertEqual(Invoice.objects.count(), 0)

        with patch.object(
            Customer,
            "validate_vat_for_issuance",
            side_effect=ValidationError("Invalid VAT"),
        ) as validate_vat:
            response = self.client.post(
                reverse("crm:service-detail", kwargs={"pk": service.pk}),
                {
                    "subscription": subscription.pk,
                    "package": target.name,
                    "action": "upgrade",
                    "kind": InvoiceKind.INVOICE,
                    "customer_reference": "",
                    "customer_note": "",
                    "confirm_invoice": "1",
                },
                follow=True,
            )

        self.assertRedirects(response, service.get_absolute_url())
        validate_vat.assert_not_called()
        subscription.refresh_from_db()
        self.assertEqual(subscription.package, target)
        self.assertEqual(subscription.payment, payment)
        self.assertEqual(Invoice.objects.count(), 0)

    def test_service_detail_upgrade_invalid_package(self):
        Package.objects.create(name="community", price=0)
        current = Package.objects.create(
            name="basic",
            verbose="Basic support",
            price=100,
            category=ServiceCategory.SUPPORT,
        )
        customer = self.create_customer()
        payment = Payment.objects.create(customer=customer, amount=100)
        service = Service.objects.create(customer=customer)
        subscription = service.subscription_set.create(
            package=current,
            expires=timezone.now() + timedelta(days=30),
            payment=payment,
        )

        response = self.client.post(
            reverse("crm:service-detail", kwargs={"pk": service.pk}),
            {
                "subscription": subscription.pk,
                "package": "missing-package",
                "action": "upgrade",
                "kind": InvoiceKind.QUOTE,
                "customer_reference": "",
                "customer_note": "",
            },
            follow=True,
        )

        self.assertRedirects(response, service.get_absolute_url())
        self.assertContains(
            response, "This subscription can not be upgraded to the selected package."
        )
        self.assertEqual(Invoice.objects.count(), 0)

    def test_service_detail_upgrade_non_upgradeable_package(self):
        Package.objects.create(name="community", price=0)
        current = Package.objects.create(
            name="premium",
            verbose="Premium support",
            price=400,
            category=ServiceCategory.SUPPORT,
        )
        target = Package.objects.create(
            name="basic",
            verbose="Basic support",
            price=100,
            category=ServiceCategory.SUPPORT,
        )
        customer = self.create_customer()
        payment = Payment.objects.create(customer=customer, amount=100)
        service = Service.objects.create(customer=customer)
        subscription = service.subscription_set.create(
            package=current,
            expires=timezone.now() + timedelta(days=30),
            payment=payment,
        )

        response = self.client.post(
            reverse("crm:service-detail", kwargs={"pk": service.pk}),
            {
                "subscription": subscription.pk,
                "package": target.name,
                "action": "upgrade",
                "kind": InvoiceKind.QUOTE,
                "customer_reference": "",
                "customer_note": "",
            },
            follow=True,
        )

        self.assertRedirects(response, service.get_absolute_url())
        self.assertContains(
            response, "This subscription can not be upgraded to the selected package."
        )
        self.assertEqual(Invoice.objects.count(), 0)

    def test_service_lists_exclude_donations_and_customer_detail_shows_them(self):
        Package.objects.create(name="community", price=0)
        customer = self.create_customer()
        payment = Payment.objects.create(customer=customer, amount=100)
        service = Service.objects.create(customer=customer)
        service.subscription_set.create(
            package=Package.objects.create(
                name="extended",
                verbose="Extended Support",
                price=600,
                category=ServiceCategory.SUPPORT,
            ),
            expires=timezone.now() + timedelta(days=30),
            payment=payment,
        )
        donation = Service.objects.create(
            customer=customer,
            kind=ServiceKind.DONATION,
        )
        donation.subscription_set.create(
            package=get_donation_package(3),
            expires=timezone.now() + timedelta(days=30),
            payment=payment,
        )

        response = self.client.get(reverse("crm:service-list", kwargs={"kind": "all"}))

        self.assertIn(service, response.context["object_list"])
        self.assertNotIn(donation, response.context["object_list"])

        response = self.client.get(customer.get_absolute_url())

        self.assertContains(response, "Logo and link on the Weblate website")
        self.assertEqual(list(response.context["services"]), [service])
        self.assertEqual(list(response.context["donations"]), [donation])


class MockPaginatedResults(UserList):
    """Mock for zammad_py paginated results supporting next_page()."""

    def next_page(self):
        return MockPaginatedResults()


class ZammadLibraryTestCase(TestCase):
    """Tests for weblate_web.zammad module."""

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.zammad.ZammadAPI")
    def test_get_zammad_client(self, mock_api_class):
        """Test get_zammad_client creates ZammadAPI with correct settings."""
        client = get_zammad_client()
        mock_api_class.assert_called_once_with(
            url="https://care.weblate.org/api/v1/",
            http_token=TEST_ZAMMAD_TOKEN,
        )
        self.assertEqual(client, mock_api_class.return_value)

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.zammad.ZammadAPI")
    def test_create_dedicated_hosting_ticket(self, mock_api_class):
        """Test create_dedicated_hosting_ticket with single email."""
        mock_client = mock_api_class.return_value
        mock_subscription = MagicMock()
        mock_subscription.service.user_emails = "user@example.com"

        create_dedicated_hosting_ticket(mock_subscription)

        mock_client.ticket.create.assert_called_once()
        params = mock_client.ticket.create.call_args.kwargs["params"]
        self.assertEqual(params["title"], "Your dedicated Weblate instance (example)")
        self.assertEqual(params["customer_id"], "guess:user@example.com")
        self.assertEqual(params["group"], "Users")
        self.assertEqual(params["tags"], "dedicated")
        self.assertEqual(params["article"]["to"], "user@example.com")
        self.assertEqual(params["article"]["cc"], "")
        self.assertEqual(params["article"]["type"], "email")
        self.assertEqual(params["article"]["sender"], "Agent")
        self.assertFalse(params["article"]["internal"])

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.zammad.ZammadAPI")
    def test_create_ticket_multiple_emails(self, mock_api_class):
        """Test create_dedicated_hosting_ticket with multiple emails."""
        mock_client = mock_api_class.return_value
        mock_subscription = MagicMock()
        mock_subscription.service.user_emails = "user@example.com,other@test.org"

        create_dedicated_hosting_ticket(mock_subscription)

        params = mock_client.ticket.create.call_args.kwargs["params"]
        self.assertEqual(params["article"]["to"], "user@example.com")
        self.assertEqual(params["article"]["cc"], "other@test.org")

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.zammad.ZammadAPI")
    def test_create_ticket_no_email(self, mock_api_class):
        """Test create_dedicated_hosting_ticket raises ValueError without email."""
        mock_subscription = MagicMock()
        mock_subscription.service.user_emails = ""

        with self.assertRaises(ValueError):
            create_dedicated_hosting_ticket(mock_subscription)


class ZammadSyncCommandTestCase(BaseCRMTestCase):
    """Tests for zammad_sync management command."""

    def setUp(self):
        super().setUp()
        Package.objects.get_or_create(name="community", defaults={"price": 0})

    def create_customer_with_service(
        self,
        name="TEST CUSTOMER",
        end_client="",
        package_name="extended",
    ):
        """Create a customer with service and active subscription."""
        customer = self.create_customer(name=name, end_client=end_client)
        package, _ = Package.objects.get_or_create(
            name=package_name,
            defaults={
                "verbose": f"{package_name.capitalize()} support",
                "price": 42,
                "category": ServiceCategory.SUPPORT,
            },
        )
        service = Service.objects.create(customer=customer)
        service.subscription_set.create(
            package=package,
            expires=timezone.now() + timedelta(days=365),
        )
        return customer, service

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.management.commands.zammad_sync.get_zammad_client")
    def test_sync_empty(self, mock_get_client):
        """Test sync with no organizations or customers."""
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_client.user.search.return_value = []
        mock_client.organization.all.return_value = MockPaginatedResults()

        call_command("zammad_sync", stdout=StringIO())

        mock_client.user.search.assert_called_once()
        mock_client.organization.all.assert_called_once()

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.management.commands.zammad_sync.get_zammad_client")
    def test_handle_hosted_account(self, mock_get_client):
        """Test updating users with hosted account link."""
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_client.user.search.return_value = [
            {"id": 1, "login": "user1"},
            {"id": 2, "login": "user2"},
        ]
        mock_client.organization.all.return_value = MockPaginatedResults()

        out = StringIO()
        call_command("zammad_sync", stdout=out)

        self.assertEqual(mock_client.user.update.call_count, 2)
        mock_client.user.update.assert_any_call(
            1, {"hosted_account": "Hosted Weblate account"}
        )
        mock_client.user.update.assert_any_call(
            2, {"hosted_account": "Hosted Weblate account"}
        )
        output = out.getvalue()
        self.assertIn("user1", output)
        self.assertIn("user2", output)

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.management.commands.zammad_sync.get_zammad_client")
    def test_sync_existing_mapped_organization(self, mock_get_client):
        """Test syncing an organization already mapped via crm ID."""
        customer, service = self.create_customer_with_service()
        subscription = service.subscription_set.first()

        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_client.user.search.return_value = []
        mock_client.organization.all.return_value = MockPaginatedResults(
            [
                {
                    "id": 100,
                    "name": "Zammad Org",
                    "crm": str(customer.pk),
                    "last_payment": "2020-01-01",
                    "service_link": "",
                    "premium_support": False,
                    "support": False,
                    "plan": "old plan",
                }
            ]
        )

        call_command("zammad_sync", stdout=StringIO())

        # Customer's zammad_id should be updated
        customer.refresh_from_db()
        self.assertEqual(customer.zammad_id, 100)
        # Organization attributes should be updated
        mock_client.organization.update.assert_any_call(
            100,
            {"last_payment": subscription.expires.date().isoformat()},
        )
        mock_client.organization.update.assert_any_call(100, {"support": True})
        mock_client.organization.update.assert_any_call(
            100, {"plan": subscription.package.verbose}
        )

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.management.commands.zammad_sync.get_zammad_client")
    def test_sync_name_matching(self, mock_get_client):
        """Test mapping organization to customer by name matching."""
        customer, _service = self.create_customer_with_service(name="Acme Corp")

        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_client.user.search.return_value = []
        mock_client.organization.all.return_value = MockPaginatedResults(
            [{"id": 200, "name": "Acme Corp"}]
        )

        call_command("zammad_sync", stdout=StringIO())

        # Customer should be mapped
        customer.refresh_from_db()
        self.assertEqual(customer.zammad_id, 200)
        # Organization should be updated with crm ID
        mock_client.organization.update.assert_any_call(200, {"crm": str(customer.pk)})

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.management.commands.zammad_sync.get_zammad_client")
    def test_sync_end_client_matching(self, mock_get_client):
        """Test mapping organization to customer by end_client name."""
        customer, _service = self.create_customer_with_service(
            name="Parent Co", end_client="End Client Inc"
        )

        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_client.user.search.return_value = []
        mock_client.organization.all.return_value = MockPaginatedResults(
            [{"id": 250, "name": "End Client Inc"}]
        )

        call_command("zammad_sync", stdout=StringIO())

        customer.refresh_from_db()
        self.assertEqual(customer.zammad_id, 250)

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.management.commands.zammad_sync.get_zammad_client")
    def test_sync_create_new_organization(self, mock_get_client):
        """Test creating a new organization for unmapped customer."""
        customer, _service = self.create_customer_with_service(name="New Corp")

        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_client.user.search.return_value = []
        mock_client.organization.all.return_value = MockPaginatedResults()
        mock_client.organization.create.return_value = {"id": 300, "name": "New Corp"}

        call_command("zammad_sync", stdout=StringIO())

        # Organization should be created
        mock_client.organization.create.assert_called_once()
        create_args = mock_client.organization.create.call_args[0][0]
        self.assertEqual(create_args["name"], "New Corp")
        self.assertEqual(create_args["crm"], str(customer.pk))

        # Customer zammad_id should be updated
        customer.refresh_from_db()
        self.assertEqual(customer.zammad_id, 300)

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.management.commands.zammad_sync.get_zammad_client")
    def test_sync_customer_uses_end_client_name(self, mock_get_client):
        """Test organization creation uses end_client over name."""
        self.create_customer_with_service(name="Parent Co", end_client="End Client Inc")

        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_client.user.search.return_value = []
        mock_client.organization.all.return_value = MockPaginatedResults()
        mock_client.organization.create.return_value = {
            "id": 350,
            "name": "End Client Inc",
        }

        call_command("zammad_sync", stdout=StringIO())

        create_args = mock_client.organization.create.call_args[0][0]
        self.assertEqual(create_args["name"], "End Client Inc")

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.management.commands.zammad_sync.get_zammad_client")
    def test_sync_customer_no_name(self, mock_get_client):
        """Test skipping customer creation when customer has no name."""
        customer = self.create_customer(name="")
        package, _ = Package.objects.get_or_create(
            name="extended",
            defaults={
                "verbose": "Extended support",
                "price": 42,
                "category": ServiceCategory.SUPPORT,
            },
        )
        service = Service.objects.create(customer=customer)
        service.subscription_set.create(
            package=package,
            expires=timezone.now() + timedelta(days=365),
        )

        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_client.user.search.return_value = []
        mock_client.organization.all.return_value = MockPaginatedResults()

        err = StringIO()
        call_command("zammad_sync", stdout=StringIO(), stderr=err)

        mock_client.organization.create.assert_not_called()
        self.assertIn("has no name", err.getvalue())

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.management.commands.zammad_sync.get_zammad_client")
    def test_sync_invalid_subscription_skipped(self, mock_get_client):
        """Test that customers with invalid subscriptions are skipped."""
        customer = self.create_customer(name="No Service Corp")
        # Create a service but no subscription
        Service.objects.create(customer=customer)

        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_client.user.search.return_value = []
        mock_client.organization.all.return_value = MockPaginatedResults()

        out = StringIO()
        call_command("zammad_sync", stdout=out)

        # Organization should not be created for customer with no subscription
        mock_client.organization.create.assert_not_called()

    def test_get_customer_service_no_services(self):
        """Test get_customer_service raises when customer has no services."""
        customer = self.create_customer()

        cmd = ZammadSyncCommand()
        cmd.stdout = OutputWrapper(StringIO())

        with self.assertRaises(InvalidSubscriptionError):
            cmd.get_customer_service(customer)

    def test_get_customer_service_no_subscription(self):
        """Test get_customer_service raises when service has no subscription."""
        customer = self.create_customer()
        Service.objects.create(customer=customer)

        cmd = ZammadSyncCommand()
        cmd.stdout = OutputWrapper(StringIO())

        with self.assertRaises(InvalidSubscriptionError):
            cmd.get_customer_service(customer)

    def test_get_customer_service_multiple_services(self):
        """Test get_customer_service raises when customer has multiple services."""
        customer = self.create_customer()
        Service.objects.create(customer=customer)
        Service.objects.create(customer=customer)

        cmd = ZammadSyncCommand()
        cmd.stdout = OutputWrapper(StringIO())

        with self.assertRaises(InvalidSubscriptionError):
            cmd.get_customer_service(customer)

    def test_get_customer_service_ignores_donations(self):
        """Test donations do not count as customer services."""
        customer, service = self.create_customer_with_service()
        donation = Service.objects.create(
            customer=customer,
            kind=ServiceKind.DONATION,
        )
        donation.subscription_set.create(
            package=get_donation_package(),
            expires=timezone.now() + timedelta(days=365),
        )

        cmd = ZammadSyncCommand()
        cmd.stdout = OutputWrapper(StringIO())

        result_service, result_subscription = cmd.get_customer_service(customer)

        self.assertEqual(result_service, service)
        self.assertEqual(result_subscription, service.subscription_set.get())

    def test_update_zammad_id(self):
        """Test update_zammad_id updates customer's zammad_id."""
        customer = self.create_customer()
        self.assertEqual(customer.zammad_id, 0)

        cmd = ZammadSyncCommand()
        cmd.stdout = OutputWrapper(StringIO())
        cmd.update_zammad_id(customer, 42)

        customer.refresh_from_db()
        self.assertEqual(customer.zammad_id, 42)

    def test_update_zammad_id_same_value(self):
        """Test update_zammad_id skips update when value is the same."""
        customer = self.create_customer()
        customer.zammad_id = 42
        customer.save(update_fields=["zammad_id"])

        cmd = ZammadSyncCommand()
        cmd.stdout = OutputWrapper(StringIO())
        cmd.update_zammad_id(customer, 42)

        self.assertEqual(cmd.stdout.getvalue(), "")

    def test_update_zammad_id_zero(self):
        """Test update_zammad_id skips update when zammad_id is 0."""
        customer = self.create_customer()

        cmd = ZammadSyncCommand()
        cmd.stdout = OutputWrapper(StringIO())
        cmd.update_zammad_id(customer, 0)

        customer.refresh_from_db()
        self.assertEqual(customer.zammad_id, 0)

    def test_get_organization_subscription(self):
        """Test get_organization_subscription returns correct data."""
        _customer, service = self.create_customer_with_service(package_name="premium")
        subscription = service.subscription_set.first()

        cmd = ZammadSyncCommand()
        result = cmd.get_organization_subscription(service, subscription)

        self.assertEqual(
            result["last_payment"], subscription.expires.date().isoformat()
        )
        self.assertEqual(result["service_link"], service.site_url)
        self.assertTrue(result["premium_support"])
        self.assertTrue(result["support"])
        self.assertEqual(result["plan"], subscription.package.verbose)

    def test_get_organization_subscription_non_premium(self):
        """Test get_organization_subscription with non-premium package."""
        _customer, service = self.create_customer_with_service(package_name="extended")
        subscription = service.subscription_set.first()

        cmd = ZammadSyncCommand()
        result = cmd.get_organization_subscription(service, subscription)

        self.assertFalse(result["premium_support"])
        self.assertTrue(result["support"])

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.management.commands.zammad_sync.get_zammad_client")
    def test_sync_unmatched_organization_warning(self, mock_get_client):
        """Test warning for organizations without CRM match."""
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_client.user.search.return_value = []
        mock_client.organization.all.return_value = MockPaginatedResults(
            [{"id": 999, "name": "Unknown Org"}]
        )

        out = StringIO()
        call_command("zammad_sync", stdout=out)

        self.assertIn("No match found", out.getvalue())


class ZammadAttachmentsCommandTestCase(BaseCRMTestCase):
    """Tests for zammad_attachments management command."""

    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())  # pylint: disable=consider-using-with
        self.storage = FileSystemStorage(location=directory)
        self.enterContext(
            patch.object(Interaction().attachment.field, "storage", self.storage)
        )

    def setup_sync(self, mock_get_client, filenames):
        customer = self.create_customer()
        customer.zammad_id = 10
        customer.save(update_fields=["zammad_id"])
        client = mock_get_client.return_value
        client.ticket.search.return_value = MockPaginatedResults(
            [{"id": 1, "article_ids": [100]}]
        )
        client.ticket_article.find.return_value = {
            "created_at": "2024-01-15T10:30:00Z",
            "attachments": [
                {"id": 500 + index, "filename": filename}
                for index, filename in enumerate(filenames)
            ],
        }
        client.ticket_article_attachment.download.return_value = b"PDF content"
        return customer, client

    @patch("weblate_web.management.commands.zammad_attachments.get_zammad_client")
    def test_normalize_attachment_paths(self, mock_get_client):
        filenames = ["../../x.pdf", r"..\..\win.pdf", "/abs.pdf", "../doc.docx"]
        customer, client = self.setup_sync(mock_get_client, filenames)

        call_command("zammad_attachments", stdout=StringIO())

        for index, filename in enumerate(filenames):
            interaction = customer.interaction_set.get(remote_id=500 + index)
            self.assertEqual(interaction.summary, filename)
            self.assertEqual(interaction.content, filename)
            self.assertEqual(interaction.details["filename"], filename)
            expected = filename.replace("\\", "/").split("/")[-1]
            self.assertEqual(interaction.attachment.name, f"attachments/{expected}")
            with interaction.attachment.open() as attachment:
                self.assertEqual(attachment.read(), b"PDF content")
        self.assertEqual(client.ticket_article_attachment.download.call_count, 4)
        self.assertEqual(len(list(Path(self.storage.location).rglob("*.pdf"))), 3)

    @patch("weblate_web.management.commands.zammad_attachments.get_zammad_client")
    def test_rejected_attachment_continues_sync(self, mock_get_client):
        customer, client = self.setup_sync(mock_get_client, ["bad.pdf", "good.pdf"])
        later = self.create_customer(name="Later customer")
        later.zammad_id = 20
        later.save(update_fields=["zammad_id"])
        tickets = {
            "organization.id:10": [{"id": 1, "article_ids": [100]}],
            "organization.id:20": [{"id": 2, "article_ids": [200]}],
        }
        client.ticket.search.side_effect = lambda query: MockPaginatedResults(
            tickets[query]
        )
        article = client.ticket_article.find.return_value
        articles = {
            100: article,
            200: {**article, "attachments": [{"id": 600, "filename": "later.pdf"}]},
        }
        client.ticket_article.find.side_effect = articles.__getitem__
        original_save = self.storage.save

        def save(name, content, **kwargs):
            if name.endswith("bad.pdf"):
                raise SuspiciousFileOperation("Rejected filename")
            return original_save(name, content, **kwargs)

        stderr = StringIO()
        with patch.object(self.storage, "save", side_effect=save):
            call_command("zammad_attachments", stdout=StringIO(), stderr=stderr)

        self.assertEqual(
            list(customer.interaction_set.values_list("remote_id", flat=True)), [501]
        )
        self.assertEqual(later.interaction_set.get().remote_id, 600)
        self.assertFalse(Interaction.objects.filter(attachment="").exists())
        self.assertEqual(ZammadSyncLog.objects.count(), 2)
        for value in [
            f"customer {customer.pk}",
            "ticket 1",
            "article 100",
            "attachment 500",
        ]:
            self.assertIn(value, stderr.getvalue())

    @patch("weblate_web.management.commands.zammad_attachments.get_zammad_client")
    def test_storage_failure_retries_only_missing_attachment(self, mock_get_client):
        customer, client = self.setup_sync(
            mock_get_client, ["first.pdf", "bad.pdf", "last.pdf"]
        )
        original_save = self.storage.save

        def save(name, content, **kwargs):
            if name.endswith("bad.pdf"):
                raise OSError("Storage unavailable")
            return original_save(name, content, **kwargs)

        with patch.object(self.storage, "save", side_effect=save):
            call_command("zammad_attachments", stdout=StringIO(), stderr=StringIO())
        self.assertEqual(customer.interaction_set.count(), 2)
        self.assertFalse(customer.interaction_set.filter(attachment="").exists())
        self.assertFalse(ZammadSyncLog.objects.exists())
        client.ticket_article_attachment.download.reset_mock()

        call_command("zammad_attachments", stdout=StringIO())
        client.ticket_article_attachment.download.assert_called_once_with(501, 100, 1)
        self.assertEqual(customer.interaction_set.count(), 3)
        self.assertEqual(ZammadSyncLog.objects.count(), 1)
        call_command("zammad_attachments", stdout=StringIO())
        call_command("zammad_attachments", "--force", stdout=StringIO())
        self.assertEqual(customer.interaction_set.count(), 3)
        self.assertEqual(client.ticket_article_attachment.download.call_count, 1)

    @patch("weblate_web.management.commands.zammad_attachments.get_zammad_client")
    def test_force_storage_failure_reopens_article(self, mock_get_client):
        customer, client = self.setup_sync(mock_get_client, ["contract.pdf"])
        ZammadSyncLog.objects.create(customer=customer, article_id=100)
        with patch.object(
            self.storage, "save", side_effect=OSError("Storage unavailable")
        ):
            call_command(
                "zammad_attachments", "--force", stdout=StringIO(), stderr=StringIO()
            )
        self.assertFalse(ZammadSyncLog.objects.exists())
        self.assertFalse(customer.interaction_set.exists())

        call_command("zammad_attachments", stdout=StringIO())
        self.assertEqual(customer.interaction_set.get().remote_id, 500)
        self.assertEqual(client.ticket_article_attachment.download.call_count, 2)
        self.assertEqual(ZammadSyncLog.objects.count(), 1)

    @patch("weblate_web.management.commands.zammad_attachments.get_zammad_client")
    def test_progress_survives_later_article_failure(self, mock_get_client):
        customer, client = self.setup_sync(mock_get_client, ["first.pdf"])
        client.ticket.search.return_value = MockPaginatedResults(
            [{"id": 1, "article_ids": [100, 101]}]
        )
        client.ticket_article.find.side_effect = [
            client.ticket_article.find.return_value,
            RuntimeError("API unavailable"),
        ]
        with self.assertRaisesMessage(RuntimeError, "API unavailable"):
            call_command("zammad_attachments", stdout=StringIO())
        self.assertEqual(customer.interaction_set.count(), 1)
        self.assertEqual(
            list(ZammadSyncLog.objects.values_list("article_id", flat=True)), [100]
        )

    @patch("weblate_web.management.commands.zammad_attachments.get_zammad_client")
    def test_repeated_results_do_not_duplicate_attachments(self, mock_get_client):
        customer, client = self.setup_sync(
            mock_get_client, ["contract.pdf", "contract.pdf"]
        )
        article = client.ticket_article.find.return_value
        article["attachments"][1]["id"] = 500
        client.ticket.search.return_value = MockPaginatedResults(
            [{"id": 1, "article_ids": [100, 100]}]
        )
        call_command("zammad_attachments", "--force", stdout=StringIO())
        self.assertEqual(customer.interaction_set.count(), 1)
        client.ticket_article_attachment.download.assert_called_once_with(500, 100, 1)
        self.assertEqual(ZammadSyncLog.objects.count(), 1)

    @patch("weblate_web.management.commands.zammad_attachments.get_zammad_client")
    def test_fileless_interaction_does_not_suppress_import(self, mock_get_client):
        customer, client = self.setup_sync(mock_get_client, ["contract.pdf"])
        customer.interaction_set.create(
            origin=Interaction.Origin.ZAMMAD_ATTACHMENT,
            summary="contract.pdf",
            remote_id=500,
        )
        call_command("zammad_attachments", "--force", stdout=StringIO())
        client.ticket_article_attachment.download.assert_called_once_with(500, 100, 1)
        self.assertEqual(customer.interaction_set.exclude(attachment="").count(), 1)

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.management.commands.zammad_attachments.get_zammad_client")
    def test_no_customers_with_zammad_id(self, mock_get_client):
        """Test command does nothing when no customers have zammad_id."""
        self.create_customer()
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client

        call_command("zammad_attachments", stdout=StringIO())

        mock_client.ticket.search.assert_not_called()

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.management.commands.zammad_attachments.get_zammad_client")
    def test_download_attachment(self, mock_get_client):
        """Test downloading and storing a PDF attachment."""
        customer = self.create_customer()
        customer.zammad_id = 10
        customer.save(update_fields=["zammad_id"])

        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_client.ticket.search.return_value = MockPaginatedResults(
            [{"id": 1, "article_ids": [100]}]
        )
        mock_client.ticket_article.find.return_value = {
            "id": 100,
            "created_at": "2024-01-15T10:30:00Z",
            "attachments": [
                {"id": 500, "filename": "contract.pdf"},
            ],
        }
        mock_client.ticket_article_attachment.download.return_value = b"PDF content"

        call_command("zammad_attachments", stdout=StringIO())

        # Verify interaction was created
        interaction = Interaction.objects.get(customer=customer)
        self.assertEqual(interaction.origin, Interaction.Origin.ZAMMAD_ATTACHMENT)
        self.assertEqual(interaction.summary, "contract.pdf")
        self.assertEqual(interaction.content, "contract.pdf")
        self.assertEqual(interaction.remote_id, 500)
        self.assertEqual(
            interaction.details,
            {
                "ticket_id": 1,
                "article_id": 100,
                "attachment_id": 500,
                "filename": "contract.pdf",
                "created_at": "2024-01-15T10:30:00+00:00",
            },
        )

        # Verify sync log was created
        self.assertTrue(
            ZammadSyncLog.objects.filter(customer=customer, article_id=100).exists()
        )

        # Verify download was called with correct args
        mock_client.ticket_article_attachment.download.assert_called_once_with(
            500, 100, 1
        )

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.management.commands.zammad_attachments.get_zammad_client")
    def test_skip_non_matching_extension(self, mock_get_client):
        """Test skipping attachments with non-allowed extensions."""
        customer = self.create_customer()
        customer.zammad_id = 10
        customer.save(update_fields=["zammad_id"])

        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_client.ticket.search.return_value = MockPaginatedResults(
            [{"id": 1, "article_ids": [100]}]
        )
        mock_client.ticket_article.find.return_value = {
            "id": 100,
            "created_at": "2024-01-15T10:30:00Z",
            "attachments": [
                {"id": 500, "filename": "image.png"},
                {"id": 501, "filename": "script.py"},
            ],
        }

        call_command("zammad_attachments", stdout=StringIO())

        self.assertFalse(Interaction.objects.filter(customer=customer).exists())
        mock_client.ticket_article_attachment.download.assert_not_called()

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.management.commands.zammad_attachments.get_zammad_client")
    def test_case_insensitive_extension(self, mock_get_client):
        """Test that file extension matching is case-insensitive."""
        customer = self.create_customer()
        customer.zammad_id = 10
        customer.save(update_fields=["zammad_id"])

        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_client.ticket.search.return_value = MockPaginatedResults(
            [{"id": 1, "article_ids": [100]}]
        )
        mock_client.ticket_article.find.return_value = {
            "id": 100,
            "created_at": "2024-01-15T10:30:00Z",
            "attachments": [
                {"id": 500, "filename": "REPORT.PDF"},
            ],
        }
        mock_client.ticket_article_attachment.download.return_value = b"PDF content"

        call_command("zammad_attachments", stdout=StringIO())

        self.assertEqual(Interaction.objects.filter(customer=customer).count(), 1)

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.management.commands.zammad_attachments.get_zammad_client")
    def test_skip_processed_articles(self, mock_get_client):
        """Test skipping already processed articles."""
        customer = self.create_customer()
        customer.zammad_id = 10
        customer.save(update_fields=["zammad_id"])

        # Mark article as already processed
        ZammadSyncLog.objects.create(customer=customer, article_id=100)

        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_client.ticket.search.return_value = MockPaginatedResults(
            [{"id": 1, "article_ids": [100]}]
        )

        call_command("zammad_attachments", stdout=StringIO())

        # Article should not be processed
        mock_client.ticket_article.find.assert_not_called()

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.management.commands.zammad_attachments.get_zammad_client")
    def test_force_mode_reprocesses(self, mock_get_client):
        """Test force mode reprocesses already processed articles."""
        customer = self.create_customer()
        customer.zammad_id = 10
        customer.save(update_fields=["zammad_id"])

        # Mark article as already processed
        ZammadSyncLog.objects.create(customer=customer, article_id=100)

        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_client.ticket.search.return_value = MockPaginatedResults(
            [{"id": 1, "article_ids": [100]}]
        )
        mock_client.ticket_article.find.return_value = {
            "id": 100,
            "created_at": "2024-01-15T10:30:00Z",
            "attachments": [
                {"id": 500, "filename": "contract.pdf"},
            ],
        }
        mock_client.ticket_article_attachment.download.return_value = b"PDF content"

        call_command("zammad_attachments", "--force", stdout=StringIO())

        # Article should be processed in force mode
        mock_client.ticket_article.find.assert_called_once_with(100)
        interaction = Interaction.objects.get(customer=customer)
        self.assertEqual(interaction.remote_id, 500)

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.management.commands.zammad_attachments.get_zammad_client")
    def test_force_mode_skips_known_attachments(self, mock_get_client):
        """Test force mode skips already imported attachments."""
        customer = self.create_customer()
        customer.zammad_id = 10
        customer.save(update_fields=["zammad_id"])

        # Create existing interaction for this attachment
        customer.interaction_set.create(
            origin=Interaction.Origin.ZAMMAD_ATTACHMENT,
            summary="contract.pdf",
            remote_id=500,
            attachment="attachments/contract.pdf",
        )

        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_client.ticket.search.return_value = MockPaginatedResults(
            [{"id": 1, "article_ids": [100]}]
        )
        mock_client.ticket_article.find.return_value = {
            "id": 100,
            "created_at": "2024-01-15T10:30:00Z",
            "attachments": [
                {"id": 500, "filename": "contract.pdf"},
            ],
        }

        call_command("zammad_attachments", "--force", stdout=StringIO())

        # Download should not be called for already imported attachment
        mock_client.ticket_article_attachment.download.assert_not_called()

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.management.commands.zammad_attachments.get_zammad_client")
    def test_multiple_allowed_extensions(self, mock_get_client):
        """Test processing attachments with different allowed extensions."""
        customer = self.create_customer()
        customer.zammad_id = 10
        customer.save(update_fields=["zammad_id"])

        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_client.ticket.search.return_value = MockPaginatedResults(
            [{"id": 1, "article_ids": [100]}]
        )
        mock_client.ticket_article.find.return_value = {
            "id": 100,
            "created_at": "2024-01-15T10:30:00Z",
            "attachments": [
                {"id": 500, "filename": "doc.pdf"},
                {"id": 501, "filename": "data.xlsx"},
                {"id": 502, "filename": "image.png"},
                {"id": 503, "filename": "text.docx"},
            ],
        }
        mock_client.ticket_article_attachment.download.return_value = b"file content"

        call_command("zammad_attachments", stdout=StringIO())

        # Only 3 allowed files should create interactions (pdf, xlsx, docx)
        self.assertEqual(Interaction.objects.filter(customer=customer).count(), 3)
        self.assertEqual(mock_client.ticket_article_attachment.download.call_count, 3)

    @override_settings(ZAMMAD_TOKEN=TEST_ZAMMAD_TOKEN)
    @patch("weblate_web.management.commands.zammad_attachments.get_zammad_client")
    def test_multiple_tickets_and_articles(self, mock_get_client):
        """Test processing multiple tickets with multiple articles."""
        customer = self.create_customer()
        customer.zammad_id = 10
        customer.save(update_fields=["zammad_id"])

        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_client.ticket.search.return_value = MockPaginatedResults(
            [
                {"id": 1, "article_ids": [100, 101]},
                {"id": 2, "article_ids": [200]},
            ]
        )
        mock_client.ticket_article.find.side_effect = [
            {
                "id": 100,
                "created_at": "2024-01-15T10:30:00Z",
                "attachments": [{"id": 500, "filename": "file1.pdf"}],
            },
            {
                "id": 101,
                "created_at": "2024-01-16T10:30:00Z",
                "attachments": [{"id": 501, "filename": "file2.docx"}],
            },
            {
                "id": 200,
                "created_at": "2024-01-17T10:30:00Z",
                "attachments": [{"id": 502, "filename": "file3.xlsx"}],
            },
        ]
        mock_client.ticket_article_attachment.download.return_value = b"content"

        call_command("zammad_attachments", stdout=StringIO())

        self.assertEqual(Interaction.objects.filter(customer=customer).count(), 3)
        self.assertEqual(ZammadSyncLog.objects.count(), 3)


class CRMCorrectionTestCase(BaseCRMTestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())  # pylint: disable=consider-using-with
        self.enterContext(override_settings(INVOICES_PATH=Path(directory)))
        self.user = User.objects.create_superuser(username="corrections")
        self.client.force_login(self.user)

    @patch.object(Invoice, "generate_files")
    @patch("weblate_web.invoices.models.ExchangeRates.get", return_value=Decimal(25))
    def test_duplicate_cancel_payments_form(self, _rates, _files):
        invoice = self.create_invoice(Decimal(100))
        retained = self.create_invoice(Decimal(100))
        retained.customer = invoice.customer
        retained.prepaid = True
        retained.save()
        response = self.client.get(invoice.get_absolute_url())
        self.assertNotIn("cancel_payments", response.context["duplicate_form"].fields)
        payment = invoice.create_payment()
        payment.paid_invoice = invoice
        payment.save()
        response = self.client.get(invoice.get_absolute_url())
        self.assertEqual(list(response.context["related_payments"]), [payment])
        self.assertContains(response, str(payment.pk), count=1)
        form = response.context["duplicate_form"]
        self.assertFalse(form["cancel_payments"].value())
        data = {
            "correct_duplicate": "1",
            "duplicate": retained.pk,
            "token": form["token"].value(),
            "issue_date": invoice.issue_date,
            "tax_date": invoice.tax_date,
            "confirm_invoice": "1",
        }
        self.client.post(invoice.get_absolute_url(), data)
        self.assertFalse(invoice.corrections.exists())
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.NEW)
        data["cancel_payments"] = "on"
        response = self.client.post(invoice.get_absolute_url(), data)
        self.assertRedirects(response, invoice.corrections.get().get_absolute_url())
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.CANCELLED)
        response = self.client.get(invoice.get_absolute_url())
        self.assertContains(response, "Cancelled")

    def create_invoice(
        self, amount: Decimal, kind: InvoiceKind = InvoiceKind.INVOICE
    ) -> Invoice:
        invoice = Invoice.objects.create(
            kind=kind,
            category=ServiceCategory.HOSTING,
            customer=self.create_customer(),
            currency=Currency.EUR,
        )
        invoice.invoiceitem_set.create(description="Refund", unit_price=amount)
        return invoice

    @patch.object(Invoice, "generate_files")
    @patch("weblate_web.invoices.models.ExchangeRates.get", return_value=Decimal(25))
    def test_issue_correction_and_confirm_refund(self, _rates, _files):
        invoice = self.create_invoice(Decimal(100))
        invoice.prepaid = True
        invoice.save()
        response = self.client.get(invoice.get_absolute_url())
        token = response.context["correction_form"]["token"].value()
        data = {
            "issue_correction": "1",
            "token": token,
            "note": "Cancelled unused service",
            "amount": "25.00",
            "issue_date": invoice.issue_date,
            "tax_date": invoice.tax_date,
            "confirm_invoice": "1",
        }
        self.assertContains(response, 'id="crm-invoice-confirm-dialog"')
        self.assertContains(response, 'name="confirm_invoice"')
        self.assertNotContains(response, "Issue this correction permanently")
        unconfirmed = data.copy()
        unconfirmed.pop("confirm_invoice")
        response = self.client.post(invoice.get_absolute_url(), unconfirmed)
        self.assertContains(
            response, "Please confirm that you want to issue a credit note."
        )
        self.assertFalse(invoice.corrections.exists())
        response = self.client.post(invoice.get_absolute_url(), data)
        correction = invoice.corrections.get()
        self.assertRedirects(response, correction.get_absolute_url())
        self.assertEqual(correction.total_amount, Decimal(-25))
        self.client.post(invoice.get_absolute_url(), data)
        self.assertEqual(invoice.corrections.count(), 1)
        with patch.object(Invoice, "generate_receipt"):
            self.client.post(correction.get_absolute_url(), {"confirm_refund": "1"})
            self.client.post(correction.get_absolute_url(), {"confirm_refund": "1"})
        self.assertEqual(Payment.objects.filter(paid_invoice=correction).count(), 1)

    @patch.object(Invoice, "generate_files")
    @patch("weblate_web.invoices.models.ExchangeRates.get", return_value=Decimal(25))
    def test_unpaid_invoice_cannot_be_refunded(self, _rates, _files):
        invoice = self.create_invoice(Decimal(100))
        response = self.client.get(invoice.get_absolute_url())
        self.assertNotIn("correction_form", response.context)
        self.assertContains(response, 'name="correct_duplicate"')
        self.assertNotContains(response, 'name="issue_correction"')
        response = self.client.post(
            invoice.get_absolute_url(),
            {
                "issue_correction": "1",
                "token": response.context["duplicate_form"]["token"].value(),
                "note": "Service cancelled",
                "amount": "100.00",
                "issue_date": invoice.issue_date,
                "tax_date": invoice.tax_date,
                "confirm_invoice": "1",
            },
        )
        self.assertContains(response, "Only paid invoices can be refunded.")
        self.assertFalse(invoice.corrections.exists())
        self.assertFalse(Payment.objects.exists())

    @patch.object(Invoice, "generate_files")
    @patch("weblate_web.invoices.models.ExchangeRates.get", return_value=Decimal(25))
    def test_duplicate_choices_and_unpaid_correction(self, _rates, _files):
        invoice = self.create_invoice(Decimal(100))
        candidates = {}
        for state in (
            "unpaid",
            "prepaid",
            "accepted",
            "processed",
            "credited",
            "other",
            "zero",
            "negative",
        ):
            amount = {"zero": 0, "negative": -100}.get(state, 100)
            candidate = self.create_invoice(Decimal(amount))
            if state != "other":
                candidate.customer = invoice.customer
            candidate.prepaid = state in {
                "prepaid",
                "credited",
                "other",
                "zero",
                "negative",
            }
            candidate.fully_credited = state == "credited"
            candidate.save()
            if state in {"accepted", "processed"}:
                Payment.objects.create(
                    customer=invoice.customer,
                    paid_invoice=candidate,
                    amount=100,
                    state=Payment.ACCEPTED
                    if state == "accepted"
                    else Payment.PROCESSED,
                )
            candidates[state] = candidate
        response = self.client.get(invoice.get_absolute_url())
        form = response.context["duplicate_form"]
        self.assertQuerySetEqual(
            form.fields["duplicate"].queryset,
            [candidates[state] for state in ("prepaid", "accepted", "processed")],
            ordered=False,
        )
        data = {
            "correct_duplicate": "1",
            "token": form["token"].value(),
            "issue_date": invoice.issue_date,
            "tax_date": invoice.tax_date,
            "confirm_invoice": "1",
            "amount": "1.00",
        }
        response = self.client.post(invoice.get_absolute_url(), data)
        self.assertFormError(
            response.context["duplicate_form"], "duplicate", "This field is required."
        )
        self.assertFalse(invoice.corrections.exists())
        data["duplicate"] = candidates["accepted"].pk
        response = self.client.post(invoice.get_absolute_url(), data)
        correction = invoice.corrections.get()
        self.assertEqual(correction.total_amount, Decimal(-100))
        self.assertEqual(
            correction.correction_note,
            f"Duplicate of invoice {candidates['accepted'].number}.",
        )
        self.assertRedirects(response, correction.get_absolute_url())
        self.assertTrue(correction.prepaid)
        self.assertEqual(correction.duplicate_of, candidates["accepted"])

        response = self.client.get(correction.get_absolute_url())
        self.assertNotContains(response, "Confirm refund done")
        self.client.post(correction.get_absolute_url(), {"confirm_refund": "1"})
        self.assertFalse(correction.paid_payment_set.exists())
        self.assertNotIn(invoice, get_unpaid_invoice_queryset())
        invoice.refresh_from_db()
        self.assertFalse(invoice.is_paid)
        self.assertTrue(invoice.is_credited)
        response = self.client.get(invoice.get_absolute_url())
        self.assertContains(response, "Credited")
        self.assertContains(response, f'href="{correction.get_absolute_url()}"')
        self.assertNotContains(response, 'name="issue_correction"')
        self.assertNotContains(response, 'name="correct_duplicate"')
        self.assertNotContains(response, 'name="confirm_refund"')
        self.assertEqual(correction.status_badge_label, "Applied to invoice")
        response = self.client.post(
            invoice.get_absolute_url(),
            {
                "issue_correction": "1",
                "token": form["token"].value(),
                "note": "Refund",
                "amount": "100.00",
                "issue_date": invoice.issue_date,
                "tax_date": invoice.tax_date,
                "confirm_invoice": "1",
            },
        )
        self.assertContains(response, "Only paid invoices can be refunded.")
        self.assertEqual(invoice.corrections.count(), 1)

        response = self.client.get(candidates["accepted"].get_absolute_url())
        self.assertContains(response, "Cancelled duplicate")
        self.assertContains(response, f'href="{invoice.get_absolute_url()}"')
        self.assertContains(response, f'href="{correction.get_absolute_url()}"')
        self.assertContains(response, 'name="issue_correction"')

    def test_corrections_require_dedicated_permission(self):
        invoice = self.create_invoice(Decimal(100))
        negative = self.create_invoice(Decimal(-100))
        user = User.objects.create_user(username="billing-staff", is_staff=True)
        user.user_permissions.add(
            *Permission.objects.filter(
                codename__in=[
                    "view_invoice",
                    "add_invoice",
                    "change_invoice",
                    "add_payment",
                ]
            )
        )
        self.client.force_login(user)
        response = self.client.get(invoice.get_absolute_url())
        self.assertNotContains(response, "Issue credit note")
        for obj, data in [
            (invoice, {"issue_correction": "1"}),
            (invoice, {"correct_duplicate": "1"}),
            (invoice, {"uncollectible": "mark", "note": "Unpaid"}),
            (negative, {"confirm_refund": "1"}),
        ]:
            self.assertEqual(
                self.client.post(obj.get_absolute_url(), data).status_code, 403
            )
        user.user_permissions.add(
            Permission.objects.get(codename="manage_invoice_corrections")
        )
        response = self.client.get(invoice.get_absolute_url())
        self.assertContains(response, "Issue credit note")
        self.assertContains(
            self.client.get(negative.get_absolute_url()), "Confirm refund done"
        )

    def test_uncollectible_and_resume(self):
        invoice = self.create_invoice(Decimal(100))
        self.client.post(
            invoice.get_absolute_url(),
            {"uncollectible": "mark", "note": "Company closed"},
        )
        invoice.refresh_from_db()
        self.assertTrue(invoice.uncollectible)
        self.assertNotIn(invoice, get_unpaid_invoice_queryset())
        self.assertFalse(Payment.objects.exists())
        self.client.post(
            invoice.get_absolute_url(),
            {"uncollectible": "resume", "note": "Customer replied"},
        )
        invoice.refresh_from_db()
        self.assertFalse(invoice.uncollectible)
        self.assertIn(invoice, get_unpaid_invoice_queryset())
        self.assertEqual(invoice.customer.interaction_set.count(), 2)
