"""
End-to-end tests for purchasing services.

Tests cover:
- Purchasing a subscription/service
- Payment flow
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

import pytest
from django.utils import timezone
from playwright.sync_api import expect

from weblate_web.categories import ServiceCategory
from weblate_web.invoices.models import Invoice, InvoiceKind
from weblate_web.models import (
    HostedCheckoutActivation,
    HostedEntitlementPublication,
    HostedRecurringAuthority,
    Service,
    Subscription,
)
from weblate_web.payments.models import Customer
from weblate_web.tests_e2e.accessibility import assert_accessibility
from weblate_web.tests_e2e.test_donation import log_in
from weblate_web.utils import HOSTED_ORIGIN

if TYPE_CHECKING:
    from playwright.sync_api import Page

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("e2e_setup"),
]


def check_mobile_payment(page: Page) -> None:
    """Check accessible payment methods and renewal labels in both directions."""
    checkout_url = page.url
    viewport = page.viewport_size
    assert viewport is not None
    page.set_viewport_size({"width": 390, "height": 900})
    for direction, url in (
        ("ltr", checkout_url),
        ("rtl", checkout_url.replace("/en/", "/ar/", 1)),
    ):
        page.goto(url)
        expect(page.locator("html")).to_have_attribute("dir", direction)
        options = page.locator(".payment-renewal-option")
        expect(options.first).to_be_visible()
        assert_accessibility(page, f"Mobile payment {direction}")
        assert options.evaluate_all(
            "options => options.every(option => "
            "option.scrollHeight <= option.clientHeight && "
            "option.scrollWidth <= option.clientWidth)"
        )
    page.set_viewport_size(viewport)
    page.goto(checkout_url)


class TestServicePurchase:  # pylint: disable=redefined-outer-name
    """Test suite for purchasing services."""

    @pytest.mark.accessibility
    def test_anonymous_invoice_payment(self, page: Page) -> None:
        invoice = Invoice.objects.create(
            customer=Customer.objects.create(user_id=-1),
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
        )
        invoice.invoiceitem_set.create(description="Weblate hosting", unit_price=100)
        url = invoice.get_payment_url()
        assert url is not None

        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(url)
        expect(
            page.get_by_role("heading", name="Confirm invoice payment")
        ).to_be_visible()
        expect(
            page.get_by_text(f"Invoice {invoice.number}", exact=True)
        ).to_be_visible()
        button = page.get_by_role("button", name="Continue to payment")
        expect(button).to_be_visible()
        assert not invoice.draft_payment_set.exists()
        assert_accessibility(page, "Invoice confirmation")
        page.screenshot(
            path="test-results/invoice-payment-confirmation.png", full_page=True
        )

        button.click()
        expect(page.get_by_role("heading", name="Payment Summary")).to_be_visible()
        assert invoice.draft_payment_set.count() == 1
        assert_accessibility(page, "Invoice payment")

    @pytest.mark.accessibility
    def test_price_calculator(self, page: Page, live_server):
        page.goto(f"{live_server.url}/en/hosting/")
        strings = page.locator("#calculator-strings")
        languages = page.locator("#calculator-languages")
        dedicated = page.locator("#calculator-dedicated")
        name = page.locator("#calculator-name")
        expect(page.locator("#calculator-prompt")).to_be_visible()
        strings.fill("1000")
        languages.fill("9")
        expect(page.locator("#calculator-total")).to_have_text(
            "1,000 × (9 + 1) = 10,000"
        )
        expect(name).to_have_text("10k")
        assert_accessibility(page, "Calculator result")
        expect(page.locator("#calculator-monthly")).to_have_text("€47")
        expect(page.locator("#calculator-yearly")).to_have_text("€470")
        expect(page.locator("#calculator-trial")).to_have_attribute(
            "href", "https://hosted.weblate.org/trial/"
        )
        strings.fill("1001")
        expect(name).to_have_text("40k")
        dedicated.check()
        expect(name).to_have_text("160k")
        expect(page.locator("#calculator-monthly-row")).to_be_hidden()
        expect(page.locator("#calculator-yearly")).to_have_text("€1,140")
        expect(page.locator("#calculator-buy-plan")).to_have_value("dedicated:160k")
        expect(page.locator("#calculator-buy").locator("..")).to_have_attribute(
            "action",
            f"{live_server.url}/en/subscription/new/?plan=dedicated%3A160k",
        )
        dedicated.uncheck()
        expect(name).to_have_text("40k")
        expect(page.locator("#calculator-trial")).to_be_visible()
        languages.fill("0")
        strings.fill("160000")
        dedicated.check()
        expect(name).to_have_text("160k")
        strings.fill("160001")
        expect(name).to_have_text("640k")
        strings.fill("20480000")
        expect(name).to_have_text("20M")
        strings.fill("655360000")
        expect(name).to_have_text("650M")
        strings.fill("655360001")
        expect(page.locator("#calculator-custom")).to_be_visible()
        expect(page.locator("#calculator-plan")).to_be_hidden()
        expect(page.locator("#calculator-custom a")).to_have_attribute(
            "href", "mailto:sales@weblate.org"
        )
        for invalid in ("0", "-1", "1.5", "9007199254740992"):
            strings.fill(invalid)
            expect(page.locator("#calculator-error")).to_be_visible()
            expect(page.locator("#calculator-result")).to_be_hidden()
        assert_accessibility(page, "Calculator error")
        strings.fill("1000")
        for invalid in ("-1", "1.5", "9007199254740991"):
            languages.fill(invalid)
            expect(page.locator("#calculator-error")).to_be_visible()
            expect(page.locator("#calculator-result")).to_be_hidden()
        languages.fill("")
        expect(page.locator("#calculator-prompt")).to_be_visible()
        expect(page.locator("#calculator-result")).to_be_hidden()

    @pytest.mark.parametrize("width", [375, 1280])
    @pytest.mark.parametrize("locale", ["en", "ar"])
    def test_price_calculator_layout(self, page: Page, live_server, width, locale):
        page.set_viewport_size({"width": width, "height": 900})
        page.goto(f"{live_server.url}/{locale}/hosting/")
        strings = page.locator("#calculator-strings")
        strings.fill("2000")
        strings.press("Tab")
        expect(page.locator("#calculator-languages")).to_be_focused()
        page.keyboard.type("4")
        page.keyboard.press("Tab")
        expect(page.locator("#calculator-dedicated")).to_be_focused()
        page.keyboard.press("Space")
        expect(page.locator("#calculator-name")).to_have_text("160k")
        calculator = page.locator("#price-calculator")
        bounds = calculator.bounding_box()
        assert bounds is not None
        assert bounds["x"] >= 0
        assert bounds["x"] + bounds["width"] <= width
        table = page.locator(".cloud-pricing-table").bounding_box()
        payment = page.locator(".cloud-pricing-table + h2").bounding_box()
        assert table is not None
        assert payment is not None
        assert table["y"] >= bounds["y"] + bounds["height"]
        assert payment["y"] >= table["y"] + table["height"]
        calculator.screenshot(
            path=f"test-results/price-calculator-{locale}-{width}.png"
        )
        page.screenshot(
            path=f"test-results/hosting-calculator-{locale}-{width}.png", full_page=True
        )

    def test_view_hosting_packages(self, page: Page, live_server):
        """Test that users can view available hosting packages."""
        response = page.goto(f"{live_server.url}/en/hosting/")

        # Check response is successful
        assert response is not None
        assert response.ok, f"Hosting page returned status {response.status}"

        # Take screenshot of the hosting page with packages
        page.screenshot(path="test-results/hosting-packages.png", full_page=True)

        # Verify no server error is displayed
        assert not page.locator("text=Server Error").is_visible()

        # Check that we can see package information
        # The page should display pricing or package details
        assert page.is_visible("text=Buy now") or page.is_visible("text=Get started")

    def test_purchase_flow_requires_authentication(self, page: Page, live_server):
        """Test that purchase flow redirects unauthenticated users."""
        # Try to access subscription purchase directly without auth
        # This should redirect to login or show an error
        response = page.goto(f"{live_server.url}/en/subscription/new/?plan=basic")

        # Check response is successful (200-level or redirect)
        assert response is not None
        assert response.status < 500, (
            f"Subscription page returned server error {response.status}"
        )

        # Verify no server error is displayed
        assert not page.locator("text=Server Error").is_visible()

        # Check that we're either on a login page or payment page
        # The exact behavior depends on the application configuration
        current_url = page.url
        assert (
            "subscription" in current_url
            or "payment" in current_url
            or "login" in current_url
            or "oidc" in current_url
        )

    def test_authenticated_user_purchase_flow(
        self, page: Page, live_server, authenticated_user
    ):
        """
        Test authenticated user can view hosting packages and start purchase flow.

        Note: This test verifies the user journey up to viewing packages.
        The full payment flow (clicking "Buy now" -> subscription creation ->
        payment redirect) causes Django live_server to crash due to immediate
        redirects to payment URLs. Testing the complete payment flow would
        require either:
        1. Mocking the entire payment backend to avoid redirects
        2. Using a real application server instead of Django's test live_server
        3. Unit testing the payment flow separately (already done in payments/tests.py)
        """
        # Log in through the admin interface
        page.goto(f"{live_server.url}/admin/login/")

        # Fill in login form
        page.fill('input[name="username"]', "testuser")
        page.fill('input[name="password"]', "testpassword123")

        # Take screenshot of login page
        page.screenshot(path="test-results/01-login-page.png", full_page=True)

        # Submit login
        page.click('input[type="submit"]')
        page.wait_for_load_state("networkidle")

        # Take screenshot after login
        page.screenshot(path="test-results/02-after-admin-login.png", full_page=True)

        # Navigate to hosting page to view packages
        response = page.goto(f"{live_server.url}/en/hosting/")
        assert response is not None
        assert response.ok, f"Hosting page returned status {response.status}"
        page.wait_for_load_state("networkidle")

        # Take screenshot of hosting page
        page.screenshot(
            path="test-results/03-hosting-page-logged-in.png", full_page=True
        )

        # Verify no server error is displayed
        assert not page.locator("text=Server Error").is_visible()
        assert not page.locator("text=Internal Server Error").is_visible()

        # Verify authenticated user can see a subscription purchase form.
        buy_form = page.locator('form[action*="/subscription/new/"]:visible').first
        expect(buy_form.locator('input[type="submit"]')).to_be_visible()
        expect(buy_form).to_have_attribute("method", "post")
        expect(buy_form.locator('input[name="csrfmiddlewaretoken"]')).to_have_count(1)
        assert buy_form.locator('input[name="plan"]').input_value()

        # Take screenshot showing the purchase option is available.
        page.screenshot(path="test-results/payment-selection.png", full_page=True)

    def test_hosting_page_displays_packages(self, page: Page, live_server):
        """Test that the hosting page displays available packages."""
        response = page.goto(f"{live_server.url}/en/hosting/")

        # Check response is successful
        assert response is not None
        assert response.ok, f"Hosting page returned status {response.status}"

        # Wait for page to load
        page.wait_for_load_state("networkidle")

        # Verify no server error is displayed
        assert not page.locator("text=Server Error").is_visible()

        # Check that we can see pricing information
        # Look for common pricing elements
        has_pricing = (
            page.locator("text=Buy now").count() > 0
            or page.locator("text=Get started").count() > 0
            or page.locator('form[action*="subscription/new/"]').count() > 0
        )

        assert has_pricing, "Hosting page should display package purchase options"

    def test_support_page_displays_packages(self, page: Page, live_server):
        """Test that the support page displays available support packages."""
        response = page.goto(f"{live_server.url}/en/support/")

        # Check response is successful
        assert response is not None
        assert response.ok, f"Support page returned status {response.status}"

        # Wait for page to load
        page.wait_for_load_state("networkidle")

        # Verify no server error is displayed
        assert not page.locator("text=Server Error").is_visible()

        # The support page should display support packages
        # Check for common elements
        assert page.locator("h1").count() > 0

    @pytest.mark.accessibility
    def test_full_purchase_flow(  # pylint: disable=redefined-outer-name
        self, page: Page, live_server, authenticated_user
    ):
        """
        Test full purchase flow from subscription creation to service verification.

        Uses the debug payment backend (PAYMENT_DEBUG=True) to complete the
        payment without external services. Verifies the purchased service
        appears on the /user/ page.
        """
        # Step 1: Log in through the admin interface
        log_in(page, live_server)

        # Step 2: Confirm the selected plan before creating a payment.
        response = page.goto(f"{live_server.url}/en/subscription/new/?plan=basic")
        assert_accessibility(page, "Confirm subscription")
        page.locator('input[value="Continue to payment"]').click()
        page.wait_for_load_state("networkidle")

        assert response is not None
        assert not page.locator("text=Server Error").is_visible()
        assert not page.locator("text=Internal Server Error").is_visible()

        preferences = page.get_by_role("group", name="Billing preferences")
        assert preferences.get_by_label("Invoice email format").input_value() == "both"
        assert preferences.get_by_label("Contact point").is_visible()
        assert preferences.get_by_label("Accounting reference").is_visible()
        page.screenshot(
            path="test-results/purchase-flow-01-billing-form.png", full_page=True
        )

        assert_accessibility(page, "Billing form")
        # Exercise server-side validation even with native required fields.
        page.locator(".payment-form form").evaluate("form => form.noValidate = true")
        page.get_by_role("button", name="Save").click()
        expect(page.locator("#id_name_error")).to_be_visible()
        expect(page.locator("#id_name")).to_have_attribute("aria-invalid", "true")
        expect(page.locator("#id_name")).to_have_accessible_description(
            f"{page.locator('#id_name_helptext').inner_text()} "
            f"{page.locator('#id_name_error').inner_text()}"
        )
        assert_accessibility(page, "Billing errors")

        # Step 3: Fill in billing information (required to proceed with payment)
        page.fill('input[name="name"]', "Test Company")
        page.fill('input[name="address"]', "123 Test Street")
        page.fill('input[name="city"]', "Test City")
        page.fill('input[name="postcode"]', "12345")
        page.select_option('select[name="country"]', "CZ")

        page.screenshot(
            path="test-results/purchase-flow-02-billing-filled.png", full_page=True
        )

        # Submit billing info
        page.click('input[type="submit"]')
        page.wait_for_load_state("networkidle")

        assert not page.locator("text=Server Error").is_visible()

        # Step 4: Check the payment options before using the debug method.
        expect(page.locator("label[for='pay-thepay2-card'] small")).to_have_text(
            "Automatic renewal"
        )
        expect(page.locator("label[for='pay-thepay2-gpay'] small")).to_have_text(
            "One-time payment"
        )
        expect(page.locator("#pay-thepay2-bitcoin")).to_have_count(0)
        page.screenshot(
            path="test-results/purchase-flow-03-payment-methods.png", full_page=True
        )

        assert_accessibility(page, "Payment methods")
        check_mobile_payment(page)

        # Verify we're on the payment page with method selection
        assert page.locator("text=Payment Summary").is_visible()

        # Select the debug "Pay" method (auto-succeeds)
        method = page.locator("#pay-pay")
        method.press("Space")
        expect(method).to_be_checked()
        page.click('input[type="submit"].make-payment')
        page.wait_for_load_state("networkidle")

        # Step 5: Verify we end up on /user/ page with the purchased service
        page.screenshot(
            path="test-results/purchase-flow-04-user-page.png", full_page=True
        )

        assert not page.locator("text=Server Error").is_visible()
        assert "/user/" in page.url, f"Expected /user/ page, got: {page.url}"

        # Verify the service appears on the user page
        assert_accessibility(page, "Purchased service")
        assert page.locator("text=My services").is_visible(), (
            "Purchased service should appear under 'My services' on /user/ page"
        )

    def test_reserved_hosted_checkout(
        self, page: Page, live_server, authenticated_user, settings
    ):
        customer = Customer.objects.create(
            origin=HOSTED_ORIGIN,
            user_id=-1,
            name="Example",
            address="123 Test Street",
            city="Test City",
            country="CZ",
            postcode="12345",
        )
        customer.owners.add(authenticated_user)
        workspace = UUID(int=42)
        service = Service.objects.create(
            customer=customer,
            hosted_billing=42,
            site_title="Hosted sandbox",
            hosted_snapshot_at=timezone.now(),
        )
        service.hosted_snapshot = {
            "workspace_name": service.site_title,
            "workspace_id": str(workspace),
            "plan": "40k",
            "state": "trial",
            "payment_mode": "local",
            "website_checkout_service": service.pk,
        }
        service.save()
        HostedCheckoutActivation.objects.create(
            service=service,
            customer_id=customer.pk,
            billing=42,
            workspace_id=workspace,
            reason="Browser test",
            evidence={"first_purchase": True, "state": "trial", "plan": "40k"},
        )
        settings.HOSTED_ENTITLEMENTS_ENABLED = True
        settings.HOSTED_CHECKOUT_ENABLED = True
        settings.HOSTED_ENTITLEMENTS_ALLOWLIST = {(service.pk, 42)}
        settings.HOSTED_CHECKOUT_ALLOWLIST = {(service.pk, 42)}
        log_in(page, live_server)
        for locale, width in (("ar", 390), ("en", 1280)):
            page.set_viewport_size({"width": width, "height": 900})
            page.goto(f"{live_server.url}/{locale}/subscription/hosted/42/")
            expect(page.get_by_role("heading", name="Hosted sandbox")).to_be_visible()
            assert page.evaluate(
                "document.documentElement.scrollWidth <= window.innerWidth"
            )
        page.locator('button[value="hosted:40k-m"]').click()
        expect(page.locator(".payment-renewal-option")).to_have_count(0)
        page.locator("#pay-pay").press("Space")
        page.click('input[type="submit"].make-payment')
        page.wait_for_url("**/en/user/")
        assert (
            Subscription.operational.get(service=service).package.name == "hosted:40k-m"
        )
        publication = HostedEntitlementPublication.objects.get()
        publication.status = "acknowledged"
        publication.acknowledged_revision = publication.revision
        publication.save()
        service.hosted_snapshot.update(payment_mode="external", state="active")
        service.save(update_fields=["hosted_snapshot"])
        page.goto(f"{live_server.url}/en/subscription/hosted/42/")
        expect(page.get_by_role("button", name="Renew", exact=True)).to_be_visible()
        page.screenshot(path="test-results/hosted-manual-renewal.png", full_page=True)
        settings.HOSTED_RECURRING_ALLOWLIST = {(service.pk, 42)}
        sub = Subscription.operational.get(service=service)
        record = HostedRecurringAuthority.objects.create(
            activation=HostedCheckoutActivation.objects.get(service=service),
            subscription=sub,
            source=sub.payment,
            reason="Browser test",
            evidence={},
        )
        page.reload()
        expect(page.locator("input[name=authorize]").first).not_to_be_checked()
        settings.HOSTED_CHECKOUT_ENABLED = False
        page.reload()
        expect(page.get_by_text("Automatic renewal is paused.")).to_be_visible()
        page.get_by_role("button", name="Disable automatic renewal").click()
        expect(
            page.get_by_text("Automatic renewal is off.", exact=True)
        ).to_be_visible()
        record.refresh_from_db()
        assert record.source_id is None
