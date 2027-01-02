from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal, cast
from unittest.mock import PropertyMock, patch
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree  # ruff:ignore[suspicious-xml-etree-import]
from zlib import crc32

import responses
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.contrib.auth.models import Permission, User
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.signing import dumps
from django.db import IntegrityError, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.models.deletion import RestrictedError
from django.template.loader import render_to_string
from django.test import (
    Client,
    RequestFactory,
    SimpleTestCase,
    TestCase,
    TransactionTestCase,
    skipUnlessDBFeature,
)
from django.test.utils import override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override
from PIL import Image as PILImage
from requests.exceptions import HTTPError, Timeout
from wlc import Activity, WeblateException
from wlc.models import Statistics

from weblate_web.categories import ServiceCategory
from weblate_web.crm.models import Interaction
from weblate_web.invoices.models import Discount, Invoice, InvoiceKind
from weblate_web.legal.models import Agreement
from weblate_web.payments.backends import (
    DebugPay,
    PaymentError,
    PaymentMethodUnavailable,
    ThePay2Card,
)
from weblate_web.payments.invitations import create_invitation, get_invitation_token
from weblate_web.payments.models import (
    Customer,
    CustomerFollowUp,
    CustomerOwnerInvitation,
    Payment,
)

from .exchange_rates import BTC_RATE_URL, ExchangeRates, UncachedExchangeRates
from .hetzner import generate_random_password
from .hosted_users import (
    EMAIL_ALLOCATION_LOCK_KEY,
    get_username_max_length,
    sync_hosted_identity,
)
from .management.commands.backups_sync import Command as BackupsSyncCommand
from .management.commands.recurring_payments import Command as RecurringPaymentsCommand
from .management.commands.sync_hosted_users import USER_SYNC_RESPONSE_SALT
from .middleware import CSRFSecurityMiddleware, SecurityMiddleware
from .models import (
    REWARD_LEVELS,
    DiscoveryActivation,
    ExternalSyncState,
    HostedIdentity,
    Package,
    Post,
    Report,
    Service,
    ServiceKind,
    Subscription,
    UnprocessablePaymentError,
    add_subscription_past_payments,
    get_donation_package,
    get_donation_reward_package_name,
    normalize_site_url_for_lock,
    process_payment,
    sync_packages,
    validate_bitmap,
)
from .packages import (
    DEDICATED_LIMIT,
    HOSTED_NONPROFIT_PLANS,
    PACKAGE_NAMES,
    PACKAGES,
    hosted_plan_requires_nonprofit_discount,
    hosted_plan_to_package,
    package_to_hosted_plan,
)
from .payments.models import PaymentConf
from .payments.validators import VAT_VALIDITY_DAYS
from .remote import (
    ACTIVITY_CACHE_KEY,
    PYPI_URL,
    WEBLATE_CONTRIBUTORS_URL,
    fetch_vat_info,
    get_activity,
    get_changes,
    get_contributors,
    get_hosted_activity,
    get_release,
)
from .templatetags.downloads import downloadlink, filesizeformat
from .templatetags.prices import price_format
from .templatetags.site_url import safe_site_url
from .templatetags.timestamps import recently
from .utils import FOSDEM_ORIGIN, FOST_ORIGIN, HOSTED_ORIGIN, PAYMENTS_ORIGIN
from .views import CustomerView, PostView, server_error

if TYPE_CHECKING:
    from collections.abc import Iterator
    from uuid import UUID

    from django.core.mail.message import EmailMultiAlternatives
    from django.http import FileResponse

TEST_DATA = Path(__file__).parent / "test-data"
TEST_ROBOTS = Path(__file__).parent / "static" / "robots.txt"
TEST_SIGNATURE = Path(__file__).parent / "static" / "weblate-black.svg"
TEST_CONTRIBUTORS = TEST_DATA / "contributors.json"
TEST_ACTIVITY = TEST_DATA / "activity.json"
TEST_VIES_WSDL = TEST_DATA / "checkVatService.wsdl"
JSON_LD_RE = re.compile(
    rb'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.DOTALL
)
JSON_LD_NONCE_RE = re.compile(
    rb'<script[^>]*type="application/ld\+json"[^>]* nonce="([^"]+)"[^>]*>',
    re.DOTALL,
)
CSP_BASE64_VALUE_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
SENTRY_SCRIPT_NONCE_RE = re.compile(
    rb'<script nonce="([^"]+)">\s*Sentry\.init', re.DOTALL
)


@dataclass
class UpcomingInvoiceCases:
    proforma: Invoice
    proforma_urls: list[str]
    invoice: Invoice
    invoice_urls: list[str]
    old_invoice: Invoice
    old_proforma: Invoice
    rejected_proforma: Invoice
    rejected_proforma_urls: list[str]
    rejected_invoice: Invoice
    rejected_invoice_urls: list[str]
    recovered_proforma: Invoice
    recovered_proforma_urls: list[str]
    recovered_invoice: Invoice
    recovered_invoice_urls: list[str]
    paid_invoice: Invoice
    paid_invoice_urls: list[str]


def get_json_ld(response) -> list[dict[str, Any]]:
    return [
        cast("dict[str, Any]", json.loads(match))
        for match in JSON_LD_RE.findall(response.content)
    ]


def get_json_ld_by_type(response, schema_type: str) -> dict[str, Any]:
    for schema in get_json_ld(response):
        if schema.get("@type") == schema_type:
            return schema
    raise AssertionError(f"Missing JSON-LD schema of type {schema_type}")


RATES_JSON = {
    "rates": [
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Australia",
            "currency": "dollar",
            "amount": 1,
            "currencyCode": "AUD",
            "rate": 15.858,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Brazil",
            "currency": "real",
            "amount": 1,
            "currencyCode": "BRL",
            "rate": 5.686,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Bulgaria",
            "currency": "lev",
            "amount": 1,
            "currencyCode": "BGN",
            "rate": 13.162,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Canada",
            "currency": "dollar",
            "amount": 1,
            "currencyCode": "CAD",
            "rate": 17.081,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "China",
            "currency": "renminbi",
            "amount": 1,
            "currencyCode": "CNY",
            "rate": 3.334,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Croatia",
            "currency": "kuna",
            "amount": 1,
            "currencyCode": "HRK",
            "rate": 3.466,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Denmark",
            "currency": "krone",
            "amount": 1,
            "currencyCode": "DKK",
            "rate": 3.448,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "EMU",
            "currency": "euro",
            "amount": 1,
            "currencyCode": "EUR",
            "rate": 22.222,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Hongkong",
            "currency": "dollar",
            "amount": 1,
            "currencyCode": "HKD",
            "rate": 2.936,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Hungary",
            "currency": "forint",
            "amount": 100,
            "currencyCode": "HUF",
            "rate": 7.883,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Iceland",
            "currency": "krona",
            "amount": 100,
            "currencyCode": "ISK",
            "rate": 18.768,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "IMF",
            "currency": "SDR",
            "amount": 1,
            "currencyCode": "XDR",
            "rate": 31.851,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "India",
            "currency": "rupee",
            "amount": 100,
            "currencyCode": "INR",
            "rate": 32.828,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Indonesia",
            "currency": "rupiah",
            "amount": 1000,
            "currencyCode": "IDR",
            "rate": 1.595,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Israel",
            "currency": "new shekel",
            "amount": 1,
            "currencyCode": "ILS",
            "rate": 6.448,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Japan",
            "currency": "yen",
            "amount": 100,
            "currencyCode": "JPY",
            "rate": 21.045,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Malaysia",
            "currency": "ringgit",
            "amount": 1,
            "currencyCode": "MYR",
            "rate": 5.518,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Mexico",
            "currency": "peso",
            "amount": 1,
            "currencyCode": "MXN",
            "rate": 1.201,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "New Zealand",
            "currency": "dollar",
            "amount": 1,
            "currencyCode": "NZD",
            "rate": 15.051,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Norway",
            "currency": "krone",
            "amount": 1,
            "currencyCode": "NOK",
            "rate": 2.629,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Philippines",
            "currency": "peso",
            "amount": 100,
            "currencyCode": "PHP",
            "rate": 43.71,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Poland",
            "currency": "zloty",
            "amount": 1,
            "currencyCode": "PLN",
            "rate": 5.984,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Romania",
            "currency": "leu",
            "amount": 1,
            "currencyCode": "RON",
            "rate": 5.407,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Russia",
            "currency": "rouble",
            "amount": 100,
            "currencyCode": "RUB",
            "rate": 35.668,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Singapore",
            "currency": "dollar",
            "amount": 1,
            "currencyCode": "SGD",
            "rate": 16.758,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "South Korea",
            "currency": "won",
            "amount": 100,
            "currencyCode": "KRW",
            "rate": 1.929,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Sweden",
            "currency": "krona",
            "amount": 1,
            "currencyCode": "SEK",
            "rate": 2.392,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Switzerland",
            "currency": "franc",
            "amount": 1,
            "currencyCode": "CHF",
            "rate": 22.819,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Thailand",
            "currency": "baht",
            "amount": 100,
            "currencyCode": "THB",
            "rate": 72.534,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "Turkey",
            "currency": "lira",
            "amount": 1,
            "currencyCode": "TRY",
            "rate": 3.806,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "United Kingdom",
            "currency": "pound",
            "amount": 1,
            "currencyCode": "GBP",
            "rate": 29.395,
        },
        {
            "validFor": "2019-05-17",
            "order": 94,
            "country": "USA",
            "currency": "dollar",
            "amount": 1,
            "currencyCode": "USD",
            "rate": 23.048,
        },
    ]
}

TEST_CUSTOMER = {
    "name": "Michal Čihař",
    "address": "Zdiměřická 1439",
    "city": "Praha 4",
    "postcode": "149 00",
    "country": "CZ",
    "vat": "CZ8003280318",
}

THEPAY2_MOCK_SETTINGS: dict[str, str | bool] = {
    "PAYMENT_DEBUG": True,
    "THEPAY_MERCHANT_ID": "00000000-0000-0000-0000-000000000000",
    "THEPAY_PASSWORD": "test-password",
    "THEPAY_PROJECT_ID": "42",
    "THEPAY_SERVER": "demo.api.thepay.cz",
}
SIGNATURE_MOCK_SETTINGS: dict[str, str] = {
    "AGREEMENTS_SIGNATURE_PATH": TEST_SIGNATURE.as_posix(),
}


def thepay_mock_create_payment() -> None:
    responses.post(
        "https://demo.api.thepay.cz/v1/projects/42/payments",
        json={
            "pay_url": "https://gate.thepay.cz/12345/pay",
            "detail_url": "https://gate.thepay.cz/12345/state",
        },
    )


def thepay_mock_repeated_payment() -> None:
    def payment_detail(request):
        payment_id = urlsplit(request.url).path.rsplit("/", 1)[-1]
        payment = Payment.objects.get(pk=payment_id)
        invoice = payment.draft_invoice
        amount = invoice.total_amount if invoice else payment.vat_amount
        currency = (
            invoice.get_currency_display()
            if invoice
            else payment.get_currency_display()
        )
        return (
            200,
            {"Content-Type": "application/json"},
            json.dumps(
                {
                    "state": "paid",
                    "currency": currency,
                    "amount": int(amount * 100),
                    "paid_amount": int(amount * 100),
                }
            ),
        )

    responses.post(
        re.compile(
            r"https://demo.api.thepay.cz/v2/projects/42/payments/[a-f0-9-]{36}/savedauthorization"
        ),
        json={
            "state": "paid",
            "message": "Ok",
            "parent": {"recurring_payments_available": True},
        },
    )
    responses.add_callback(
        responses.GET,
        re.compile(r"https://demo.api.thepay.cz/v1/projects/42/payments/[a-f0-9-]{36}"),
        callback=payment_detail,
    )


def cnb_mock_rates() -> None:
    rates = {
        str(item["currencyCode"]): Decimal(str(item["rate"]))
        for item in RATES_JSON["rates"]
    }
    # Payments can carry a UTC tax date while invoice dates use local time.
    days = {timezone.now().date(), timezone.localdate()}
    for day in days:
        ExchangeRates.datacache[day.isoformat()] = rates.copy()
        responses.get(
            f"https://api.cnb.cz/cnbapi/exrates/daily?date={day.isoformat()}",
            json=RATES_JSON,
        )
    ExchangeRates.datacache["2016-07-29"] = rates.copy()
    # Matches Fio payments mock
    responses.get(
        "https://api.cnb.cz/cnbapi/exrates/daily?date=2016-07-29",
        json=RATES_JSON,
    )


def thepay_mock_payment(payment: str | UUID) -> None:
    payment_object = Payment.objects.get(pk=payment)
    invoice = payment_object.draft_invoice
    amount = invoice.total_amount if invoice else payment_object.vat_amount
    currency = (
        invoice.get_currency_display()
        if invoice
        else payment_object.get_currency_display()
    )
    responses.get(
        f"https://demo.api.thepay.cz/v1/projects/42/payments/{payment}?merchant_id=00000000-0000-0000-0000-000000000000",
        json={
            "uid": "efd7d8e6-2fa3-3c46-b475-51762331bf56",
            "project_id": 1,
            "order_id": "CZ12131415",
            "state": "paid",
            "currency": currency,
            "amount": int(amount * 100),
            "paid_amount": int(amount * 100),
            "created_at": "2019-01-01T12:00:00+00:00",
            "finished_at": "2019-01-01T12:00:00+00:00",
            "valid_to": "2019-01-01T12:00:00+00:00",
            "fee": 121,
            "description": "Some description of the payment purpose.",
            "description_for_merchant": "Some description for merchant.",
            "payment_method": "card",
            "pay_url": "https://gate.thepay.cz/12345/pay",
            "detail_url": "https://gate.thepay.cz/12345/state",
            "customer": {
                "name": "Joe Doe",
                "ip": "192.168.0.1",
                "email": "joe.doe@gmail.com",
            },
            "offset_account": {
                "iban": "CZ6508000000192000145399",
                "owner_name": "Joe Doe",
            },
            "offset_account_status": "not_available",
            "offset_account_determined_at": "2019-01-01T12:00:00+00:00",
            "card": {
                "number": "515735******2654",
                "expiration_date": "2022-05",
                "brand": "MASTERCARD",
                "type": "debit",
            },
            "events": [
                {
                    "occured_at": "2021-04-20T11:05:49.000000Z",
                    "type": "state_change",
                    "data": "expired",
                }
            ],
            "parent": {"recurring_payments_available": True},
        },
    )
    cnb_mock_rates()


def mock_vies(valid: bool = True) -> None:
    responses.add(
        responses.GET,
        "https://ec.europa.eu/taxation_customs/vies/checkVatService.wsdl",
        body=TEST_VIES_WSDL.read_text(),
    )
    if valid:
        payload = """
<env:Envelope xmlns:env="http://schemas.xmlsoap.org/soap/envelope/">
    <env:Header/>
    <env:Body>
        <ns2:checkVatResponse xmlns:ns2="urn:ec.europa.eu:taxud:vies:services:checkVat:types">
            <ns2:countryCode>CZ</ns2:countryCode>
            <ns2:vatNumber>8003280318</ns2:vatNumber>
            <ns2:requestDate>2024-07-09+02:00</ns2:requestDate>
            <ns2:valid>true</ns2:valid>
            <ns2:name>Ing. Michal Čihař</ns2:name>
            <ns2:address>Nábřežní 694
CVIKOV II
471 54  CVIKOV</ns2:address>
        </ns2:checkVatResponse>
    </env:Body>
</env:Envelope>
"""
    else:
        payload = """
<env:Envelope xmlns:env="http://schemas.xmlsoap.org/soap/envelope/">
    <env:Header/>
    <env:Body>
        <ns2:checkVatResponse xmlns:ns2="urn:ec.europa.eu:taxud:vies:services:checkVat:types">
            <ns2:countryCode>CZ</ns2:countryCode>
            <ns2:vatNumber>8003280317</ns2:vatNumber>
            <ns2:requestDate>2024-07-09+02:00</ns2:requestDate>
            <ns2:valid>false</ns2:valid>
            <ns2:name>---</ns2:name>
            <ns2:address>---</ns2:address>
        </ns2:checkVatResponse>
    </env:Body>
</env:Envelope>
"""

    responses.add(
        responses.POST,
        "https://ec.europa.eu/taxation_customs/vies/services/checkVatService",
        body=payload,
    )


def fake_remote() -> None:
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
    cache.set("wlweb-contributors", [])
    projects = [
        {
            "failing_percent": 0.4,
            "translated_percent": 20.3,
            "total_words": 12385202,
            "failing": 3708,
            "translated_words": 1773069,
            "url_translate": "https://hosted.weblate.org/projects/godot-engine/",
            "fuzzy_percent": 3.9,
            "recent_changes": 2401,
            "translated": 160302,
            "fuzzy": 31342,
            "total": 787070,
            "last_change": timezone.now(),
            "name": "Godot Engine",
            "url": "https://hosted.weblate.org/engage/godot-engine/",
        },
        {
            "failing_percent": 1.4,
            "translated_percent": 46.0,
            "total_words": 7482588,
            "failing": 14319,
            "translated_words": 2917305,
            "url_translate": "https://hosted.weblate.org/projects/phpmyadmin/",
            "fuzzy_percent": 12.3,
            "recent_changes": 3652,
            "translated": 465082,
            "fuzzy": 124794,
            "total": 1009956,
            "last_change": timezone.now() - timedelta(seconds=3600),
            "name": "phpMyAdmin",
            "url": "https://hosted.weblate.org/engage/phpmyadmin/",
        },
        {
            "failing_percent": 0.4,
            "translated_percent": 48.8,
            "total_words": 1386375,
            "failing": 1121,
            "translated_words": 586192,
            "url_translate": "https://hosted.weblate.org/projects/weblate/",
            "fuzzy_percent": 9.5,
            "recent_changes": 2864,
            "translated": 125298,
            "fuzzy": 24461,
            "total": 256275,
            "last_change": timezone.now() - timedelta(seconds=14400),
            "name": "Weblate",
            "url": "https://hosted.weblate.org/engage/weblate/",
        },
        {
            "failing_percent": 0.8,
            "translated_percent": 20.1,
            "total_words": 7707495,
            "failing": 4459,
            "translated_words": 1066440,
            "url_translate": "https://hosted.weblate.org/projects/f-droid/",
            "fuzzy_percent": 0.7,
            "recent_changes": 7080,
            "translated": 104941,
            "fuzzy": 4011,
            "total": 520867,
            "last_change": timezone.now() - timedelta(days=1),
            "name": "F-Droid",
            "url": "https://hosted.weblate.org/engage/f-droid/",
        },
        {
            "failing_percent": 1.0,
            "translated_percent": 72.9,
            "total_words": 324480,
            "failing": 883,
            "translated_words": 231003,
            "url_translate": "https://hosted.weblate.org/projects/freeplane/",
            "fuzzy_percent": 2.1,
            "recent_changes": 535,
            "translated": 61980,
            "fuzzy": 1787,
            "total": 84920,
            "last_change": timezone.now() - timedelta(days=4),
            "name": "Freeplane",
            "url": "https://hosted.weblate.org/engage/freeplane/",
        },
        {
            "failing_percent": 4.4,
            "translated_percent": 57.8,
            "total_words": 2016830,
            "failing": 25211,
            "translated_words": 1036249,
            "url_translate": "https://hosted.weblate.org/projects/osmand/",
            "fuzzy_percent": 3.0,
            "recent_changes": 3633,
            "translated": 325725,
            "fuzzy": 16981,
            "total": 562798,
            "last_change": timezone.now() - timedelta(days=30),
            "name": "OsmAnd",
            "url": "https://hosted.weblate.org/engage/osmand/",
        },
    ]
    cache.set(ACTIVITY_CACHE_KEY, {"daily_activity": [0] * 25, "projects": projects})


class UserTestCase(TestCase):
    credentials = {
        "username": "testuser",
        "password": "testpassword",
        "email": "noreply@weblate.org",
    }
    _user = None

    def login(self):
        user = self.create_user()
        self.client.login(**self.credentials)
        return user

    def create_user(self):
        if self._user is None:
            self._user = User.objects.create_user(**self.credentials)
        return self._user


class PostTestCase(TestCase):
    @staticmethod
    def create_post(title="testpost", body="testbody", timestamp=None):
        if timestamp is None:
            timestamp = timezone.now() - timedelta(days=1)
        return Post.objects.create(
            title=title, slug=title, body=body, timestamp=timestamp
        )


class ViewTestCase(PostTestCase):
    """Views testing."""

    def setUp(self) -> None:
        super().setUp()
        fake_remote()
        sync_packages()

    def test_index_redirect(self) -> None:
        response = self.client.get("/")
        links = response["Link"]

        self.assertRedirects(response, "/en/", 302)
        self.assertIn('</en/support/>; rel="help"', links)
        self.assertIn('</en/privacy/>; rel="privacy-policy"', links)
        self.assertIn('</en/terms/>; rel="terms-of-service"', links)
        self.assertIn('</site.webmanifest>; rel="manifest"', links)

    def test_index_en(self) -> None:
        response = self.client.get("/en/")
        self.assertContains(response, "yearly")

    def test_hosting_calculator_catalog(self) -> None:
        response = self.client.get("/en/hosting/")
        self.assertContains(response, 'id="calculator-packages"')
        catalog = response.context["calculator_packages"]
        self.assertEqual(catalog["dedicated_minimum"], DEDICATED_LIMIT)
        self.assertEqual([plan["limit"] for plan in catalog["plans"]], sorted(PACKAGES))
        for plan in catalog["plans"]:
            limit = plan["limit"]
            self.assertEqual(plan["name"], PACKAGE_NAMES[limit])
            self.assertEqual(plan["yearly_price"], price_format(PACKAGES[limit]))
            self.assertEqual(plan["monthly_price"], price_format(PACKAGES[limit] // 10))
            self.assertEqual(
                plan["dedicated_plan"],
                f"dedicated:{PACKAGE_NAMES[limit].lower()}",
            )

    def test_index_missing_timestamp(self) -> None:
        snapshot = cache.get(ACTIVITY_CACHE_KEY)
        changes = snapshot["projects"]
        del changes[0]["last_change"]
        cache.set(ACTIVITY_CACHE_KEY, snapshot)

        response = self.client.get("/en/")

        for text in (
            "2,401 translations",
            "3,652 translations recently",
            "2,864 translations today",
            "7,080 translations yesterday",
            "535 translations this week",
            "3,633 translations this month",
        ):
            self.assertContains(response, text)

    def test_index_link_headers(self) -> None:
        response = self.client.get("/en/")
        links = response["Link"]

        self.assertIn('</en/support/>; rel="help"', links)
        self.assertIn('</en/privacy/>; rel="privacy-policy"', links)
        self.assertIn('</en/terms/>; rel="terms-of-service"', links)
        self.assertIn('</site.webmanifest>; rel="manifest"', links)

    def test_index_cs(self) -> None:
        response = self.client.get("/cs/")
        self.assertContains(response, "ročně")

    def test_index_link_headers_localized(self) -> None:
        response = self.client.get("/cs/")
        links = response["Link"]

        self.assertIn('</cs/support/>; rel="help"', links)
        self.assertIn('</cs/privacy/>; rel="privacy-policy"', links)
        self.assertIn('</cs/terms/>; rel="terms-of-service"', links)

    def test_index_he(self) -> None:
        response = self.client.get("/he/")
        self.assertContains(response, "שנתי")

    def test_index_ar(self) -> None:
        response = self.client.get("/ar/")
        self.assertContains(response, 'lang="ar"')
        self.assertContains(response, 'dir="rtl"')
        self.assertContains(
            response,
            '<h2 class="section-title hp-style">المستخدمون والداعمون</h2>',
            html=True,
        )

    def test_index_be(self) -> None:
        response = self.client.get("/be/")
        self.assertContains(response, "штогод")

    def test_index_be_latin(self) -> None:
        response = self.client.get("/be-latn/")
        self.assertContains(response, "Nieabmiežavany")

    def test_terms(self) -> None:
        response = self.client.get("/en/terms/")
        self.assertContains(response, "21668027")

    def test_privacy(self) -> None:
        response = self.client.get("/en/privacy/")
        self.assertContains(response, "21668027")

    def test_security_txt(self) -> None:
        response = self.client.get("/security.txt", follow=True)
        self.assertRedirects(response, "/.well-known/security.txt", status_code=301)
        self.assertContains(response, "https://hackerone.com/weblate")

    def test_accesslint_verify(self) -> None:
        response = self.client.get("/.well-known/accesslint-verify")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/plain")
        self.assertEqual(response.content.strip(), b"D2ifmEaL8T8EpoTJnees2AzK")

    def test_robots_txt_content_signals(self) -> None:
        response = self.client.get("/robots.txt")

        self.assertRedirects(
            response,
            "/static/robots.txt",
            status_code=301,
            fetch_redirect_response=False,
        )
        self.assertIn(
            "Content-Signal: ai-train=no, search=yes, ai-input=no",
            TEST_ROBOTS.read_text(),
        )

    def test_llms_txt(self) -> None:
        response = self.client.get("/llms.txt")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
        self.assertContains(response, "# Weblate")
        self.assertContains(response, "> Weblate")
        self.assertContains(response, "## Product")
        self.assertContains(response, "https://docs.weblate.org/")
        self.assertContains(response, "https://github.com/WeblateOrg/weblate")

    def test_localized_docs(self) -> None:
        response = self.client.get("/uk/contribute/")
        self.assertContains(response, "https://docs.weblate.org/uk/latest/contributing")

    @responses.activate
    def test_about(self) -> None:
        responses.add(
            responses.GET, WEBLATE_CONTRIBUTORS_URL, body=TEST_CONTRIBUTORS.read_text()
        )
        get_contributors(force=True)
        response = self.client.get("/en/about/")
        self.assertContains(response, "comradekingu")
        # Test error handling, cached content should stay there
        responses.replace(responses.GET, WEBLATE_CONTRIBUTORS_URL, status=500)
        get_contributors(force=True)
        response = self.client.get("/en/about/")
        self.assertContains(response, "comradekingu")

    def test_site_json_ld(self) -> None:
        response = self.client.get("/en/about/")

        schemas = get_json_ld(response)

        self.assertEqual(len(schemas), 1)
        self.assertEqual(schemas[0]["@context"], "https://schema.org")
        graph = schemas[0]["@graph"]
        types = {item["@type"] for item in graph}
        self.assertEqual(types, {"Organization", "WebSite"})
        organization = next(item for item in graph if item["@type"] == "Organization")
        website = next(item for item in graph if item["@type"] == "WebSite")
        self.assertEqual(organization["@id"], "https://weblate.org/#organization")
        self.assertEqual(organization["alternateName"], "Weblate")
        self.assertEqual(organization["url"], "https://weblate.org/")
        self.assertEqual(
            organization["logo"], "https://weblate.org/static/weblate-512.png"
        )
        self.assertEqual(website["@id"], "https://weblate.org/#website")
        self.assertEqual(website["publisher"], {"@id": organization["@id"]})

    @override_settings(DEBUG=False, COMPRESS_ENABLED=False)
    def test_site_json_ld_csp_nonce(self) -> None:
        response = self.client.get("/en/about/")
        nonces = JSON_LD_NONCE_RE.findall(response.content)

        self.assertEqual(len(nonces), 1)
        nonce = nonces[0].decode()
        self.assertRegex(nonce, CSP_BASE64_VALUE_RE)
        self.assertIn(f"'nonce-{nonce}'", response["Content-Security-Policy"])

    @override_settings(DEBUG=False, COMPRESS_ENABLED=False)
    @patch("sentry_sdk.last_event_id", return_value="test-event-id")
    def test_server_error_sentry_script_csp_nonce(self, last_event_id) -> None:
        request = RequestFactory().get("/en/test-error/")
        response = SecurityMiddleware(server_error)(request)
        nonces = SENTRY_SCRIPT_NONCE_RE.findall(response.content)

        self.assertEqual(response.status_code, 500)
        self.assertEqual(len(nonces), 1)
        nonce = nonces[0].decode()
        self.assertRegex(nonce, CSP_BASE64_VALUE_RE)
        self.assertIn(f"'nonce-{nonce}'", response["Content-Security-Policy"])
        self.assertNotIn("'unsafe-inline'", response["Content-Security-Policy"])
        self.assertContains(response, "test-event-id", status_code=500)
        last_event_id.assert_called_once_with()

    @responses.activate
    def test_activity(self) -> None:
        responses.add(
            responses.GET,
            "https://hosted.weblate.org/api/activity/",
            json={
                "daily_activity": json.loads(TEST_ACTIVITY.read_text()),
                "projects": [],
            },
        )
        get_activity(force=True)
        response = self.client.get("/img/activity.svg")
        self.assertContains(response, "<svg")
        # Test error handling, cached content should stay there
        responses.replace(
            responses.GET, "https://hosted.weblate.org/api/activity/", status=500
        )
        get_activity(force=True)
        response = self.client.get("/img/activity.svg")
        self.assertContains(response, "<svg")

    def test_download_en(self) -> None:
        response = self.client.get("/en/download/")
        self.assertContains(response, "Download Weblate")

    def test_sitemap_lang(self) -> None:
        response = self.client.get("/sitemap-es.xml")
        self.assertContains(response, "http://testserver/es/features/")

    def test_sitemap_news(self) -> None:
        self.create_post()
        response = self.client.get("/sitemap-news.xml")
        self.assertContains(response, "testpost")

    def test_sitemaps(self) -> None:
        # Get root sitemap
        response = self.client.get("/sitemap.xml")
        self.assertContains(response, "<sitemapindex")

        # Parse it
        tree = ElementTree.fromstring(response.content)  # ruff:ignore[suspicious-xml-element-tree-usage]
        sitemaps = tree.findall("{http://www.sitemaps.org/schemas/sitemap/0.9}sitemap")
        for sitemap in sitemaps:
            location = sitemap.find("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")
            self.assertIsNotNone(location)
            response = self.client.get(
                cast("str", cast("ElementTree.Element", location).text)
            )
            self.assertContains(response, "<urlset")
            # Try if it's a valid XML
            ElementTree.fromstring(response.content)  # ruff:ignore[suspicious-xml-element-tree-usage]


class UtilTestCase(TestCase):
    """Helper code testing."""

    def test_recently_missing_timestamp(self) -> None:
        for value in (None, ""):
            with self.subTest(value=value):
                self.assertEqual(recently(value), "")

    def test_format(self) -> None:
        self.assertEqual(filesizeformat(0), "0 bytes")
        self.assertEqual(filesizeformat(1000), "1000 bytes")
        self.assertEqual(filesizeformat(1000000), "976.6 KiB")
        self.assertEqual(filesizeformat(1000000000), "953.7 MiB")
        self.assertEqual(filesizeformat(10000000000000), "9313.2 GiB")

    def test_downloadlink(self) -> None:
        self.assertEqual(
            downloadlink(
                {
                    "comment_text": "",
                    "digests": {
                        "blake2b_256": "67b8258109f5829a8a616552cee382ed827c606bf397f992b068e744c533d86a",
                        "md5": "e4acec80cbda61a4dffbc591062c1e0e",
                        "sha256": "59224c80144b7784b6efb6dae6bc17745cbbb7938c417c436237d695d75a7db2",
                    },
                    "downloads": -1,
                    "filename": "Weblate-5.3.1-py3-none-any.whl",
                    "has_sig": False,
                    "md5_digest": "e4acec80cbda61a4dffbc591062c1e0e",
                    "packagetype": "bdist_wheel",
                    "python_version": "py3",
                    "requires_python": ">=3.9",
                    "size": 68485094,
                    "upload_time": "2023-12-19T14:02:25",
                    "upload_time_iso_8601": "2023-12-19T14:02:25.035680Z",
                    "url": "https://files.pythonhosted.org/packages/67/b8/258109f5829a8a616552cee382ed827c606bf397f992b068e744c533d86a/Weblate-5.3.1-py3-none-any.whl",
                    "yanked": False,
                    "yanked_reason": None,
                }
            ),
            {
                "name": "Weblate-5.3.1-py3-none-any.whl",
                "size": "65.3 MiB",
                "text": "Python Wheel package",
                "url": "https://files.pythonhosted.org/packages/67/b8/258109f5829a8a616552cee382ed827c606bf397f992b068e744c533d86a/Weblate-5.3.1-py3-none-any.whl",
            },
        )
        self.assertEqual(
            downloadlink(
                {
                    "comment_text": "",
                    "digests": {
                        "blake2b_256": "149cb3501dc08c06d1c3f9f9b71746268731b7b25e9b13122679d8a219b74857",
                        "md5": "b0cb1a21719712693ea85e4c14ba8559",
                        "sha256": "0b3a3862b3703efee302b62d28914e5b610405eec9db1c232729b31f41a694e5",
                    },
                    "downloads": -1,
                    "filename": "Weblate-5.3.1.tar.gz",
                    "has_sig": False,
                    "md5_digest": "b0cb1a21719712693ea85e4c14ba8559",
                    "packagetype": "sdist",
                    "python_version": "source",
                    "requires_python": ">=3.9",
                    "size": 69811080,
                    "upload_time": "2023-12-19T14:02:53",
                    "upload_time_iso_8601": "2023-12-19T14:02:53.564201Z",
                    "url": "https://files.pythonhosted.org/packages/14/9c/b3501dc08c06d1c3f9f9b71746268731b7b25e9b13122679d8a219b74857/Weblate-5.3.1.tar.gz",
                    "yanked": False,
                    "yanked_reason": None,
                }
            ),
            {
                "name": "Weblate-5.3.1.tar.gz",
                "size": "66.6 MiB",
                "text": "Sources tarball, gzip compressed",
                "url": "https://files.pythonhosted.org/packages/14/9c/b3501dc08c06d1c3f9f9b71746268731b7b25e9b13122679d8a219b74857/Weblate-5.3.1.tar.gz",
            },
        )


class BitmapValidationTest(SimpleTestCase):
    """Bitmap validation testing."""

    @staticmethod
    def get_image_content(
        image_format: str, size: tuple[int, int] = (570, 260)
    ) -> bytes:
        content = BytesIO()
        PILImage.new("RGB", size).save(content, image_format)
        return content.getvalue()

    @classmethod
    def get_uploaded_image(
        cls, image_format: str, size: tuple[int, int] = (570, 260)
    ) -> SimpleUploadedFile:
        return SimpleUploadedFile(
            f"image.{image_format.lower()}", cls.get_image_content(image_format, size)
        )

    @staticmethod
    def corrupt_png_chunk_crc(content: bytes, chunk_type: bytes) -> bytes:
        data = bytearray(content)
        position = 8
        while position < len(data):
            chunk_length = int.from_bytes(data[position : position + 4], "big")
            crc_position = position + 8 + chunk_length
            if data[position + 4 : position + 8] == chunk_type:
                data[crc_position] ^= 1
                return bytes(data)
            position = crc_position + 4
        raise ValueError(f"Missing PNG chunk: {chunk_type!r}")

    @staticmethod
    def resize_png_header(content: bytes, size: tuple[int, int]) -> bytes:
        data = bytearray(content)
        data[16:20] = size[0].to_bytes(4, "big")
        data[20:24] = size[1].to_bytes(4, "big")
        data[29:33] = crc32(data[12:29]).to_bytes(4, "big")
        return bytes(data)

    def test_valid_png(self) -> None:
        upload = self.get_uploaded_image("PNG")

        validate_bitmap(upload)

        upload_file = upload.file
        if upload_file is None:
            self.fail("Uploaded file was closed")
        self.assertEqual(cast("Any", upload_file).content_type, "image/png")
        self.assertEqual(upload_file.tell(), 0)

    def test_invalid_image(self) -> None:
        upload = SimpleUploadedFile("image.png", b"invalid image")

        with self.assertRaises(ValidationError) as error:
            validate_bitmap(upload)

        self.assertEqual(error.exception.code, "invalid_image")
        self.assertEqual(error.exception.messages, ["Invalid image!"])

    def test_corrupt_identified_image(self) -> None:
        upload = SimpleUploadedFile(
            "image.png",
            self.corrupt_png_chunk_crc(self.get_image_content("PNG"), b"IDAT"),
        )

        with self.assertRaises(ValidationError) as error:
            validate_bitmap(upload)

        self.assertEqual(error.exception.code, "invalid_image")
        self.assertEqual(error.exception.messages, ["Invalid image!"])

    def test_decompression_bomb_image(self) -> None:
        upload = SimpleUploadedFile(
            "image.png",
            self.resize_png_header(
                self.get_image_content("PNG", (1, 1)), (20_000, 20_000)
            ),
        )

        with self.assertRaises(ValidationError) as error:
            validate_bitmap(upload)

        self.assertEqual(error.exception.code, "invalid_image")
        self.assertEqual(error.exception.messages, ["Invalid image!"])

    def test_unsupported_image_type(self) -> None:
        upload = self.get_uploaded_image("GIF")

        with self.assertRaises(ValidationError) as error:
            validate_bitmap(upload)

        self.assertEqual(
            error.exception.messages, ["Unsupported image type: image/gif"]
        )

    def test_invalid_image_dimensions(self) -> None:
        upload = self.get_uploaded_image("PNG", (570, 261))

        with self.assertRaises(ValidationError) as error:
            validate_bitmap(upload)

        self.assertEqual(
            error.exception.messages,
            ["Please upload an image with a resolution of 570 x 260 pixels."],
        )


def create_payment(
    *,
    recurring: Literal["y", ""] = "y",
    user: User,
    customer: Customer | None = None,
    **kwargs,
) -> tuple[Payment, str, str]:
    if customer is None:
        customer = Customer.objects.create(
            email="weblate@example.com",
            user_id=user.pk,
            origin=PAYMENTS_ORIGIN,
        )
    customer.owners.add(user)
    payment = Payment.objects.create(
        customer=customer,
        amount=100,
        description="Test payment",
        backend="pay",
        recurring=recurring,
        **kwargs,
    )
    return (
        payment,
        reverse("payment", kwargs={"pk": payment.pk}),
        reverse("payment-customer", kwargs={"pk": payment.pk}),
    )


class PaymentCustomerAccessTest(UserTestCase):
    edit_data = {
        "name": "Updated Customer",
        "address": "Updated address",
        "city": "Updated city",
        "postcode": "12345",
        "country": "CZ",
    }

    def create_customer(self, user: User, *, origin: str = PAYMENTS_ORIGIN) -> Customer:
        customer = Customer.objects.create(
            name="Original Customer",
            address="Original address",
            city="Original city",
            postcode="54321",
            country="CZ",
            email=user.email,
            origin=origin,
            user_id=user.pk,
        )
        customer.owners.add(user)
        return customer

    def create_payment(
        self, user: User, customer: Customer
    ) -> tuple[Payment, str, str]:
        with override("en"):
            return create_payment(user=user, customer=customer)

    def create_draft_payment(
        self, customer: Customer
    ) -> tuple[Invoice, Payment, str, str]:
        invoice = Invoice.objects.create(
            customer=customer,
            kind=InvoiceKind.DRAFT,
            category=ServiceCategory.HOSTING,
            vat_rate=customer.vat_rate,
        )
        invoice.invoiceitem_set.create(description="Test service", unit_price=100)
        payment = invoice.create_payment()
        return (
            invoice,
            payment,
            reverse("payment", kwargs={"pk": payment.pk}),
            reverse("payment-customer", kwargs={"pk": payment.pk}),
        )

    def test_anonymous_user_can_not_edit_website_payment_customer(self) -> None:
        owner = self.create_user()
        customer = self.create_customer(owner)
        payment, payment_url, customer_url = self.create_payment(owner, customer)

        response = self.client.get(payment_url)
        self.assertNotContains(response, customer_url)
        self.assertEqual(self.client.get(customer_url).status_code, 404)
        self.assertEqual(
            self.client.post(customer_url, self.edit_data).status_code, 404
        )

        customer.refresh_from_db()
        self.assertEqual(customer.name, "Original Customer")
        self.assertEqual(payment.state, Payment.NEW)

    def test_owner_can_edit_website_payment_customer(self) -> None:
        owner = self.login()
        customer = self.create_customer(owner)
        _payment, payment_url, customer_url = self.create_payment(owner, customer)

        self.assertContains(self.client.get(payment_url), customer_url)
        self.assertEqual(self.client.get(customer_url).status_code, 200)
        response = self.client.post(customer_url, self.edit_data)
        self.assertRedirects(response, payment_url)

        customer.refresh_from_db()
        self.assertEqual(customer.name, self.edit_data["name"])

    def test_customer_edit_adds_vat_to_linked_draft_and_payment(self) -> None:
        owner = self.login()
        customer = self.create_customer(owner)
        customer.country = "US"
        customer.save(update_fields=["country"])
        invoice, payment, payment_url, customer_url = self.create_draft_payment(
            customer
        )
        self.assertEqual(invoice.vat_rate, 0)
        self.assertEqual(payment.amount, 100)

        response = self.client.post(customer_url, self.edit_data, follow=True)

        self.assertRedirects(response, payment_url)
        self.assertContains(response, "€121")
        self.assertContains(response, "(including VAT)")
        invoice.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(invoice.vat_rate, 21)
        self.assertEqual(payment.amount, 121)
        self.assertTrue(payment.amount_fixed)

    def test_customer_edit_removes_vat_from_linked_draft_and_payment(self) -> None:
        owner = self.login()
        customer = self.create_customer(owner)
        invoice, payment, payment_url, customer_url = self.create_draft_payment(
            customer
        )
        self.assertEqual(invoice.vat_rate, 21)
        self.assertEqual(payment.amount, 121)
        edit_data = {**self.edit_data, "country": "US"}

        response = self.client.post(customer_url, edit_data, follow=True)

        self.assertRedirects(response, payment_url)
        self.assertContains(response, "€100")
        self.assertNotContains(response, "(including VAT)")
        invoice.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(invoice.vat_rate, 0)
        self.assertEqual(payment.amount, 100)
        self.assertTrue(payment.amount_fixed)

    def test_account_customer_edit_recalculates_all_draft_payments(self) -> None:
        owner = self.login()
        customer = self.create_customer(owner)
        customer.country = "US"
        customer.save(update_fields=["country"])
        drafts = [self.create_draft_payment(customer) for _ in range(2)]

        with override("en"):
            response = self.client.post(
                reverse("edit-customer", kwargs={"pk": customer.pk}),
                self.edit_data,
            )
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response["Location"], "/user/")

        for invoice, payment, _payment_url, _customer_url in drafts:
            invoice.refresh_from_db()
            payment.refresh_from_db()
            self.assertEqual(invoice.vat_rate, 21)
            self.assertEqual(payment.amount, 121)
            self.assertEqual(payment.requested_amount, 121)

    @override("en")
    def test_account_customer_edit_saves_invoice_email_format(self) -> None:
        customer = self.create_customer(self.login())
        url = reverse("edit-customer", kwargs={"pk": customer.pk})
        self.assertContains(self.client.get(url), "Billing preferences")
        for invoice_format in ("pdf", "both", "xml"):
            with self.subTest(invoice_format=invoice_format):
                response = self.client.post(
                    url, {**self.edit_data, "invoice_email_format": invoice_format}
                )
                self.assertEqual(response.status_code, 302)
                customer.refresh_from_db()
                self.assertEqual(customer.invoice_email_format, invoice_format)

        response = self.client.post(url, self.edit_data)
        self.assertEqual(response.status_code, 302)
        customer.refresh_from_db()
        self.assertEqual(customer.invoice_email_format, "xml")

    def test_account_customer_edit_rejects_final_invoice_payment(self) -> None:
        owner = self.login()
        customer = self.create_customer(owner)
        invoice = Invoice.objects.create(
            customer=customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            vat_rate=customer.vat_rate,
        )
        invoice.invoiceitem_set.create(description="Test service", unit_price=100)
        invoice.create_payment()

        with override("en"):
            response = self.client.post(
                reverse("edit-customer", kwargs={"pk": customer.pk}),
                {**self.edit_data, "country": "US"},
            )
        self.assertEqual(response.status_code, 404)
        customer.refresh_from_db()
        self.assertEqual(customer.name, "Original Customer")
        self.assertEqual(customer.country, "CZ")

    def test_account_customer_edit_rejects_retryable_draft_payment(self) -> None:
        owner = self.login()
        customer = self.create_customer(owner)
        _invoice, payment, _payment_url, _customer_url = self.create_draft_payment(
            customer
        )
        with override("en"):
            url = reverse("edit-customer", kwargs={"pk": customer.pk})
            for state in (Payment.PENDING, Payment.REJECTED, Payment.ACCEPTED):
                with self.subTest(state=state):
                    payment.state = state
                    payment.save(update_fields=["state"])
                    response = self.client.get(url)
                    self.assertContains(response, "Billing information is locked")
                    self.assertNotContains(response, 'name="invoice_email_format"')
                    response = self.client.post(url, {"invoice_email_format": "xml"})
                    self.assertEqual(response.status_code, 404)
        customer.refresh_from_db()
        self.assertEqual(customer.name, "Original Customer")
        self.assertEqual(customer.invoice_email_format, "both")

    def test_customer_edit_recalculates_fixed_donation_from_request(self) -> None:
        owner = self.login()
        customer = self.create_customer(owner)
        customer.country = "US"
        customer.save(update_fields=["country"])
        payment, payment_url, customer_url = self.create_payment(owner, customer)
        payment.amount = Decimal("4.00")
        payment.requested_amount = Decimal("4.00")
        payment.amount_fixed = True
        payment.extra = {"category": "donate", "reward": 1}
        payment.save(
            update_fields=["amount", "requested_amount", "amount_fixed", "extra"]
        )
        self.assertEqual(payment.amount, Decimal("4.00"))

        response = self.client.post(customer_url, self.edit_data, follow=True)

        self.assertRedirects(response, payment_url)
        self.assertContains(response, "requested donation of €4")
        self.assertContains(response, "adjusted down to €3.99")
        payment.refresh_from_db()
        self.assertEqual(payment.requested_amount, Decimal("4.00"))
        self.assertEqual(payment.amount, Decimal("3.99"))

        response = self.client.post(
            customer_url, {**self.edit_data, "country": "US"}, follow=True
        )
        self.assertNotContains(response, "Donation adjustment")
        payment.refresh_from_db()
        self.assertEqual(payment.requested_amount, Decimal("4.00"))
        self.assertEqual(payment.amount, Decimal("4.00"))

    def test_customer_edit_does_not_update_linked_proforma(self) -> None:
        owner = self.login()
        customer = self.create_customer(owner)
        invoice = Invoice.objects.create(
            customer=customer,
            kind=InvoiceKind.PROFORMA,
            category=ServiceCategory.HOSTING,
            vat_rate=21,
        )
        invoice.invoiceitem_set.create(description="Test service", unit_price=100)
        payment = Payment.objects.create(
            customer=customer,
            amount=121,
            amount_fixed=True,
            description="Test service",
            draft_invoice=invoice,
        )
        customer_url = reverse("payment-customer", kwargs={"pk": payment.pk})
        edit_data = {**self.edit_data, "country": "US"}

        self.client.post(customer_url, edit_data)

        invoice.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(invoice.vat_rate, 21)
        self.assertEqual(payment.amount, 121)

    def test_other_user_can_not_edit_website_payment_customer(self) -> None:
        owner = User.objects.create_user(username="owner", email="owner@example.com")
        customer = self.create_customer(owner)
        _payment, _payment_url, customer_url = self.create_payment(owner, customer)
        self.login()

        self.assertEqual(self.client.get(customer_url).status_code, 404)
        self.assertEqual(
            self.client.post(customer_url, self.edit_data).status_code, 404
        )

        customer.refresh_from_db()
        self.assertEqual(customer.name, "Original Customer")

    def test_non_new_payment_customer_can_not_be_edited(self) -> None:
        owner = self.login()
        customer = self.create_customer(owner)
        payment, _payment_url, customer_url = self.create_payment(owner, customer)

        for state in (
            Payment.PENDING,
            Payment.REJECTED,
            Payment.ACCEPTED,
            Payment.PROCESSED,
        ):
            with self.subTest(state=state):
                payment.state = state
                payment.save(update_fields=["state"])
                self.assertEqual(
                    self.client.post(customer_url, self.edit_data).status_code, 404
                )

        customer.refresh_from_db()
        self.assertEqual(customer.name, "Original Customer")

    def test_customer_edit_locks_payment_row(self) -> None:
        query = CustomerView().get_queryset().query

        self.assertTrue(query.select_for_update)

    def test_hosted_payment_customer_remains_bearer_editable(self) -> None:
        hosted_user = self.create_user()
        customer = self.create_customer(hosted_user, origin=HOSTED_ORIGIN)
        customer.owners.clear()
        payment, payment_url, customer_url = self.create_payment(hosted_user, customer)
        customer.owners.clear()
        with override_settings(PAYMENT_LEGACY_PAYMENT_IDS=[str(payment.pk)]):
            self.assertEqual(self.client.get(customer_url).status_code, 200)
            response = self.client.post(customer_url, self.edit_data, follow=True)
        self.assertRedirects(response, payment_url)
        self.assertContains(response, "€121")
        self.assertContains(response, "(including VAT)")

        customer.refresh_from_db()
        self.assertEqual(customer.name, self.edit_data["name"])

    @override_settings(
        PAYMENT_HOSTED_PRE_CUTOVER_COMPATIBILITY=True, PAYMENT_DEBUG=True
    )
    def test_pre_cutover_hosted_purchases(self) -> None:
        purchaser = self.create_user()
        customer = self.create_customer(purchaser, origin=HOSTED_ORIGIN)
        for extra in (
            {"plan": 1, "period": "m"},
            {"billing": 42, "plan": 1, "period": "y"},
        ):
            with self.subTest(extra=extra), override("en"):
                payment, payment_url, customer_url = create_payment(
                    user=purchaser, customer=customer, extra=extra
                )
                customer.owners.clear()
                self.assertRedirects(
                    self.client.post(customer_url, self.edit_data), payment_url
                )
                customer.refresh_from_db()
                self.assertEqual(customer.name, self.edit_data["name"])
                with override_settings(PAYMENT_HOSTED_PRE_CUTOVER_COMPATIBILITY=False):
                    self.assertTrue(
                        self.client.get(payment_url)
                        .headers["Location"]
                        .startswith(settings.LOGIN_URL)
                    )
                    with override_settings(
                        PAYMENT_LEGACY_PAYMENT_IDS=[str(payment.pk)]
                    ):
                        self.assertEqual(self.client.get(payment_url).status_code, 200)
                response = self.client.post(payment_url, {"method": "pay"})
                self.assertEqual(response.status_code, 302)
                payment.refresh_from_db()
                self.assertEqual(payment.state, Payment.ACCEPTED)

    @override_settings(PAYMENT_HOSTED_PRE_CUTOVER_COMPATIBILITY=True)
    def test_pre_cutover_integrated_payments_require_ownership(self) -> None:
        user = self.login()
        for user_id, extra in (
            (-1, {"billing": 42}),
            (7, {"billing": 42, "hosted_purchaser": 7}),
            (7, {"billing": 42, "hosted_renewal": True}),
        ):
            with self.subTest(user_id=user_id, extra=extra), override("en"):
                customer = Customer.objects.create(
                    origin=HOSTED_ORIGIN, user_id=user_id
                )
                _, payment_url, customer_url = create_payment(
                    user=user, customer=customer, extra=extra
                )
                customer.owners.clear()
                self.assertEqual(
                    self.client.post(payment_url, {"method": "pay"}).status_code, 403
                )
                self.assertEqual(
                    self.client.post(customer_url, self.edit_data).status_code, 403
                )

    def test_hosted_payment_requires_current_owner(self) -> None:
        user = self.create_user()
        customer = self.create_customer(user, origin=HOSTED_ORIGIN)
        payment, payment_url, customer_url = self.create_payment(user, customer)
        customer.owners.clear()
        for url in (payment_url, customer_url):
            response = self.client.get(url)
            self.assertTrue(response.headers["Location"].startswith(settings.LOGIN_URL))
        self.client.force_login(user)
        for extra in (
            {"billing": 42, "hosted_purchaser": 7},
            {"billing": 42, "hosted_renewal": True},
        ):
            payment.extra = extra
            payment.save(update_fields=["extra"])
            for url in (payment_url, customer_url):
                self.assertEqual(self.client.get(url).status_code, 403)
                self.assertEqual(self.client.post(url, self.edit_data).status_code, 403)
            customer.owners.add(user)
            self.assertEqual(self.client.get(customer_url).status_code, 200)
            self.assertEqual(self.client.get(payment_url).status_code, 200)
            customer.owners.remove(user)
        customer.refresh_from_db()
        self.assertEqual(customer.name, "Original Customer")

    @override_settings(PAYMENT_DEBUG=True)
    def test_hosted_owner_can_update_customer_and_pay(self) -> None:
        owner = self.login()
        with override("en"):
            customer = Customer.objects.create(user_id=-1, origin=HOSTED_ORIGIN)
            payment, payment_url, customer_url = create_payment(
                user=owner,
                customer=customer,
                extra={"billing": 42, "hosted_purchaser": 7},
            )
            response = self.client.post(customer_url, self.edit_data)
            self.assertRedirects(response, payment_url)
            customer.refresh_from_db()
            self.assertEqual(customer.name, self.edit_data["name"])
            payment.refresh_from_db()
            self.assertEqual(payment.state, Payment.NEW)

            response = self.client.post(payment_url, {"method": "pay"})
            self.assertEqual(response.status_code, 302)
            payment.refresh_from_db()
            self.assertEqual(payment.state, Payment.ACCEPTED)

    @override_settings(PAYMENT_DEBUG=True)
    def test_hosted_checkout_after_conversion(self) -> None:
        user = self.login()
        customer = self.create_customer(user, origin=HOSTED_ORIGIN)
        service = Service.objects.create(customer=customer, hosted_billing=42)
        extra = {"billing": 42, "plan": 7, "period": "m", "hosted_purchaser": user.pk}
        payment, url, _ = create_payment(user=user, customer=customer, extra=extra)
        repeat, repeat_url, _ = create_payment(
            user=user,
            customer=customer,
            repeat=payment,
            extra={"billing": "42", "plan": None, "period": "m"},
        )
        self.assertEqual(self.client.get(url).status_code, 200)
        backend = DebugPay(payment)
        service.hosted_snapshot = {"payment_mode": "external"}
        service.save(update_fields=["hosted_snapshot"])
        with patch.object(DebugPay, "perform") as perform:
            for response in (
                self.client.get(url),
                self.client.post(url, {"method": "pay"}),
                self.client.post(
                    repeat_url, {"method": "pay", "secret": settings.PAYMENT_SECRET}
                ),
            ):
                self.assertRedirects(
                    response, reverse("home"), fetch_redirect_response=False
                )
            with self.assertRaises(PaymentMethodUnavailable):
                backend.initiate(None, "", "")
            with self.assertRaises(PaymentMethodUnavailable):
                repeat.trigger_recurring()
            perform.assert_not_called()
        for attempt in (payment, repeat):
            attempt.refresh_from_db()
            self.assertEqual(attempt.state, Payment.NEW)

        standalone, standalone_url, _ = create_payment(
            user=user, customer=customer, extra={"plan": 7, "period": "m"}
        )
        self.client.post(standalone_url, {"method": "pay"})
        standalone.refresh_from_db()
        self.assertEqual(standalone.state, Payment.ACCEPTED)
        unrelated, _, _ = create_payment(user=user, extra=extra)
        self.assertFalse(unrelated.hosted_payment_blocked)

    def test_hosted_invalid_billing_ids(self) -> None:
        user = self.create_user()
        customer = self.create_customer(user, origin=HOSTED_ORIGIN)
        payment, _, _ = self.create_payment(user, customer)
        for value in (True, False, 0, -1, None, "0", "bad", 1.5):
            with self.subTest(value=value):
                payment.extra = {"billing": value}
                self.assertTrue(payment.hosted_payment_blocked)
                payment.extra["hosted_renewal"] = True
                self.assertTrue(payment.hosted_payment_blocked)
        payment.extra = {"billing": "42", "hosted_renewal": True}
        self.assertTrue(payment.hosted_payment_blocked)

    def test_hosted_automated_payment_scope(self) -> None:
        user = self.create_user()
        customer = self.create_customer(user, origin=HOSTED_ORIGIN)
        original, original_url, _ = self.create_payment(user, customer)
        with override("en"):
            repeat, url, _ = create_payment(
                user=user, customer=customer, repeat=original
            )
        valid = {"method": "pay", "secret": settings.PAYMENT_SECRET}
        self.assertEqual(self.client.post(original_url, valid).status_code, 403)
        with override_settings(PAYMENT_HOSTED_PRE_CUTOVER_COMPATIBILITY=True):
            self.assertEqual(
                self.client.post(url, {**valid, "method": "other"}).status_code, 403
            )
            self.assertEqual(
                self.client.post(url, {**valid, "secret": "invalid"}).status_code, 403
            )
            self.assertEqual(self.client.post(url, valid).status_code, 302)
        repeat.refresh_from_db()
        self.assertEqual(repeat.state, Payment.ACCEPTED)

    def test_authenticated_fosdem_customer_is_linked_to_user(self) -> None:
        user = self.login()

        response = self.client.post(
            "/en/donate/events/fosdem/", {"amount": 30}, follow=True
        )

        self.assertEqual(response.status_code, 200)
        payment = Payment.objects.get()
        self.assertTrue(payment.customer.owners.filter(pk=user.pk).exists())

    @override_settings(PAYMENT_DEBUG=True)
    def test_fosdem_donation_with_only_hosted_customer_returns_locally(self) -> None:
        user = self.login()
        hosted_customer = self.create_customer(user, origin=HOSTED_ORIGIN)

        response = self.client.post("/en/donate/events/fosdem/", {"amount": 30})

        self.assertEqual(response.status_code, 302)
        payment = Payment.objects.get()
        customer = payment.customer
        self.assertNotEqual(customer.pk, hosted_customer.pk)
        self.assertEqual(customer.origin, PAYMENTS_ORIGIN)
        self.assertTrue(customer.owners.filter(pk=user.pk).exists())

        customer.name = "FOSDEM donor"
        customer.address = "Example street"
        customer.city = "Prague"
        customer.postcode = "11000"
        customer.country = "CZ"
        customer.save(update_fields=["name", "address", "city", "postcode", "country"])
        response = self.client.post(f"/en/payment/{payment.pk}/", {"method": "reject"})
        self.assertRedirects(
            response,
            f"/en/donate/process/?payment={payment.pk}",
            fetch_redirect_response=False,
        )

    def test_conference_donations_prefer_website_customer(self) -> None:
        user = self.login()
        hosted_customer = self.create_customer(user, origin=HOSTED_ORIGIN)
        website_customer = self.create_customer(user)

        for event, amount in (("fosdem", 30), ("fost", 33)):
            with self.subTest(event=event):
                response = self.client.post(
                    reverse(f"{event}-donate"), {"amount": amount}
                )
                self.assertEqual(response.status_code, 302)
        self.assertCountEqual(
            Payment.objects.values_list("customer_id", "amount"),
            [(website_customer.pk, 30), (website_customer.pk, 33)],
        )
        hosted_customer.refresh_from_db()
        self.assertEqual(hosted_customer.user_id, user.pk)


class CustomerOwnerAccessTest(UserTestCase):
    def setUp(self) -> None:
        cache.clear()
        self.owner = self.login()
        self.customer = Customer.objects.create(
            email=self.owner.email,
            origin=PAYMENTS_ORIGIN,
            user_id=self.owner.pk,
        )
        self.customer.owners.add(self.owner)
        with override("en"):
            self.url = reverse("customer-owner", kwargs={"pk": self.customer.pk})
            self.user_url = reverse("user")

    def test_owner_invitation_requires_acceptance(self) -> None:
        new_owner = User.objects.create_user(
            username="new-owner", email="new-owner@example.com"
        )

        response = self.client.post(self.url, {"email": new_owner.email})

        self.assertRedirects(response, self.user_url)
        self.assertNotIn(new_owner, self.customer.owners.all())
        self.assertNotIn(new_owner.email, self.customer.get_notify_emails())
        invitation = CustomerOwnerInvitation.objects.get(customer=self.customer)
        self.assertEqual(invitation.email, new_owner.email)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.customer.verbose_name, mail.outbox[0].subject)
        self.assertIn(self.customer.verbose_name, mail.outbox[0].body)

        self.client.force_login(new_owner)
        accept_url = reverse(
            "customer-owner-invitation",
            kwargs={"token": get_invitation_token(invitation)},
        )
        response = self.client.post(accept_url)

        self.assertRedirects(response, self.user_url)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, CustomerOwnerInvitation.Status.ACCEPTED)
        self.assertIn(new_owner, self.customer.owners.all())
        self.assertIn(new_owner.email, self.customer.get_notify_emails())

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend")
    def test_invitation_preserves_address_through_smtp_and_acceptance(self) -> None:
        submitted = "Invitee@straße.example"
        envelope = "Invitee@xn--strae-oqa.example"
        recipient = User.objects.create_user(username="recipient", email=envelope)
        with patch(
            "django.core.mail.backends.smtp.EmailBackend.connection_class",
            new_callable=PropertyMock,
        ) as connection_class:
            response = self.client.post(self.url, {"email": submitted})
        self.assertRedirects(response, self.user_url)
        smtp = connection_class.return_value.return_value
        smtp.sendmail.assert_called_once()
        self.assertEqual(smtp.sendmail.call_args.args[1], [envelope])
        invitation = self.customer.owner_invitations.get()
        self.assertEqual(invitation.email, submitted)

        accept_url = reverse(
            "customer-owner-invitation",
            kwargs={"token": get_invitation_token(invitation)},
        )
        for username, email in (
            ("different-domain", "Invitee@strasse.example"),
            ("different-local", "invitee@xn--strae-oqa.example"),
        ):
            with self.subTest(email=email):
                other = User.objects.create_user(username=username, email=email)
                self.client.force_login(other)
                self.assertRedirects(self.client.get(accept_url), self.user_url)
                self.assertRedirects(self.client.post(accept_url), self.user_url)
                self.assertNotIn(other, self.customer.owners.all())

        self.client.force_login(recipient)
        self.assertEqual(self.client.get(accept_url).status_code, 200)
        self.assertRedirects(self.client.post(accept_url), self.user_url)
        invitation.refresh_from_db()
        self.assertEqual(invitation.acted_by, recipient)
        self.assertIn(recipient, self.customer.owners.all())

    def test_invitation_rejects_unsupported_addresses(self) -> None:
        for address in (
            "user@K.example",
            "user@xn--a.example",
            "uſer@example.com",
        ):
            with self.subTest(address=address):
                response = self.client.post(self.url, {"email": address}, follow=True)
                self.assertContains(
                    response, "Enter an e-mail address supported for invitations."
                )
        self.assertFalse(self.customer.owner_invitations.exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_invitation_response_does_not_disclose_account_existence(self) -> None:
        User.objects.create_user(username="existing", email="existing@example.com")

        existing = self.client.post(
            self.url, {"email": "existing@example.com"}, follow=True
        )
        missing = self.client.post(
            self.url, {"email": "missing@example.com"}, follow=True
        )

        confirmation = "If the address is valid, an invitation to manage this customer account has been sent."
        self.assertContains(existing, confirmation)
        self.assertContains(missing, confirmation)
        self.assertNotContains(existing, "User not found")
        self.assertNotContains(missing, "User not found")
        self.assertEqual(self.customer.owner_invitations.count(), 2)

    def test_pending_invitation_is_resent(self) -> None:
        self.client.post(self.url, {"email": "invitee@example.com"})
        invitation = CustomerOwnerInvitation.objects.get(customer=self.customer)
        original_expiry = invitation.expires_at

        with patch("weblate_web.payments.invitations.timezone.now") as now:
            now.return_value = original_expiry - timedelta(days=6)
            self.client.post(self.url, {"email": "invitee@EXAMPLE.COM"})

        invitation.refresh_from_db()
        self.assertEqual(self.customer.owner_invitations.count(), 1)
        self.assertEqual(len(mail.outbox), 2)
        self.assertGreater(invitation.expires_at, original_expiry)
        self.assertEqual(
            list(
                self.customer.interaction_set.order_by("timestamp", "pk").values_list(
                    "details__action", flat=True
                )
            ),
            ["invite", "resend_invitation"],
        )

    def test_failed_send_does_not_overwrite_successful_resend(self) -> None:
        initial_now = timezone.now()
        retry_now = initial_now + timedelta(minutes=1)
        send_count = 0

        def resend_then_fail(*_args, **_kwargs):
            nonlocal send_count
            send_count += 1
            if send_count == 1:
                with patch(
                    "weblate_web.payments.invitations.timezone.now",
                    return_value=retry_now,
                ):
                    create_invitation(self.customer, "invitee@example.com", self.owner)
                raise RuntimeError("Initial delivery failed")

        with (
            patch(
                "weblate_web.payments.invitations.timezone.now",
                return_value=initial_now,
            ),
            patch(
                "weblate_web.payments.invitations.send_notification",
                side_effect=resend_then_fail,
            ),
        ):
            invitation = create_invitation(
                self.customer, "invitee@example.com", self.owner
            )

        assert invitation is not None
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, CustomerOwnerInvitation.Status.PENDING)
        self.assertEqual(invitation.expires_at, retry_now + timedelta(days=7))
        self.assertEqual(send_count, 2)

    def test_existing_owner_is_not_invited(self) -> None:
        invitation = CustomerOwnerInvitation.objects.create(
            customer=self.customer,
            email=self.owner.email,
            invited_by=self.owner,
            expires_at=timezone.now() + timedelta(days=7),
        )

        self.client.post(self.url, {"email": self.owner.email})

        invitation.refresh_from_db()
        self.assertEqual(invitation.status, CustomerOwnerInvitation.Status.REVOKED)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(
            self.customer.interaction_set.get().details["action"],
            "skip_existing_owner",
        )

    def test_invitation_rate_limit(self) -> None:
        cache.clear()
        for index in range(10):
            self.client.post(self.url, {"email": f"invitee-{index}@example.com"})

        response = self.client.post(
            self.url, {"email": "blocked@example.com"}, follow=True
        )

        self.assertContains(response, "Too many administrator invitations")
        self.assertEqual(self.customer.owner_invitations.count(), 10)

    def test_invitation_rejects_wrong_or_duplicate_account(self) -> None:
        invitee = User.objects.create_user(
            username="invitee", email="duplicate@example.com"
        )
        duplicate = User.objects.create_user(username="duplicate")
        User.objects.filter(pk=duplicate.pk).update(email="duplicate@EXAMPLE.COM")
        invitation = CustomerOwnerInvitation.objects.create(
            customer=self.customer,
            email="duplicate@example.com",
            invited_by=self.owner,
            expires_at=timezone.now() + timedelta(days=7),
        )
        self.client.force_login(invitee)

        response = self.client.post(
            reverse(
                "customer-owner-invitation",
                kwargs={"token": get_invitation_token(invitation)},
            ),
            follow=True,
        )

        self.assertContains(response, "not available for your account")
        self.assertNotIn(invitee, self.customer.owners.all())

    def test_owner_can_revoke_invitation(self) -> None:
        invitation = CustomerOwnerInvitation.objects.create(
            customer=self.customer,
            email="invitee@example.com",
            invited_by=self.owner,
            expires_at=timezone.now() + timedelta(days=7),
        )

        self.client.post(
            self.url,
            {"revoke": "1", "invitation": invitation.pk},
        )

        invitation.refresh_from_db()
        self.assertEqual(invitation.status, CustomerOwnerInvitation.Status.REVOKED)

    def test_owner_can_not_revoke_accepted_invitation(self) -> None:
        invitation = CustomerOwnerInvitation.objects.create(
            customer=self.customer,
            email="invitee@example.com",
            invited_by=self.owner,
            status=CustomerOwnerInvitation.Status.ACCEPTED,
            expires_at=timezone.now() + timedelta(days=7),
        )

        self.client.post(
            self.url,
            {"revoke": "1", "invitation": invitation.pk},
        )

        invitation.refresh_from_db()
        self.assertEqual(invitation.status, CustomerOwnerInvitation.Status.ACCEPTED)
        self.assertFalse(
            self.customer.interaction_set.filter(
                details__action="revoke_invitation"
            ).exists()
        )

    def test_owner_can_remove_original_owner(self) -> None:
        peer_owner = User.objects.create_user(
            username="peer-owner", email="peer-owner@example.com"
        )
        self.customer.owners.add(peer_owner)
        self.client.force_login(peer_owner)

        response = self.client.post(
            self.url,
            {"owner": self.owner.pk, "remove": "1"},
        )

        self.assertRedirects(response, self.user_url)
        self.assertNotIn(self.owner, self.customer.owners.all())
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.user_id, self.owner.pk)
        interaction = Interaction.objects.get(customer=self.customer)
        self.assertEqual(interaction.origin, Interaction.Origin.CUSTOMER_OWNER)
        self.assertEqual(interaction.summary, "Removed account administrator")
        self.assertEqual(interaction.user, peer_owner)
        self.assertEqual(interaction.details["action"], "remove")
        self.assertEqual(interaction.details["owner"], self.owner.pk)

    def test_removed_creator_cannot_regain_access_through_donations(self) -> None:
        peer_owner = User.objects.create_user(
            username="peer-owner", email="peer-owner@example.com"
        )
        self.customer.owners.add(peer_owner)
        payment = Payment.objects.create(
            customer=self.customer, amount=30, description="Existing payment"
        )
        self.client.force_login(peer_owner)
        self.client.post(self.url, {"owner": self.owner.pk, "remove": "1"})
        self.client.force_login(self.owner)

        customer_url = reverse("edit-customer", kwargs={"pk": self.customer.pk})
        self.assertEqual(self.client.get(customer_url).status_code, 404)
        self.assertEqual(
            self.client.get(
                reverse("user-invoice", kwargs={"pk": payment.pk})
            ).status_code,
            404,
        )

        fosdem_url = reverse("fosdem-donate")
        self.assertEqual(self.client.get(fosdem_url, {"amount": 30}).status_code, 200)
        self.assertFalse(self.customer.owners.filter(pk=self.owner.pk).exists())
        response = self.client.post(fosdem_url, {"amount": 30})
        self.assertEqual(response.status_code, 302)
        fosdem_payment = Payment.objects.exclude(pk=payment.pk).get()
        self.assertNotEqual(fosdem_payment.customer_id, self.customer.pk)

        response = self.client.post(
            reverse("donate-new"), {"amount": 30, "reward": "0"}
        )
        self.assertEqual(response.status_code, 302)
        donation_payment = Payment.objects.exclude(
            pk__in=[payment.pk, fosdem_payment.pk]
        ).get()
        self.assertEqual(donation_payment.customer_id, fosdem_payment.customer_id)
        self.assertFalse(self.customer.owners.filter(pk=self.owner.pk).exists())
        self.assertEqual(self.client.get(customer_url).status_code, 404)
        self.assertEqual(
            self.client.post(
                self.url, {"owner": peer_owner.pk, "remove": "1"}
            ).status_code,
            404,
        )
        self.assertTrue(self.customer.owners.filter(pk=peer_owner.pk).exists())
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.user_id, self.owner.pk)

    def test_removing_hosted_customer_owner_preserves_purchaser_id(self) -> None:
        self.customer.origin = HOSTED_ORIGIN
        self.customer.save(update_fields=["origin"])
        peer_owner = User.objects.create_user(
            username="peer-owner", email="peer-owner@example.com"
        )
        self.customer.owners.add(peer_owner)
        self.client.force_login(peer_owner)

        self.client.post(self.url, {"owner": self.owner.pk, "remove": "1"})

        self.customer.refresh_from_db()
        self.assertEqual(self.customer.user_id, self.owner.pk)
        self.assertFalse(self.customer.owners.filter(pk=self.owner.pk).exists())

    def test_owner_can_not_remove_self(self) -> None:
        response = self.client.post(
            self.url,
            {"owner": self.owner.pk, "remove": "1"},
            follow=True,
        )

        self.assertContains(response, "You cannot remove yourself.")
        self.assertIn(self.owner, self.customer.owners.all())
        self.assertFalse(Interaction.objects.filter(customer=self.customer).exists())

    def test_outsider_can_not_change_owners(self) -> None:
        outsider = User.objects.create_user(
            username="outsider", email="outsider@example.com"
        )
        target = User.objects.create_user(username="target", email="target@example.com")
        self.client.force_login(outsider)

        response = self.client.post(self.url, {"email": target.email})

        self.assertEqual(response.status_code, 404)
        self.assertNotIn(target, self.customer.owners.all())
        self.assertFalse(Interaction.objects.filter(customer=self.customer).exists())

    def test_no_op_owner_changes_are_not_logged(self) -> None:
        non_owner = User.objects.create_user(
            username="non-owner", email="non-owner@example.com"
        )

        self.client.post(
            self.url,
            {"owner": non_owner.pk, "remove": "1"},
        )

        self.assertFalse(Interaction.objects.filter(customer=self.customer).exists())

    def test_owner_controls_explain_full_access(self) -> None:
        content = render_to_string(
            "snippets/customer-owners.html",
            {"customer": self.customer, "user": self.owner},
        )

        self.assertIn("Account administrators", content)
        self.assertIn(
            "Account administrators have full control over this customer account",
            content,
        )
        self.assertIn("Only add people you trust.", content)
        self.assertIn("Invite administrator", content)


class FakturaceTestCase(UserTestCase):
    def assert_notifications(self, *subjects: str) -> list[EmailMultiAlternatives]:
        self.assertEqual(sorted(m.subject for m in mail.outbox), sorted(subjects))
        result = cast("list[EmailMultiAlternatives]", mail.outbox)
        mail.outbox = []
        return result

    def create_donation(
        self,
        years: int = 1,
        days: int = 0,
        recurring: Literal["y", ""] = "y",
        reward: int = 3,
    ) -> Service:
        user = self.create_user()
        customer = Customer.objects.create(
            user_id=-1,
            origin=PAYMENTS_ORIGIN,
            name=TEST_CUSTOMER["name"],
            address=TEST_CUSTOMER["address"],
            city=TEST_CUSTOMER["city"],
            postcode=TEST_CUSTOMER["postcode"],
            country=TEST_CUSTOMER["country"],
        )
        customer.owners.add(user)
        service = Service.objects.create(
            customer=customer,
            kind=ServiceKind.DONATION,
            donation_link_url="https://example.com/weblate",
            donation_link_text="Weblate donation test",
        )
        subscription = service.subscription_set.create(
            package=get_donation_package(reward),
            expires=timezone.now() + timedelta(days=days) + relativedelta(years=years),
        )
        subscription.payment = create_payment(
            recurring=recurring,
            user=user,
            state=Payment.PROCESSED,
            customer=customer,
        )[0]
        subscription.save(update_fields=["payment"])
        return service

    def create_packages(self) -> None:
        Package.objects.bulk_create(
            [
                Package(name="community", verbose="Community support", price=0),
                Package(
                    name="basic",
                    verbose="Basic support",
                    price=21,
                    category=ServiceCategory.SUPPORT,
                ),
                Package(
                    name="extended",
                    verbose="Extended support",
                    price=42,
                    category=ServiceCategory.SUPPORT,
                ),
                Package(
                    name="premium",
                    verbose="Premium support",
                    price=84,
                    category=ServiceCategory.SUPPORT,
                ),
                Package(
                    name="test:test-1-m",
                    verbose="Weblate hosting (basic)",
                    price=42,
                    category=ServiceCategory.DEDICATED,
                ),
                Package(
                    name="test:test-1",
                    verbose="Weblate hosting (basic)",
                    price=420,
                    category=ServiceCategory.DEDICATED,
                ),
                Package(
                    name="test:test-2",
                    verbose="Weblate hosting (upgraded)",
                    price=840,
                    category=ServiceCategory.DEDICATED,
                ),
            ]
        )

    def create_service(
        self,
        years: int = 1,
        days: int = 0,
        recurring: Literal["y", ""] = "y",
        package: str = "extended",
    ) -> Service:
        user = self.create_user()
        self.create_packages()
        customer = Customer.objects.create(
            user_id=-1,
            origin=PAYMENTS_ORIGIN,
            name=TEST_CUSTOMER["name"],
            address=TEST_CUSTOMER["address"],
            city=TEST_CUSTOMER["city"],
            postcode=TEST_CUSTOMER["postcode"],
            country=TEST_CUSTOMER["country"],
        )
        customer.owners.add(user)
        service = Service.objects.create(customer=customer)
        subscription = service.subscription_set.create(
            package=Package.objects.get_or_create(name=package)[0],
            expires=timezone.now() + timedelta(days=days) + relativedelta(years=years),
        )
        subscription.payment = create_payment(
            recurring=recurring,
            user=user,
            customer=customer,
            extra={"subscription": subscription.pk},
            state=Payment.PROCESSED,
        )[0]
        subscription.save(update_fields=["payment"])
        return service


class ThePayRenewalTransactionTest(TransactionTestCase):
    @staticmethod
    def create_renewal(kind: ServiceKind) -> Payment:
        Package.objects.get_or_create(name="community", defaults={"price": 0})
        customer = Customer.objects.create(name="Renewal customer", user_id=-1)
        service = Service.objects.create(customer=customer, kind=kind)
        package = (
            get_donation_package(3)
            if kind == ServiceKind.DONATION
            else Package.objects.create(name="extended", price=42)
        )
        parent = Payment.objects.create(
            customer=customer,
            backend="thepay2-card",
            amount=package.price,
            recurring="y",
            state=Payment.PROCESSED,
        )
        service.subscription_set.create(
            package=package, payment=parent, expires=timezone.now() - timedelta(days=2)
        )
        return parent

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_runs_submit_one_committed_child_per_renewal(self) -> None:
        for kind in (ServiceKind.SERVICE, ServiceKind.DONATION):
            with self.subTest(kind=kind):
                self.check_concurrent_renewal(kind)

    def check_concurrent_renewal(self, kind: ServiceKind) -> None:
        parent = self.create_renewal(kind)
        ready_to_prepare = Barrier(2)
        request_started = Event()
        request_can_finish = Event()
        prepare = RecurringPaymentsCommand.prepare_renewal

        def prepare_together(*args):
            ready_to_prepare.wait(timeout=10)
            return prepare(*args)

        def charge(method, url, **kwargs):
            self.assertEqual(method, "post")
            self.assertEqual(url, f"payments/{parent.pk}/savedauthorization")
            request_started.set()
            self.assertTrue(request_can_finish.wait(timeout=10))
            return {"state": "waiting_for_confirmation"}

        def run():
            try:
                RecurringPaymentsCommand.handle_recurring_payments(kind)
            finally:
                connections.close_all()

        with (
            patch.object(
                RecurringPaymentsCommand,
                "prepare_renewal",
                side_effect=prepare_together,
            ),
            patch.object(ThePay2Card, "request", side_effect=charge) as provider,
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            workers = [executor.submit(run) for _ in range(2)]
            try:
                self.assertTrue(request_started.wait(timeout=10))
                child = Payment.objects.get(repeat=parent)
                self.assertEqual(child.state, Payment.PENDING)
                self.assertEqual(
                    provider.call_args.kwargs["json"]["uid"], str(child.pk)
                )
            finally:
                request_can_finish.set()
            for worker in workers:
                worker.result(timeout=20)
        self.assertEqual(Payment.objects.filter(repeat=parent).count(), 1)
        provider.assert_called_once()

    def test_reservation_rollback_prevents_submission(self) -> None:
        parent = self.create_renewal(ServiceKind.DONATION)
        prepare = RecurringPaymentsCommand.peform_payment

        def rollback(*args, **kwargs):
            prepared = prepare(*args, **kwargs)
            self.assertIsNotNone(prepared)
            self.assertTrue(
                Payment.objects.filter(repeat=parent, state=Payment.PENDING).exists()
            )
            raise PaymentError("Rollback before committing the charge")

        with (
            patch.object(
                RecurringPaymentsCommand, "peform_payment", side_effect=rollback
            ),
            patch.object(ThePay2Card, "request") as provider,
        ):
            RecurringPaymentsCommand.handle_donations()
        provider.assert_not_called()
        self.assertFalse(Payment.objects.filter(repeat=parent).exists())


class HostedBillingMigrationTest(TransactionTestCase):
    def test_existing_zero_billing_ids_become_null_before_uniqueness(self) -> None:
        previous = ("weblate_web", "0053_service_activity_drop_state_serviceactivity")
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        executor.migrate([previous])
        try:
            apps = executor.loader.project_state([previous]).apps
            historical = apps.get_model("weblate_web", "Service")
            customer = apps.get_model("payments", "Customer").objects.create(
                origin=PAYMENTS_ORIGIN, user_id=-1
            )
            first = historical.objects.create(customer_id=customer.pk, hosted_billing=0)
            second = historical.objects.create(
                customer_id=customer.pk, hosted_billing=0
            )
            assigned = historical.objects.create(
                customer_id=customer.pk, hosted_billing=42
            )
        finally:
            MigrationExecutor(connection).migrate(leaves)
        self.assertIsNone(Service.objects.get(pk=first.pk).hosted_billing)
        self.assertIsNone(Service.objects.get(pk=second.pk).hosted_billing)
        self.assertEqual(Service.objects.get(pk=assigned.pk).hosted_billing, 42)


class HostedSubscriptionTest(FakturaceTestCase):
    def setUp(self) -> None:
        super().setUp()
        Package.objects.create(name="community", verbose="Community support", price=0)
        for name, price in (
            ("hosted:10k-m", 47),
            ("hosted:10k", 470),
            ("hosted:40k-m", 70),
            ("hosted:40k", 700),
        ):
            Package.objects.create(
                name=name,
                verbose=name,
                price=price,
                category=ServiceCategory.SHARED,
                limit_hosted_strings=10_000 if "10k" in name else 40_000,
            )
        self.owner = self.create_user()
        self.customer = Customer.objects.create(
            origin=PAYMENTS_ORIGIN,
            user_id=self.owner.pk,
            email=self.owner.email,
            name=TEST_CUSTOMER["name"],
            address=TEST_CUSTOMER["address"],
            city=TEST_CUSTOMER["city"],
            postcode=TEST_CUSTOMER["postcode"],
            country=TEST_CUSTOMER["country"],
        )
        self.customer.owners.add(self.owner)
        self.service = Service.objects.create(customer=self.customer, hosted_billing=42)

    def use_website_billing(self) -> None:
        self.service.hosted_billing = None
        self.service.save(update_fields=["hosted_billing"])

    def pay(
        self,
        package_name: str,
        *,
        service: Service | None = None,
        recurring: str | None = None,
    ) -> Payment:
        package = Package.objects.get(name=package_name)
        payment = Payment.objects.create(
            customer=self.customer,
            amount=package.price,
            description="Hosted subscription",
            recurring=package.get_repeat() if recurring is None else recurring,
            extra={
                "subscription": package.name,
                "service": (service or self.service).pk,
            },
            state=Payment.ACCEPTED,
        )
        process_payment(payment)
        payment.refresh_from_db()
        return payment

    @override_settings(TIME_ZONE="Europe/Prague")
    @responses.activate
    def test_billing_dates_near_midnight(self) -> None:
        for month, hour in ((1, 23), (7, 22)):
            for enabled in (True, False):
                with (
                    self.subTest(month=month, enabled=enabled),
                    patch(
                        "django.utils.timezone.now",
                        return_value=datetime(2026, month, 2, hour, 30, tzinfo=UTC),
                    ),
                ):
                    cnb_mock_rates()
                    service = Service.objects.create(customer=self.customer)
                    purchase_invoice = Subscription.new_subscription_invoice(
                        kind=InvoiceKind.DRAFT,
                        customer=self.customer,
                        package=Package.objects.get(name="hosted:10k-m"),
                        service=service,
                    )
                    purchase_item = purchase_invoice.invoiceitem_set.get()
                    self.assertEqual(purchase_item.start_date, date(2026, month, 3))
                    self.assertEqual(purchase_item.end_date, date(2026, month + 1, 2))
                    payment = self.pay("hosted:10k-m", service=service)
                    self.assertEqual(payment.start, date(2026, month, 3))
                    self.assertEqual(payment.end, date(2026, month + 1, 3))
                    subscription = service.subscription_set.get()
                    subscription.enabled = enabled
                    subscription.save(update_fields=["enabled"])
                    invoice = subscription.create_invoice(kind=InvoiceKind.INVOICE)
                    item = invoice.invoiceitem_set.get()
                    self.assertEqual(
                        item.start_date,
                        date(2026, month + 1, 4) if enabled else date(2026, month, 3),
                    )
                    self.assertEqual(
                        item.end_date,
                        date(2026, month + 2, 3)
                        if enabled
                        else date(2026, month + 1, 2),
                    )
                    self.assertEqual(
                        subscription.get_outstanding_renewal_invoice(), invoice
                    )
                    renewal = invoice.create_payment(recurring="m")
                    renewal.paid_invoice = invoice
                    renewal.state = Payment.ACCEPTED
                    renewal.save(update_fields=["paid_invoice", "state"])
                    self.assertTrue(subscription.has_accepted_renewal_payment())

    def test_unique_billing_association_and_existing_customer(self) -> None:
        self.assertEqual(self.service.customer, self.customer)
        self.assertEqual(list(self.customer.owners.all()), [self.owner])
        with self.assertRaises(IntegrityError), transaction.atomic():
            Service.objects.create(customer=self.customer, hosted_billing=42)
        Service.objects.create(customer=self.customer)
        Service.objects.create(customer=self.customer)
        self.assertEqual(Service.objects.filter(hosted_billing=42).count(), 1)
        self.assertEqual(Service.objects.filter(hosted_billing=None).count(), 2)

    def test_legacy_hosted_payment_stays_on_existing_path(self) -> None:
        payment = Payment.objects.create(
            customer=self.customer,
            amount=47,
            description="Hosted payment",
            extra={"billing": 42},
            state=Payment.ACCEPTED,
        )
        call_command("process_payments")
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.ACCEPTED)
        self.assertFalse(self.service.subscription_set.exists())

    def test_new_monthly_and_yearly_subscriptions(self) -> None:
        for name, period in (("hosted:10k-m", "m"), ("hosted:10k", "y")):
            with self.subTest(name=name):
                service = Service.objects.create(customer=self.customer)
                payment = self.pay(name, service=service)
                subscription = service.subscription_set.get()
                self.assertEqual(subscription.package.name, name)
                self.assertEqual(subscription.payment, payment)
                self.assertEqual(
                    timezone.localdate(subscription.expires),
                    cast("date", payment.start)
                    + (
                        relativedelta(months=1)
                        if period == "m"
                        else relativedelta(years=1)
                    ),
                )
                service.refresh_from_db()
                self.assertEqual(service.status, "shared")
                self.assertEqual(service.limit_hosted_strings, 10_000)
                expires = subscription.expires
                process_payment(payment)
                subscription.refresh_from_db()
                self.assertEqual(subscription.expires, expires)
                self.assertEqual(service.subscription_set.count(), 1)

    def test_renewal_upgrade_downgrade_and_cancellation(self) -> None:
        self.check_month_end(2027, 28)

    def test_leap_year_renewal_upgrade_downgrade_and_cancellation(self) -> None:
        self.check_month_end(2028, 29)

    def check_month_end(self, year: int, day: int) -> None:
        self.enterContext(
            patch(
                "django.utils.timezone.now",
                return_value=datetime(year - 1, 12, 31, 12, tzinfo=UTC),
            )
        )
        self.use_website_billing()
        first = self.pay("hosted:10k-m")
        subscription = self.service.subscription_set.get()
        first_expiry = datetime(year, 1, 31, 12, tzinfo=UTC)
        self.assertEqual(subscription.expires, first_expiry)

        upgrade = Payment.objects.create(
            customer=self.customer,
            amount=23,
            description="Upgrade",
            recurring="m",
            extra={"subscription_upgrade": subscription.pk, "package": "hosted:40k-m"},
            state=Payment.ACCEPTED,
        )
        process_payment(upgrade)
        subscription.refresh_from_db()
        self.assertEqual(subscription.package.name, "hosted:40k-m")
        self.assertEqual(subscription.expires, first_expiry)
        self.assertEqual(subscription.payment, upgrade)
        self.assertIn(first, subscription.past_payments.all())

        renewal = Payment.objects.create(
            customer=self.customer,
            amount=70,
            description="Renewal",
            recurring="m",
            repeat=upgrade,
            extra={"subscription": subscription.pk},
            state=Payment.ACCEPTED,
        )
        process_payment(renewal)
        subscription.refresh_from_db()
        self.assertEqual(subscription.expires, datetime(year, 2, day, 12, tzinfo=UTC))

        downgrade = self.pay("hosted:10k-m")
        subscription.refresh_from_db()
        self.assertEqual(subscription.package.name, "hosted:10k-m")
        self.assertEqual(subscription.payment, downgrade)
        # Each purchase adds one calendar month, including across February.
        self.assertEqual(subscription.expires, datetime(year, 3, day, 12, tzinfo=UTC))
        self.assertEqual(self.service.subscription_set.count(), 1)

        self.client.force_login(self.owner)
        self.assertTrue(
            Subscription.objects.filter(
                pk=subscription.pk, service__customer__owners=self.owner
            ).exists()
        )
        with override("en"):
            response = self.client.post(
                reverse("subscription-disable", kwargs={"pk": subscription.pk})
            )
            self.assertRedirects(response, reverse("user"))
        downgrade.refresh_from_db()
        self.assertEqual(downgrade.recurring, "")
        subscription.expires = timezone.now() - timedelta(days=1)
        subscription.save(update_fields=["expires"])
        self.service.refresh_from_db()
        self.assertEqual(self.service.status, "community")

    def test_nonrecurring_upgrade_replaces_recurring_payment(self) -> None:
        first = self.pay("hosted:10k-m")
        subscription = self.service.subscription_set.get()
        upgrade = Payment.objects.create(
            customer=self.customer,
            amount=23,
            description="One-time upgrade",
            recurring="",
            extra={"subscription_upgrade": subscription.pk, "package": "hosted:40k-m"},
            state=Payment.ACCEPTED,
        )
        process_payment(upgrade)
        subscription.refresh_from_db()
        self.assertEqual(subscription.payment, upgrade)
        self.assertEqual(subscription.payment_obj.recurring, "")
        self.assertIn(first, subscription.past_payments.all())

    @override("en")
    def test_upgrade_payment_summary_distinguishes_charge_from_renewal(self) -> None:
        self.pay("hosted:10k")
        subscription = self.service.subscription_set.get()
        invoice = subscription.create_upgrade_invoice(
            kind=InvoiceKind.DRAFT,
            package=Package.objects.get(name="hosted:40k"),
        )
        payment = invoice.create_payment(recurring="y")
        self.client.force_login(self.owner)
        response = self.client.get(payment.get_payment_url())
        self.assertContains(response, "This upgrade charge is a one-time payment.")
        self.assertContains(
            response,
            "Future subscription payments are due yearly until you cancel the subscription.",
        )
        self.assertNotContains(
            response, "Payment will be issued yearly till you cancel the subscription."
        )

    def test_expired_subscription_continues_from_old_expiry(self) -> None:
        for category, name in (
            (ServiceCategory.SHARED, "hosted:10k-m"),
            (ServiceCategory.DEDICATED, "dedicated:test-m"),
        ):
            with self.subTest(category=category):
                if category == ServiceCategory.DEDICATED:
                    Package.objects.create(
                        name=name,
                        verbose=name,
                        price=47,
                        category=category,
                    )
                service = Service.objects.create(customer=self.customer)
                self.pay(name, service=service)
                subscription = service.subscription_set.get()
                previous_expiry = timezone.now() - timedelta(days=2)
                subscription.expires = previous_expiry
                subscription.save(update_fields=["expires"])
                self.pay(name, service=service)
                subscription.refresh_from_db()
                self.assertEqual(
                    subscription.expires, previous_expiry + relativedelta(months=1)
                )
                self.assertEqual(service.subscription_set.count(), 1)

    def test_shared_purchase_invoice_matches_chained_period(self) -> None:
        self.pay("hosted:10k-m")
        subscription = self.service.subscription_set.get()
        subscription.expires = datetime(2028, 1, 30, 12, tzinfo=UTC)
        subscription.save(update_fields=["expires"])
        original_expiry = subscription.expires
        invoice = Subscription.new_subscription_invoice(
            kind=InvoiceKind.DRAFT,
            customer=self.customer,
            package=Package.objects.get(name="hosted:10k-m"),
            service=self.service,
        )
        item = invoice.invoiceitem_set.get()
        self.assertEqual(
            item.start_date, timezone.localdate(original_expiry + timedelta(days=1))
        )
        self.assertEqual(
            item.end_date,
            timezone.localdate(original_expiry + relativedelta(months=1)),
        )
        payment = invoice.create_payment(recurring="m")
        payment.state = Payment.ACCEPTED
        payment.save(update_fields=["state"])
        process_payment(payment)
        subscription.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(payment.start, timezone.localdate(original_expiry))
        self.assertEqual(
            subscription.expires, original_expiry + relativedelta(months=1)
        )

    def test_terminated_renewal_invoice_matches_granted_period(self) -> None:
        self.pay("hosted:10k-m")
        subscription = self.service.subscription_set.get()
        subscription.enabled = False
        subscription.expires = timezone.now() - timedelta(days=20)
        subscription.save(update_fields=["enabled", "expires"])
        invoice = subscription.create_invoice(kind=InvoiceKind.DRAFT)
        invoice.refresh_from_db()
        item = invoice.invoiceitem_set.get()
        start = datetime.fromisoformat(invoice.extra["start_date"])
        self.assertEqual(item.start_date, timezone.localdate(start))
        self.assertEqual(
            item.end_date,
            timezone.localdate(start + relativedelta(months=1) - timedelta(days=1)),
        )
        payment = invoice.create_payment(recurring="m")
        payment.state = Payment.ACCEPTED
        payment.save(update_fields=["state"])
        with patch(
            "weblate_web.models.timezone.now", return_value=start + timedelta(days=2)
        ):
            process_payment(payment)
        subscription.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(payment.start, timezone.localdate(start))
        self.assertEqual(subscription.expires, start + relativedelta(months=1))

    @override("en")
    @responses.activate
    def test_terminated_renewal_does_not_reuse_stale_invoice(self) -> None:
        self.use_website_billing()
        cnb_mock_rates()
        self.pay("hosted:10k-m")
        subscription = self.service.subscription_set.get()
        subscription.enabled = False
        subscription.expires = timezone.now() - timedelta(days=20)
        subscription.save(update_fields=["enabled", "expires"])
        invoice = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        self.assertEqual(list(subscription.get_renewal_invoices()), [invoice])
        with patch(
            "weblate_web.models.timezone.now",
            return_value=timezone.now() + timedelta(days=2),
        ):
            self.assertEqual(list(subscription.get_renewal_invoices()), [])
            self.client.force_login(self.owner)
            response = self.client.post(
                reverse("subscription-pay", kwargs={"pk": subscription.pk})
            )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(invoice.draft_payment_set.exists())
        self.assertEqual(Payment.objects.filter(state=Payment.NEW).count(), 1)

    @override("en")
    @responses.activate
    def test_terminated_renewal_waits_for_accepted_old_invoice(self) -> None:
        cnb_mock_rates()
        self.pay("hosted:10k-m")
        subscription = self.service.subscription_set.get()
        subscription.enabled = False
        subscription.expires = timezone.now() - timedelta(days=20)
        subscription.save(update_fields=["enabled", "expires"])
        invoice = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        payment = invoice.create_payment(recurring="m")
        payment.paid_invoice = invoice
        payment.state = Payment.ACCEPTED
        payment.save(update_fields=["paid_invoice", "state"])
        with patch(
            "weblate_web.models.timezone.now",
            return_value=timezone.now() + timedelta(days=2),
        ):
            self.assertTrue(subscription.has_accepted_renewal_payment())

    @override("en")
    @responses.activate
    def test_legacy_month_end_renewal_invoice_is_reused(self) -> None:
        self.use_website_billing()
        cnb_mock_rates()
        self.pay("hosted:10k-m")
        subscription = self.service.subscription_set.get()
        subscription.expires = datetime(2028, 1, 31, 12, tzinfo=UTC)
        subscription.save(update_fields=["expires"])
        invoice = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        item = invoice.invoiceitem_set.get()
        item.end_date = timezone.localdate(
            subscription.expires + timedelta(days=1) + relativedelta(months=1)
        )
        item.save(update_fields=["end_date"])
        self.assertEqual(list(subscription.get_renewal_invoices()), [invoice])
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("subscription-pay", kwargs={"pk": subscription.pk})
        )
        self.assertRedirects(
            response,
            reverse("invoice-pay", kwargs={"pk": invoice.pk}),
            fetch_redirect_response=False,
        )
        self.assertFalse(invoice.draft_payment_set.exists())

    @override("en")
    def test_unassociated_shared_service_has_no_legacy_plan_link(self) -> None:
        self.pay("hosted:10k-m")
        self.client.force_login(self.owner)
        url = reverse("user")
        self.assertContains(self.client.get(url), "billing=42")
        self.service.hosted_billing = None
        self.service.save(update_fields=["hosted_billing"])
        response = self.client.get(url)
        self.assertNotContains(response, "Change plan")
        self.assertNotContains(response, "create/billing/?billing=")

    def test_terminated_renewal_starts_new_period(self) -> None:
        for category, name in (
            (ServiceCategory.SHARED, "hosted:10k-m"),
            (ServiceCategory.DEDICATED, "dedicated:test-m"),
        ):
            with self.subTest(category=category):
                if category == ServiceCategory.DEDICATED:
                    Package.objects.create(
                        name=name,
                        verbose=name,
                        price=47,
                        category=category,
                    )
                service = Service.objects.create(customer=self.customer)
                self.pay(name, service=service)
                subscription = service.subscription_set.get()
                subscription.enabled = False
                subscription.expires = timezone.now() - timedelta(days=20)
                subscription.save(update_fields=["enabled", "expires"])
                renewal = Payment.objects.create(
                    customer=self.customer,
                    amount=47,
                    description="Renewal after termination",
                    recurring="m",
                    extra={"subscription": subscription.pk},
                    state=Payment.ACCEPTED,
                )
                process_payment(renewal)
                renewal.refresh_from_db()
                subscription.refresh_from_db()
                self.assertTrue(subscription.enabled)
                self.assertEqual(renewal.start, timezone.localdate())
                self.assertEqual(
                    timezone.localdate(subscription.expires),
                    timezone.localdate() + relativedelta(months=1),
                )

    def test_terminated_purchase_starts_new_period(self) -> None:
        self.pay("hosted:10k-m")
        subscription = self.service.subscription_set.get()
        subscription.enabled = False
        subscription.expires = timezone.now() - timedelta(days=20)
        subscription.save(update_fields=["enabled", "expires"])
        purchase = self.pay("hosted:10k-m")
        subscription.refresh_from_db()
        self.assertTrue(subscription.enabled)
        self.assertEqual(purchase.start, timezone.localdate())
        self.assertEqual(
            timezone.localdate(subscription.expires),
            timezone.localdate() + relativedelta(months=1),
        )

    def test_yearly_switch_applies_only_after_payment(self) -> None:
        self.use_website_billing()
        self.pay("hosted:10k-m")
        subscription = self.service.subscription_set.get()
        initial_expiry = subscription.expires
        yearly = Package.objects.get(name="hosted:10k")
        self.client.force_login(self.owner)
        with override("en"):
            response = self.client.post(
                reverse("subscription-pay", kwargs={"pk": subscription.pk}),
                {"switch_yearly": 1},
            )
        self.assertEqual(response.status_code, 302)
        payment = Payment.objects.get(state=Payment.NEW)
        self.assertEqual(cast("Invoice", payment.draft_invoice).get_package(), yearly)
        subscription.refresh_from_db()
        self.assertEqual(subscription.package.name, "hosted:10k-m")
        self.assertEqual(subscription.expires, initial_expiry)
        payment.state = Payment.ACCEPTED
        payment.save(update_fields=["state"])
        process_payment(payment)
        subscription.refresh_from_db()
        self.assertEqual(subscription.package, yearly)
        self.assertEqual(subscription.expires, initial_expiry + relativedelta(years=1))
        self.assertEqual(payment.recurring, "y")

    @override("en")
    @responses.activate
    def test_accepted_yearly_switch_blocks_duplicate_renewal(self) -> None:
        self.use_website_billing()
        cnb_mock_rates()
        self.pay("hosted:10k-m")
        subscription = self.service.subscription_set.get()
        yearly = Package.objects.get(name="hosted:10k")
        invoice = subscription.create_invoice(kind=InvoiceKind.INVOICE, package=yearly)
        payment = invoice.create_payment(recurring="y")
        payment.paid_invoice = invoice
        payment.state = Payment.ACCEPTED
        payment.save(update_fields=["paid_invoice", "state"])
        self.assertTrue(subscription.has_accepted_renewal_payment())
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("subscription-pay", kwargs={"pk": subscription.pk}),
            {"switch_yearly": 1},
            follow=True,
        )
        self.assertContains(response, "awaiting processing")
        self.assertEqual(Invoice.objects.count(), 1)
        subscription.refresh_from_db()
        self.assertEqual(subscription.package.name, "hosted:10k-m")

    def test_monthly_package_without_yearly_variant(self) -> None:
        Package.objects.create(
            name="hosted:legacy-m",
            verbose="Legacy monthly package",
            price=47,
            category=ServiceCategory.SHARED,
        )
        self.pay("hosted:legacy-m")
        subscription = self.service.subscription_set.get()
        self.assertIsNone(subscription.yearly_package)
        self.assertEqual(list(subscription.get_renewal_invoices()), [])


class PaymentsTest(FakturaceTestCase):
    def setUp(self) -> None:
        super().setUp()
        fake_remote()

    def create_vat_customer(self) -> Customer:
        return Customer.objects.create(
            email="weblate@example.com",
            user_id=self.create_user().pk,
            origin=PAYMENTS_ORIGIN,
            name=TEST_CUSTOMER["name"],
            address=TEST_CUSTOMER["address"],
            city=TEST_CUSTOMER["city"],
            postcode=TEST_CUSTOMER["postcode"],
            country=TEST_CUSTOMER["country"],
            vat=TEST_CUSTOMER["vat"],
        )

    def prepare_payment(self):
        user = self.login()
        with override("en"):
            payment, url, customer_url = create_payment(user=user)
            response = self.client.get(url, follow=True)
            self.assertRedirects(response, customer_url)
            self.assertContains(response, "Please provide your billing")
            response = self.client.post(
                customer_url,
                TEST_CUSTOMER,
                follow=True,
            )
            self.assertRedirects(response, url)
            self.assertContains(response, "Test payment")
            self.assertContains(response, "€121")
            return payment, url, customer_url

    def test_view(self) -> None:
        self.prepare_payment()

    def check_payment(self, payment, state) -> None:
        fresh = Payment.objects.get(pk=payment.pk)
        self.assertEqual(fresh.state, state)

    @override_settings(PAYMENT_DEBUG=True)
    @responses.activate
    def test_pay(self) -> None:
        cnb_mock_rates()
        payment, url, _dummy = self.prepare_payment()
        response = self.client.post(url, {"method": "pay"})
        self.assertRedirects(
            response,
            f"/en/donate/process/?payment={payment.pk}",
            fetch_redirect_response=False,
        )
        self.check_payment(payment, Payment.ACCEPTED)

        self.login()

        invoice_url = reverse("user-invoice", kwargs={"pk": payment.pk})
        response = self.client.get(invoice_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"], "application/pdf")

        response = self.client.get(f"{invoice_url}?receipt=1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"], "application/pdf")

        response = self.client.get(
            reverse("user-invoice-xml", kwargs={"pk": payment.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"], "application/xml")
        invoice = Payment.objects.get(pk=payment.pk).paid_invoice
        assert invoice is not None
        self.assertEqual(
            b"".join(cast("FileResponse", response)),
            invoice.en_16931_xml_path.read_bytes(),
        )

    def test_user_invoice_denies_other_payment_customer(self) -> None:
        user = self.create_user()
        other_user = User.objects.create_user(
            username="otheruser",
            email="other@example.com",
        )
        customer = Customer.objects.create(
            email="weblate@example.com",
            user_id=user.pk,
            origin=PAYMENTS_ORIGIN,
            name=TEST_CUSTOMER["name"],
            address=TEST_CUSTOMER["address"],
            city=TEST_CUSTOMER["city"],
            postcode=TEST_CUSTOMER["postcode"],
            country=TEST_CUSTOMER["country"],
        )
        customer.owners.add(user)
        invoice = Invoice.objects.create(
            customer=customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            vat_rate=21,
        )
        payment = Payment.objects.create(
            customer=customer,
            amount=100,
            description="Test payment",
            backend="pay",
            recurring="",
            state=Payment.ACCEPTED,
            paid_invoice=invoice,
        )

        self.client.force_login(other_user)
        for route in ("user-invoice", "user-invoice-xml"):
            with self.subTest(route=route):
                response = self.client.get(reverse(route, kwargs={"pk": payment.pk}))
                self.assertEqual(response.status_code, 404)

    def test_user_invoice_denies_other_pending_payment_customer(self) -> None:
        user = self.create_user()
        other_user = User.objects.create_user(
            username="otheruser",
            email="other@example.com",
        )
        customer = Customer.objects.create(
            email="weblate@example.com",
            user_id=user.pk,
            origin=PAYMENTS_ORIGIN,
            name=TEST_CUSTOMER["name"],
            address=TEST_CUSTOMER["address"],
            city=TEST_CUSTOMER["city"],
            postcode=TEST_CUSTOMER["postcode"],
            country=TEST_CUSTOMER["country"],
        )
        customer.owners.add(user)
        invoice = Invoice.objects.create(
            customer=customer,
            kind=InvoiceKind.PROFORMA,
            category=ServiceCategory.HOSTING,
            vat_rate=21,
        )
        payment = Payment.objects.create(
            customer=customer,
            amount=100,
            description="Test payment",
            backend="pay",
            recurring="",
            state=Payment.PENDING,
            draft_invoice=invoice,
        )

        self.client.force_login(other_user)
        response = self.client.get(reverse("user-invoice", kwargs={"pk": payment.pk}))
        self.assertEqual(response.status_code, 404)

    @override("en")
    def test_pending_payment_only_shows_invoice_links_to_authorized_users(self) -> None:
        owner = self.create_user()
        service_owner = User.objects.create_user(username="service-owner")
        other_user = User.objects.create_user(username="unrelated")
        customer = Customer.objects.create(user_id=owner.pk, origin=HOSTED_ORIGIN)
        customer.owners.add(owner)
        service_customer = Customer.objects.create(
            user_id=service_owner.pk, origin=HOSTED_ORIGIN
        )
        service_customer.owners.add(service_owner)
        Package.objects.get_or_create(name="community", defaults={"price": 0})
        service = Service.objects.create(customer=service_customer)
        invoice = Invoice.objects.create(
            customer=customer,
            kind=InvoiceKind.PROFORMA,
            category=ServiceCategory.HOSTING,
        )
        payment = Payment.objects.create(
            customer=customer,
            amount=100,
            backend="fio-bank",
            state=Payment.PENDING,
            draft_invoice=invoice,
        )
        Subscription.objects.create(
            service=service,
            payment=payment,
            package=Package.objects.create(name="pending-test", price=100),
            expires=timezone.now(),
        )
        with (
            TemporaryDirectory() as directory,
            override_settings(INVOICES_PATH=Path(directory)),
        ):
            invoice.en_16931_xml_path.write_bytes(b"<invoice />")
            for user, authorized in (
                (None, False),
                (other_user, False),
                (owner, True),
                (service_owner, True),
            ):
                with self.subTest(user=user):
                    if user is not None:
                        self.client.force_login(user)
                    response = self.client.get(payment.get_complete_url())
                    self.assertContains(response, "Payment Instructions")
                    for route in ("user-invoice", "user-invoice-xml"):
                        href = reverse(route, args=[payment.pk])
                        if authorized:
                            self.assertContains(response, f'href="{href}"')
                        else:
                            self.assertNotContains(response, f'href="{href}"')

    def test_staff_invoice_requires_permission(self) -> None:
        user = self.login()
        user.is_staff = True
        user.save(update_fields=["is_staff"])
        invoice = Invoice.objects.create(
            customer=self.create_vat_customer(),
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            vat_rate=21,
        )
        url = reverse("invoice-pdf", kwargs={"pk": invoice.pk})

        for suffix in ("", "?receipt=1"):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.client.get(url + suffix).status_code, 403)
        xml_url = reverse("invoice-xml", kwargs={"pk": invoice.pk})
        self.assertEqual(self.client.get(xml_url).status_code, 403)

        user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="invoices", codename="view_invoice"
            )
        )
        with patch("pathlib.Path.open", return_value=BytesIO(b"%PDF-invoice")):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(cast("FileResponse", response)), b"%PDF-invoice")
        with patch("pathlib.Path.open", return_value=BytesIO(b"<invoice />")):
            response = self.client.get(xml_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(cast("FileResponse", response)), b"<invoice />")
        with patch("pathlib.Path.open", side_effect=FileNotFoundError):
            self.assertEqual(self.client.get(xml_url).status_code, 404)

    def test_staff_agreement_requires_permission_or_ownership(self) -> None:
        user = self.login()
        user.is_staff = True
        user.save(update_fields=["is_staff"])
        customer = self.create_vat_customer()
        with patch.object(Agreement, "generate_files"):
            agreement = Agreement.objects.create(customer=customer)
        url = reverse("agreement-download", kwargs={"pk": agreement.pk})

        self.assertEqual(self.client.get(url).status_code, 404)

        customer.owners.add(user)
        with patch("pathlib.Path.open", return_value=BytesIO(b"%PDF-agreement")):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(cast("FileResponse", response)), b"%PDF-agreement")

        customer.owners.clear()
        user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="invoices", codename="view_invoice"
            )
        )
        with patch("pathlib.Path.open", return_value=BytesIO(b"%PDF-agreement")):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(cast("FileResponse", response)), b"%PDF-agreement")

    def test_staff_receipt_unpaid_invoice_404(self) -> None:
        user = self.create_user()
        user.is_staff = True
        user.save(update_fields=["is_staff"])
        user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="invoices", codename="view_invoice"
            )
        )
        self.client.force_login(user)
        customer = Customer.objects.create(
            email="weblate@example.com",
            user_id=user.pk,
            origin=PAYMENTS_ORIGIN,
            name=TEST_CUSTOMER["name"],
            address=TEST_CUSTOMER["address"],
            city=TEST_CUSTOMER["city"],
            postcode=TEST_CUSTOMER["postcode"],
            country=TEST_CUSTOMER["country"],
        )
        invoice = Invoice.objects.create(
            customer=customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            vat_rate=21,
        )

        response = self.client.get(
            reverse("invoice-pdf", kwargs={"pk": invoice.pk}) + "?receipt=1"
        )
        self.assertEqual(response.status_code, 404)

    def test_staff_receipt_oserror_404(self) -> None:
        user = self.create_user()
        user.is_staff = True
        user.save(update_fields=["is_staff"])
        user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="invoices", codename="view_invoice"
            )
        )
        self.client.force_login(user)
        customer = Customer.objects.create(
            email="weblate@example.com",
            user_id=user.pk,
            origin=PAYMENTS_ORIGIN,
            name=TEST_CUSTOMER["name"],
            address=TEST_CUSTOMER["address"],
            city=TEST_CUSTOMER["city"],
            postcode=TEST_CUSTOMER["postcode"],
            country=TEST_CUSTOMER["country"],
        )
        invoice = Invoice.objects.create(
            customer=customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            vat_rate=21,
        )
        Payment.objects.create(
            customer=customer,
            amount=100,
            description="Test payment",
            backend="pay",
            recurring="",
            state=Payment.ACCEPTED,
            paid_invoice=invoice,
        )

        with patch("pathlib.Path.open", side_effect=OSError("cannot open")):
            response = self.client.get(
                reverse("invoice-pdf", kwargs={"pk": invoice.pk}) + "?receipt=1"
            )
        self.assertEqual(response.status_code, 404)

    def test_staff_receipt_valueerror_404(self) -> None:
        user = self.create_user()
        user.is_staff = True
        user.save(update_fields=["is_staff"])
        user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="invoices", codename="view_invoice"
            )
        )
        self.client.force_login(user)
        customer = Customer.objects.create(
            email="weblate@example.com",
            user_id=user.pk,
            origin=PAYMENTS_ORIGIN,
            name=TEST_CUSTOMER["name"],
            address=TEST_CUSTOMER["address"],
            city=TEST_CUSTOMER["city"],
            postcode=TEST_CUSTOMER["postcode"],
            country=TEST_CUSTOMER["country"],
        )
        invoice = Invoice.objects.create(
            customer=customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            vat_rate=21,
        )
        Payment.objects.create(
            customer=customer,
            amount=100,
            description="Test payment",
            backend="pay",
            recurring="",
            state=Payment.ACCEPTED,
            paid_invoice=invoice,
        )

        with patch(
            "weblate_web.invoices.models.Invoice.receipt_filename",
            new_callable=PropertyMock,
            side_effect=ValueError("no receipt"),
        ):
            response = self.client.get(
                reverse("invoice-pdf", kwargs={"pk": invoice.pk}) + "?receipt=1"
            )
        self.assertEqual(response.status_code, 404)

    @responses.activate
    def test_paid_receipt_missing_file_404(self) -> None:
        cnb_mock_rates()
        user = self.login()
        customer = Customer.objects.create(
            email="weblate@example.com",
            user_id=user.pk,
            origin=PAYMENTS_ORIGIN,
            name=TEST_CUSTOMER["name"],
            address=TEST_CUSTOMER["address"],
            city=TEST_CUSTOMER["city"],
            postcode=TEST_CUSTOMER["postcode"],
            country=TEST_CUSTOMER["country"],
        )
        invoice = Invoice.objects.create(
            customer=customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            vat_rate=21,
        )
        invoice.invoiceitem_set.create(description="Test item", unit_price=100)
        invoice.generate_files()
        payment = Payment.objects.create(
            customer=customer,
            amount=100,
            description="Test payment",
            backend="pay",
            recurring="",
            state=Payment.ACCEPTED,
            paid_invoice=invoice,
        )
        paid_invoice = payment.paid_invoice
        self.assertIsNotNone(paid_invoice)
        paid_invoice = cast("Invoice", paid_invoice)
        self.assertTrue(paid_invoice.is_paid)
        paid_invoice.receipt_path.unlink(missing_ok=True)

        response = self.client.get(
            reverse("user-invoice", kwargs={"pk": payment.pk}) + "?receipt=1"
        )
        self.assertEqual(response.status_code, 404)

    def test_user_receipt_unpaid_paid_invoice_404(self) -> None:
        user = self.login()
        customer = Customer.objects.create(
            email="weblate@example.com",
            user_id=user.pk,
            origin=PAYMENTS_ORIGIN,
            name=TEST_CUSTOMER["name"],
            address=TEST_CUSTOMER["address"],
            city=TEST_CUSTOMER["city"],
            postcode=TEST_CUSTOMER["postcode"],
            country=TEST_CUSTOMER["country"],
        )
        invoice = Invoice.objects.create(
            customer=customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            vat_rate=21,
        )
        payment = Payment.objects.create(
            customer=customer,
            amount=100,
            description="Test payment",
            backend="pay",
            recurring="",
            state=Payment.ACCEPTED,
            paid_invoice=invoice,
        )

        with patch(
            "weblate_web.invoices.models.Invoice.is_paid",
            new_callable=PropertyMock,
            return_value=False,
        ):
            response = self.client.get(
                reverse("user-invoice", kwargs={"pk": payment.pk}) + "?receipt=1"
            )
        self.assertEqual(response.status_code, 404)

    def test_user_receipt_valueerror_404(self) -> None:
        user = self.login()
        customer = Customer.objects.create(
            email="weblate@example.com",
            user_id=user.pk,
            origin=PAYMENTS_ORIGIN,
            name=TEST_CUSTOMER["name"],
            address=TEST_CUSTOMER["address"],
            city=TEST_CUSTOMER["city"],
            postcode=TEST_CUSTOMER["postcode"],
            country=TEST_CUSTOMER["country"],
        )
        invoice = Invoice.objects.create(
            customer=customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.HOSTING,
            vat_rate=21,
        )
        payment = Payment.objects.create(
            customer=customer,
            amount=100,
            description="Test payment",
            backend="pay",
            recurring="",
            state=Payment.ACCEPTED,
            paid_invoice=invoice,
        )

        with patch(
            "weblate_web.invoices.models.Invoice.receipt_filename",
            new_callable=PropertyMock,
            side_effect=ValueError("no receipt"),
        ):
            response = self.client.get(
                reverse("user-invoice", kwargs={"pk": payment.pk}) + "?receipt=1"
            )
        self.assertEqual(response.status_code, 404)

    @responses.activate
    def test_invalid_vat(self) -> None:
        mock_vies(valid=False)
        cnb_mock_rates()
        payment, url, customer_url = self.prepare_payment()
        # Inject invalid VAT
        customer = Customer.objects.get(pk=payment.customer.pk)
        customer.vat = "CZ8003280317"
        customer.save()

        response = self.client.get(url, follow=True)
        self.assertRedirects(response, customer_url)
        self.assertContains(response, "The VAT ID is no longer valid")

    @responses.activate
    def test_prefetch_vat(self) -> None:
        mock_vies(valid=True)
        cnb_mock_rates()
        self.prepare_payment()
        call_command("background_vat")

    def test_prefetch_vat_filtering(self) -> None:
        now = timezone.now()
        never_validated = self.create_vat_customer()
        due = self.create_vat_customer()
        recent = self.create_vat_customer()
        Customer.objects.filter(pk=never_validated.pk).update(
            vat_validated=None,
            vat_validation_state=Customer.VatValidationState.UNKNOWN,
            vat_validation_error={},
        )
        Customer.objects.filter(pk=due.pk).update(
            vat_validated=now - timedelta(days=VAT_VALIDITY_DAYS - 2, minutes=1),
            vat_validation_state=Customer.VatValidationState.VALID,
        )
        Customer.objects.filter(pk=recent.pk).update(
            vat_validated=now,
            vat_validation_state=Customer.VatValidationState.VALID,
        )

        with patch.object(
            Customer, "prepayment_validation", autospec=True
        ) as prepayment_validation:
            fetch_vat_info(delay=0)

        self.assertEqual(
            {call.args[0].pk for call in prepayment_validation.call_args_list},
            {never_validated.pk, due.pk},
        )
        self.assertTrue(
            all(
                call.kwargs == {"automated": True, "force": True}
                for call in prepayment_validation.call_args_list
            )
        )

    def test_prefetch_vat_all(self) -> None:
        recent = self.create_vat_customer()

        with patch.object(
            Customer, "prepayment_validation", autospec=True
        ) as prepayment_validation:
            fetch_vat_info(fetch_all=True, delay=0)

        self.assertEqual(
            {call.args[0].pk for call in prepayment_validation.call_args_list},
            {recent.pk},
        )
        self.assertEqual(
            prepayment_validation.call_args.kwargs,
            {"automated": True, "force": True},
        )

    def test_background_vat_silences_vies_and_zeep_logs(self) -> None:
        def noisy_fetch(*, fetch_all: bool, delay: int) -> None:
            logging.getLogger("vies").error("MS_MAX_CONCURRENT_REQ")
            logging.getLogger("zeep.wsdl.bindings.soap").warning(
                "Forcing soap:address location to HTTPS"
            )

        with (
            patch(
                "weblate_web.management.commands.background_vat.fetch_vat_info",
                side_effect=noisy_fetch,
            ),
            self.assertNoLogs(level="WARNING"),
        ):
            call_command("background_vat", delay=0)

    def test_background_vat_restores_loggers_after_failure(self) -> None:
        vies_logger = logging.getLogger("vies")
        zeep_logger = logging.getLogger("zeep")
        original_configuration = (
            list(vies_logger.handlers),
            vies_logger.propagate,
            list(zeep_logger.handlers),
            zeep_logger.propagate,
        )

        with (
            patch(
                "weblate_web.management.commands.background_vat.fetch_vat_info",
                side_effect=RuntimeError("Unexpected failure"),
            ),
            self.assertRaises(RuntimeError),
        ):
            call_command("background_vat", delay=0)

        self.assertEqual(
            (
                vies_logger.handlers,
                vies_logger.propagate,
                zeep_logger.handlers,
                zeep_logger.propagate,
            ),
            original_configuration,
        )

    def test_prefetch_vat_transient_errors_retry_without_interaction(self) -> None:
        customer = self.create_vat_customer()
        original_validation = timezone.now() - timedelta(days=VAT_VALIDITY_DAYS)
        Customer.objects.filter(pk=customer.pk).update(
            vat_validated=original_validation,
            vat_validation_state=Customer.VatValidationState.VALID,
            vat_validation_error={},
        )
        error = ValidationError("Temporary VIES failure", code="other:Error: TIMEOUT")

        with patch(
            "weblate_web.payments.models.validate_vatin", side_effect=error
        ) as validate:
            for _attempt in range(2):
                fetch_vat_info(delay=0)

        customer.refresh_from_db()
        self.assertEqual(customer.vat_validated, original_validation)
        self.assertEqual(
            customer.vat_validation_state, Customer.VatValidationState.VALID
        )
        self.assertEqual(customer.vat_validation_error, {})
        self.assertEqual(customer.interaction_set.count(), 0)
        self.assertEqual(validate.call_count, 2)

    def test_prefetch_vat_invalid_errors_store_state_without_interaction(self) -> None:
        customer = self.create_vat_customer()
        Customer.objects.filter(pk=customer.pk).update(
            vat_validated=None,
            vat_validation_state=Customer.VatValidationState.UNKNOWN,
            vat_validation_error={},
        )
        error = ValidationError("Invalid VAT", code="Invalid VAT")

        with patch(
            "weblate_web.payments.models.validate_vatin", side_effect=error
        ) as validate:
            fetch_vat_info(delay=0)
            fetch_vat_info(delay=0)
            fetch_vat_info(fetch_all=True, delay=0)

        customer.refresh_from_db()
        self.assertEqual(
            customer.vat_validation_state, Customer.VatValidationState.INVALID
        )
        self.assertIsNotNone(customer.vat_validated)
        self.assertEqual(
            customer.vat_validation_error,
            {
                "vat": str(customer.vat),
                "code": "Invalid VAT",
                "message": "Invalid VAT",
            },
        )
        self.assertEqual(customer.interaction_set.count(), 0)
        self.assertEqual(validate.call_count, 2)

    def test_prefetch_vat_valid_to_invalid_creates_interaction(self) -> None:
        customer = self.create_vat_customer()
        Customer.objects.filter(pk=customer.pk).update(
            vat_validated=timezone.now() - timedelta(days=VAT_VALIDITY_DAYS),
            vat_validation_state=Customer.VatValidationState.VALID,
            vat_validation_error={},
        )

        with patch(
            "weblate_web.payments.models.validate_vatin",
            side_effect=ValidationError("Invalid VAT", code="Invalid VAT"),
        ):
            fetch_vat_info(delay=0)

        self.assertEqual(customer.interaction_set.count(), 1)
        interaction = customer.interaction_set.get()
        self.assertEqual(interaction.details["vat"], str(customer.vat))
        self.assertEqual(interaction.details["code"], "Invalid VAT")
        self.assertEqual(interaction.details["message"], "Invalid VAT")
        self.assertTrue(interaction.details["automated"])

    def test_manual_vat_validation_retries_recent_invalid_state(self) -> None:
        customer = self.create_vat_customer()
        Customer.objects.filter(pk=customer.pk).update(
            vat_validated=timezone.now(),
            vat_validation_state=Customer.VatValidationState.INVALID,
            vat_validation_error={
                "vat": str(customer.vat),
                "code": "Invalid VAT",
                "message": "Invalid VAT",
            },
        )
        customer.refresh_from_db()

        with patch("weblate_web.payments.models.validate_vatin") as validate:
            customer.prepayment_validation()

        self.assertEqual(validate.call_count, 1)
        self.assertEqual(validate.call_args.kwargs, {"force": True})
        customer.refresh_from_db()
        self.assertEqual(
            customer.vat_validation_state, Customer.VatValidationState.VALID
        )
        self.assertIsNotNone(customer.vat_validated)
        self.assertEqual(customer.vat_validation_error, {})

    @override_settings(PAYMENT_DEBUG=True)
    def test_reject(self) -> None:
        payment, url, _dummy = self.prepare_payment()
        response = self.client.post(url, {"method": "reject"})
        self.assertRedirects(
            response,
            f"/en/donate/process/?payment={payment.pk}",
            fetch_redirect_response=False,
        )
        self.check_payment(payment, Payment.REJECTED)

        self.login()
        response = self.client.get(reverse("user-invoice", kwargs={"pk": payment.pk}))
        self.assertEqual(response.status_code, 404)

    @override_settings(PAYMENT_DEBUG=True)
    def test_pending(self) -> None:
        payment, url, _dummy = self.prepare_payment()
        response = self.client.post(url, {"method": "pending"})
        complete_url = reverse("payment-complete", kwargs={"pk": payment.pk})
        self.assertRedirects(
            response,
            f"https://cihar.com/?url=http://localhost:1234{complete_url}",
            fetch_redirect_response=False,
        )
        self.check_payment(payment, Payment.PENDING)
        response = self.client.get(complete_url)
        self.assertRedirects(
            response,
            f"/en/donate/process/?payment={payment.pk}",
            fetch_redirect_response=False,
        )
        self.check_payment(payment, Payment.ACCEPTED)


class PaymentTest(FakturaceTestCase):
    def setUp(self) -> None:
        super().setUp()
        fake_remote()

    def test_donate_page(self) -> None:
        response = self.client.get("/en/donate/")
        self.assertContains(response, "/donate/new/")
        self.login()

        # Check rewards on page
        response = self.client.get("/en/donate/new/")
        self.assertContains(response, "list of supporters")
        self.assertContains(response, f"From {price_format(REWARD_LEVELS[1])}")
        self.assertContains(response, f"From {price_format(REWARD_LEVELS[2])}")
        self.assertContains(response, f"From {price_format(REWARD_LEVELS[3])}")
        self.assertContains(response, "Any amount")
        self.assertContains(response, f'data-amount="{REWARD_LEVELS[1]}"')
        self.assertContains(response, f'data-amount="{REWARD_LEVELS[2]}"')
        self.assertContains(response, f'data-amount="{REWARD_LEVELS[3]}"')
        self.assertContains(response, 'data-reward-input="reward-1"')
        self.assertNotContains(response, 'class="close"')

    @override("en")
    @responses.activate
    def test_subscription_creation_requires_confirmed_post(self) -> None:
        cnb_mock_rates()
        user = self.create_user()
        package = Package.objects.create(
            name="backup", verbose="Weblate backup service (yearly)", price=300
        )
        url = reverse("subscription-new")
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(user)

        response = csrf_client.get(url, {"plan": package.name})
        self.assertContains(response, "Continue to payment")
        self.assertContains(response, 'name="plan" value="backup"')
        self.assertFalse(Customer.objects.exists())
        self.assertFalse(Invoice.objects.exists())
        self.assertFalse(Payment.objects.exists())

        response = csrf_client.post(url, {"plan": package.name})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Customer.objects.exists())
        self.assertFalse(Invoice.objects.exists())
        self.assertFalse(Payment.objects.exists())

        response = csrf_client.post(
            f"{url}?plan=basic",
            {"plan": package.name},
            HTTP_X_CSRFTOKEN=csrf_client.cookies["csrftoken"].value,
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Customer.objects.count(), 1)
        self.assertEqual(Invoice.objects.count(), 1)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(Payment.objects.get().extra["subscription"], package.name)

    @responses.activate
    def test_subscription_post_preserves_plan_through_login(self) -> None:
        cnb_mock_rates()
        self.create_packages()
        user = self.create_user()
        csrf_client = Client(enforce_csrf_checks=True)

        response = csrf_client.get("/en/support/")
        self.assertContains(response, 'action="/en/subscription/new/?plan=basic"')
        url = "/en/subscription/new/?plan=basic"
        token = csrf_client.cookies["csrftoken"].value
        response = csrf_client.post(url, {"plan": "basic"}, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 302)
        next_url = parse_qs(urlsplit(response.headers["Location"]).query)["next"][0]
        self.assertEqual(next_url, url)
        self.assertFalse(Payment.objects.exists())

        csrf_client.force_login(user)
        response = csrf_client.get(next_url)
        self.assertContains(response, "Confirm your purchase")
        self.assertContains(response, 'name="plan" value="basic"')
        self.assertFalse(Payment.objects.exists())

        response = csrf_client.post(next_url, {"plan": "basic"}, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Payment.objects.count(), 1)

    def test_fosdem_creation_requires_confirmed_post(self) -> None:
        self.check_conference_creation("FOSDEM", 30)

    def test_fost_creation_requires_confirmed_post(self) -> None:
        self.check_conference_creation("FOST", 33)

    def check_conference_creation(self, event: str, amount: int) -> None:
        url = reverse(f"{event.lower()}-donate")
        csrf_client = Client(enforce_csrf_checks=True)

        response = csrf_client.get(url)
        self.assertContains(response, f"Confirm your {event} donation")
        self.assertContains(response, f'name="amount" value="{amount}"')
        self.assertFalse(Customer.objects.exists())
        self.assertFalse(Payment.objects.exists())

        response = csrf_client.post(url, {"amount": amount})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Customer.objects.exists())
        self.assertFalse(Payment.objects.exists())

        response = csrf_client.post(
            url,
            {"amount": amount},
            HTTP_X_CSRFTOKEN=csrf_client.cookies["csrftoken"].value,
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Customer.objects.count(), 1)
        payment = Payment.objects.get()
        self.assertEqual(payment.amount, amount)
        self.assertTrue(payment.amount_fixed)
        self.assertEqual(payment.get_currency_display(), "EUR")
        self.assertEqual(payment.description, f"{event} donation")

    def test_legacy_fosdem_donation_redirect(self) -> None:
        for old_url in ("/fr/fosdem/donate/", "/fosdem/donate/"):
            with self.subTest(url=old_url):
                response = self.client.get(
                    old_url, {"amount": 50}, headers={"accept-language": "fr"}
                )
                self.assertRedirects(
                    response,
                    "/fr/donate/events/fosdem/?amount=50",
                    status_code=308,
                    fetch_redirect_response=False,
                )
        self.assertFalse(Payment.objects.exists())

        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.get("/en/donate/events/fosdem/")
        response = csrf_client.post(
            "/en/fosdem/donate/?amount=30",
            {"amount": 50},
            follow=True,
            HTTP_X_CSRFTOKEN=csrf_client.cookies["csrftoken"].value,
        )
        self.assertEqual(
            response.redirect_chain[0], ("/en/donate/events/fosdem/?amount=30", 308)
        )
        self.assertEqual(Payment.objects.get().amount, 50)
        self.assertEqual(Customer.objects.count(), 1)

    def test_conference_donation_display_windows(self) -> None:
        cases: tuple[tuple[datetime, dict[str, tuple[int, ...]]], ...] = (
            (datetime(2026, 11, 30, 22, 59, tzinfo=UTC), {}),
            (datetime(2026, 11, 30, 23, tzinfo=UTC), {"fost": (33,)}),
            (datetime(2026, 12, 3, 22, 59, tzinfo=UTC), {"fost": (33,)}),
            (datetime(2026, 12, 3, 23, tzinfo=UTC), {}),
            (datetime(2027, 1, 27, 22, 59, tzinfo=UTC), {}),
            (datetime(2027, 1, 27, 23, tzinfo=UTC), {"fosdem": (30, 50)}),
            (datetime(2027, 2, 1, 22, 59, tzinfo=UTC), {"fosdem": (30, 50)}),
            (datetime(2027, 2, 1, 23, tzinfo=UTC), {}),
        )
        for now, expected in cases:
            with (
                self.subTest(now=now),
                patch("django.utils.timezone.now", return_value=now),
            ):
                response = self.client.get("/en/donate/")
                for event in ("fost", "fosdem"):
                    url = reverse(f"{event}-donate")
                    offers = expected.get(event, ())
                    self.assertContains(response, f'action="{url}"', count=len(offers))
                    for amount in offers:
                        self.assertContains(response, f'name="amount" value="{amount}"')
                    if not offers:
                        self.assertEqual(self.client.get(url).status_code, 200)

    def test_creation_inputs_and_ownership(self) -> None:
        subscription_url = "/en/subscription/new/"
        package = Package.objects.create(name="backup", verbose="Backup", price=300)

        response = self.client.get(subscription_url, {"plan": package.name})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].startswith(settings.LOGIN_URL))
        self.assertIn("plan%3Dbackup", response.headers["Location"])
        self.login()
        self.assertRedirects(
            self.client.get(subscription_url, {"plan": "missing"}),
            "/en/support/",
        )
        self.assertEqual(
            self.client.get(
                subscription_url, {"plan": package.name, "service": "9999"}
            ).status_code,
            404,
        )
        for event in ("fosdem", "fost"):
            url = reverse(f"{event}-donate")
            for amount in ("invalid", "4", "101"):
                with self.subTest(event=event, amount=amount):
                    self.assertEqual(
                        self.client.get(url, {"amount": amount}).status_code, 400
                    )
                    self.assertEqual(
                        self.client.post(url, {"amount": amount}).status_code, 400
                    )
        self.assertFalse(Customer.objects.exists())
        self.assertFalse(Invoice.objects.exists())
        self.assertFalse(Payment.objects.exists())

    def test_manual_backend_not_offered(self) -> None:
        customer = Customer.objects.create(
            name="Test Customer",
            address="Test address",
            city="Test City",
            postcode="12345",
            country="CZ",
            origin=PAYMENTS_ORIGIN,
            user_id=-1,
        )
        payment = Payment.objects.create(
            customer=customer,
            amount=100,
            description="Test payment",
        )

        response = self.client.get(f"/en/payment/{payment.pk}/")

        self.assertContains(response, "Please choose payment method")
        self.assertNotContains(response, 'value="manual"')
        self.assertNotContains(response, "pay-manual")
        self.assertNotContains(response, "Manual payment")

    @override_settings(**THEPAY2_MOCK_SETTINGS, **SIGNATURE_MOCK_SETTINGS)
    @responses.activate
    def test_service_workflow_card(self) -> None:  # ruff:ignore[too-many-statements]
        self.login()
        thepay_mock_create_payment()
        Package.objects.create(name="community", verbose="Community support", price=0)
        Package.objects.create(name="extended", verbose="Extended support", price=42)
        response = self.client.post(
            "/en/subscription/new/", {"plan": "extended"}, follow=True
        )
        self.assertContains(response, "Please provide your billing")
        payment = Payment.objects.all().get()
        self.assertEqual(payment.state, Payment.NEW)
        self.assertEqual(payment.amount, Decimal("50.82"))
        self.assertEqual(cast("Invoice", payment.draft_invoice).vat_rate, 21)
        customer_url = reverse("payment-customer", kwargs={"pk": payment.uuid})
        payment_url = reverse("payment", kwargs={"pk": payment.uuid})
        self.assertRedirects(response, customer_url)
        response = self.client.post(customer_url, TEST_CUSTOMER, follow=True)
        self.assertContains(response, "Please choose payment method")
        self.assertContains(response, "€50.82")
        self.assertContains(response, "(including VAT)")
        response = self.client.post(payment_url, {"method": "thepay2-card"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith("https://gate.thepay.cz/"))  # type: ignore[attr-defined]

        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.PENDING)

        # Perform the payment
        thepay_mock_payment(payment.pk)

        # Back to our web
        response = self.client.get(payment.get_complete_url(), follow=True)
        self.assertRedirects(response, "/en/user/")
        self.assertContains(response, "Thank you for your subscription")
        self.assert_notifications(
            "Your payment on weblate.org", "Your new subscription on weblate.org"
        )

        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.PROCESSED)
        self.assertEqual(cast("Invoice", payment.paid_invoice).vat_rate, 21)

        subscription_count = Subscription.objects.count()
        response = self.client.get(
            reverse("donate-process"), {"payment": str(payment.pk)}
        )
        self.assertRedirects(response, reverse("user"))
        self.assertEqual(Subscription.objects.count(), subscription_count)
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.PROCESSED)

        # Edit customer info
        customer = Customer.objects.get()
        self.assertEqual(customer.name, TEST_CUSTOMER["name"])
        edit_customer = TEST_CUSTOMER.copy()
        edit_customer["name"] = "Test Customer"
        response = self.client.post(
            reverse("edit-customer", kwargs={"pk": customer.pk}),
            edit_customer,
            follow=True,
        )
        self.assertRedirects(response, reverse("user"))
        customer.refresh_from_db()
        self.assertEqual(customer.name, edit_customer["name"])

        # Data processing agreements
        agreements_url = reverse("customer-agreement", kwargs={"pk": customer.pk})
        response = self.client.get(agreements_url)
        self.assertContains(response, "Weblate_Data_Processing_Agreement_Sample.pdf")
        self.assertContains(response, "Weblate_Privacy_Policy.pdf")

        # No agreement without consent
        response = self.client.post(agreements_url, follow=True)
        self.assertContains(response, "This field is required.")
        self.assertEqual(customer.agreement_set.count(), 0)

        # Create agreement
        response = self.client.post(agreements_url, {"consent": 1}, follow=True)
        self.assertRedirects(response, agreements_url)
        self.assertEqual(customer.agreement_set.count(), 1)

        # No agreement on second attempt
        response = self.client.post(agreements_url, {"consent": 1}, follow=True)
        self.assertRedirects(response, agreements_url)
        self.assertEqual(customer.agreement_set.count(), 1)

        # Download agreement
        agreement = customer.agreement_set.get()
        response = self.client.get(
            reverse("agreement-download", kwargs={"pk": agreement.pk})
        )
        self.assertEqual(response.headers["Content-Type"], "application/pdf")

        # Service should not get notifications on expiry now
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications()

        # Move expiry into past and renew
        thepay_mock_repeated_payment()
        subscription = Subscription.objects.all().get()
        subscription.expires -= timedelta(days=365)
        subscription.save(update_fields=["expires"])
        RecurringPaymentsCommand.handle_subscriptions()
        self.assert_notifications("Your payment on weblate.org")

        # Disable recurring payments
        response = self.client.post(
            reverse("subscription-disable", kwargs={"pk": subscription.pk})
        )
        self.assertRedirects(response, reverse("user"))

        # Ensure no payment is made
        subscription = Subscription.objects.all().get()
        with patch(
            "weblate_web.management.commands.recurring_payments.timezone.now",
            return_value=subscription.expires,
        ):
            RecurringPaymentsCommand.handle_subscriptions()
        self.assert_notifications("Your expired payment on weblate.org")

    def test_donation_workflow_invalid_reward(self) -> None:
        self.login()
        response = self.client.post(
            "/en/donate/new/",
            {"recurring": "y", "amount": 10, "reward": 2},
            follow=True,
        )
        self.assertContains(response, "Insufficient donation for selected reward!")

    def test_donation_reward_packages(self) -> None:
        for reward in range(4):
            package = get_donation_package(reward)
            self.assertEqual(package.name, get_donation_reward_package_name(reward))
            self.assertEqual(package.price, REWARD_LEVELS[reward])
            self.assertEqual(package.category, ServiceCategory.DONATE)
            self.assertEqual(package.donation_reward, reward)

        self.assertEqual(
            get_donation_package(0).donation_payment_description,
            "Weblate donation",
        )
        self.assertEqual(
            get_donation_package(3).donation_payment_description,
            "Weblate donation: Logo and link on the Weblate website",
        )
        package = Package.objects.create(
            name="test",
            verbose="Test package",
            price=42,
        )
        with self.assertRaises(ValueError):
            _description = package.donation_payment_description

    def test_donation_reward_edit_forms_match_package_reward(self) -> None:
        self.login()
        expected_fields = {
            1: ("donation_link_text",),
            2: ("donation_link_text", "donation_link_url"),
            3: ("donation_link_text", "donation_link_url", "donation_link_image"),
        }
        for reward, fields in expected_fields.items():
            donation = self.create_donation(reward=reward)
            with override("en"):
                response = self.client.get(
                    reverse("donate-edit", kwargs={"pk": donation.pk})
                )
            self.assertEqual(response.status_code, 200)
            content = response.content.decode()
            for field in fields:
                self.assertIn(f'name="{field}"', content)
            for field in {"donation_link_url", "donation_link_image"} - set(fields):
                self.assertNotIn(f'name="{field}"', content)

        donation = self.create_donation(reward=0)
        with override("en"):
            response = self.client.get(
                reverse("donate-edit", kwargs={"pk": donation.pk})
            )
        self.assertEqual(response.status_code, 404)

    def test_donation_workflow_card_reward(self) -> None:
        self.test_donation_workflow_card(2)

    @override_settings(**THEPAY2_MOCK_SETTINGS)
    @responses.activate
    def test_donation_workflow_card(self, reward=0) -> None:  # ruff:ignore[too-many-statements]
        self.login()
        thepay_mock_create_payment()
        response = self.client.post(
            "/en/donate/new/",
            {"recurring": "y", "amount": 1000, "reward": reward},
            follow=True,
        )
        self.assertContains(response, "Please provide your billing")
        payment = Payment.objects.all().get()
        self.assertEqual(payment.amount, 1000)
        self.assertEqual(payment.state, Payment.NEW)
        customer_url = reverse("payment-customer", kwargs={"pk": payment.uuid})
        payment_url = reverse("payment", kwargs={"pk": payment.uuid})
        self.assertRedirects(response, customer_url)
        response = self.client.post(customer_url, TEST_CUSTOMER, follow=True)
        self.assertContains(response, "Please choose payment method")
        response = self.client.post(payment_url, {"method": "thepay2-card"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith("https://gate.thepay.cz/"))  # type: ignore[attr-defined]

        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.PENDING)

        # Perform the payment
        thepay_mock_payment(payment.pk)

        # Back to our web
        response = self.client.get(payment.get_complete_url(), follow=True)
        donation = Service.objects.filter(kind=ServiceKind.DONATION).get()
        subscription = cast("Subscription", donation.donation_subscription)
        self.assertEqual(
            subscription.package.name,
            get_donation_reward_package_name(reward),
        )
        redirect_url = f"/en/donate/edit/{donation.pk}/" if reward else "/en/user/"
        self.assertRedirects(response, redirect_url)
        self.assertContains(response, "You are the heart of Weblate")

        payment.refresh_from_db()
        self.assertEqual(payment.paid_invoice.total_amount, 1000)  # type: ignore[union-attr]
        self.assertEqual(payment.state, Payment.PROCESSED)

        # Manual renew
        response = self.client.post(
            reverse("donate-pay", kwargs={"pk": donation.pk}), follow=True
        )
        renew = Payment.objects.exclude(pk=payment.pk).get()
        self.assertEqual(renew.state, Payment.NEW)
        self.assertContains(response, "Please choose payment method")

        response = self.client.post(
            reverse("payment", kwargs={"pk": renew.uuid}), {"method": "thepay2-card"}
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith("https://gate.thepay.cz/"))  # type: ignore[attr-defined]

        renew.refresh_from_db()
        self.assertEqual(renew.state, Payment.PENDING)

        # Perform the payment
        thepay_mock_payment(renew.pk)

        # Back to our web
        response = self.client.get(renew.get_complete_url(), follow=True)
        self.assertRedirects(response, redirect_url)
        self.assertContains(response, "You are the heart of Weblate")
        self.assert_notifications(
            "Your payment on weblate.org", "Your payment on weblate.org"
        )

        renew.refresh_from_db()
        self.assertEqual(renew.state, Payment.PROCESSED)
        self.assertEqual(payment.paid_invoice.total_amount, 1000)  # type: ignore[union-attr]
        subscription = cast("Subscription", donation.donation_subscription)
        self.assertEqual(
            subscription.package.name,
            get_donation_reward_package_name(reward),
        )

        # Service should not get notifications on expiry now
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications()

        # Move expiry into past and renew
        thepay_mock_repeated_payment()
        donation = Service.objects.filter(kind=ServiceKind.DONATION).get()
        renewal_subscription = donation.donation_subscription
        self.assertIsNotNone(renewal_subscription)
        renewal_subscription = cast("Subscription", renewal_subscription)
        renewal_subscription.expires -= timedelta(days=365 * 2)
        renewal_subscription.save(update_fields=["expires"])
        RecurringPaymentsCommand.handle_donations()
        self.assert_notifications("Your payment on weblate.org")

        # Disable recurring payments
        response = self.client.post(
            reverse("donate-disable", kwargs={"pk": donation.pk})
        )
        self.assertRedirects(response, reverse("user"))

        # Ensure no payment is made
        donation = Service.objects.filter(kind=ServiceKind.DONATION).get()
        expired_subscription = donation.donation_subscription
        self.assertIsNotNone(expired_subscription)
        expired_subscription = cast("Subscription", expired_subscription)
        expired_subscription.expires -= timedelta(days=365)
        expired_subscription.save(update_fields=["expires"])
        RecurringPaymentsCommand.handle_donations()
        self.assert_notifications("Your expired payment on weblate.org")

    def test_donation_workflow_bank(self) -> None:
        self.login()
        response = self.client.post(
            "/en/donate/new/",
            {"recurring": "y", "amount": 10, "reward": 0},
            follow=True,
        )
        self.assertContains(response, "Please provide your billing")
        payment = Payment.objects.all().get()
        self.assertEqual(payment.state, Payment.NEW)
        customer_url = reverse("payment-customer", kwargs={"pk": payment.uuid})
        payment_url = reverse("payment", kwargs={"pk": payment.uuid})
        self.assertRedirects(response, customer_url)
        response = self.client.post(customer_url, TEST_CUSTOMER, follow=True)
        self.assertContains(response, "Please choose payment method")
        response = self.client.post(payment_url, {"method": "fio-bank"}, follow=True)
        self.assertContains(response, "Payment Instructions")
        # Verify that second submission doesn't break anything
        response = self.client.post(payment_url, {"method": "fio-bank"}, follow=True)
        self.assertContains(response, "Payment Instructions")

        # Verify that get will also display payment instructions
        response = self.client.get(payment_url, follow=True)
        self.assertContains(response, "Payment Instructions")

        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.PENDING)

    def test_your_donations(self) -> None:
        with override("en"):
            # Check login link
            self.assertContains(self.client.get(reverse("donate")), "user-anonymous")
            user = self.login()

            # No login/donations
            response = self.client.get(reverse("donate"))
            self.assertNotContains(response, "user-anonymous")
            self.assertNotContains(response, "Your donations")

            customer = Customer.objects.create(
                user_id=-1,
                origin=PAYMENTS_ORIGIN,
            )
            customer.owners.add(user)
            # Donation show show up
            service = Service.objects.create(
                customer=customer,
                kind=ServiceKind.DONATION,
            )
            service.subscription_set.create(
                package=get_donation_package(2),
                expires=timezone.now() + relativedelta(years=1),
                payment=create_payment(user=user, customer=customer)[0],
            )
            self.assertContains(self.client.get(reverse("user")), "My donations")

    def test_user_view_keeps_services_and_donations_separate(self) -> None:
        self.login()
        service = self.create_service()
        donation = self.create_donation()

        with override("en"):
            response = self.client.get(reverse("user"))

        self.assertEqual(
            {item.pk for item in response.context["user_services"]},
            {service.pk},
        )
        self.assertEqual(
            {item.pk for item in response.context["user_donations"]},
            {donation.pk},
        )

    def test_active_customers_exclude_donation_only_customers(self) -> None:
        service = self.create_service()
        donation = self.create_donation()

        self.assertEqual(
            set(Customer.objects.active().values_list("pk", flat=True)),
            {service.customer_id},
        )
        self.assertNotEqual(service.customer_id, donation.customer_id)

    def test_user_view_renders_active_donation_without_payment(self) -> None:
        self.login()
        donation = self.create_donation()
        subscription = cast("Subscription", donation.donation_subscription)
        subscription.payment = None
        subscription.save(update_fields=["payment"])

        with override("en"):
            response = self.client.get(reverse("user"))

        self.assertContains(response, "My donations")
        self.assertContains(response, "No renewal")

    def test_donor_listing_only_shows_active_logo_rewards(self) -> None:
        logo_donation = self.create_donation(reward=3)
        logo_donation.donation_link_text = "Logo donor"
        logo_donation.save(update_fields=["donation_link_text"])
        link_donation = self.create_donation(reward=2)
        link_donation.donation_link_text = "Link donor"
        link_donation.save(update_fields=["donation_link_text"])
        expired_donation = self.create_donation(years=0, days=-1, reward=3)
        expired_donation.donation_link_text = "Expired logo donor"
        expired_donation.save(update_fields=["donation_link_text"])

        response = self.client.get(reverse("donate"))

        self.assertContains(response, "Logo donor")
        self.assertNotContains(response, "Link donor")
        self.assertNotContains(response, "Expired logo donor")

    def test_link(self) -> None:
        self.create_donation()
        response = self.client.get("/en/thanks/", follow=True)
        self.assertContains(response, "https://example.com/weblate")
        self.assertContains(response, "Weblate donation test")

    @responses.activate
    @override_settings(PAYMENT_DEBUG=True)
    def test_recurring(self) -> None:
        donation = self.create_donation(years=0)
        subscription = cast("Subscription", donation.donation_subscription)
        payment = cast("Payment", subscription.payment_obj)
        self.assertIsNotNone(payment)
        # No recurring payments for now
        self.assertEqual(payment.payment_set.count(), 0)

        # Trigger payment and process it
        call_command("recurring_payments")

        # There should be additional payment
        self.assertEqual(payment.payment_set.count(), 1)
        # Verify it is processed
        self.assertEqual(payment.payment_set.get().state, Payment.PROCESSED)

        # Verify expiry has been moved
        old = subscription.expires
        subscription.refresh_from_db()
        self.assertGreater(subscription.expires, old)

        # Process pending payments (should do nothing)
        call_command("process_payments")

    @override_settings(**THEPAY2_MOCK_SETTINGS)
    @responses.activate
    def test_fosdem_donation(self) -> None:
        self.check_conference_donation("FOSDEM", "BE", 30, FOSDEM_ORIGIN, FOSDEM_ORIGIN)

    @override_settings(**THEPAY2_MOCK_SETTINGS)
    @responses.activate
    def test_fost_donation(self) -> None:
        self.check_conference_donation("FOST", "FR", 33, FOST_ORIGIN, reverse("donate"))

    def check_conference_donation(
        self, event: str, country: str, amount: int, origin: str, return_url: str
    ) -> None:
        thepay_mock_create_payment()
        message_url = return_url if event == "FOST" else "/en/about/"

        response = self.client.post(
            reverse(f"{event.lower()}-donate"), {"amount": amount}, follow=True
        )
        self.assertContains(response, "Please provide your name")
        payment = Payment.objects.all().get()
        self.assertEqual(payment.amount, amount)
        self.assertEqual(payment.customer.origin, origin)
        self.assertEqual(payment.customer.country_code, country)
        self.assertEqual(payment.state, Payment.NEW)
        customer_url = reverse("payment-customer", kwargs={"pk": payment.uuid})
        payment_url = reverse("payment", kwargs={"pk": payment.uuid})
        self.assertRedirects(response, customer_url)
        response = self.client.post(
            customer_url, {"name": f"{event} Visitor", "country": country}, follow=True
        )
        self.assertContains(response, "Please choose payment method")
        response = self.client.post(payment_url, {"method": "thepay2-card"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith("https://gate.thepay.cz/"))  # type: ignore[attr-defined]

        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.PENDING)

        gateway_url = (
            f"https://demo.api.thepay.cz/v1/projects/42/payments/{payment.pk}"
            "?merchant_id=00000000-0000-0000-0000-000000000000"
        )
        responses.get(gateway_url, json={"state": "waiting_for_payment"})
        responses.get(gateway_url, json={"state": "payment_cancelled"})
        thepay_mock_payment(payment.pk)

        response = self.client.get(payment.get_complete_url())
        self.assertTemplateUsed(response, "payment/pending.html")
        self.assertNotContains(response, "Thank you for your donation")
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.PENDING)

        response = self.client.get(payment.get_complete_url())
        self.assertRedirects(response, return_url, fetch_redirect_response=False)
        response = self.client.get(message_url)
        self.assertContains(response, "The payment was rejected")
        self.assertNotContains(response, "Thank you for your donation")
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.REJECTED)
        self.assertIsNone(payment.paid_invoice_id)

        # The donor retries and the provider confirms payment.
        response = self.client.get(payment.get_complete_url())
        self.assertRedirects(response, return_url, fetch_redirect_response=False)

        response = self.client.get(message_url)
        self.assertContains(response, f"Thank you for your donation and enjoy {event}.")

        # Verify payment info
        payment.refresh_from_db()
        self.assertEqual(payment.paid_invoice.total_amount, amount)  # type: ignore[union-attr]
        self.assertEqual(payment.state, Payment.PROCESSED)

        paid_invoice_id = payment.paid_invoice_id
        response = self.client.get(payment.get_complete_url())
        self.assertRedirects(response, return_url, fetch_redirect_response=False)
        self.assertContains(self.client.get(message_url), "Thank you for your donation")
        payment.refresh_from_db()
        self.assertEqual(payment.paid_invoice_id, paid_invoice_id)
        self.assertEqual(payment.state, Payment.PROCESSED)

    @override_settings(PAYMENT_DEBUG=True)
    def test_fosdem_immediate_rejection(self) -> None:
        self.client.post("/en/donate/events/fosdem/", {"amount": 30})
        payment = Payment.objects.get()
        payment.customer.name = "FOSDEM Visitor"
        payment.customer.save(update_fields=["name"])

        response = self.client.post(payment.get_payment_url(), {"method": "reject"})
        self.assertRedirects(response, FOSDEM_ORIGIN, fetch_redirect_response=False)
        response = self.client.get("/en/about/")
        self.assertContains(response, "The payment was rejected: Debug reject")
        self.assertNotContains(response, "Thank you for your donation")
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.REJECTED)


class PostTest(PostTestCase):
    def setUp(self) -> None:
        super().setUp()
        fake_remote()

    def test_future(self) -> None:
        past = self.create_post()
        future = self.create_post(
            "futurepost", "futurebody", timezone.now() + timedelta(days=1)
        )
        response = self.client.get("/feed/")
        self.assertContains(response, "testpost")
        self.assertNotContains(response, "futurepost")
        response = self.client.get("/news/", follow=True)
        self.assertContains(response, "testpost")
        self.assertNotContains(response, "futurepost")
        response = self.client.get(past.get_absolute_url(), follow=True)
        self.assertContains(response, "testpost")
        self.assertContains(response, "testbody")
        response = self.client.get(future.get_absolute_url(), follow=True)
        self.assertEqual(response.status_code, 404)

    def test_detail_share_links(self) -> None:
        post = Post.objects.create(
            title="Česky & English + #Weblate",
            slug="testpost",
            body="Post body",
            timestamp=timezone.now() - timedelta(days=1),
        )

        with override("en"):
            response = self.client.get(post.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        share_text = {
            "text": [f"{post.title} https://weblate.org/news/archive/testpost/"]
        }
        share_groups = re.findall(
            r'<div class="post-links(?: post-links-top)?">(.*?)</div>',
            response.content.decode(),
            re.DOTALL,
        )
        self.assertEqual(len(share_groups), 2)
        for group in share_groups:
            links = re.findall(
                r'<a href="([^"]+)"\s+class="icon icon-([a-z]+)"\s+aria-label="([^"]+)"',
                group,
            )
            self.assertEqual(
                [(icon, label) for _, icon, label in links],
                [
                    ("mastodon", "Share on Mastodon"),
                    ("in", "Share on LinkedIn"),
                    ("tw", "Share on X"),
                    ("bluesky", "Share on Bluesky"),
                    ("fb", "Share on Facebook"),
                ],
            )
            mastodon_url = urlsplit(links[0][0])
            self.assertEqual(
                mastodon_url._replace(fragment="").geturl(),
                "https://share.joinmastodon.org/",
            )
            self.assertEqual(parse_qs(mastodon_url.fragment), share_text)
            bluesky_url = urlsplit(links[3][0])
            self.assertEqual(
                bluesky_url._replace(query="").geturl(),
                "https://bsky.app/intent/compose",
            )
            self.assertEqual(parse_qs(bluesky_url.query), share_text)

    def test_detail_json_ld(self) -> None:
        author = User.objects.create_user(username="schema-author", last_name="Author")
        post = Post.objects.create(
            title="Schema post",
            slug="schema-post",
            body="Post body",
            timestamp=timezone.now() - timedelta(days=1),
            author=author,
            topic="release",
            summary="Post summary",
        )

        response = self.client.get(post.get_absolute_url(), follow=True)
        schema = get_json_ld_by_type(response, "BlogPosting")

        self.assertEqual(response.context["object"], post)
        self.assertIsInstance(response.context["view"], PostView)
        self.assertEqual(schema["headline"], post.title)
        self.assertEqual(schema["description"], post.summary)
        self.assertEqual(schema["url"], "https://weblate.org/news/archive/schema-post/")
        self.assertEqual(
            schema["mainEntityOfPage"],
            {
                "@type": "WebPage",
                "@id": "https://weblate.org/news/archive/schema-post/",
            },
        )
        self.assertEqual(schema["author"], {"@type": "Person", "name": "Author"})
        self.assertEqual(
            schema["publisher"], {"@id": "https://weblate.org/#organization"}
        )
        self.assertEqual(schema["isPartOf"], {"@id": "https://weblate.org/#website"})
        self.assertEqual(schema["articleSection"], "Release")
        self.assertEqual(schema["datePublished"], schema["dateModified"])
        self.assertEqual(schema["inLanguage"], "en")

    def test_detail_json_ld_escapes_script_content(self) -> None:
        payload = "</script><img src=x onerror=prompt(document.domain)>"
        post = Post.objects.create(
            title=payload,
            slug="xss-schema",
            body="safe",
            timestamp=timezone.now() - timedelta(days=1),
            summary=payload,
        )

        response = self.client.get(post.get_absolute_url(), follow=True)
        schema = get_json_ld_by_type(response, "BlogPosting")

        self.assertNotContains(response, payload)
        self.assertNotContains(response, "<img src=x")
        self.assertEqual(schema["headline"], payload)
        self.assertEqual(schema["description"], payload)

    def test_archive_escapes_title_and_summary(self) -> None:
        payload = '"><img src=x onerror=prompt(document.domain)>'
        post = Post.objects.create(
            title=payload, slug="xss-title", body="safe", timestamp=timezone.now()
        )
        post.summary = payload
        post.save(update_fields=["summary"])

        response = self.client.get("/news/", follow=True)

        self.assertNotContains(response, "<img src=x onerror=prompt(document.domain)>")
        self.assertContains(
            response, "&lt;img src=x onerror=prompt(document.domain)&gt;"
        )

    def test_body_escapes_raw_html(self) -> None:
        payload = '"><img src=x onerror=prompt(document.domain)>'
        post = self.create_post(title="xss-post", body=payload)

        response = self.client.get(post.get_absolute_url(), follow=True)

        self.assertNotContains(response, payload)
        self.assertContains(
            response, "&lt;img src=x onerror=prompt(document.domain)&gt;"
        )

    def test_body_escapes_unsafe_link(self) -> None:
        post = self.create_post(title="xss-link", body="[link](javascript:alert(1))")

        response = self.client.get(post.get_absolute_url(), follow=True)

        self.assertNotContains(response, 'href="javascript:alert(1)"')
        self.assertContains(response, "[link](javascript:alert(1))")

    def test_body_allows_mailto_link(self) -> None:
        post = self.create_post(
            title="mailto-link",
            body="[Care](mailto:care@weblate.org)",
        )

        self.assertIn(
            '<a href="mailto:care@weblate.org">Care</a>',
            post.body_rendered,
        )

    def test_body_allows_relative_link(self) -> None:
        post = self.create_post(
            title="relative-link",
            body="[News](/news/)",
        )

        self.assertIn('<a href="/news/">News</a>', post.body_rendered)

    def test_body_plain_autolink_boundaries(self) -> None:
        post = self.create_post(
            title="plain-autolink",
            body="Links: https://example.com). and https://example.com/",
        )

        self.assertIn(
            '<a href="https://example.com">https://example.com</a>).',
            post.body_rendered,
        )
        self.assertIn(
            '<a href="https://example.com/">https://example.com/</a>',
            post.body_rendered,
        )

    def test_body_escapes_image_url(self) -> None:
        post = self.create_post(
            title="xss-image",
            body='![logo](<https://example.com/" onerror="alert(1)>)',
        )

        self.assertNotIn('src="https://example.com/" onerror=', post.body_rendered)
        self.assertNotIn(' onerror="alert(1)"', post.body_rendered)
        self.assertIn('src="https://example.com/%22%20onerror=', post.body_rendered)

    def test_body_escapes_image_alt(self) -> None:
        post = self.create_post(
            title="xss-image-alt",
            body='![" onerror="alert(1)](https://example.com/logo.png)',
        )

        self.assertNotIn('alt="" onerror="alert(1)"', post.body_rendered)
        self.assertNotIn(' onerror="alert(1)"', post.body_rendered)
        self.assertIn('alt="&quot; onerror=&quot;alert(1)"', post.body_rendered)

    def test_body_renders_table_and_strikethrough(self) -> None:
        post = self.create_post(
            title="markdown-table",
            body="| Status |\n| --- |\n| ~~Deprecated~~ |",
        )

        self.assertIn("<table>", post.body_rendered)
        self.assertIn("<th>Status</th>", post.body_rendered)
        self.assertIn("<s>Deprecated</s>", post.body_rendered)

    def test_feed_escapes_raw_html_in_body(self) -> None:
        self.create_post(
            title="xss-feed",
            body='"><img src=x onerror=prompt(document.domain)>',
        )

        response = self.client.get("/feed/")

        self.assertNotContains(response, "<img")
        self.assertContains(
            response, "&amp;lt;img src=x onerror=prompt(document.domain)&amp;gt;"
        )


class APITest(UserTestCase):  # ruff:ignore[too-many-public-methods]
    def test_payment_secret_configuration(self) -> None:
        payment_conf = PaymentConf()
        for value in (None, "", "   "):
            with (
                self.subTest(value=value),
                self.assertRaisesMessage(
                    ImproperlyConfigured,
                    "PAYMENT_SECRET must be configured with a non-empty value.",
                ),
            ):
                payment_conf.configure_secret(value)
        self.assertEqual(payment_conf.configure_secret(" configured "), " configured ")

    @override_settings(PAYMENT_SECRET="")
    def test_empty_payment_secret_does_not_disable_csrf(self) -> None:
        request = RequestFactory().post("/", {"secret": ""})
        request.resolver_match = cast("Any", SimpleNamespace(view_name="payment"))
        middleware = CSRFSecurityMiddleware(lambda _request: None)

        middleware.process_view(request, None, (), {})

        self.assertFalse(hasattr(request, "_dont_enforce_csrf_checks"))

    def test_payment_secret_csrf_scope(self) -> None:
        user = self.create_user()
        with override("en"):
            payment, payment_url, _customer_url = create_payment(user=user)
        csrf_client = Client(enforce_csrf_checks=True)

        response = csrf_client.post(payment_url, {"method": "pay"})
        self.assertEqual(response.status_code, 403)

        response = csrf_client.post(
            payment_url, {"method": "pay", "secret": "incorrect"}
        )
        self.assertEqual(response.status_code, 403)

        response = csrf_client.post(
            payment_url, {"method": "pay", "secret": settings.PAYMENT_SECRET}
        )
        self.assertEqual(response.status_code, 302)

        customer = payment.customer
        service = Service.objects.create(customer=customer)
        original_service_secret = service.secret
        csrf_client.force_login(user)
        with override("en"):
            response = csrf_client.post(
                reverse("service-token", kwargs={"pk": service.pk}),
                {"secret": settings.PAYMENT_SECRET},
            )
        self.assertEqual(response.status_code, 403)
        service.refresh_from_db()
        self.assertEqual(service.secret, original_service_secret)

    def test_hosted_invalid(self) -> None:
        response = self.client.post("/api/hosted/", {"payload": dumps({}, key="dummy")})
        self.assertEqual(response.status_code, 400)

    @override_settings(PAYMENT_SECRET="")
    def test_hosted_empty_secret(self) -> None:
        response = self.client.post("/api/hosted/", {"payload": dumps({}, key="")})
        self.assertEqual(response.status_code, 400)

    def test_hosted_missing(self) -> None:
        response = self.client.post("/api/hosted/")
        self.assertEqual(response.status_code, 400)

    def test_support_missing(self) -> None:
        response = self.client.post("/api/support/")
        self.assertEqual(response.status_code, 404)

    def perform_support(self, *, delta: int = 1, expected: str = "extended"):
        Package.objects.create(name="community", verbose="Community support", price=0)
        extended = Package.objects.create(
            name="extended", verbose="Extended support", price=42
        )
        customer = Customer.objects.create(
            user_id=-1,
            origin=PAYMENTS_ORIGIN,
        )
        service = Service.objects.create(customer=customer)
        service.subscription_set.create(
            package=extended, expires=timezone.now() + timedelta(days=delta)
        )
        response = self.client.post(
            "/api/support/",
            {"secret": service.secret},
            headers={"user-agent": "Mozilla/1.2.3"},
        )
        self.assertEqual(response.status_code, 400)
        response = self.client.post(
            "/api/support/",
            {"secret": service.secret},
            headers={"user-agent": "Weblate/non-version"},
        )
        self.assertEqual(response.status_code, 400)
        response = self.client.post(
            "/api/support/",
            {"secret": service.secret},
            headers={"user-agent": "Weblate/1.2.3"},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["name"], expected)
        if expected == "community":
            self.assertEqual(payload["package"], "")
        elif expected == "extended":
            self.assertEqual(payload["package"], "Extended support")
        else:
            raise ValueError("Missing package expectation!")
        return service

    def _post_support_report(
        self,
        service: Service,
        site_url: str,
        *,
        public_projects: list[dict[str, str]] | None = None,
    ):
        data: dict[str, Any] = {
            "secret": service.secret,
            "site_url": site_url,
            "discoverable": "1",
        }
        if public_projects is not None:
            data["public_projects"] = json.dumps(public_projects)
        response = self.client.post(
            "/api/support/",
            data,
            headers={"user-agent": "Weblate/1.2.3"},
        )
        self.assertEqual(response.status_code, 200)
        return response

    def test_support(self) -> None:
        self.perform_support()

    def test_support_report_version(self) -> None:
        service = self.perform_support()
        for version in (
            "1.2.3",
            "2026.10",
            "2026.10.1",
            "2026.10.123",
            "2026.10.dev0",
            "2026.10.dev123",
            "2026.10.dev" + "1" * 21,
            "2026.10.dev" + "1" * 22,
            "2026.10.dev" + "1" * 23,
            "2026.10." + "1" * 24,
            "2026.10." + "1" * 25,
        ):
            with self.subTest(version=version):
                response = self.client.post(
                    "/api/support/",
                    {"secret": service.secret},
                    headers={"user-agent": f"Weblate/{version}"},
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(service.report_set.latest("pk").version, version[:32])
                service.refresh_from_db()
                self.assertEqual(service.site_version, version[:32])

    def test_support_report_payload(self) -> None:
        service = self.perform_support()
        response = self.client.post(
            "/api/support/",
            {
                "secret": service.secret,
                "site_url": "HTTPS://Example.COM:443/",
                "site_title": "Example service",
                "ssh_key": "ssh-ed25519 test",
                "users": "1",
                "projects": "2",
                "components": "3",
                "languages": "4",
                "source_strings": "5",
                "words": "6",
                "strings": "7",
                "discoverable": "1",
            },
            headers={"user-agent": "Weblate/1.2.3"},
        )

        self.assertEqual(response.status_code, 200)
        report = service.report_set.latest("pk")
        self.assertEqual(report.site_url, "https://example.com")
        self.assertEqual(report.site_title, "Example service")
        self.assertEqual(report.ssh_key, "ssh-ed25519 test")
        self.assertEqual(report.users, 1)
        self.assertEqual(report.projects, 2)
        self.assertEqual(report.components, 3)
        self.assertEqual(report.languages, 4)
        self.assertEqual(report.source_strings, 5)
        self.assertEqual(report.hosted_words, 6)
        self.assertEqual(report.hosted_strings, 7)
        self.assertTrue(report.discoverable)

    def test_dedicated_report_creates_over_limit_followup(self) -> None:
        Package.objects.create(name="community", verbose="Community support", price=0)
        package = Package.objects.create(
            name="dedicated:test",
            verbose="Dedicated test",
            price=100,
            category=ServiceCategory.DEDICATED,
            limit_projects=10,
            limit_languages=20,
            limit_source_strings=1_000,
            limit_hosted_words=2_000,
            limit_hosted_strings=3_000,
        )
        customer = Customer.objects.create(user_id=-1, origin=PAYMENTS_ORIGIN)
        service = Service.objects.create(
            customer=customer, backup_repository="already-configured"
        )
        service.subscription_set.create(
            package=package, expires=timezone.now() + timedelta(days=30)
        )

        response = self.client.post(
            "/api/support/",
            {
                "secret": service.secret,
                "site_url": "https://dedicated.example.com",
                "projects": 11,
                "languages": 20,
                "source_strings": 1_000,
                "words": 2_001,
                "strings": 3_000,
            },
            headers={"user-agent": "Weblate/1.2.3"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["in_limits"])
        followup = service.followups.get(type=CustomerFollowUp.Type.OVER_LIMIT)
        self.assertEqual(followup.customer, customer)
        self.assertEqual(
            followup.details["exceeded_limits"],
            {
                "hosted_words": {"usage": 2_001, "limit": 2_000},
                "projects": {"usage": 11, "limit": 10},
            },
        )

        response = self.client.post(
            "/api/support/",
            {
                "secret": service.secret,
                "site_url": "https://dedicated.example.com",
                "projects": 12,
                "words": 2_000,
            },
            headers={"user-agent": "Weblate/1.2.3"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            service.followups.filter(type=CustomerFollowUp.Type.OVER_LIMIT).count(),
            1,
        )
        followup.refresh_from_db()
        self.assertEqual(
            followup.details["exceeded_limits"],
            {"projects": {"usage": 12, "limit": 10}},
        )

    def test_shared_report_does_not_create_over_limit_followup(self) -> None:
        Package.objects.create(name="community", verbose="Community support", price=0)
        package = Package.objects.create(
            name="shared:test",
            verbose="Shared test",
            price=100,
            category=ServiceCategory.SHARED,
            limit_projects=10,
        )
        customer = Customer.objects.create(user_id=-1, origin=PAYMENTS_ORIGIN)
        service = Service.objects.create(customer=customer)
        service.subscription_set.create(
            package=package, expires=timezone.now() + timedelta(days=30)
        )

        response = self.client.post(
            "/api/support/",
            {
                "secret": service.secret,
                "site_url": "https://shared.example.com",
                "projects": 11,
            },
            headers={"user-agent": "Weblate/1.2.3"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["in_limits"])
        self.assertFalse(
            service.followups.filter(type=CustomerFollowUp.Type.OVER_LIMIT).exists()
        )

    def test_expired_dedicated_report_creates_stop_followup(self) -> None:
        Package.objects.create(name="community", verbose="Community support", price=0)
        package = Package.objects.create(
            name="dedicated:expired",
            verbose="Expired dedicated",
            price=100,
            category=ServiceCategory.DEDICATED,
        )
        customer = Customer.objects.create(user_id=-1, origin=PAYMENTS_ORIGIN)
        service = Service.objects.create(
            customer=customer, backup_repository="already-configured"
        )
        subscription = service.subscription_set.create(
            package=package,
            expires=timezone.now() - timedelta(days=61),
        )

        self._post_support_report(service, "https://expired.example.com")

        followup = service.followups.get(type=CustomerFollowUp.Type.EXPIRED_DEDICATED)
        first_followup_id = followup.pk
        first_report_id = followup.details["report_id"]
        self.assertEqual(followup.customer, customer)
        self.assertEqual(followup.details["service_id"], service.pk)
        self.assertEqual(
            followup.details["contract_expired_at"], subscription.expires.isoformat()
        )
        self.assertEqual(followup.details["site_url"], "https://expired.example.com")

        self._post_support_report(service, "https://expired.example.com")

        followup.refresh_from_db()
        self.assertEqual(followup.pk, first_followup_id)
        self.assertNotEqual(followup.details["report_id"], first_report_id)
        self.assertEqual(
            service.followups.filter(
                type=CustomerFollowUp.Type.EXPIRED_DEDICATED
            ).count(),
            1,
        )

        subscription.expires = timezone.now() + timedelta(days=30)
        subscription.save(update_fields=["expires"])
        self._post_support_report(service, "https://expired.example.com")

        self.assertFalse(
            service.followups.filter(
                type=CustomerFollowUp.Type.EXPIRED_DEDICATED
            ).exists()
        )

    def test_dedicated_report_waits_for_contract_grace_period(self) -> None:
        Package.objects.create(name="community", verbose="Community support", price=0)
        package = Package.objects.create(
            name="dedicated:grace",
            verbose="Dedicated in grace period",
            price=100,
            category=ServiceCategory.DEDICATED,
        )
        customer = Customer.objects.create(user_id=-1, origin=PAYMENTS_ORIGIN)
        service = Service.objects.create(customer=customer)
        service.subscription_set.create(
            package=package,
            expires=timezone.now() - timedelta(days=59),
        )

        self._post_support_report(service, "https://grace.example.com")

        self.assertFalse(
            service.followups.filter(
                type=CustomerFollowUp.Type.EXPIRED_DEDICATED
            ).exists()
        )

    def test_non_dedicated_report_does_not_create_stop_followup(self) -> None:
        Package.objects.create(name="community", verbose="Community support", price=0)
        package = Package.objects.create(
            name="shared:expired",
            verbose="Expired shared hosting",
            price=100,
            category=ServiceCategory.SHARED,
        )
        customer = Customer.objects.create(user_id=-1, origin=PAYMENTS_ORIGIN)
        service = Service.objects.create(customer=customer)
        service.subscription_set.create(
            package=package,
            expires=timezone.now() - timedelta(days=61),
        )

        self._post_support_report(service, "https://shared-expired.example.com")

        self.assertFalse(
            service.followups.filter(
                type=CustomerFollowUp.Type.EXPIRED_DEDICATED
            ).exists()
        )

    def test_support_rejects_invalid_report_payload(self) -> None:
        service = self.perform_support()
        report_count = service.report_set.count()

        response = self.client.post(
            "/api/support/",
            {
                "secret": service.secret,
                "site_url": "https://example.com",
                "site_title": "Invalid report",
                "users": "not-a-number",
                "discoverable": "1",
            },
            headers={"user-agent": "Weblate/1.2.3"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": ["Enter a whole number."]})
        service.refresh_from_db()
        self.assertEqual(service.site_url, "")
        self.assertEqual(service.site_title, "")
        self.assertFalse(service.discoverable)
        self.assertEqual(service.report_set.count(), report_count)

    def test_support_expired(self) -> None:
        self.perform_support(delta=-1, expected="community")

    def test_support_discovery(self) -> None:
        service = self.perform_support()
        site_url = "https://example.com"
        self._post_support_report(service, site_url)
        service.refresh_from_db()
        self.assertFalse(service.discoverable)

        # Previously listed installations can continue using older clients.
        service.discovery_verified_url = site_url
        service.save(update_fields=["discovery_verified_url"])
        self._post_support_report(service, site_url)
        service.refresh_from_db()
        self.assertTrue(service.discoverable)

        self._post_support_report(service, "https://example.com/new-location")
        service.refresh_from_db()
        self.assertFalse(service.discoverable)
        self.assertEqual(service.discovery_verified_url, "")

    def test_support_rejects_invalid_site_url(self) -> None:
        service = self.perform_support()
        report_count = service.report_set.count()

        invalid_urls = (
            "javascript:alert(document.domain)",
            "data:text/html,<script>alert(1)</script>",
            "ftp://example.com",
            "https://user:password@example.com",
            "https://example.com?query",
            "https://example.com#fragment",
            r"https://example.com/a\b",
            "https://example.com/a/../b",
            "https://example.com/a/%2e%2e/b",
            "https://example.com:0",
            "https:///missing-host",
            "http://[",
        )
        for site_url in invalid_urls:
            with self.subTest(site_url=site_url):
                response = self.client.post(
                    "/api/support/",
                    {
                        "secret": service.secret,
                        "site_url": site_url,
                        "site_title": "Unsafe service",
                        "discoverable": "1",
                        "public_projects": json.dumps(
                            [
                                {
                                    "name": "Unsafe project",
                                    "url": "/projects/unsafe/",
                                    "web": "https://example.com/projects/unsafe/",
                                }
                            ]
                        ),
                    },
                    headers={"user-agent": "Weblate/1.2.3"},
                )

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {"error": ["Invalid server URL."]})
                service.refresh_from_db()
                self.assertEqual(service.site_url, "")
                self.assertEqual(service.site_title, "")
                self.assertFalse(service.discoverable)
                self.assertEqual(service.report_set.count(), report_count)
                self.assertFalse(service.project_set.exists())

    def test_site_url_model_validation(self) -> None:
        customer = Customer.objects.create(user_id=-1, origin=PAYMENTS_ORIGIN)

        with self.assertRaisesMessage(ValidationError, "Invalid server URL."):
            Service.objects.create(
                customer=customer,
                site_url="javascript:alert(document.domain)",
            )

        service = Service.objects.create(
            customer=customer,
            site_url="HTTPS://Example.COM:443/",
        )
        self.assertEqual(service.site_url, "https://example.com")
        with self.assertRaisesMessage(ValidationError, "Invalid server URL."):
            Report.objects.create(
                service=service,
                site_url="javascript:alert(document.domain)",
            )

    def test_legacy_unsafe_site_url_is_not_rendered_as_link(self) -> None:
        service = self.perform_support()
        service.project_set.create(
            name="Test project",
            url="/projects/test/",
            web="https://example.com/projects/test/",
        )
        payload = "javascript:alert(document.domain)"
        Service.objects.filter(pk=service.pk).update(
            site_url=payload,
            discovery_verified_url=payload,
            site_title="Unsafe service",
            site_projects=2,
            discoverable=True,
        )
        service.report_set.update(site_url=payload, site_title="Unsafe service")

        response = self.client.get("/en/discover/")
        self.assertNotContains(response, 'href="javascript:')
        self.assertContains(response, 'href="#"')
        self.assertContains(response, '<span class="project">Test project</span>')
        self.assertContains(response, 'href="#/projects/"')

        user = self.login()
        service.customer.owners.add(user)
        response = self.client.get("/en/user/")
        self.assertNotContains(response, 'href="javascript:')
        self.assertContains(response, 'href="#"')
        self.assertContains(response, f'href="#/manage/?activation={service.secret}"')

    def test_safe_site_url(self) -> None:
        self.assertEqual(safe_site_url("javascript:alert(1)"), "#")
        self.assertEqual(safe_site_url("data:text/html,unsafe"), "#")
        self.assertEqual(
            safe_site_url("HTTPS://Example.COM:443/"), "https://example.com"
        )

    def test_support_discovery_projects(self) -> None:
        service = self.perform_support()
        service = Service.objects.get(pk=service.pk)
        self.assertFalse(service.discoverable)

        # Enable discovery
        self.client.post(
            "/api/support/",
            {
                "secret": service.secret,
                "site_url": "https://example.com",
                "discoverable": "1",
                "public_projects": json.dumps(
                    [
                        {
                            "name": "Prj1",
                            "url": "/projects/p/",
                            "web": "https://weblate.org/",
                        }
                    ]
                ),
            },
            headers={"user-agent": "Weblate/1.2.3"},
        )
        self.assertEqual(service.project_set.count(), 1)
        project = service.project_set.get()
        self.assertEqual(project.name, "Prj1")

        # Project name change
        self.client.post(
            "/api/support/",
            {
                "secret": service.secret,
                "site_url": "https://example.com",
                "discoverable": "1",
                "public_projects": json.dumps(
                    [
                        {
                            "name": "Prj2",
                            "url": "/projects/p/",
                            "web": "https://weblate.org/",
                        }
                    ]
                ),
            },
            headers={"user-agent": "Weblate/1.2.3"},
        )
        self.assertEqual(service.project_set.count(), 1)
        project = service.project_set.get()
        self.assertEqual(project.name, "Prj2")

        # Invalid listing of projects
        self.client.post(
            "/api/support/",
            {
                "secret": service.secret,
                "site_url": "https://example.com",
                "discoverable": "1",
                "public_projects": json.dumps(
                    [
                        {
                            "name": "Prj3",
                            "url": "/projects/p3/",
                        }
                    ]
                ),
            },
            headers={"user-agent": "Weblate/1.2.3"},
        )
        self.assertEqual(service.project_set.count(), 0)

    def test_support_site_url_lock(self) -> None:
        self.assertEqual(
            normalize_site_url_for_lock("HTTPS://Allowed.Example.com:443/"),
            "https://allowed.example.com",
        )
        self.assertEqual(
            normalize_site_url_for_lock("http://allowed.example.com:80/"),
            "http://allowed.example.com",
        )
        self.assertEqual(
            normalize_site_url_for_lock("https://allowed.example.com:8443/"),
            "https://allowed.example.com:8443",
        )

        service = self.perform_support()
        service.site_url = "https://allowed.example.com"
        service.site_url_lock = True
        service.discovery_verified_url = service.site_url
        service.save(
            update_fields=["site_url", "site_url_lock", "discovery_verified_url"]
        )

        response = self._post_support_report(service, "https://wrong.example.com")
        self.assertFalse(response.json()["in_limits"])
        service = Service.objects.get(pk=service.pk)
        self.assertFalse(service.discoverable)
        self.assertEqual(service.site_url, "https://allowed.example.com")
        followup = service.followups.get()
        self.assertEqual(followup.customer, service.customer)
        self.assertEqual(followup.type, CustomerFollowUp.Type.LOCKED_SITE_URL)
        self.assertEqual(followup.details["service_id"], service.pk)
        self.assertEqual(
            followup.details["locked_site_url"], "https://allowed.example.com"
        )
        self.assertEqual(
            followup.details["reported_site_url"], "https://wrong.example.com"
        )

        self._post_support_report(service, "https://other-wrong.example.com")
        self.assertEqual(service.followups.count(), 1)
        followup.refresh_from_db()
        self.assertEqual(
            followup.details["reported_site_url"],
            "https://other-wrong.example.com",
        )

        self._post_support_report(service, "https://allowed.example.com")
        service = Service.objects.get(pk=service.pk)
        self.assertTrue(service.discoverable)
        self.assertEqual(service.followups.count(), 1)
        followup.refresh_from_db()
        self.assertEqual(
            followup.details["reported_site_url"],
            "https://other-wrong.example.com",
        )

        self._post_support_report(service, "https://allowed.example.com:443/")
        service = Service.objects.get(pk=service.pk)
        self.assertTrue(service.discoverable)

        self._post_support_report(
            service,
            "https://allowed.example.com",
            public_projects=[
                {
                    "name": "Allowed project",
                    "url": "/projects/allowed/",
                    "web": "https://allowed.example.com/projects/allowed/",
                }
            ],
        )
        self.assertEqual(service.project_set.count(), 1)
        project = service.project_set.get()
        self.assertEqual(project.name, "Allowed project")

        response = self._post_support_report(
            service,
            "https://wrong.example.com",
            public_projects=[
                {
                    "name": "Wrong project",
                    "url": "/projects/wrong/",
                    "web": "https://wrong.example.com/projects/wrong/",
                }
            ],
        )
        self.assertFalse(response.json()["in_limits"])
        self.assertEqual(service.project_set.count(), 1)
        project = service.project_set.get()
        self.assertEqual(project.name, "Allowed project")

        response = self.client.post(
            "/api/support/",
            {
                "secret": service.secret,
                "site_url": "http://[",
                "discoverable": "1",
            },
            headers={"user-agent": "Weblate/1.2.3"},
        )
        self.assertEqual(response.status_code, 400)
        service = Service.objects.get(pk=service.pk)
        self.assertEqual(service.site_url, "https://allowed.example.com")

    def test_user(self) -> None:
        user = self.create_user()
        HostedIdentity.objects.create(
            provider=settings.HOSTED_IDENTITY_PROVIDER,
            external_id="42",
            user=user,
        )
        response = self.client.post(
            "/api/user/",
            {
                "payload": dumps(
                    {
                        "external_id": "42",
                        "profile": {
                            "username": user.username,
                            "email": "updated@example.com",
                        },
                    },
                    key=settings.PAYMENT_SECRET,
                    salt="weblate.user",
                )
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "User updated"})
        response = self.client.post(
            "/api/user/",
            {
                "payload": dumps(
                    {
                        "external_id": "43",
                        "profile": {
                            "username": "x",
                            "last_name": "First Last",
                            "email": "noreply@weblate.org",
                        },
                    },
                    key=settings.PAYMENT_SECRET,
                    salt="weblate.user",
                )
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "User created"})

    def test_user_invalid(self) -> None:
        response = self.client.post("/api/user/", {"payload": dumps({}, key="dummy")})
        self.assertEqual(response.status_code, 400)

    @override_settings(PAYMENT_SECRET="")
    def test_user_empty_secret(self) -> None:
        response = self.client.post(
            "/api/user/",
            {
                "payload": dumps(
                    {
                        "external_id": "forged",
                        "username": "forged-user",
                    },
                    key="",
                    salt="weblate.user",
                )
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(User.objects.filter(username="forged-user").exists())

    def test_user_default_secret(self) -> None:
        response = self.client.post(
            "/api/user/",
            {
                "payload": dumps(
                    {
                        "external_id": "forged",
                        "username": "forged-user",
                    },
                    key="secret",
                    salt="weblate.user",
                )
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(User.objects.filter(username="forged-user").exists())

    def test_user_missing(self) -> None:
        response = self.client.post("/api/user/")
        self.assertEqual(response.status_code, 400)

    def test_user_rename(self) -> None:
        user = self.create_user()
        HostedIdentity.objects.create(
            provider=settings.HOSTED_IDENTITY_PROVIDER,
            external_id="42",
            user=user,
        )
        response = self.client.post(
            "/api/user/",
            {
                "payload": dumps(
                    {"external_id": "42", "changes": {"username": "other"}},
                    key=settings.PAYMENT_SECRET,
                    salt="weblate.user",
                )
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(username="testuser").exists())
        self.assertTrue(User.objects.filter(username="other").exists())

    def test_user_external_id(self) -> None:
        response = self.client.post(
            "/api/user/",
            {
                "payload": dumps(
                    {
                        "external_id": "42",
                        "profile": {
                            "username": "remote",
                            "last_name": "Remote User",
                            "email": "remote@example.com",
                        },
                    },
                    key=settings.PAYMENT_SECRET,
                    salt="weblate.user",
                )
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "User created"})
        user = User.objects.get(username="remote")
        self.assertEqual(user.email, "remote@example.com")
        self.assertEqual(
            user.hosted_identities.get().external_id,
            "42",
        )
        old_password = user.password

        response = self.client.post(
            "/api/user/",
            {
                "payload": dumps(
                    {
                        "external_id": "42",
                        "changes": {
                            "username": "renamed",
                            "email": "renamed@example.com",
                        },
                    },
                    key=settings.PAYMENT_SECRET,
                    salt="weblate.user",
                )
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "User updated"})
        user.refresh_from_db()
        self.assertEqual(user.username, "renamed")
        self.assertEqual(user.email, "renamed@example.com")
        self.assertNotEqual(user.password, old_password)
        self.assertEqual(User.objects.count(), 1)

    def test_user_external_id_unique_username(self) -> None:
        User.objects.create_user(username="taken", email="taken@example.com")
        response = self.client.post(
            "/api/user/",
            {
                "payload": dumps(
                    {
                        "external_id": "42",
                        "profile": {
                            "username": "remote",
                            "email": "remote@example.com",
                        },
                    },
                    key=settings.PAYMENT_SECRET,
                    salt="weblate.user",
                )
            },
        )
        self.assertEqual(response.status_code, 200)
        user = User.objects.get(email="remote@example.com")

        response = self.client.post(
            "/api/user/",
            {
                "payload": dumps(
                    {
                        "external_id": "42",
                        "changes": {"username": "taken"},
                    },
                    key=settings.PAYMENT_SECRET,
                    salt="weblate.user",
                )
            },
        )

        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        self.assertEqual(user.username, "taken-1")

    @override_settings(HOSTED_USER_SYNC_API="https://hosted.example/users/")
    @responses.activate
    def test_user_external_id_unique_username_case_insensitive(self) -> None:
        User.objects.create_user(username="IvanS", email="taken@example.com")
        response = self.client.post(
            "/api/user/",
            {
                "payload": dumps(
                    {
                        "external_id": "42",
                        "profile": {
                            "username": "ivans",
                            "email": "remote@example.com",
                        },
                    },
                    key=settings.PAYMENT_SECRET,
                    salt="weblate.user",
                )
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            User.objects.get(email="remote@example.com").username, "ivans-1"
        )

        User.objects.create_user(username="LenaS", email="taken2@example.com")
        responses.add(
            responses.POST,
            "https://hosted.example/users/",
            json={
                "payload": dumps(
                    {
                        "cursor": "cursor-1",
                        "users": [
                            {
                                "external_id": "43",
                                "profile": {
                                    "username": "lenas",
                                    "email": "remote-sync@example.com",
                                },
                            }
                        ],
                    },
                    key=settings.PAYMENT_SECRET,
                    salt=USER_SYNC_RESPONSE_SALT,
                )
            },
        )

        call_command("sync_hosted_users")

        self.assertEqual(
            User.objects.get(email="remote-sync@example.com").username, "lenas-1"
        )

    def test_user_external_id_retries_username_race(self) -> None:
        original_save = User.save
        raised_username_conflict = False

        def create_conflict(user: User, *args, **kwargs):
            nonlocal raised_username_conflict
            if user.email == "remote-race@example.com" and not raised_username_conflict:
                raised_username_conflict = True
                raise IntegrityError("Duplicate entry 'remote-race' for key 'username'")
            return original_save(user, *args, **kwargs)

        with patch.object(User, "save", create_conflict):
            response = self.client.post(
                "/api/user/",
                {
                    "payload": dumps(
                        {
                            "external_id": "42",
                            "profile": {
                                "username": "remote-race",
                                "email": "remote-race@example.com",
                            },
                        },
                        key=settings.PAYMENT_SECRET,
                        salt="weblate.user",
                    )
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            User.objects.get(email="remote-race@example.com").username, "remote-race-1"
        )

    def test_user_external_id_normalizes_null_profile_values(self) -> None:
        response = self.client.post(
            "/api/user/",
            {
                "payload": dumps(
                    {
                        "external_id": "42",
                        "profile": {
                            "username": "remote",
                            "last_name": None,
                            "email": None,
                        },
                    },
                    key=settings.PAYMENT_SECRET,
                    salt="weblate.user",
                )
            },
        )

        self.assertEqual(response.status_code, 200)
        user = User.objects.get(username="remote")
        self.assertEqual(user.email, "")
        self.assertEqual(user.last_name, "")

    def test_user_external_id_normalizes_fallback_username(self) -> None:
        response = self.client.post(
            "/api/user/",
            {
                "payload": dumps(
                    {
                        "external_id": "bad id!" * 30,
                        "profile": {"email": "remote@example.com"},
                    },
                    key=settings.PAYMENT_SECRET,
                    salt="weblate.user",
                )
            },
        )

        self.assertEqual(response.status_code, 200)
        user = User.objects.get(email="remote@example.com")
        self.assertLessEqual(len(user.username), get_username_max_length())
        self.assertNotIn(" ", user.username)
        self.assertNotIn("!", user.username)

    def test_user_external_id_prefers_is_active(self) -> None:
        response = self.client.post(
            "/api/user/",
            {
                "payload": dumps(
                    {
                        "external_id": "42",
                        "profile": {
                            "username": "remote",
                            "email": "remote@example.com",
                            "active": True,
                            "is_active": False,
                        },
                    },
                    key=settings.PAYMENT_SECRET,
                    salt="weblate.user",
                )
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.get(username="remote").is_active)

    def test_hosted_identity_update_does_not_cycle_unusable_password(self) -> None:
        user = self.create_user()
        user.set_unusable_password()
        user.save(update_fields=["password"])
        HostedIdentity.objects.create(
            provider="https://hosted.weblate.org/idp/metadata",
            external_id="42",
            user=user,
        )
        old_password = user.password

        sync_hosted_identity(
            provider="https://hosted.weblate.org/idp/metadata",
            external_id="42",
            profile={"email": "renamed@example.com"},
        )

        user.refresh_from_db()
        self.assertEqual(user.email, "renamed@example.com")
        self.assertEqual(user.password, old_password)

    def test_linked_hosted_user_retains_duplicate_email(self) -> None:
        user = User.objects.create_user(
            username="linked-user", email="duplicate@example.com"
        )
        User.objects.create_user(
            username="historical-duplicate", email="DUPLICATE@example.com"
        )
        HostedIdentity.objects.create(
            provider="https://hosted.weblate.org/idp/metadata",
            external_id="42",
            user=user,
        )

        synced_user, created = sync_hosted_identity(
            provider="https://hosted.weblate.org/idp/metadata",
            external_id="42",
            profile={"email": "duplicate@example.com"},
        )

        self.assertFalse(created)
        self.assertEqual(synced_user, user)
        user.refresh_from_db()
        self.assertEqual(user.email, "duplicate@example.com")

    def test_hosted_sync_serializes_email_allocation(self) -> None:
        sync_hosted_identity(
            provider="https://hosted.weblate.org/idp/metadata",
            external_id="email-lock",
            profile={"email": "serialized@example.com"},
        )

        self.assertTrue(
            ExternalSyncState.objects.filter(key=EMAIL_ALLOCATION_LOCK_KEY).exists()
        )

    def test_user_external_id_does_not_link_existing_username(self) -> None:
        user = self.create_user()
        response = self.client.post(
            "/api/user/",
            {
                "payload": dumps(
                    {
                        "external_id": "42",
                        "profile": {
                            "username": user.username,
                            "email": "new@example.com",
                        },
                    },
                    key=settings.PAYMENT_SECRET,
                    salt="weblate.user",
                )
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "User created"})
        user.refresh_from_db()
        self.assertNotEqual(user.email, "new@example.com")
        created = User.objects.get(email="new@example.com")
        self.assertEqual(created.username, f"{user.username}-1")
        self.assertEqual(
            HostedIdentity.objects.get(external_id="42").user,
            created,
        )

    def test_user_external_id_unique_per_provider_user(self) -> None:
        user = self.create_user()
        HostedIdentity.objects.create(
            provider="https://hosted.weblate.org/idp/metadata",
            external_id="old",
            user=user,
        )

        with self.assertRaises(IntegrityError), transaction.atomic():
            HostedIdentity.objects.create(
                provider="https://hosted.weblate.org/idp/metadata",
                external_id="new",
                user=user,
            )

        HostedIdentity.objects.create(
            provider="https://other.example/idp/metadata",
            external_id="new",
            user=user,
        )

    def test_user_external_id_deletes_losing_race_user(self) -> None:
        def create_existing_identity(
            *_args: object, **_kwargs: object
        ) -> tuple[HostedIdentity, bool]:
            user = User.objects.create_user(
                username="winner", email="winner@example.com"
            )
            identity = HostedIdentity.objects.create(
                provider="https://hosted.weblate.org/idp/metadata",
                external_id="42",
                user=user,
            )
            return identity, False

        with patch(
            "weblate_web.hosted_users.HostedIdentity.objects.get_or_create",
            side_effect=create_existing_identity,
        ):
            user, created = sync_hosted_identity(
                provider="https://hosted.weblate.org/idp/metadata",
                external_id="42",
                profile={"email": "remote@example.com"},
            )

        self.assertFalse(created)
        self.assertIsNotNone(user)
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(User.objects.get().email, "remote@example.com")

    def test_user_external_id_rejects_duplicate_email_candidates(self) -> None:
        User.objects.create_user(username="first", email="dup@example.com")
        User.objects.create_user(username="second", email="DUP@example.com")
        response = self.client.post(
            "/api/user/",
            {
                "payload": dumps(
                    {
                        "external_id": "42",
                        "profile": {
                            "username": "remote",
                            "email": "dup@example.com",
                        },
                    },
                    key=settings.PAYMENT_SECRET,
                    salt="weblate.user",
                )
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            User.objects.filter(email__iexact="dup@example.com").count(), 2
        )
        self.assertFalse(HostedIdentity.objects.filter(external_id="42").exists())

    def test_user_database_error(self) -> None:
        with patch(
            "weblate_web.views.sync_hosted_payload",
            side_effect=IntegrityError("broken"),
        ):
            response = self.client.post(
                "/api/user/",
                {
                    "payload": dumps(
                        {"external_id": "42"},
                        key=settings.PAYMENT_SECRET,
                        salt="weblate.user",
                    )
                },
            )

        self.assertEqual(response.status_code, 400)

    def test_user_missing_external_id_is_not_synchronized(self) -> None:
        response = self.client.post(
            "/api/user/",
            {
                "payload": dumps(
                    {
                        "profile": {
                            "username": "remote",
                            "email": "remote@example.com",
                        }
                    },
                    key=settings.PAYMENT_SECRET,
                    salt="weblate.user",
                )
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(User.objects.filter(username="remote").exists())

    def test_user_invalid_payload_type(self) -> None:
        response = self.client.post(
            "/api/user/",
            {
                "payload": dumps(
                    ["external_id", "42"],
                    key=settings.PAYMENT_SECRET,
                    salt="weblate.user",
                )
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(HostedIdentity.objects.exists())

    @override_settings(HOSTED_USER_SYNC_API="https://hosted.example/users/")
    @responses.activate
    def test_sync_hosted_users_counts_successful_payloads(self) -> None:
        responses.add(
            responses.POST,
            "https://hosted.example/users/",
            json={
                "payload": dumps(
                    {
                        "cursor": "cursor-1",
                        "users": [
                            {"external_id": " "},
                            {"username": "broken"},
                            {
                                "external_id": "42",
                                "profile": {
                                    "username": "remote",
                                    "email": "remote@example.com",
                                },
                            },
                        ],
                    },
                    key=settings.PAYMENT_SECRET,
                    salt=USER_SYNC_RESPONSE_SALT,
                )
            },
        )
        output = StringIO()
        error = StringIO()

        call_command("sync_hosted_users", "--verbose", stdout=output, stderr=error)

        self.assertIn("Synchronized 1 hosted users", output.getvalue())
        self.assertIn("Skipping hosted user payload", error.getvalue())
        self.assertIn("Not advancing hosted user sync cursor", error.getvalue())
        self.assertTrue(User.objects.filter(username="remote").exists())
        self.assertEqual(ExternalSyncState.objects.get(key="hosted-users").cursor, "")

    @override_settings(HOSTED_USER_SYNC_API="https://hosted.example/users/")
    @responses.activate
    def test_sync_hosted_users_ignores_unrelated_duplicate_emails(self) -> None:
        User.objects.create_user(username="duplicate-a", email="dup@example.com")
        User.objects.create_user(username="duplicate-b", email="DUP@example.com")
        responses.add(
            responses.POST,
            "https://hosted.example/users/",
            json={
                "payload": dumps(
                    {
                        "cursor": "cursor-after-duplicates",
                        "users": [
                            {
                                "external_id": "unrelated",
                                "profile": {
                                    "username": "unrelated",
                                    "email": "unrelated@example.com",
                                },
                            }
                        ],
                    },
                    key=settings.PAYMENT_SECRET,
                    salt=USER_SYNC_RESPONSE_SALT,
                )
            },
        )

        call_command("sync_hosted_users")

        self.assertTrue(User.objects.filter(username="unrelated").exists())
        self.assertEqual(
            ExternalSyncState.objects.get(key="hosted-users").cursor,
            "cursor-after-duplicates",
        )

    @override_settings(HOSTED_USER_SYNC_API="https://hosted.example/users/")
    @responses.activate
    def test_sync_hosted_users_skips_empty_external_id(self) -> None:
        responses.add(
            responses.POST,
            "https://hosted.example/users/",
            json={
                "payload": dumps(
                    {"cursor": "cursor-1", "users": [{"external_id": " "}]},
                    key=settings.PAYMENT_SECRET,
                    salt=USER_SYNC_RESPONSE_SALT,
                )
            },
        )
        output = StringIO()
        error = StringIO()

        call_command("sync_hosted_users", "--verbose", stdout=output, stderr=error)

        self.assertIn("Synchronized 0 hosted users", output.getvalue())
        self.assertIn("Skipping hosted user payload", error.getvalue())
        self.assertIn("Not advancing hosted user sync cursor", error.getvalue())
        self.assertEqual(ExternalSyncState.objects.get(key="hosted-users").cursor, "")

    @override_settings(HOSTED_USER_SYNC_API="https://hosted.example/users/")
    @responses.activate
    def test_sync_hosted_users_only_missing(self) -> None:
        existing = User.objects.create_user(
            username="existing", email="existing@example.com"
        )
        HostedIdentity.objects.create(
            provider="https://hosted.weblate.org/idp/metadata",
            external_id="42",
            user=existing,
        )
        responses.add(
            responses.POST,
            "https://hosted.example/users/",
            json={
                "payload": dumps(
                    {
                        "cursor": "cursor-1",
                        "users": [
                            {
                                "external_id": "42",
                                "profile": {
                                    "username": "existing-renamed",
                                    "email": "existing@example.com",
                                },
                            },
                            {
                                "external_id": "43",
                                "profile": {
                                    "username": "missing",
                                    "email": "missing@example.com",
                                },
                            },
                        ],
                    },
                    key=settings.PAYMENT_SECRET,
                    salt=USER_SYNC_RESPONSE_SALT,
                )
            },
        )
        output = StringIO()
        error = StringIO()

        call_command(
            "sync_hosted_users",
            "--verbose",
            "--only-missing",
            stdout=output,
            stderr=error,
        )

        self.assertIn("Skipped 1 already linked hosted users", output.getvalue())
        self.assertIn("Synchronized 1 hosted users", output.getvalue())
        self.assertIn("Not advancing hosted user sync cursor", error.getvalue())
        existing.refresh_from_db()
        self.assertEqual(existing.username, "existing")
        self.assertTrue(User.objects.filter(username="missing").exists())
        self.assertEqual(ExternalSyncState.objects.get(key="hosted-users").cursor, "")

    @override_settings(HOSTED_USER_SYNC_API="https://hosted.example/users/")
    @responses.activate
    def test_sync_hosted_users_updates_cursor(self) -> None:
        responses.add(
            responses.POST,
            "https://hosted.example/users/",
            json={
                "payload": dumps(
                    {
                        "cursor": "cursor-1",
                        "users": [
                            {
                                "external_id": "42",
                                "profile": {
                                    "username": "remote",
                                    "email": "remote@example.com",
                                },
                            },
                        ],
                    },
                    key=settings.PAYMENT_SECRET,
                    salt=USER_SYNC_RESPONSE_SALT,
                )
            },
        )
        output = StringIO()
        error = StringIO()

        call_command("sync_hosted_users", "--verbose", stdout=output, stderr=error)

        self.assertIn("Synchronized 1 hosted users", output.getvalue())
        self.assertEqual(error.getvalue(), "")
        self.assertEqual(
            ExternalSyncState.objects.get(key="hosted-users").cursor, "cursor-1"
        )

    @override_settings(HOSTED_USER_SYNC_API="https://hosted.example/users/")
    @responses.activate
    def test_sync_hosted_users_invalid_json_response(self) -> None:
        responses.add(
            responses.POST,
            "https://hosted.example/users/",
            body="not json",
        )

        with self.assertRaisesMessage(
            RuntimeError, "Invalid hosted user sync response"
        ):
            call_command("sync_hosted_users")

    @override_settings(HOSTED_USER_SYNC_API="https://hosted.example/users/")
    def test_sync_hosted_users_invalid_response_payload(self) -> None:
        invalid_responses: tuple[object, ...] = (
            [],
            {},
            {"payload": 1},
            {"payload": "invalid"},
            {
                "payload": dumps(
                    ["not", "a", "dict"],
                    key=settings.PAYMENT_SECRET,
                    salt=USER_SYNC_RESPONSE_SALT,
                )
            },
        )

        for response_json in invalid_responses:
            with self.subTest(response=response_json), responses.RequestsMock() as rsps:
                rsps.add(
                    responses.POST,
                    "https://hosted.example/users/",
                    json=response_json,
                )

                with self.assertRaisesMessage(
                    RuntimeError, "Invalid hosted user sync response"
                ):
                    call_command("sync_hosted_users")

    @override_settings(HOSTED_USER_SYNC_API="https://hosted.example/users/")
    @responses.activate
    def test_sync_hosted_users_without_cursor(self) -> None:
        responses.add(
            responses.POST,
            "https://hosted.example/users/",
            json={
                "payload": dumps(
                    {"users": []},
                    key=settings.PAYMENT_SECRET,
                    salt=USER_SYNC_RESPONSE_SALT,
                )
            },
        )
        output = StringIO()

        call_command("sync_hosted_users", "--verbose", stdout=output)

        self.assertIn("Synchronized 0 hosted users", output.getvalue())
        self.assertEqual(ExternalSyncState.objects.get(key="hosted-users").cursor, "")

    def test_fetch_vat_denied(self) -> None:
        response = self.client.post(reverse("js-vat"))
        self.assertEqual(response.status_code, 302)

    @responses.activate
    def test_fetch_vat(self) -> None:
        self.login()
        mock_vies()
        cnb_mock_rates()
        response = self.client.post(reverse("js-vat"))
        self.assertEqual(response.status_code, 400)
        response = self.client.post(reverse("js-vat"), {"vat": "CZ8003283018"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "countryCode": "CZ",
                "vatNumber": "8003280318",
                "requestDate": "2024-07-09",
                "valid": True,
                "name": "Ing. Michal Čihař",
                "address": "Nábřežní 694\nCVIKOV II\n471 54  CVIKOV",
            },
        )


@override_settings(
    NOTIFY_SUBSCRIPTION=["noreply@example.com"],
    PAYMENT_DEBUG=True,
)
class ExpiryTest(FakturaceTestCase):
    def test_customer_extra_upcoming_notification_days_validation(self) -> None:
        customer = Customer(
            user_id=-1,
            name="TEST CUSTOMER",
            address=TEST_CUSTOMER["address"],
            city=TEST_CUSTOMER["city"],
            postcode=TEST_CUSTOMER["postcode"],
            country="US",
            origin="https://example.com/customer",
            upcoming_payment_notification_days=366,
        )
        with self.assertRaises(ValidationError) as exc:
            customer.full_clean()
        self.assertEqual(
            list(exc.exception.message_dict),
            ["upcoming_payment_notification_days"],
        )

    def test_customer_extra_upcoming_notification_days_conflicts_with_default(
        self,
    ) -> None:
        service = self.create_service()
        customer = service.customer
        customer.upcoming_payment_notification_days = 31
        with self.assertRaises(ValidationError) as exc:
            customer.full_clean()
        self.assertEqual(
            list(exc.exception.message_dict),
            ["upcoming_payment_notification_days"],
        )

    def test_customer_extra_upcoming_notification_days_allows_31_for_monthly_only(
        self,
    ) -> None:
        service = self.create_service(
            years=0, days=45, recurring="", package="test:test-1-m"
        )
        customer = service.customer
        customer.upcoming_payment_notification_days = 31
        customer.full_clean()

    def _create_invoice_case(
        self,
        customer: Customer,
        *,
        kind: InvoiceKind,
        description: str,
        issue_days: int = 0,
        payment_states: tuple[int, ...] = (),
    ) -> tuple[Invoice, list[str]]:
        invoice = Invoice.objects.create(
            customer=customer,
            kind=kind,
            category=ServiceCategory.HOSTING,
            vat_rate=21,
            issue_date=timezone.localdate() + timedelta(days=issue_days),
        )
        invoice.invoiceitem_set.create(description=description, unit_price=100)

        relation = "draft_invoice" if kind == InvoiceKind.PROFORMA else "paid_invoice"
        payment_urls = []
        for index, state in enumerate(payment_states):
            payment = Payment.objects.create(
                customer=customer,
                amount=121,
                amount_fixed=True,
                description=f"{description} payment {index}",
                backend="pay",
                state=state,
                **{relation: invoice},
            )
            payment_urls.append(payment.get_payment_url())

        return invoice, payment_urls

    def _prepare_upcoming_invoice_cases(  # ruff:ignore[too-many-locals]
        self, customer: Customer
    ) -> UpcomingInvoiceCases:
        proforma, proforma_urls = self._create_invoice_case(
            customer,
            kind=InvoiceKind.PROFORMA,
            description="Pending pro forma",
            payment_states=(Payment.NEW, Payment.PENDING),
        )
        invoice, invoice_urls = self._create_invoice_case(
            customer,
            kind=InvoiceKind.INVOICE,
            description="Pending invoice",
            payment_states=(Payment.PENDING, Payment.NEW),
        )
        old_invoice, _ = self._create_invoice_case(
            customer,
            kind=InvoiceKind.INVOICE,
            description="Old invoice",
            issue_days=-40,
        )
        old_proforma, _ = self._create_invoice_case(
            customer,
            kind=InvoiceKind.PROFORMA,
            description="Old pro forma",
            issue_days=-40,
        )
        rejected_proforma, rejected_proforma_urls = self._create_invoice_case(
            customer,
            kind=InvoiceKind.PROFORMA,
            description="Rejected pro forma",
            payment_states=(Payment.REJECTED,),
        )
        rejected_invoice, rejected_invoice_urls = self._create_invoice_case(
            customer,
            kind=InvoiceKind.INVOICE,
            description="Rejected invoice",
            payment_states=(Payment.REJECTED,),
        )
        recovered_proforma, recovered_proforma_urls = self._create_invoice_case(
            customer,
            kind=InvoiceKind.PROFORMA,
            description="Recovered pro forma",
            payment_states=(Payment.REJECTED, Payment.PROCESSED),
        )
        recovered_invoice, recovered_invoice_urls = self._create_invoice_case(
            customer,
            kind=InvoiceKind.INVOICE,
            description="Recovered invoice",
            payment_states=(Payment.REJECTED, Payment.PROCESSED),
        )
        paid_invoice, paid_invoice_urls = self._create_invoice_case(
            customer,
            kind=InvoiceKind.INVOICE,
            description="Paid invoice",
            payment_states=(Payment.PROCESSED,),
        )
        return UpcomingInvoiceCases(
            proforma=proforma,
            proforma_urls=proforma_urls,
            invoice=invoice,
            invoice_urls=invoice_urls,
            old_invoice=old_invoice,
            old_proforma=old_proforma,
            rejected_proforma=rejected_proforma,
            rejected_proforma_urls=rejected_proforma_urls,
            rejected_invoice=rejected_invoice,
            rejected_invoice_urls=rejected_invoice_urls,
            recovered_proforma=recovered_proforma,
            recovered_proforma_urls=recovered_proforma_urls,
            recovered_invoice=recovered_invoice,
            recovered_invoice_urls=recovered_invoice_urls,
            paid_invoice=paid_invoice,
            paid_invoice_urls=paid_invoice_urls,
        )

    def test_expiring_donate(self) -> None:
        donation = self.create_donation(years=0, days=-2, recurring="")
        subscription = cast("Subscription", donation.donation_subscription)
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications("Expiring subscriptions on weblate.org")
        RecurringPaymentsCommand.handle_donations()
        self.assert_notifications(
            "Your expired payment on weblate.org",
            "Your expired payment on weblate.org",
        )
        subscription.refresh_from_db()
        self.assertFalse(subscription.enabled)
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications()

    def test_expiring_donate_full_command_keeps_summary(self) -> None:
        donation = self.create_donation(years=0, recurring="")
        subscription = cast("Subscription", donation.donation_subscription)
        timestamp = timezone.now().replace(day=1)
        subscription.expires = timestamp - timedelta(days=2)
        subscription.save(update_fields=["expires"])

        with patch(
            "weblate_web.management.commands.recurring_payments.timezone.now",
            return_value=timestamp,
        ):
            call_command("recurring_payments")

        self.assert_notifications(
            "Expiring subscriptions on weblate.org",
            "Your expired payment on weblate.org",
            "Your expired payment on weblate.org",
        )
        subscription.refresh_from_db()
        self.assertFalse(subscription.enabled)

    def test_expiring_recurring_donate(self) -> None:
        donation = self.create_donation(years=0, days=-2)
        subscription = cast("Subscription", donation.donation_subscription)
        payment = subscription.payment_obj
        payment.paid_invoice = Invoice.objects.create(
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.DONATE,
            customer=payment.customer,
        )
        payment.save(update_fields=["paid_invoice"])
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications()
        RecurringPaymentsCommand.handle_donations()
        self.assert_notifications("Your payment on weblate.org")
        repeated = Payment.objects.get(repeat=payment)
        repeated_invoice = cast("Invoice", repeated.paid_invoice)
        self.assertEqual(repeated_invoice.category, ServiceCategory.DONATE)
        RecurringPaymentsCommand.handle_donations()
        self.assert_notifications()

    @override_settings(**THEPAY2_MOCK_SETTINGS)
    @responses.activate
    def test_lost_thepay_renewal_response_is_reconciled_by_uid(self) -> None:
        endpoint = re.compile(
            r"https://demo.api.thepay.cz/v2/projects/42/payments/[a-f0-9-]{36}/savedauthorization"
        )
        subscriptions = [
            self.create_service(years=0, days=-2).subscription_set.get(),
            self.create_donation(years=0, days=-2).subscription_set.get(),
            self.create_donation(years=0, days=-2).subscription_set.get(),
        ]
        parents = [subscription.payment_obj for subscription in subscriptions]
        Payment.objects.filter(pk__in=[parent.pk for parent in parents]).update(
            backend="thepay2-card"
        )
        expiries = [subscription.expires for subscription in subscriptions]
        lost_parents = {str(parent.pk) for parent in parents[:2]}
        provider_payments = {}
        submitted = []

        def charge(request):
            payload = json.loads(request.body)
            submitted.append(payload["uid"])
            provider_payments[payload["uid"]] = payload["value"]
            if request.url.split("/")[-2] in lost_parents:
                raise Timeout("ThePay accepted the charge but the response was lost")
            return 200, {}, json.dumps({"state": "paid"})

        responses.add_callback(responses.POST, endpoint, callback=charge)
        RecurringPaymentsCommand.handle_recurring_payments()
        self.assert_notifications("Your payment on weblate.org")

        lookups = []
        for parent in parents[:2]:
            child = Payment.objects.get(repeat=parent)
            self.assertEqual(child.state, Payment.PENDING)
            self.assertEqual(child.details["recurring_attempt"], 1)
            value = provider_payments[str(child.pk)]
            self.assertEqual(
                value,
                {
                    "amount": str(child.vat_amount_minor),
                    "currency": child.get_currency_display(),
                },
            )
            lookups.append(
                responses.get(
                    f"https://demo.api.thepay.cz/v1/projects/42/payments/{child.pk}",
                    json={
                        "state": "paid",
                        "paid_amount": int(value["amount"]),
                        "currency": value["currency"],
                    },
                )
            )

        RecurringPaymentsCommand.handle_recurring_payments()
        RecurringPaymentsCommand.handle_recurring_payments()
        self.assertEqual(len(submitted), 3)
        self.assertEqual([lookup.call_count for lookup in lookups], [1, 1])
        for subscription, expiry, parent in zip(
            subscriptions, expiries, parents, strict=True
        ):
            subscription.refresh_from_db()
            self.assertEqual(subscription.expires, expiry + relativedelta(years=1))
            self.assertEqual(
                Payment.objects.get(repeat=parent).state, Payment.PROCESSED
            )
        self.assert_notifications(
            "Your payment on weblate.org", "Your payment on weblate.org"
        )

    @override_settings(**THEPAY2_MOCK_SETTINGS)
    @responses.activate
    def test_missing_thepay_renewal_is_held_until_confirmed_failed(self) -> None:
        donation = self.create_donation(years=0, days=-2)
        parent = donation.subscription_set.get().payment_obj
        parent.backend = "thepay2-card"
        parent.save(update_fields=["backend"])
        endpoint = f"https://demo.api.thepay.cz/v2/projects/42/payments/{parent.pk}/savedauthorization"
        charge = responses.post(endpoint, body=Timeout())
        RecurringPaymentsCommand.handle_donations()
        child = Payment.objects.get(repeat=parent)
        # Simulate a child left behind by an older worker.
        Payment.objects.filter(pk=child.pk).update(state=Payment.NEW)
        detail = f"https://demo.api.thepay.cz/v1/projects/42/payments/{child.pk}"
        missing = responses.get(
            detail, status=404, json={"message": "Payment not found"}
        )
        with patch("sentry_sdk.capture_message") as capture:
            RecurringPaymentsCommand.handle_donations()
            RecurringPaymentsCommand.handle_donations()
        self.assertEqual(missing.call_count, 2)
        capture.assert_called_once()
        child.refresh_from_db()
        self.assertEqual(child.state, Payment.PENDING)
        self.assertTrue(child.details["thepay_renewal_not_found"])
        self.assert_notifications()

        failure = responses.get(detail, json={"state": "error"})
        RecurringPaymentsCommand.handle_donations()
        self.assertEqual(charge.call_count, 1)
        self.assertEqual(failure.call_count, 1)
        child.refresh_from_db()
        self.assertEqual(child.state, Payment.REJECTED)
        self.assert_notifications("Your payment on weblate.org failed")

        retry = responses.post(endpoint, json={"state": "paid"})
        RecurringPaymentsCommand.handle_donations()
        self.assertEqual(retry.call_count, 1)
        replacement = Payment.objects.get(repeat=parent, state=Payment.PROCESSED)
        self.assertEqual(replacement.details["recurring_attempt"], 2)

    def test_expired_thepay_authorization_stops_donation_retries(self) -> None:
        donation = self.create_donation(years=0, days=-2)
        subscription = cast("Subscription", donation.donation_subscription)
        expires = subscription.expires
        parent = subscription.payment_obj
        parent.backend = "thepay2-card"
        parent.save(update_fields=["backend"])
        with patch(
            "weblate_web.payments.backends.ThePay2Card.request",
            return_value={
                "state": "error",
                "message": "Parent payment expired.",
                "parent": {"recurring_payments_available": False},
            },
        ) as request:
            RecurringPaymentsCommand.handle_donations()
            mails = self.assert_notifications("Your payment on weblate.org failed")
            self.assertIn("Automatic renewal has stopped", mails[0].body)
            self.assertIn("Parent payment expired.", mails[0].body)
            self.assertIn("automatic renewal attempt 1 of 3", mails[0].body)
            self.assertIn("This was the last automatic renewal attempt.", mails[0].body)
            self.assertNotIn("We will retry automatic renewal.", mails[0].body)
            attempt = Payment.objects.get(repeat=parent)
            self.assertEqual(attempt.state, Payment.REJECTED)
            self.assertTrue(attempt.has_unavailable_recurring_authorization)
            parent.refresh_from_db()
            self.assertEqual(parent.state, Payment.PROCESSED)
            self.assertEqual(parent.recurring, "")
            subscription.refresh_from_db()
            self.assertEqual(subscription.expires, expires)
            RecurringPaymentsCommand.handle_donations()
        request.assert_called_once()
        interaction = parent.customer.interaction_set.get(
            details__reason=Payment.RECURRING_AUTHORIZATION_FAILURE
        )
        self.assertEqual(interaction.details["payment_id"], str(parent.pk))
        self.assertEqual(interaction.details["failed_payment_id"], str(attempt.pk))
        self.assert_notifications(
            "Your expired payment on weblate.org",
            "Your expired payment on weblate.org",
        )

    @override_settings(**THEPAY2_MOCK_SETTINGS)
    @responses.activate
    def test_paid_thepay_renewal_applies_term_when_authorization_ends(self) -> None:
        cnb_mock_rates()
        for is_donation in (True, False):
            with self.subTest(is_donation=is_donation):
                if is_donation:
                    service = self.create_donation(years=0, days=-2)
                    run_renewals = RecurringPaymentsCommand.handle_donations
                else:
                    service = self.create_service(years=0, days=-2)
                    run_renewals = RecurringPaymentsCommand.handle_subscriptions
                subscription = service.subscription_set.get()
                expires = subscription.expires
                parent = subscription.payment_obj
                parent.backend = "thepay2-card"
                if not is_donation:
                    parent.paid_invoice = Invoice.objects.create(
                        customer=parent.customer,
                        category=subscription.package.category,
                        kind=InvoiceKind.INVOICE,
                        prepaid=True,
                    )
                parent.save(update_fields=["backend", "paid_invoice"])
                charge = responses.post(
                    f"https://demo.api.thepay.cz/v2/projects/42/payments/{parent.pk}/savedauthorization",
                    status=202,
                    json={
                        "state": "waiting_for_confirmation",
                        "parent": {"recurring_payments_available": False},
                    },
                )

                run_renewals()

                child = Payment.objects.get(repeat=parent)
                self.assertEqual(child.draft_invoice_id is None, is_donation)
                self.assertEqual(child.state, Payment.PENDING)
                self.assert_notifications()
                parent.refresh_from_db()
                self.assertEqual(parent.recurring, "")
                detail = (
                    f"https://demo.api.thepay.cz/v1/projects/42/payments/{child.pk}"
                )
                pending = responses.get(
                    detail, json={"state": "waiting_for_confirmation"}
                )
                run_renewals()
                self.assertEqual(pending.call_count, 1)
                child.refresh_from_db()
                self.assertEqual(child.state, Payment.PENDING)
                responses.get(
                    detail,
                    json={
                        "state": "paid",
                        "paid_amount": child.vat_amount_minor,
                        "currency": child.get_currency_display(),
                    },
                )
                with patch(
                    "weblate_web.management.commands.recurring_payments.timezone.now",
                    return_value=timezone.now() + timedelta(days=15),
                ):
                    run_renewals()
                child.refresh_from_db()
                self.assertEqual(child.state, Payment.PROCESSED)
                self.assertFalse(child.has_unavailable_recurring_authorization)
                parent.refresh_from_db()
                self.assertEqual(parent.recurring, "")
                subscription.refresh_from_db()
                self.assertEqual(subscription.expires, expires + relativedelta(years=1))
                self.assertTrue(subscription.enabled)
                self.assert_notifications("Your payment on weblate.org")
                interaction = parent.customer.interaction_set.get(
                    details__reason=Payment.RECURRING_AUTHORIZATION_FAILURE
                )
                self.assertEqual(interaction.details["child_payment_id"], str(child.pk))

                with patch(
                    "weblate_web.management.commands.recurring_payments.timezone.now",
                    return_value=subscription.expires,
                ):
                    run_renewals()
                self.assertEqual(charge.call_count, 1)
                self.assertEqual(Payment.objects.filter(repeat=parent).count(), 1)
                self.assertNotIn(
                    "Your payment on weblate.org failed",
                    [m.subject for m in mail.outbox],
                )
                mail.outbox.clear()

    def test_expiring_donate_notify_user(self) -> None:
        self.create_donation(years=0, days=7, recurring="")
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        mails = self.assert_notifications(
            "Expiring subscriptions on weblate.org",
            "Your upcoming payment on weblate.org",
            "Your upcoming payment on weblate.org",
        )
        self.assertEqual("Your upcoming payment on weblate.org", mails[0].subject)
        self.assertIn("€100", cast("str", mails[0].alternatives[0][0]))
        self.assertIn("€100", mails[0].body)
        self.assertIn("Your donation on weblate.org should renew soon", mails[0].body)
        self.assertNotIn("Your subscription on weblate.org", mails[0].body)

    def test_expiring_recurring_donate_notify_user(self) -> None:
        self.create_donation(years=0, days=7)
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        mails = self.assert_notifications(
            "Your upcoming payment on weblate.org",
            "Your upcoming payment on weblate.org",
        )
        self.assertIn("€100", cast("str", mails[0].alternatives[0][0]))
        self.assertIn("€100", mails[0].body)

    def test_expiring_donate_notify_user_extra_customer_notification(self) -> None:
        donation = self.create_donation(years=0, days=14, recurring="")
        donation.customer.upcoming_payment_notification_days = 14
        donation.customer.save(update_fields=["upcoming_payment_notification_days"])
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications(
            "Expiring subscriptions on weblate.org",
            "Your upcoming payment on weblate.org",
            "Your upcoming payment on weblate.org",
        )

    def test_expiring_donate_notify_user_extra_customer_notification_before_default(
        self,
    ) -> None:
        donation = self.create_donation(years=0, days=45, recurring="")
        donation.customer.upcoming_payment_notification_days = 45
        donation.customer.save(update_fields=["upcoming_payment_notification_days"])
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications(
            "Your upcoming payment on weblate.org",
            "Your upcoming payment on weblate.org",
        )

    def test_expiring_donate_notify_user_extra_customer_notification_disabled(
        self,
    ) -> None:
        donation = self.create_donation(years=0, days=14, recurring="")
        donation.customer.upcoming_payment_notification_days = 0
        donation.customer.save(update_fields=["upcoming_payment_notification_days"])
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications("Expiring subscriptions on weblate.org")

    def test_expired_donate_notify_user_monthly_after_two_months(self) -> None:
        donation = self.create_donation(years=0, days=-62, recurring="")
        subscription = cast("Subscription", donation.donation_subscription)
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        mails = self.assert_notifications(
            "Expiring subscriptions on weblate.org",
            "Your upcoming payment on weblate.org",
            "Your upcoming payment on weblate.org",
        )
        self.assertIn("Your donation on weblate.org is expired", mails[0].body)
        subscription.refresh_from_db()
        self.assertFalse(subscription.enabled)
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications()

    def test_expired_donate_notify_user_not_weekly_after_two_months(self) -> None:
        self.create_donation(years=0, days=-63, recurring="")
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications("Expiring subscriptions on weblate.org")

    def test_expired_donate_cleanup_after_grace_period(self) -> None:
        donation = self.create_donation(years=0, days=-11, recurring="")
        subscription = cast("Subscription", donation.donation_subscription)
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications("Expiring subscriptions on weblate.org")
        subscription.refresh_from_db()
        self.assertFalse(subscription.enabled)
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications()

    def test_expiring_subscription(self) -> None:
        self.create_service(years=0, days=-2, recurring="")
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications("Expiring subscriptions on weblate.org")
        RecurringPaymentsCommand.handle_subscriptions()
        self.assert_notifications(
            "Your expired payment on weblate.org", "Your expired payment on weblate.org"
        )

    def test_expiring_recurring_subscription(self) -> None:
        self.create_service(years=0, days=-2)
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications()
        RecurringPaymentsCommand.handle_subscriptions()
        self.assert_notifications("Your payment on weblate.org")
        RecurringPaymentsCommand.handle_subscriptions()
        self.assert_notifications()

    def test_hosted_linked_subscription_skips_website_renewal(self) -> None:
        service = self.create_service(years=0, days=-2)
        service.hosted_billing = 42
        service.save(update_fields=["hosted_billing"])
        subscription = service.subscription_set.get()
        self.assertTrue(subscription.payment_obj.recurring)
        payments_before = Payment.objects.count()

        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        RecurringPaymentsCommand.handle_subscriptions()

        self.assert_notifications()
        self.assertEqual(Payment.objects.count(), payments_before)

    def test_expiring_subscription_notify_user(self) -> None:
        self.create_service(years=0, days=7, recurring="")
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        mails = self.assert_notifications(
            "Expiring subscriptions on weblate.org",
            "Your upcoming payment on weblate.org",
            "Your upcoming payment on weblate.org",
        )
        self.assertIn(
            "Your subscription on weblate.org should renew soon", mails[0].body
        )
        self.assertNotIn("Your donation on weblate.org", mails[0].body)

    def test_subscription_payment_delete_is_restricted(self) -> None:
        service = self.create_service(years=0, days=-7)
        subscription = service.subscription_set.get()
        self.assertIsNotNone(subscription.payment)
        payment = cast("Payment", subscription.payment)
        with self.assertRaises(RestrictedError):
            payment.delete()
        subscription.refresh_from_db()
        self.assertEqual(subscription.payment, payment)

    def test_expired_subscription_notify_user_monthly_after_two_months(self) -> None:
        self.create_service(years=0, days=-62, recurring="")
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications(
            "Expiring subscriptions on weblate.org",
            "Your expired payment on weblate.org",
            "Your expired payment on weblate.org",
        )

    def test_expired_subscription_notify_user_not_weekly_after_two_months(self) -> None:
        self.create_service(years=0, days=-63, recurring="")
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications("Expiring subscriptions on weblate.org")

    def test_expiring_recurring_subscription_notify_user(self) -> None:
        self.create_service(years=0, days=7)
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications(
            "Your upcoming payment on weblate.org",
            "Your upcoming payment on weblate.org",
        )

    def test_expiring_subscription_notify_user_extra_customer_notification(
        self,
    ) -> None:
        service = self.create_service(years=0, days=14, recurring="")
        service.customer.upcoming_payment_notification_days = 14
        service.customer.save(update_fields=["upcoming_payment_notification_days"])
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications(
            "Expiring subscriptions on weblate.org",
            "Your upcoming payment on weblate.org",
            "Your upcoming payment on weblate.org",
        )

    def test_expiring_subscription_notify_user_extra_customer_notification_before_default(
        self,
    ) -> None:
        service = self.create_service(years=0, days=45, recurring="")
        service.customer.upcoming_payment_notification_days = 45
        service.customer.save(update_fields=["upcoming_payment_notification_days"])
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications(
            "Your upcoming payment on weblate.org",
            "Your upcoming payment on weblate.org",
        )

    def test_expiring_monthly_subscription_notify_user_31_days_before(self) -> None:
        service = self.create_service(
            years=0, days=31, recurring="", package="test:test-1-m"
        )
        service.customer.upcoming_payment_notification_days = 31
        service.customer.full_clean()
        service.customer.save(update_fields=["upcoming_payment_notification_days"])
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications(
            "Expiring subscriptions on weblate.org",
            "Your upcoming payment on weblate.org",
            "Your upcoming payment on weblate.org",
        )

    def test_expiring_subscription_notify_user_extra_customer_notification_disabled(
        self,
    ) -> None:
        service = self.create_service(years=0, days=14, recurring="")
        service.customer.upcoming_payment_notification_days = 0
        service.customer.save(update_fields=["upcoming_payment_notification_days"])
        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assert_notifications("Expiring subscriptions on weblate.org")

    def test_expiring_subscription_notify_user_lists_unpaid_invoices_and_recent_proformas(
        self,
    ) -> None:
        service = self.create_service(years=0, days=7)
        cases = self._prepare_upcoming_invoice_cases(service.customer)

        RecurringPaymentsCommand.notify_expiry(force_summary=True)
        mails = self.assert_notifications(
            "Your upcoming payment on weblate.org",
            "Your upcoming payment on weblate.org",
        )
        user_mail = next(
            mail
            for mail in mails
            if mail.subject == "Your upcoming payment on weblate.org"
        )
        html_body = cast("str", user_mail.alternatives[0][0])
        self.assertIn("There might already be an invoice for this renewal", html_body)
        self.assertIn(cases.proforma.number, html_body)
        self.assertIn(cases.invoice.number, html_body)
        self.assertIn(cases.old_invoice.number, html_body)
        self.assertIn(cases.rejected_proforma.number, html_body)
        self.assertIn(cases.rejected_invoice.number, html_body)
        self.assertNotIn(cases.old_proforma.number, html_body)
        self.assertNotIn(cases.paid_invoice.number, html_body)
        self.assertNotIn(cases.recovered_proforma.number, html_body)
        self.assertNotIn(cases.recovered_invoice.number, html_body)
        self.assertEqual(html_body.count(cases.proforma.number), 1)
        self.assertEqual(html_body.count(cases.invoice.number), 1)
        self.assertIn(cases.proforma_urls[1], html_body)
        self.assertIn(cases.invoice_urls[1], html_body)
        self.assertIn(cases.rejected_proforma_urls[0], html_body)
        self.assertIn(cases.rejected_invoice_urls[0], html_body)
        self.assertNotIn(cases.recovered_proforma_urls[1], html_body)
        self.assertNotIn(cases.recovered_invoice_urls[1], html_body)
        self.assertNotIn(cases.proforma_urls[0], html_body)
        self.assertNotIn(cases.invoice_urls[0], html_body)


class SubscriptionPricingTest(FakturaceTestCase):
    def test_upgrade_payment_rejects_invoice_priced_before_renewal(self) -> None:
        service = self.create_service(years=0, days=30, package="basic")
        subscription = service.subscription_set.get()
        upgrade_invoice = subscription.create_upgrade_invoice(
            kind=InvoiceKind.DRAFT,
            package=Package.objects.get(name="premium"),
        )
        upgrade_payment = upgrade_invoice.create_payment(recurring="y")
        renewal_invoice = subscription.create_invoice(kind=InvoiceKind.DRAFT)
        renewal_payment = renewal_invoice.create_payment(recurring="y")
        renewal_payment.state = Payment.ACCEPTED
        renewal_payment.save(update_fields=["state"])
        process_payment(renewal_payment)

        upgrade_payment.state = Payment.ACCEPTED
        upgrade_payment.save(update_fields=["state"])
        with self.assertRaises(UnprocessablePaymentError):
            process_payment(upgrade_payment)

        subscription.refresh_from_db()
        self.assertEqual(subscription.package.name, "basic")
        self.assertEqual(subscription.payment, renewal_payment)

    def test_new_payment_rejects_cross_period_active_upgrade(self) -> None:
        service = self.create_service(package="test:test-1")
        subscription = service.subscription_set.get()
        original_expiry = subscription.expires
        package = Package.objects.create(
            name="test:test-2-m",
            verbose="Weblate hosting (upgraded)",
            price=84,
            category=ServiceCategory.DEDICATED,
        )
        invoice = Subscription.new_subscription_invoice(
            kind=InvoiceKind.DRAFT,
            customer=service.customer,
            package=package,
            service=service,
        )
        payment = invoice.create_payment(recurring="m")
        payment.state = Payment.ACCEPTED
        payment.save(update_fields=["state"])
        with self.assertRaises(UnprocessablePaymentError):
            process_payment(payment)

        subscription.refresh_from_db()
        self.assertEqual(subscription.package.name, "test:test-1")
        self.assertEqual(subscription.expires, original_expiry)

        with override("en"):
            self.client.force_login(service.customer.owners.get())
            response = self.client.post(
                reverse("subscription-new"),
                {"plan": package.name, "service": str(service.pk)},
            )
            self.assertEqual(response.status_code, 404)


@override_settings(
    NOTIFY_SUBSCRIPTION=["noreply@example.com"],
    PAYMENT_DEBUG=True,
)
class ServiceTest(FakturaceTestCase):
    @override("en")
    def test_backup_setup_guidance(self) -> None:
        self.login()
        Package.objects.create(
            name="backup", verbose="Weblate backup service (yearly)", price=300
        )
        service = self.create_service(package="backup")
        connection_text = "Connect your Weblate installation using the activation token to provision your backup storage."
        for connected, provisioned in ((False, False), (True, False), (True, True)):
            with self.subTest(connected=connected, provisioned=provisioned):
                if connected and not service.report_set.exists():
                    service.report_set.create(site_url="https://example.com")
                if provisioned:
                    service.backup_repository = "ssh://backup.example.com/./backups"
                    service.save(update_fields=["backup_repository"])
                response = self.client.get(reverse("user"))
                self.assertContains(response, "Set up your backups")
                self.assertContains(response, "installation’s Backups tab")
                self.assertContains(
                    response, "encryption passphrase and private SSH key"
                )
                self.assertNotContains(response, "For increased comfort")
                if connected:
                    self.assertNotContains(response, connection_text)
                else:
                    self.assertContains(response, connection_text)
                if provisioned:
                    self.assertContains(response, service.backup_repository)

    @override("en")
    def test_expired_backup_has_no_setup_guidance(self) -> None:
        self.login()
        Package.objects.create(
            name="backup", verbose="Weblate backup service (yearly)", price=300
        )
        service = self.create_service(package="backup", years=0, days=-1)
        self.assertTrue(service.backup_subscriptions.exists())
        self.assertFalse(service.has_paid_backup())
        for repository in ("", "ssh://backup.example.com/./backups"):
            with self.subTest(repository=repository):
                service.backup_repository = repository
                service.save(update_fields=["backup_repository"])
                response = self.client.get(reverse("user"))
                self.assertNotContains(response, "Set up your backups")
                self.assertNotContains(response, "provision your backup storage")
                if repository:
                    self.assertContains(response, repository)

    @override("en")
    def test_support_keeps_optional_connection_guidance(self) -> None:
        self.login()
        self.create_service()
        response = self.client.get(reverse("user"))
        self.assertContains(response, "For increased comfort")
        self.assertNotContains(response, "Set up your backups")

    @override("en")
    @responses.activate
    def test_backup_checkout_without_other_subscription(self) -> None:
        cnb_mock_rates()
        self.login()
        package = Package.objects.create(
            name="backup", verbose="Weblate backup service (yearly)", price=300
        )
        self.assertFalse(Subscription.objects.exists())
        response = self.client.get(reverse("subscription-new"), {"plan": "backup"})
        self.assertContains(response, "Continue to payment")
        self.assertFalse(Payment.objects.exists())
        response = self.client.post(reverse("subscription-new"), {"plan": "backup"})
        payment = Payment.objects.get()
        self.assertRedirects(
            response, payment.get_payment_url(), fetch_redirect_response=False
        )
        self.assertEqual(payment.extra["subscription"], package.name)

    @override("en")
    @responses.activate
    def test_fully_credited_invoice_does_not_block_renewal(self) -> None:
        cnb_mock_rates()
        self.login()
        service = self.create_service(recurring="", package="test:test-1-m")
        subscription = service.subscription_set.get()
        invoice = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        invoice.credited_amount = invoice.total_amount
        invoice.fully_credited = True
        invoice.save(update_fields=["credited_amount", "fully_credited"])
        self.assertEqual(list(subscription.get_renewal_invoices()), [])
        self.assertIsNone(subscription.get_outstanding_renewal_invoice())
        self.assertFalse(subscription.has_accepted_renewal_payment())
        response = self.client.post(
            reverse("subscription-pay", kwargs={"pk": subscription.pk}), follow=True
        )
        self.assertNotContains(response, "awaiting processing")
        self.assertFalse(invoice.draft_payment_set.exists())
        self.assertIn("payment", response.context)

    @override("en")
    @responses.activate
    def test_renewal_reuses_outstanding_invoice(self) -> None:
        cnb_mock_rates()
        self.login()
        service = self.create_service(recurring="", package="test:test-1-m")
        subscription = service.subscription_set.get()
        expires = subscription.expires
        invoice = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        invoice_count = Invoice.objects.count()
        url = reverse("subscription-pay", kwargs={"pk": subscription.pk})
        invoice_url = reverse("invoice-pay", kwargs={"pk": invoice.pk})

        for data in ({}, {}, {"switch_yearly": 1}):
            response = self.client.post(url, data, follow=True)
            self.assertContains(response, invoice.number)
            self.assertContains(response, "Continue to payment")
            self.assertFalse(invoice.draft_payment_set.exists())
            self.assertEqual(Invoice.objects.count(), invoice_count)
        self.assertContains(response, "before switching to annual billing")
        subscription.refresh_from_db()
        self.assertEqual(subscription.package.name, "test:test-1-m")
        self.assertEqual(subscription.expires, expires)

        owner = service.customer.owners.get()
        service.customer.owners.remove(owner)
        self.assertEqual(self.client.post(url).status_code, 404)
        service.customer.owners.add(owner)

        response = self.client.post(invoice_url)
        payment = invoice.draft_payment_set.get()
        self.assertRedirects(
            response, payment.get_absolute_url(), fetch_redirect_response=False
        )
        self.assertEqual(payment.recurring, "m")
        self.client.post(payment.get_payment_url(), {"method": "pay"}, follow=True)
        subscription.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(payment.paid_invoice, invoice)
        self.assertEqual(payment.state, Payment.PROCESSED)
        self.assertEqual(subscription.payment_id, payment.pk)
        self.assertEqual(payment.recurring, "m")
        self.assertEqual(subscription.expires, expires + relativedelta(months=1))
        self.assertEqual(Invoice.objects.count(), invoice_count)
        self.assertIsNone(subscription.get_outstanding_renewal_invoice())

    @responses.activate
    def test_outstanding_renewal_invoice_selection(self) -> None:
        cnb_mock_rates()
        service = self.create_service()
        subscription = service.subscription_set.get()
        first = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        second = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        self.assertEqual(subscription.get_outstanding_renewal_invoice(), first)
        Invoice.objects.filter(pk=second.pk).update(
            issue_date=timezone.localdate() - timedelta(days=90)
        )
        self.assertEqual(subscription.get_outstanding_renewal_invoice(), second)

        for changes in (
            {"kind": InvoiceKind.QUOTE},
            {"kind": InvoiceKind.DRAFT},
            {"kind": InvoiceKind.PROFORMA},
            {"prepaid": True},
            {"extra": {"subscription": subscription.pk + 1}},
            {"extra": {"subscription": str(subscription.pk)}},
            {"extra": {"subscription_upgrade": subscription.pk}},
            {"customer": Customer.objects.create(name="Other customer", user_id=-1)},
        ):
            with self.subTest(changes=changes):
                Invoice.objects.filter(pk=second.pk).update(**changes)
                self.assertEqual(subscription.get_outstanding_renewal_invoice(), first)
                Invoice.objects.filter(pk=second.pk).update(
                    kind=InvoiceKind.INVOICE,
                    prepaid=False,
                    extra={"subscription": subscription.pk},
                    customer=service.customer,
                )
        Payment.objects.create(
            customer=service.customer, amount=second.total_amount, paid_invoice=second
        )
        self.assertEqual(subscription.get_outstanding_renewal_invoice(), first)

    @responses.activate
    def test_outstanding_invoice_matches_current_renewal(self) -> None:
        cnb_mock_rates()
        service = self.create_service()
        subscription = service.subscription_set.get()
        invoice = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        original_package = subscription.package
        subscription.package = Package.objects.get(name="premium")
        self.assertIsNone(subscription.get_outstanding_renewal_invoice())
        subscription.package = original_package
        subscription.expires += relativedelta(years=1)
        self.assertIsNone(subscription.get_outstanding_renewal_invoice())
        subscription.expires -= relativedelta(years=1)
        self.assertEqual(subscription.get_outstanding_renewal_invoice(), invoice)
        item = invoice.invoiceitem_set.get()
        assert item.end_date is not None
        item.end_date += timedelta(days=2)
        item.save()
        self.assertIsNone(subscription.get_outstanding_renewal_invoice())

    @responses.activate
    def test_outstanding_invoice_pauses_automatic_renewal(self) -> None:
        cnb_mock_rates()
        service = self.create_service(years=0, days=-2)
        subscription = service.subscription_set.get()
        invoice = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        invoice_count = Invoice.objects.count()
        payment_count = Payment.objects.count()
        with patch.object(RecurringPaymentsCommand, "peform_payment") as perform:
            RecurringPaymentsCommand.handle_subscriptions()
        perform.assert_not_called()
        subscription.refresh_from_db()
        self.assertEqual(subscription.payment_obj.recurring, "y")
        self.assertEqual(Invoice.objects.count(), invoice_count)
        self.assertEqual(Payment.objects.count(), payment_count)
        self.assertEqual(len(mail.outbox), 2)
        for message in mail.outbox:
            self.assertIn(invoice.number, message.body)

    @override("en")
    @responses.activate
    def test_accepted_invoice_waits_for_renewal_processing(self) -> None:
        cnb_mock_rates()
        service = self.create_service(years=0, days=-2)
        subscription = service.subscription_set.get()
        expires = subscription.expires
        invoice = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        payment = invoice.create_payment(recurring="y")
        payment.state = Payment.ACCEPTED
        payment.paid_invoice = invoice
        payment.save(update_fields=["state", "paid_invoice"])
        invoice_count = Invoice.objects.count()
        payment_count = Payment.objects.count()

        self.assertTrue(subscription.has_accepted_renewal_payment())
        self.assertIsNone(subscription.get_outstanding_renewal_invoice())
        self.assertIsNone(invoice.get_payment_url())
        with patch.object(RecurringPaymentsCommand, "peform_payment") as perform:
            RecurringPaymentsCommand.handle_subscriptions()
        perform.assert_not_called()
        self.assertEqual(mail.outbox, [])
        self.assertEqual(Invoice.objects.count(), invoice_count)
        self.assertEqual(Payment.objects.count(), payment_count)

        # Both phases of the recurring command must wait for processing.
        with patch.object(Subscription, "should_notify", return_value=True):
            for recurring in ("", "y"):
                subscription.payment_obj.recurring = recurring
                subscription.payment_obj.save(update_fields=["recurring"])
                RecurringPaymentsCommand.notify_expiry(force_summary=True)
        self.assertEqual(mail.outbox, [])

        process_payment(payment)
        subscription.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.PROCESSED)
        self.assertEqual(subscription.expires, expires + relativedelta(years=1))
        self.assertFalse(subscription.has_accepted_renewal_payment())

        # At the next renewal, the old processed invoice must not block charging.
        with (
            patch(
                "weblate_web.management.commands.recurring_payments.timezone.now",
                return_value=subscription.expires,
            ),
            patch.object(
                RecurringPaymentsCommand, "peform_payment", return_value=None
            ) as perform,
        ):
            RecurringPaymentsCommand.handle_subscriptions()
        perform.assert_called_once()

    @override("en")
    @responses.activate
    def test_invoice_acceptance_during_recurring_lookup(self) -> None:
        cnb_mock_rates()
        service = self.create_service(years=0, days=-2)
        subscription = service.subscription_set.get()
        expires = subscription.expires
        invoice = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        payment = invoice.create_payment()
        get_invoices = Subscription.get_renewal_invoices

        def accept_after_lookup(current: Subscription) -> Iterator[Invoice]:
            invoices = list(get_invoices(current))
            payment.paid_invoice = invoice
            payment.state = Payment.ACCEPTED
            payment.save(update_fields=["paid_invoice", "state"])
            return iter(invoices)

        with (
            patch.object(
                Subscription,
                "get_renewal_invoices",
                autospec=True,
                side_effect=accept_after_lookup,
            ),
            patch.object(RecurringPaymentsCommand, "peform_payment") as perform,
        ):
            RecurringPaymentsCommand.handle_subscriptions()
        perform.assert_not_called()
        self.assertEqual(mail.outbox, [])
        subscription.refresh_from_db()
        self.assertEqual(subscription.expires, expires)

    @override("en")
    @responses.activate
    def test_accepted_invoice_blocks_manual_renewal(self) -> None:
        cnb_mock_rates()
        service = self.create_service(package="test:test-1-m")
        self.client.force_login(service.customer.owners.get())
        subscription = service.subscription_set.get()
        invoice = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        payment = invoice.create_payment()
        payment.paid_invoice = invoice
        payment.state = Payment.ACCEPTED
        payment.save(update_fields=["paid_invoice", "state"])
        invoice_count = Invoice.objects.count()
        payment_count = Payment.objects.count()
        for data in ({}, {"switch_yearly": 1}):
            with self.subTest(data=data):
                response = self.client.post(
                    reverse("subscription-pay", kwargs={"pk": subscription.pk}),
                    data,
                    follow=True,
                )
                self.assertContains(response, "awaiting processing")
                subscription.refresh_from_db()
                self.assertEqual(subscription.package.name, "test:test-1-m")
                self.assertEqual(Invoice.objects.count(), invoice_count)
                self.assertEqual(Payment.objects.count(), payment_count)

    @override("en")
    @responses.activate
    def test_reused_invoice_payment_restores_recurrence(self) -> None:
        cnb_mock_rates()
        service = self.create_service(recurring="", package="test:test-1-m")
        subscription = service.subscription_set.get()
        invoice = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        payment = invoice.create_payment()
        url = reverse("invoice-pay", kwargs={"pk": invoice.pk})
        for state in (Payment.NEW, Payment.PENDING, Payment.REJECTED):
            with self.subTest(state=state):
                payment.state = state
                payment.recurring = ""
                payment.save(update_fields=["state", "recurring"])
                self.assertContains(self.client.get(url), "Continue to payment")
                payment.refresh_from_db()
                self.assertEqual(payment.recurring, "")
                response = self.client.post(url)
                self.assertRedirects(
                    response, payment.get_absolute_url(), fetch_redirect_response=False
                )
                payment.refresh_from_db()
                self.assertEqual(payment.recurring, "m" if state == Payment.NEW else "")
                self.assertEqual(payment.state, state)
                self.assertEqual(invoice.draft_payment_set.count(), 1)

        # Invoice payments for a new purchase must keep their existing settings.
        invoice.extra = {"subscription": subscription.package.name}
        invoice.save(update_fields=["extra"])
        payment.recurring = ""
        payment.state = Payment.NEW
        payment.save(update_fields=["recurring", "state"])
        self.client.post(url)
        payment.refresh_from_db()
        self.assertEqual(payment.recurring, "")

    @responses.activate
    def test_uncollectible_renewal_suppresses_reminders(self) -> None:
        cnb_mock_rates()
        service = self.create_service(years=0, days=-3, recurring="")
        subscription = service.subscription_set.get()
        invoice = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        invoice.uncollectible = True
        invoice.save(update_fields=["uncollectible"])
        for notification in ("payment_missing", "payment_expired", "payment_upcoming"):
            with self.subTest(notification=notification):
                subscription.send_notification(notification)
                self.assertEqual(mail.outbox, [])
        self.assertEqual(subscription.get_outstanding_renewal_invoice(), invoice)
        self.assertTrue(invoice.can_be_paid())

        collectible = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        for notification in ("payment_missing", "payment_expired", "payment_upcoming"):
            with self.subTest(notification=notification, collectible=True):
                mail.outbox = []
                subscription.send_notification(notification)
                self.assertEqual(len(mail.outbox), 2)
                for message in cast("list[EmailMultiAlternatives]", mail.outbox):
                    for body in (message.body, cast("str", message.alternatives[0][0])):
                        self.assertIn(collectible.number, body)
                        self.assertIn(collectible.get_payment_url(), body)
                        self.assertNotIn(invoice.number, body)
                    attachments = [
                        attachment
                        for attachment in message.attachments
                        if attachment.mimetype == "application/pdf"
                    ]
                    self.assertEqual(len(attachments), 1)
                    self.assertEqual(attachments[0].filename, collectible.filename)

    @responses.activate
    def test_renewal_invoice_reminders(self) -> None:
        cnb_mock_rates()
        service = self.create_service(years=0, days=-3, recurring="")
        subscription = service.subscription_set.get()
        # This UUID used to wrap at a hyphen in plain-text payment links.
        # pylint: disable=protected-access
        with patch.object(
            Invoice._meta.get_field("uuid"),
            "get_default",
            return_value="348f4586-18ff-4dfe-afa8-f98ca8e0dde2",
        ):
            invoice = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        # pylint: enable=protected-access
        later_invoice = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        other_subscription = service.subscription_set.create(
            package=subscription.package,
            expires=subscription.expires,
            payment=subscription.payment,
        )
        unrelated_invoice = other_subscription.create_invoice(kind=InvoiceKind.INVOICE)
        unrelated_proforma = other_subscription.create_invoice(
            kind=InvoiceKind.PROFORMA
        )
        invoice_count = Invoice.objects.count()
        payment_count = Payment.objects.count()
        for notification in ("payment_missing", "payment_expired", "payment_upcoming"):
            with self.subTest(notification=notification):
                mail.outbox = []
                subscription.send_notification(notification)
                self.assertEqual(len(mail.outbox), 2)
                for message in cast("list[EmailMultiAlternatives]", mail.outbox):
                    if notification in {"payment_missing", "payment_expired"}:
                        self.assertEqual(
                            message.subject, "Your expired payment on weblate.org"
                        )
                    html = cast("str", message.alternatives[0][0])
                    for body in (html, message.body):
                        self.assertIn(invoice.number, body)
                        self.assertIn(invoice.display_total_amount, body)
                        self.assertIn(invoice.get_payment_url(), body)
                        self.assertNotIn(later_invoice.number, body)
                        self.assertNotIn(later_invoice.get_payment_url(), body)
                        if notification == "payment_upcoming":
                            self.assertIn(unrelated_invoice.number, body)
                            self.assertIn(unrelated_proforma.number, body)
                            self.assertEqual(body.count(invoice.number), 1)
                            self.assertNotIn("automatically charged soon", body)
                    self.assertIn("Due date:", html)
                    attachments = [
                        attachment
                        for attachment in message.attachments
                        if attachment.mimetype == "application/pdf"
                    ]
                    self.assertEqual(len(attachments), 1)
                    self.assertEqual(attachments[0].filename, invoice.filename)
                    self.assertEqual(attachments[0].content, invoice.path.read_bytes())
                self.assertEqual(Invoice.objects.count(), invoice_count)
                self.assertEqual(Payment.objects.count(), payment_count)

    @staticmethod
    def set_customer_vat(
        service: Service,
        *,
        state: Customer.VatValidationState = Customer.VatValidationState.VALID,
        validated: datetime | None = None,
        error: dict[str, str] | None = None,
    ) -> None:
        vat = TEST_CUSTOMER["vat"]
        Customer.objects.filter(pk=service.customer_id).update(
            vat=vat,
            vat_validated=validated or timezone.now(),
            vat_validation_state=state,
            vat_validation_error=error or {},
        )

    def test_recurring_payment_revalidates_vat(self) -> None:
        service = self.create_service(years=0, days=-2)
        subscription = service.subscription_set.get()
        expires = subscription.expires
        self.set_customer_vat(
            service,
            state=Customer.VatValidationState.UNKNOWN,
            validated=timezone.now() - timedelta(days=VAT_VALIDITY_DAYS),
        )

        with patch("weblate_web.payments.models.validate_vatin") as validate:
            RecurringPaymentsCommand.handle_subscriptions()

        validate.assert_called_once()
        repeated = subscription.payment_obj.payment_set.get()
        self.assertEqual(repeated.state, Payment.PROCESSED)
        self.assertEqual(repeated.amount, subscription.get_renewal_amount())
        subscription.refresh_from_db()
        self.assertGreater(subscription.expires, expires)

    def test_recurring_invoice_validates_vat_before_pricing(self) -> None:
        service = self.create_service(years=0, days=-2)
        Customer.objects.filter(pk=service.customer_id).update(
            country="DE",
            vat="DE123456789",
            vat_validated=timezone.now(),
            vat_validation_state=Customer.VatValidationState.VALID,
        )
        subscription = Subscription.objects.get(pk=service.subscription_set.get().pk)
        payment = subscription.payment_obj
        payment.paid_invoice = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        payment.save(update_fields=["paid_invoice"])
        Customer.objects.filter(pk=service.customer_id).update(
            vat_validated=timezone.now() - timedelta(days=VAT_VALIDITY_DAYS),
            vat_validation_state=Customer.VatValidationState.UNKNOWN,
        )

        with patch("weblate_web.payments.models.validate_vatin") as validate:
            RecurringPaymentsCommand.handle_subscriptions()

        validate.assert_called_once()
        repeated = payment.payment_set.get()
        self.assertEqual(repeated.state, Payment.PROCESSED)
        self.assertEqual(repeated.amount, subscription.get_renewal_amount())
        self.assertEqual(cast("Invoice", repeated.draft_invoice).vat_rate, 0)
        self.assertEqual(cast("Invoice", repeated.paid_invoice).vat_rate, 0)

    def test_recurring_payment_rejects_invalid_vat(self) -> None:
        service = self.create_service(years=0, days=-2)
        subscription = service.subscription_set.get()
        expires = subscription.expires
        self.set_customer_vat(
            service,
            validated=timezone.now() - timedelta(days=VAT_VALIDITY_DAYS),
        )
        error = ValidationError(
            "The VIES service rejected the VAT ID", code="INVALID_INPUT"
        )

        with patch("weblate_web.payments.models.validate_vatin", side_effect=error):
            RecurringPaymentsCommand.handle_subscriptions()

        repeated = subscription.payment_obj.payment_set.get()
        self.assertEqual(repeated.state, Payment.REJECTED)
        self.assertIsNone(repeated.draft_invoice)
        self.assertEqual(
            repeated.details,
            {
                "failure_code": Payment.VAT_VALIDATION_FAILURE,
                "failure_detail": "The VIES service rejected the VAT ID",
                "recurring_attempt": 1,
            },
        )
        self.assertEqual(
            repeated.get_reject_reason(),
            "The VAT ID could not be validated, so the recurring payment was not attempted. Validation service response: The VIES service rejected the VAT ID",
        )
        with patch(
            "weblate_web.payments.models.gettext",
            return_value="Localized VAT validation failure: {}",
        ):
            localized_email = render_to_string(
                "mail/payment_failed.html", {"payment": repeated}
            )
        self.assertIn(
            "Localized VAT validation failure: The VIES service rejected the VAT ID",
            localized_email,
        )
        subscription.refresh_from_db()
        self.assertEqual(subscription.expires, expires)
        self.assertEqual(
            set(service.customer.interaction_set.values_list("origin", flat=True)),
            {Interaction.Origin.EMAIL, Interaction.Origin.VIES},
        )
        messages = self.assert_notifications("Your payment on weblate.org failed")
        html_content = cast("str", messages[0].alternatives[0][0])
        self.assertIn("Detailed failure reason:", html_content)
        self.assertIn(repeated.get_reject_reason(), html_content)

    def test_recurring_payment_rejects_transient_vat_failure(self) -> None:
        service = self.create_service(years=0, days=-2)
        subscription = service.subscription_set.get()
        expires = subscription.expires
        self.set_customer_vat(
            service,
            validated=timezone.now() - timedelta(days=VAT_VALIDITY_DAYS),
        )
        error = ValidationError(
            "The VIES service is unavailable", code="other:Error: TIMEOUT"
        )

        with patch("weblate_web.payments.models.validate_vatin", side_effect=error):
            RecurringPaymentsCommand.handle_subscriptions()

        repeated = subscription.payment_obj.payment_set.get()
        self.assertEqual(repeated.state, Payment.REJECTED)
        self.assertEqual(
            repeated.details["failure_detail"], "The VIES service is unavailable"
        )
        subscription.refresh_from_db()
        self.assertEqual(subscription.expires, expires)
        self.assertFalse(
            service.customer.interaction_set.filter(
                origin=Interaction.Origin.VIES
            ).exists()
        )
        self.assert_notifications("Your payment on weblate.org failed")

    def test_recurring_invoice_reuses_invalid_vat_and_stops_after_retries(
        self,
    ) -> None:
        service = self.create_service(years=0, days=-2)
        subscription = service.subscription_set.get()
        payment = subscription.payment_obj
        payment.paid_invoice = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        payment.save(update_fields=["paid_invoice"])
        vat = TEST_CUSTOMER["vat"]
        self.set_customer_vat(
            service,
            state=Customer.VatValidationState.INVALID,
            error={
                "vat": vat,
                "code": "INVALID_INPUT",
                "message": "The VIES service rejected the VAT ID",
            },
        )

        with patch("weblate_web.payments.models.validate_vatin") as validate:
            for _attempt in range(4):
                RecurringPaymentsCommand.handle_subscriptions()

        validate.assert_not_called()
        payment.refresh_from_db()
        self.assertEqual(payment.recurring, "")
        self.assertEqual(payment.payment_set.filter(state=Payment.REJECTED).count(), 3)
        interaction = service.customer.interaction_set.get(
            details__reason=Payment.RECURRING_ATTEMPTS_EXHAUSTED
        )
        self.assertEqual(interaction.details["payment_id"], str(payment.pk))
        final_failure = payment.payment_set.latest("created")
        self.assertEqual(
            interaction.details["failed_payment_id"], str(final_failure.pk)
        )
        mails = self.assert_notifications(*["Your payment on weblate.org failed"] * 3)
        for attempt, message in enumerate(mails, start=1):
            with self.subTest(attempt=attempt):
                self.assertIn(f"automatic renewal attempt {attempt} of 3", message.body)
        for message in mails[:2]:
            self.assertIn("We will retry automatic renewal.", message.body)
        self.assertIn("This was the last automatic renewal attempt.", mails[2].body)
        self.assertNotIn("We will retry automatic renewal.", mails[2].body)

    def test_recurring_invoice_success_resets_vat_failure_count(self) -> None:
        service = self.create_service(years=0, days=-2)
        subscription = service.subscription_set.get()
        payment = subscription.payment_obj
        payment.paid_invoice = subscription.create_invoice(kind=InvoiceKind.INVOICE)
        payment.save(update_fields=["paid_invoice"])
        vat = TEST_CUSTOMER["vat"]
        invalid_vat = {
            "vat": vat,
            "code": "INVALID_INPUT",
            "message": "The VIES service rejected the VAT ID",
        }
        self.set_customer_vat(
            service,
            state=Customer.VatValidationState.INVALID,
            error=invalid_vat,
        )

        for _attempt in range(2):
            RecurringPaymentsCommand.handle_subscriptions()

        self.set_customer_vat(service)
        with patch("weblate_web.payments.models.validate_vatin") as validate:
            RecurringPaymentsCommand.handle_subscriptions()
        validate.assert_called_once()
        self.assertEqual(payment.payment_set.filter(state=Payment.PROCESSED).count(), 1)

        subscription.refresh_from_db()
        with patch(
            "weblate_web.management.commands.recurring_payments.timezone.now",
            return_value=subscription.expires,
        ):
            self.set_customer_vat(
                service,
                state=Customer.VatValidationState.INVALID,
                error=invalid_vat,
            )
            for _attempt in range(2):
                RecurringPaymentsCommand.handle_subscriptions()

        payment.refresh_from_db()
        self.assertEqual(payment.recurring, "y")
        self.assertEqual(payment.payment_set.filter(state=Payment.REJECTED).count(), 4)

    @responses.activate
    def test_upcoming_payment(self) -> None:
        service = self.create_service(
            years=0, days=3, recurring="", package="test:test-1-m"
        )
        subscription = service.subscription_set.all().get()
        self.assertEqual(subscription.get_expected_payment_amount(), 42)

        discount = Discount.objects.create(percents=50)
        service.customer.discount = discount
        service.customer.save()
        self.assertEqual(subscription.get_expected_payment_amount(), 21)

        discount.percents = 10
        discount.save()
        self.assertEqual(subscription.get_expected_payment_amount(), Decimal("37.80"))

        subscription.package.price = 1027
        subscription.package.save(update_fields=["price"])
        discount.percents = 50
        discount.save(update_fields=["percents"])
        self.assertEqual(subscription.get_expected_payment_amount(), Decimal("513.50"))

    def test_recurring_donation_payment_uses_previous_amount_and_donation_extra(
        self,
    ) -> None:
        donation = self.create_donation(years=0, days=-2, reward=3)
        subscription = cast("Subscription", donation.donation_subscription)
        self.assertIsNotNone(subscription.payment)
        payment = cast("Payment", subscription.payment)
        Payment.objects.filter(pk=payment.pk).update(
            amount=Decimal("122.99"),
            amount_fixed=True,
            requested_amount=Decimal("123.00"),
        )

        with patch.object(
            RecurringPaymentsCommand, "peform_payment", return_value=None
        ) as perform_payment:
            RecurringPaymentsCommand.handle_donations()

        perform_payment.assert_called_once()
        self.assertEqual(
            perform_payment.call_args.kwargs,
            {
                "amount": Decimal("123.00"),
                "recurring": "y",
                "end_date": subscription.expires,
                "extra": {"donation_service": donation.pk},
            },
        )

    def test_past_subscription_payment_delete_is_restricted(self) -> None:
        service = self.create_service()
        subscription = service.subscription_set.get()
        past_payment = create_payment(
            user=service.customer.owners.get(),
            customer=service.customer,
            state=Payment.PROCESSED,
        )[0]
        subscription.past_payments.add(past_payment)

        with self.assertRaises(RestrictedError):
            past_payment.delete()

    def test_add_subscription_past_payments_is_idempotent(self) -> None:
        service = self.create_service()
        subscription = service.subscription_set.get()
        past_payment = create_payment(
            user=service.customer.owners.get(),
            customer=service.customer,
            state=Payment.PROCESSED,
        )[0]

        add_subscription_past_payments(subscription, past_payment)
        add_subscription_past_payments(subscription, past_payment)

        self.assertEqual(
            list(subscription.past_payments.values_list("pk", flat=True)),
            [past_payment.pk],
        )

    def test_recurring_service_payment_uses_package_price_and_subscription_extra(
        self,
    ) -> None:
        service = self.create_service(years=0, days=-2)
        subscription = service.subscription_set.get()

        with patch.object(
            RecurringPaymentsCommand, "peform_payment", return_value=None
        ) as perform_payment:
            RecurringPaymentsCommand.handle_subscriptions()

        perform_payment.assert_called_once()
        self.assertEqual(
            perform_payment.call_args.kwargs,
            {
                "amount": subscription.package.price,
                "recurring": "y",
                "end_date": subscription.expires,
                "extra": {"subscription": subscription.pk},
            },
        )

    @responses.activate
    def test_hosted_pay(self) -> None:
        mock_vies()
        cnb_mock_rates()
        with override("en"):
            self.login()
            service = self.create_service(
                years=0, days=3, recurring="", package="test:test-1-m"
            )
            hosted = service.hosted_subscriptions
            self.assertEqual(
                timezone.localdate(hosted[0].expires),
                timezone.localdate() + timedelta(days=3),
            )

            # Trigger customer editing
            service.customer.name = ""
            service.customer.save()

            subscription = service.subscription_set.get()
            response = self.client.post(
                reverse("subscription-pay", kwargs={"pk": subscription.pk}),
                follow=True,
            )
            payment_url = response.redirect_chain[0][0].split("localhost:1234")[-1]
            payment_edit_url = response.redirect_chain[1][0]
            self.assertTrue(payment_url.startswith("/en/payment/"))
            response = self.client.post(payment_edit_url, TEST_CUSTOMER, follow=True)
            self.assertRedirects(response, payment_url)
            response = self.client.post(payment_url, {"method": "pay"}, follow=True)
            self.assertRedirects(response, reverse("user"))
            self.assertContains(response, "Weblate hosting (basic)")
            self.assertContains(response, "Download invoice")
            self.assertContains(response, "Download receipt")

        service = Service.objects.get(pk=service.pk)
        hosted = service.hosted_subscriptions
        self.assertEqual(len(hosted), 1)
        self.assertEqual(hosted[0].package.name, "test:test-1-m")
        payment = hosted[0].payment_obj
        self.assertEqual(payment.amount, Decimal("50.82"))
        self.assertEqual(
            timezone.localdate(hosted[0].expires),
            timezone.localdate() + timedelta(days=3) + relativedelta(months=1),
        )

    @responses.activate
    def test_hosted_pay_yearly(self) -> None:
        mock_vies()
        cnb_mock_rates()
        with override("en"):
            self.login()
            service = self.create_service(
                years=0, days=3, recurring="", package="test:test-1-m"
            )
            subscription = service.subscription_set.get()
            response = self.client.post(
                reverse("subscription-pay", kwargs={"pk": subscription.pk}),
                {"switch_yearly": 1},
                follow=True,
            )
            payment_url = response.redirect_chain[0][0].split("localhost:1234")[-1]
            self.assertTrue(payment_url.startswith("/en/payment/"))
            subscription.refresh_from_db()
            self.assertEqual(subscription.package.name, "test:test-1-m")
            response = self.client.post(payment_url, {"method": "pay"}, follow=True)
            self.assertRedirects(response, reverse("user"))
            self.assertContains(response, "Weblate hosting (basic)")

        service = Service.objects.get(pk=service.pk)
        hosted = service.hosted_subscriptions
        self.assertEqual(len(hosted), 1)
        self.assertEqual(hosted[0].package.name, "test:test-1")
        self.assertEqual(hosted[0].payment_obj.amount, Decimal("508.20"))
        self.assertEqual(
            timezone.localdate(hosted[0].expires),
            timezone.localdate() + timedelta(days=3) + relativedelta(years=1),
        )

    @override_settings(ZAMMAD_TOKEN="test")  # ruff:ignore[hardcoded-password-argument]
    @responses.activate
    def test_dedicated_new(self) -> None:
        mock_vies()
        cnb_mock_rates()
        self.create_packages()
        responses.add(
            responses.POST,
            "https://care.weblate.org/api/v1/tickets",
            json={
                "id": 19,
                "group_id": 2,
                "priority_id": 2,
                "state_id": 1,
                "organization_id": None,
                "number": "22019",
                "title": "Help me!",
                "owner_id": 1,
                "customer_id": 10,
                "note": None,
                "first_response_at": None,
                "first_response_escalation_at": None,
                "first_response_in_min": None,
                "first_response_diff_in_min": None,
                "close_at": None,
                "close_escalation_at": None,
                "close_in_min": None,
                "close_diff_in_min": None,
                "update_escalation_at": None,
                "update_in_min": None,
                "update_diff_in_min": None,
                "last_contact_at": None,
                "last_contact_agent_at": None,
                "last_contact_customer_at": None,
                "last_owner_update_at": None,
                "create_article_type_id": 10,
                "create_article_sender_id": 1,
                "article_count": 1,
                "escalation_at": None,
                "pending_time": None,
                "type": None,
                "time_unit": None,
                "preferences": {},
                "updated_by_id": 3,
                "created_by_id": 3,
                "created_at": "2021-11-08T14:17:41.913Z",
                "updated_at": "2021-11-08T14:17:41.994Z",
                "article_ids": [30],
                "ticket_time_accounting_ids": [],
            },
        )

        with override("en"):
            self.login()
            response = self.client.post(
                reverse("subscription-new"),
                {"plan": "test:test-1"},
                follow=True,
            )
            payment_url = response.redirect_chain[0][0].split("localhost:1234")[-1]
            payment_edit_url = response.redirect_chain[1][0]
            self.assertTrue(payment_url.startswith("/en/payment/"))
            response = self.client.post(payment_edit_url, TEST_CUSTOMER, follow=True)
            self.assertRedirects(response, payment_url)
            response = self.client.post(payment_url, {"method": "pay"}, follow=True)
            self.assertRedirects(response, reverse("user"))
            self.assertContains(response, "Weblate hosting (upgraded)")

    @responses.activate
    def test_hosted_upgrade(self) -> None:
        mock_vies()
        cnb_mock_rates()
        with override("en"):
            self.login()
            service = self.create_service(
                years=0, days=10, recurring="", package="test:test-1"
            )
            service.customer.country = "US"
            service.customer.save(update_fields=["country"])
            suggestions = service.get_suggestions()
            self.assertEqual(len(suggestions), 1)
            self.assertEqual(suggestions[0][0], "test:test-2")
            subscription = service.subscription_set.get()
            expires = subscription.expires
            target = Package.objects.get(name="test:test-2")
            upgrade_price = subscription.get_upgrade_price(target)
            self.assertGreaterEqual(upgrade_price, Decimal(5))

            response = self.client.post(
                reverse("subscription-upgrade", kwargs={"pk": subscription.pk}),
                follow=True,
            )
            payment_url = response.redirect_chain[0][0].split("localhost:1234")[-1]
            self.assertTrue(payment_url.startswith("/en/payment/"))
            self.assertContains(response, "This upgrade charge is a one-time payment.")
            self.assertContains(
                response,
                "Future subscription payments are due yearly until you cancel the subscription.",
            )
            payment = Payment.objects.get(state=Payment.NEW)
            draft_invoice = payment.draft_invoice
            self.assertIsNotNone(draft_invoice)
            draft_invoice = cast("Invoice", draft_invoice)
            self.assertEqual(payment.recurring, "y")
            self.assertEqual(payment.amount, int(upgrade_price))
            self.assertEqual(draft_invoice.total_amount, upgrade_price)
            self.assertEqual(
                draft_invoice.extra["subscription_upgrade"],
                subscription.pk,
            )
            self.assertEqual(draft_invoice.get_package(), target)
            self.assertEqual(
                draft_invoice.all_items[0].unit_price,
                upgrade_price,
            )
            response = self.client.post(payment_url, {"method": "pay"}, follow=True)
            self.assertRedirects(response, reverse("user"))
            self.assertContains(response, "Weblate hosting (upgraded)")

        service = Service.objects.get(pk=service.pk)
        hosted = service.hosted_subscriptions
        self.assertEqual(len(hosted), 1)
        self.assertEqual(hosted[0].package.name, "test:test-2")
        self.assertEqual(hosted[0].expires, expires)
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.PROCESSED)
        self.assertEqual(payment.start, timezone.localdate())
        self.assertEqual(payment.end, timezone.localdate(expires))
        self.assertFalse(hosted[0].upgrade_package)

    def test_hosted_upgrade_below_invoice_minimum(self) -> None:
        with override("en"):
            self.login()
            service = self.create_service(
                years=0, days=3, recurring="", package="test:test-1"
            )
            subscription = service.subscription_set.get()
            original_payment = subscription.payment
            expires = subscription.expires
            target = Package.objects.get(name="test:test-2")
            self.assertLess(subscription.get_upgrade_price(target), Decimal(5))
            with self.assertRaises(ValueError):
                subscription.create_upgrade_invoice(
                    kind=InvoiceKind.DRAFT, package=target
                )

            response = self.client.post(
                reverse("subscription-upgrade", kwargs={"pk": subscription.pk}),
                follow=True,
            )

            self.assertRedirects(response, reverse("user"))
            self.assertContains(response, "Weblate hosting (upgraded)")

        subscription.refresh_from_db()
        self.assertEqual(subscription.package, target)
        self.assertEqual(subscription.payment, original_payment)
        self.assertEqual(subscription.expires, expires)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(Invoice.objects.count(), 0)

    def test_hosted_upgrade_full_remaining_period(self) -> None:
        self.login()
        service = self.create_service(package="test:test-1")
        subscription = service.subscription_set.get()
        target = Package.objects.get(name="test:test-2")

        self.assertEqual(
            subscription.get_upgrade_price(target),
            Decimal(target.price - subscription.package.price),
        )

    def test_hosted_upgrade_rejects_downgrade(self) -> None:
        self.login()
        service = self.create_service(package="test:test-2")
        subscription = service.subscription_set.get()
        target = Package.objects.get(name="test:test-1")

        self.assertIsNone(subscription.upgrade_package)
        self.assertFalse(subscription.can_upgrade_to(target))
        with self.assertRaises(ValueError):
            subscription.create_upgrade_invoice(kind=InvoiceKind.DRAFT, package=target)

    def test_hosted_upgrade_invalid_post_redirects(self) -> None:
        with override("en"):
            self.login()
            service = self.create_service(package="test:test-1")
            subscription = service.subscription_set.get()

            response = self.client.post(
                reverse("subscription-upgrade", kwargs={"pk": subscription.pk}),
                {"package": "test:test-1"},
                follow=True,
            )

            self.assertRedirects(response, reverse("user"))
            self.assertContains(
                response,
                "This subscription can not be upgraded to the selected package.",
            )
            self.assertFalse(Payment.objects.filter(state=Payment.NEW).exists())

    def test_upgrade_payment_invalid_data_is_unprocessable(self) -> None:
        service = self.create_service(package="test:test-1")
        subscription = service.subscription_set.get()
        payment = Payment.objects.create(
            amount=1,
            customer=service.customer,
            extra={
                "subscription_upgrade": subscription.pk,
                "package": "missing-package",
            },
            state=Payment.ACCEPTED,
        )

        with self.assertRaises(UnprocessablePaymentError):
            process_payment(payment)

    def test_upgrade_payment_invalid_data_shows_error(self) -> None:
        with override("en"):
            self.login()
            service = self.create_service(package="test:test-1")
            subscription = service.subscription_set.get()
            payment = Payment.objects.create(
                amount=1,
                customer=service.customer,
                extra={
                    "subscription_upgrade": subscription.pk,
                    "package": "missing-package",
                },
                state=Payment.ACCEPTED,
            )

            response = self.client.get(
                reverse("donate-process"),
                {"payment": str(payment.pk)},
                follow=True,
            )

            self.assertRedirects(response, reverse("user"))
            self.assertContains(
                response,
                "Payment was processed, but the subscription could not be updated. "
                "Please contact us.",
            )

        payment.refresh_from_db()
        subscription.refresh_from_db()
        self.assertEqual(payment.state, Payment.ACCEPTED)
        self.assertEqual(subscription.package.name, "test:test-1")

    @responses.activate
    def test_support_upgrade_to_premium(self) -> None:
        mock_vies()
        cnb_mock_rates()
        with override("en"):
            self.login()
            service = self.create_service(
                years=0, days=3, recurring="", package="basic"
            )
            service.customer.country = "US"
            service.customer.save(update_fields=["country"])
            subscription = service.subscription_set.get()
            expires = subscription.expires
            suggestions = {
                suggestion[0]: suggestion for suggestion in service.get_suggestions()
            }
            self.assertEqual(suggestions["extended"][5], "Stay updated")
            self.assertEqual(suggestions["premium"][5], "Be premium")
            self.assertEqual(suggestions["extended"][6], subscription.pk)
            self.assertEqual(suggestions["premium"][6], subscription.pk)
            target = Package.objects.get(name="premium")
            self.assertEqual(
                subscription.get_upgrade_price(target),
                Decimal(1),
            )
            original_payment = subscription.payment

            response = self.client.post(
                reverse("subscription-upgrade", kwargs={"pk": subscription.pk}),
                {"package": "premium"},
                follow=True,
            )

            self.assertRedirects(response, reverse("user"))
            self.assertContains(response, "Premium support")

        service = Service.objects.get(pk=service.pk)
        subscription = service.subscription_set.get()
        self.assertEqual(subscription.package.name, "premium")
        self.assertEqual(subscription.payment, original_payment)
        self.assertEqual(subscription.expires, expires)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(Invoice.objects.count(), 0)

    def test_subscription_new_support_upgrade_below_invoice_minimum(self) -> None:
        with override("en"):
            self.login()
            service = self.create_service(
                years=0, days=3, recurring="", package="basic"
            )
            subscription = service.subscription_set.get()
            original_payment = subscription.payment
            expires = subscription.expires
            target = Package.objects.get(name="premium")
            self.assertLess(subscription.get_upgrade_price(target), Decimal(5))

            response = self.client.post(
                reverse("subscription-new"),
                {"plan": "premium", "service": str(service.pk)},
                follow=True,
            )

            self.assertRedirects(response, reverse("user"))
            self.assertContains(
                response,
                "Please confirm the upgrade from your account page.",
            )

        subscription.refresh_from_db()
        self.assertNotEqual(subscription.package, target)
        self.assertEqual(subscription.payment, original_payment)
        self.assertEqual(subscription.expires, expires)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(Invoice.objects.count(), 0)

    def test_extended_support_upgrade_to_premium(self) -> None:
        self.login()
        service = self.create_service(package="extended")
        subscription = service.subscription_set.get()
        target = Package.objects.get(name="premium")

        self.assertEqual(subscription.upgrade_package, target)
        self.assertTrue(subscription.can_upgrade_to(target))

    @responses.activate
    def test_upgrade_replaces_recurring_payment(self) -> None:
        mock_vies()
        cnb_mock_rates()
        with override("en"):
            self.login()
            service = self.create_service(
                years=1, days=0, recurring="y", package="basic"
            )
            service.customer.country = "US"
            service.customer.save(update_fields=["country"])
            subscription = service.subscription_set.get()
            recurring_payment = subscription.payment_obj
            recurring_payment.paid_invoice = subscription.create_invoice(
                kind=InvoiceKind.INVOICE
            )
            recurring_payment.save(update_fields=["paid_invoice"])

            response = self.client.post(
                reverse("subscription-upgrade", kwargs={"pk": subscription.pk}),
                {"package": "premium"},
                follow=True,
            )
            payment_url = response.redirect_chain[0][0].split("localhost:1234")[-1]
            self.assertTrue(payment_url.startswith("/en/payment/"))
            upgrade_payment = Payment.objects.exclude(pk=recurring_payment.pk).get()
            response = self.client.post(payment_url, {"method": "pay"}, follow=True)
            self.assertRedirects(response, reverse("user"))

        subscription.refresh_from_db()
        upgrade_payment.refresh_from_db()
        self.assertEqual(subscription.package.name, "premium")
        self.assertEqual(subscription.payment, upgrade_payment)
        self.assertEqual(upgrade_payment.recurring, "y")
        self.assertIn(recurring_payment, subscription.past_payments.all())
        self.assertEqual(upgrade_payment.state, Payment.PROCESSED)

        subscription.expires = timezone.now() - timedelta(days=2)
        subscription.save(update_fields=["expires"])
        with patch.object(
            RecurringPaymentsCommand, "peform_payment", return_value=None
        ) as perform_payment:
            RecurringPaymentsCommand.handle_subscriptions()

        perform_payment.assert_called_once()


class HostedPackageMappingTest(SimpleTestCase):
    def test_commercial_plans(self) -> None:
        for slug, name in (
            ("10k", "10k"),
            ("40k", "40k"),
            ("160k", "160k"),
            ("640k", "640k"),
            ("2-5m", "2.5m"),
            ("10m", "10m"),
            ("basic", "basic"),
            ("medium", "medium"),
            ("advanced", "advanced"),
            ("advanced-20000", "advanced-20000"),
            ("enterprise", "enterprise"),
        ):
            for period, suffix in (("m", "-m"), ("y", "")):
                with self.subTest(slug=slug, period=period):
                    package = f"hosted:{name}{suffix}"
                    self.assertEqual(hosted_plan_to_package(slug, period), package)
                    self.assertEqual(package_to_hosted_plan(package), slug)
                    self.assertFalse(hosted_plan_requires_nonprofit_discount(slug))

    def test_nonprofit_aliases(self) -> None:
        for alias, slug in HOSTED_NONPROFIT_PLANS.items():
            for period in ("m", "y"):
                with self.subTest(alias=alias, period=period):
                    package = hosted_plan_to_package(alias, period)
                    self.assertEqual(package, hosted_plan_to_package(slug, period))
                    self.assertEqual(package_to_hosted_plan(package), slug)
                    self.assertTrue(hosted_plan_requires_nonprofit_discount(alias))

    def test_unsupported_mappings(self) -> None:
        for slug, message in (
            ("libre", "Noncommercial"),
            ("libre-2-5m", "Noncommercial"),
            ("weblate-unlimited", "Noncommercial"),
            ("enterprise-collabora", "Retired"),
            ("enterprise-for-non-profit-200-languages", "Retired"),
            ("custom", "Unsupported Hosted plan"),
        ):
            with self.subTest(slug=slug), self.assertRaisesRegex(ValueError, message):
                hosted_plan_to_package(slug, "y")
        with self.assertRaisesRegex(ValueError, "Unsupported Hosted billing period"):
            hosted_plan_to_package("10k", "monthly")
        for name in ("basic", "dedicated:160k", "hosted:20m", "hosted:10k-y"):
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(ValueError, "no supported Hosted plan"),
            ):
                package_to_hosted_plan(name)


class CommunityPackageTest(TestCase):
    def test_clean_install(self) -> None:
        sync_packages()
        fallback = Package.objects.get(name="community")
        self.assertTrue(fallback.hidden)
        self.assertEqual(fallback.price, 0)
        self.assertEqual(str(fallback), "Community support")
        fallback.verbose = "Custom community label"
        fallback.limit_projects = 7
        fallback.save()
        self.assertEqual(sync_packages(), [])
        fallback.refresh_from_db()
        self.assertEqual(fallback.limit_projects, 7)
        self.assertEqual(str(fallback), "Custom community label")


class CommandsTestCase(FakturaceTestCase):
    def test_sync_legacy_hosted_packages(self) -> None:
        existing = Package.objects.create(name="hosted:medium", price=1)
        sync_packages()
        existing.refresh_from_db()
        self.assertEqual(existing.price, 680)
        self.assertTrue(existing.hidden)
        for slug, monthly_price, strings, languages, projects in (
            ("basic", 26, 1000, 15, 1),
            ("medium", 68, 3000, 30, 2),
            ("advanced", 136, 10000, 60, 0),
            ("advanced-20000", 136, 20000, 30, 0),
            ("enterprise", 411, 50000, 100, 0),
        ):
            for period, multiplier in (("m", 1), ("y", 10)):
                with self.subTest(slug=slug, period=period):
                    package = Package.objects.get(
                        name=hosted_plan_to_package(slug, period)
                    )
                    self.assertEqual(package.category, ServiceCategory.SHARED)
                    self.assertEqual(package.price, monthly_price * multiplier)
                    self.assertEqual(package.limit_source_strings, strings)
                    self.assertEqual(package.limit_languages, languages)
                    self.assertEqual(package.limit_projects, projects)
                    self.assertTrue(package.hidden)
                    self.assertEqual(package.get_repeat(), period)
        self.assertEqual(sync_packages(), [])

    @override("en")
    def test_hidden_package_is_unavailable_for_new_purchases(self) -> None:
        sync_packages()
        self.login()
        url = reverse("subscription-new")
        package = Package.objects.create(name="hidden-example", price=15, hidden=True)
        data = {"plan": package.name}
        self.assertRedirects(self.client.get(url, data), reverse("support"))
        self.assertRedirects(self.client.post(url, data), reverse("support"))

        customer = Customer.objects.create(user_id=-1, origin=HOSTED_ORIGIN)
        customer.owners.add(self.create_user())
        service = Service.objects.create(customer=customer, hosted_billing=123)
        data["service"] = str(service.pk)
        self.assertRedirects(self.client.post(url, data), reverse("support"))
        with self.assertRaisesRegex(ValueError, "unavailable for new subscriptions"):
            Subscription.new_subscription_invoice(
                kind=InvoiceKind.DRAFT, customer=customer, package=package
            )

        self.assertFalse(Invoice.objects.exists())
        self.assertFalse(Payment.objects.exists())
        data["plan"] = "hosted:10k"
        self.assertRedirects(
            self.client.post(url, data),
            "https://hosted.weblate.org/billing/123/",
            fetch_redirect_response=False,
        )

    def test_legacy_hosted_package_upgrade_targets(self) -> None:
        sync_packages()
        customer = Customer.objects.create(user_id=-1)
        service = Service.objects.create(customer=customer)
        for legacy, successor in (
            ("basic", "10k"),
            ("medium", "40k"),
            ("advanced", "640k"),
            ("advanced-20000", "640k"),
            ("enterprise", "10m"),
        ):
            for period in ("m", "y"):
                with self.subTest(legacy=legacy, period=period):
                    package = Package.objects.get(
                        name=hosted_plan_to_package(legacy, period)
                    )
                    subscription = Subscription(
                        service=service,
                        package=package,
                        expires=timezone.now() + timedelta(days=20),
                    )
                    target = subscription.upgrade_package
                    assert target is not None
                    self.assertEqual(
                        target.name, hosted_plan_to_package(successor, period)
                    )
                    self.assertFalse(target.hidden)
                    target.hidden = True
                    self.assertFalse(subscription.can_upgrade_to(target))

    def test_sync_packages_corrects_existing_categories(self) -> None:
        sync_packages()
        expected = {
            "hosted:10k": ServiceCategory.SHARED,
            "hosted:10k-m": ServiceCategory.SHARED,
            "dedicated:160k": ServiceCategory.DEDICATED,
            "basic": ServiceCategory.SUPPORT,
            "install:linux": ServiceCategory.SUPPORT,
            get_donation_reward_package_name(1): ServiceCategory.DONATE,
        }
        packages = list(Package.objects.filter(name__in=expected))
        count = Package.objects.count()
        Package.objects.filter(name__in=expected).update(
            category=ServiceCategory.UNCATEGORIZED
        )

        with StringIO() as buffer:
            call_command("sync_packages", stdout=buffer)
            self.assertNotEqual(buffer.getvalue(), "")
        self.assertEqual(Package.objects.count(), count)
        for package in packages:
            with self.subTest(name=package.name):
                package.refresh_from_db()
                self.assertEqual(package.category, expected[package.name])

        with StringIO() as buffer:
            call_command("sync_packages", stdout=buffer)
            self.assertEqual(buffer.getvalue(), "")

    def test_list_contacts(self) -> None:
        with StringIO() as buffer:
            call_command("list_contacts", stdout=buffer)
            self.assertEqual(buffer.getvalue(), "")

        self.create_service()
        with StringIO() as buffer:
            call_command("list_contacts", stdout=buffer)
            self.assertEqual(buffer.getvalue(), "noreply@weblate.org\n")

    def test_sync_packages(self) -> None:
        with StringIO() as buffer:
            call_command("sync_packages", stdout=buffer)
            self.assertNotEqual(buffer.getvalue(), "")
        for reward in range(4):
            package = Package.objects.get(name=get_donation_reward_package_name(reward))
            self.assertEqual(package.category, ServiceCategory.DONATE)
            self.assertEqual(package.price, REWARD_LEVELS[reward])

        with StringIO() as buffer:
            call_command("sync_packages", stdout=buffer)
            self.assertEqual(buffer.getvalue(), "")


class BackgroundFetchTestCase(FakturaceTestCase):
    """Tests for background_fetch management command and underlying code."""

    @responses.activate
    def test_get_release(self) -> None:
        pypi_data = {
            "releases": {
                "5.0": [
                    {
                        "comment_text": "",
                        "digests": {"sha256": "abc123"},
                        "downloads": 0,
                        "filename": "Weblate-5.0.tar.gz",
                        "has_sig": False,
                        "md5_digest": "md5",
                        "packagetype": "sdist",
                        "python_version": "source",
                        "requires_python": ">=3.9",
                        "size": 1000,
                        "upload_time": "2024-01-01T00:00:00",
                        "upload_time_iso_8601": "2024-01-01T00:00:00.000000Z",
                        "url": "https://example.com/Weblate-5.0.tar.gz",
                        "yanked": False,
                        "yanked_reason": None,
                    }
                ],
                "5.1": [
                    {
                        "comment_text": "",
                        "digests": {"sha256": "def456"},
                        "downloads": 0,
                        "filename": "Weblate-5.1.tar.gz",
                        "has_sig": False,
                        "md5_digest": "md5",
                        "packagetype": "sdist",
                        "python_version": "source",
                        "requires_python": ">=3.9",
                        "size": 2000,
                        "upload_time": "2024-06-01T00:00:00",
                        "upload_time_iso_8601": "2024-06-01T00:00:00.000000Z",
                        "url": "https://example.com/Weblate-5.1.tar.gz",
                        "yanked": False,
                        "yanked_reason": None,
                    }
                ],
                "4.0": [],
            }
        }
        responses.add(responses.GET, PYPI_URL, json=pypi_data)
        result = get_release(force=True)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["filename"], "Weblate-5.1.tar.gz")

    @responses.activate
    def test_get_release_error(self) -> None:
        responses.add(responses.GET, PYPI_URL, status=500)
        result = get_release(force=True)
        self.assertEqual(result, [])

    @responses.activate
    def test_get_release_network_error(self) -> None:
        responses.add(responses.GET, PYPI_URL, body=OSError("Connection refused"))
        result = get_release(force=True)
        self.assertEqual(result, [])

    @responses.activate
    def test_get_release_caching(self) -> None:
        pypi_data = {
            "releases": {
                "5.0": [
                    {
                        "comment_text": "",
                        "digests": {"sha256": "abc123"},
                        "downloads": 0,
                        "filename": "Weblate-5.0.tar.gz",
                        "has_sig": False,
                        "md5_digest": "md5",
                        "packagetype": "sdist",
                        "python_version": "source",
                        "requires_python": ">=3.9",
                        "size": 1000,
                        "upload_time": "2024-01-01T00:00:00",
                        "upload_time_iso_8601": "2024-01-01T00:00:00.000000Z",
                        "url": "https://example.com/Weblate-5.0.tar.gz",
                        "yanked": False,
                        "yanked_reason": None,
                    }
                ],
            }
        }
        responses.add(responses.GET, PYPI_URL, json=pypi_data)
        result = get_release(force=True)
        self.assertEqual(len(result), 1)
        # Cached result returned without force
        responses.replace(responses.GET, PYPI_URL, status=500)
        result = get_release(force=False)
        self.assertEqual(len(result), 1)

    @responses.activate
    @override_settings(
        CHANGES_API="https://activity.example/api/", CHANGES_KEY="test-token"
    )
    def test_activity_snapshot_shared_and_weekly_sum(self) -> None:
        cache.delete(ACTIVITY_CACHE_KEY)
        responses.get(
            "https://activity.example/api/activity/",
            json={
                "daily_activity": list(range(1, 53)),
                "projects": [],
            },
        )
        self.assertEqual(get_activity(), list(range(28, 53)))
        self.assertEqual(get_changes(), [])
        self.assertEqual(len(responses.calls), 1)
        self.assertEqual(
            responses.calls[0].request.headers["Authorization"], "Token test-token"
        )
        response = self.client.get("/en/")
        self.assertEqual(response.context["activity_sum"], sum(range(46, 53)))

    def test_activity_refresh_failure_preserves_cache(self) -> None:
        snapshot = {"daily_activity": [1, 2], "projects": []}
        cache.set(ACTIVITY_CACHE_KEY, snapshot)
        with patch("weblate_web.remote.Weblate") as client:
            client.return_value.get_activity.side_effect = WeblateException("403")
            self.assertEqual(get_hosted_activity(force=True), snapshot)
        self.assertEqual(cache.get(ACTIVITY_CACHE_KEY), snapshot)

    def test_activity_unavailable_and_zero(self) -> None:
        for daily, available in (([], False), ([0] * 25, True)):
            with self.subTest(daily=daily):
                cache.set(ACTIVITY_CACHE_KEY, {"daily_activity": daily, "projects": []})
                response = self.client.get("/en/")
                self.assertEqual(b"trans-bottom" in response.content, available)
                response = self.client.get("/img/activity.svg")
                self.assertContains(response, "<svg")

    def test_get_changes(self) -> None:
        mock_stat_data: dict[str, Any] = {
            "last_change": "2024-06-01T00:00:00Z",
            "name": "Project A",
            "recent_changes": 12,
            "url": "https://hosted.weblate.org/engage/project-a/",
            "translated_percent": 50.0,
        }
        mock_stat_old_data: dict[str, Any] = {
            "last_change": "2024-01-01T00:00:00Z",
            "name": "Project B",
            "recent_changes": 5,
            "url": "https://hosted.weblate.org/engage/project-b/",
            "translated_percent": 30.0,
        }
        with patch("weblate_web.remote.Weblate") as mock_weblate:
            mock_stat_a = Statistics(mock_weblate.return_value, **mock_stat_data)
            mock_stat_old = Statistics(mock_weblate.return_value, **mock_stat_old_data)
            mock_weblate.return_value.get_activity.return_value = Activity(
                [1], [mock_stat_a, mock_stat_old]
            )
            result = get_changes(force=True)
        self.assertEqual(len(result), 2)
        # Should be sorted by last_change descending, Project C excluded (None)
        self.assertEqual(result[0]["name"], "Project A")
        self.assertEqual(result[1]["name"], "Project B")

    def test_get_changes_error(self) -> None:
        cache.delete(ACTIVITY_CACHE_KEY)
        with patch("weblate_web.remote.Weblate") as mock_weblate:
            mock_weblate.return_value.get_activity.side_effect = WeblateException(
                "Connection failed"
            )
            result = get_changes(force=True)
        self.assertEqual(result, [])

    def test_get_changes_caching(self) -> None:
        fake_remote()
        mock_stat_data: dict[str, Any] = {
            "last_change": "2024-06-01T00:00:00Z",
            "name": "Project A",
            "recent_changes": 12,
            "url": "https://hosted.weblate.org/engage/project-a/",
            "translated_percent": 50.0,
        }
        with patch("weblate_web.remote.Weblate") as mock_weblate:
            mock_stat = Statistics(mock_weblate.return_value, **mock_stat_data)
            mock_weblate.return_value.get_activity.return_value = Activity(
                [1], [mock_stat]
            )
            result = get_changes(force=True)
            self.assertEqual(len(result), 1)
            # Cached result returned without force
            mock_weblate.return_value.get_activity.side_effect = Exception(
                "Should not be called"
            )
            result = get_changes(force=False)
            self.assertEqual(len(result), 1)

        self.assertIsInstance(result[0]["last_change"], datetime)
        self.assertEqual(result[0]["recent_changes"], 12)
        response = self.client.get("/cs/")
        self.assertContains(response, "Project A")
        self.assertContains(response, "12 překladů")

    @patch("weblate_web.management.commands.background_fetch.get_release")
    @patch("weblate_web.management.commands.background_fetch.get_hosted_activity")
    @patch("weblate_web.management.commands.background_fetch.get_contributors")
    def test_disable_stale_services_no_report(self, *mocks: object) -> None:
        """Service with discoverable=True but no report should not be disabled."""
        service = self.create_service()
        service.discoverable = True
        service.save(update_fields=["discoverable"])
        call_command("background_fetch")
        service.refresh_from_db()
        self.assertTrue(service.discoverable)

    @patch("weblate_web.management.commands.background_fetch.get_release")
    @patch("weblate_web.management.commands.background_fetch.get_hosted_activity")
    @patch("weblate_web.management.commands.background_fetch.get_contributors")
    def test_disable_stale_services_fresh(self, *mocks: object) -> None:
        """Service with a recent report should not be disabled."""
        service = self.create_service()
        service.discoverable = True
        service.site_url = "https://example.com"
        service.discovery_verified_url = service.site_url
        service.save(
            update_fields=["discoverable", "site_url", "discovery_verified_url"]
        )
        Report.objects.create(
            service=service, site_url="https://example.com", discoverable=True
        )
        call_command("background_fetch")
        service.refresh_from_db()
        self.assertTrue(service.discoverable)

    @patch("weblate_web.management.commands.background_fetch.get_release")
    @patch("weblate_web.management.commands.background_fetch.get_hosted_activity")
    @patch("weblate_web.management.commands.background_fetch.get_contributors")
    def test_disable_stale_services_stale(self, *mocks: object) -> None:
        """Service with a stale report (>3 days old) should be disabled."""
        service = self.create_service()
        service.discoverable = True
        service.site_url = "https://example.com"
        service.discovery_verified_url = service.site_url
        service.save(
            update_fields=["discoverable", "site_url", "discovery_verified_url"]
        )
        report = Report.objects.create(
            service=service, site_url="https://example.com", discoverable=True
        )
        # Make the report stale by backdating its timestamp
        Report.objects.filter(pk=report.pk).update(
            timestamp=timezone.now() - timedelta(days=4)
        )
        call_command("background_fetch")
        service.refresh_from_db()
        self.assertFalse(service.discoverable)

    @patch("weblate_web.management.commands.background_fetch.get_release")
    @patch("weblate_web.management.commands.background_fetch.get_hosted_activity")
    @patch("weblate_web.management.commands.background_fetch.get_contributors")
    def test_disable_stale_services_not_discoverable(self, *mocks: object) -> None:
        """Service that is not discoverable should not be affected."""
        service = self.create_service()
        report = Report.objects.create(service=service, site_url="https://example.com")
        Report.objects.filter(pk=report.pk).update(
            timestamp=timezone.now() - timedelta(days=4)
        )
        call_command("background_fetch")
        service.refresh_from_db()
        self.assertFalse(service.discoverable)

    @responses.activate
    def test_background_fetch_command(self) -> None:
        """Test that the background_fetch command calls all remote functions."""
        responses.add(
            responses.GET,
            WEBLATE_CONTRIBUTORS_URL,
            body=TEST_CONTRIBUTORS.read_text(),
        )
        responses.add(
            responses.GET,
            "https://hosted.weblate.org/api/activity/",
            json={
                "daily_activity": json.loads(TEST_ACTIVITY.read_text()),
                "projects": [],
            },
        )
        responses.add(
            responses.GET,
            PYPI_URL,
            json={
                "releases": {
                    "5.0": [
                        {
                            "comment_text": "",
                            "digests": {"sha256": "abc"},
                            "downloads": 0,
                            "filename": "Weblate-5.0.tar.gz",
                            "has_sig": False,
                            "md5_digest": "md5",
                            "packagetype": "sdist",
                            "python_version": "source",
                            "requires_python": ">=3.9",
                            "size": 1000,
                            "upload_time": "2024-01-01T00:00:00",
                            "upload_time_iso_8601": "2024-01-01T00:00:00.000000Z",
                            "url": "https://example.com/Weblate-5.0.tar.gz",
                            "yanked": False,
                            "yanked_reason": None,
                        }
                    ],
                }
            },
        )
        with patch("weblate_web.remote.Weblate") as mock_weblate:
            mock_weblate.return_value.get_activity.return_value = Activity([1], [])
            call_command("background_fetch")
        # Verify all remote functions populated the cache
        self.assertIsNotNone(cache.get("wlweb-contributors"))
        self.assertIsNotNone(cache.get(ACTIVITY_CACHE_KEY))
        self.assertIsNotNone(cache.get("wlweb-release-x"))


class ExchangeRatesTestCase(SimpleTestCase):
    def mock_rate(self):
        # Valid response
        responses.get(
            "https://api.cnb.cz/cnbapi/exrates/daily?date=2000-01-01",
            json=RATES_JSON,
        )
        # Proper error response
        responses.get(
            "https://api.cnb.cz/cnbapi/exrates/daily?date=2000-01-02",
            status=500,
        )
        # Server error without a proper status code
        responses.get(
            "https://api.cnb.cz/cnbapi/exrates/daily?date=2000-01-03",
            "Interní chyba serveru",
        )
        responses.get(
            "https://api.cnb.cz/cnbapi/exrates/daily?date=2000-01-04",
            status=500,
        )
        responses.get(
            "https://api.cnb.cz/cnbapi/exrates/daily?date=2000-01-05",
            status=500,
        )
        responses.get(
            "https://api.cnb.cz/cnbapi/exrates/daily?date=2000-01-06",
            status=500,
        )
        responses.get(
            "https://api.cnb.cz/cnbapi/exrates/daily?date=2000-01-07",
            status=500,
        )

    @responses.activate
    def test_mocked(self):
        self.mock_rate()
        self.assertEqual(
            UncachedExchangeRates.get("EUR", date(2000, 1, 1)), Decimal("22.222")
        )

    @responses.activate
    def test_czk(self):
        self.assertEqual(UncachedExchangeRates.get("CZK", date(2000, 1, 1)), Decimal(1))

    @responses.activate
    def test_btc(self):
        self.mock_rate()
        responses.get(
            BTC_RATE_URL,
            json=[[946684800, 7000, 7200, 7100, 7150, 10]],
        )

        self.assertEqual(
            UncachedExchangeRates.get("BTC", date(2000, 1, 1)),
            Decimal("158887.300"),
        )

    @responses.activate
    def test_fallback(self):
        self.mock_rate()
        self.assertEqual(
            UncachedExchangeRates.get("EUR", date(2000, 1, 2)), Decimal("22.222")
        )

    @responses.activate
    def test_fallback_hidden_error(self):
        self.mock_rate()
        self.assertEqual(
            UncachedExchangeRates.get("EUR", date(2000, 1, 3)), Decimal("22.222")
        )

    @responses.activate
    def test_error(self):
        self.mock_rate()
        with self.assertRaises(HTTPError):
            UncachedExchangeRates.get("EUR", date(2000, 1, 7))


class StorageBoxTestCase(FakturaceTestCase):
    def test_password_is_ascii_and_within_byte_limit(self):
        password = generate_random_password()
        # Ensure all characters are ASCII
        self.assertTrue(all(ord(ch) < 128 for ch in password))
        # Ensure the UTF-8 encoded password fits within the 128-byte limit
        self.assertLessEqual(len(password.encode("utf-8")), 128)
        # For ASCII, character count should match UTF-8 byte length
        self.assertEqual(len(password), len(password.encode("utf-8")))

    @responses.activate
    def test_create_fail(self):
        service = self.create_service(years=0, days=-2, recurring="")
        responses.post(
            "https://api.hetzner.com/v1/storage_boxes/153391/subaccounts",
            status=422,
            json={
                "error": {
                    "code": "invalid_input",
                    "message": "invalid input in field password",
                    "details": {
                        "fields": [
                            {
                                "name": "password",
                                "messages": [
                                    "The password must contain at least one upper case letter, one lower case letter, one number, and a special character"
                                ],
                            }
                        ]
                    },
                }
            },
        )
        with (
            patch("weblate_web.models.create_storage_folder"),
            self.assertRaisesRegex(
                HTTPError, "invalid input in field password, The password must contain"
            ),
        ):
            service.create_backup_repository(Report())

    @responses.activate
    def test_create_fail_without_details(self):
        service = self.create_service(years=0, days=-2, recurring="")
        responses.post(
            "https://api.hetzner.com/v1/storage_boxes/153391/subaccounts",
            status=422,
            json={
                "error": {
                    "code": "invalid_input",
                    "message": "invalid input in field password",
                    "details": None,
                }
            },
        )
        with (
            patch("weblate_web.models.create_storage_folder"),
            self.assertRaisesRegex(HTTPError, "invalid input in field password"),
        ):
            service.create_backup_repository(Report())

    @responses.activate
    def test_create(self):
        service = self.create_service(years=0, days=-2, recurring="")
        responses.post(
            "https://api.hetzner.com/v1/storage_boxes/153391/subaccounts",
            json={
                "action": {
                    "id": 13,
                    "command": "create_subaccount",
                    "status": "running",
                    "progress": 0,
                    "started": "2016-01-30T23:50:00+00:00",
                    "finished": None,
                    "resources": [
                        {"id": 42, "type": "storage_box"},
                        {"id": 42, "type": "storage_box_subaccount"},
                    ],
                    "error": None,
                }
            },
        )
        responses.get(
            "https://api.hetzner.com/v1/storage_boxes/153391/actions/13",
            json={
                "action": {
                    "id": 13,
                    "command": "create_subaccount",
                    "status": "success",
                    "progress": 100,
                    "started": "2016-01-30T23:50:00+00:00",
                    "finished": "2016-01-30T23:50:00+00:00",
                    "resources": [
                        {"id": 42, "type": "storage_box"},
                        {"id": 42, "type": "storage_box_subaccount"},
                    ],
                    "error": None,
                }
            },
        )
        responses.get(
            "https://api.hetzner.com/v1/storage_boxes/153391/subaccounts/42",
            json={
                "subaccount": {
                    "id": 42,
                    "username": "u1337-sub1",
                    "home_directory": "my_backups/host01.my.company",
                    "server": "u1337-sub1.your-storagebox.de",
                    "access_settings": {
                        "reachable_externally": False,
                        "readonly": False,
                        "samba_enabled": False,
                        "ssh_enabled": False,
                        "webdav_enabled": False,
                    },
                    "description": "host01 backup",
                    "labels": {
                        "environment": "prod",
                        "example.com/my": "label",
                        "just-a-key": "",
                    },
                    "created": "2016-01-30T23:55:00+00:00",
                    "storage_box": 42,
                }
            },
        )
        with patch("weblate_web.models.create_storage_folder"):
            service.create_backup_repository(Report())

    @responses.activate
    def test_sync(self):
        test_repo = "ssh://u1337-sub1@u1337-sub1.your-storagebox.de:23/./backups"
        service = self.create_service(years=0, days=-2, recurring="")
        service.backup_repository = test_repo

        responses.get(
            "https://api.hetzner.com/v1/storage_boxes/153391/subaccounts",
            json={
                "subaccounts": [
                    {
                        "id": 42,
                        "username": "u1337-sub1",
                        "home_directory": "weblate/host01.my.company",
                        "server": "u1337-sub1.your-storagebox.de",
                        "access_settings": {
                            "reachable_externally": False,
                            "readonly": False,
                            "samba_enabled": False,
                            "ssh_enabled": False,
                            "webdav_enabled": False,
                        },
                        "description": "host01 backup",
                        "labels": {
                            "environment": "prod",
                            "example.com/my": "label",
                            "just-a-key": "",
                        },
                        "created": "2016-01-30T23:55:00+00:00",
                        "storage_box": 42,
                    }
                ]
            },
        )
        responses.put(
            "https://api.hetzner.com/v1/storage_boxes/153391/subaccounts/42",
            json={
                "subaccount": {
                    "id": 42,
                    "username": "u1337-sub1",
                    "home_directory": "my_backups/host01.my.company",
                    "server": "u1337-sub1.your-storagebox.de",
                    "access_settings": {
                        "reachable_externally": False,
                        "readonly": False,
                        "samba_enabled": False,
                        "ssh_enabled": False,
                        "webdav_enabled": False,
                    },
                    "description": "host01 backup",
                    "labels": {
                        "environment": "prod",
                        "example.com/my": "label",
                        "just-a-key": "",
                    },
                    "created": "2016-01-30T23:55:00+00:00",
                    "storage_box": 42,
                }
            },
        )
        responses.post(
            "https://api.hetzner.com/v1/storage_boxes/153391/subaccounts/42/actions/update_access_settings",
            json={
                "action": {
                    "id": 13,
                    "command": "update_access_settings",
                    "status": "running",
                    "progress": 0,
                    "started": "2016-01-30T23:50:00+00:00",
                    "finished": None,
                    "resources": [
                        {"id": 42, "type": "storage_box"},
                        {"id": 42, "type": "storage_box_subaccount"},
                    ],
                    "error": None,
                }
            },
        )
        responses.get(
            "https://api.hetzner.com/v1/storage_boxes/153391/actions/13",
            json={
                "action": {
                    "id": 13,
                    "command": "update_access_settings",
                    "status": "success",
                    "progress": 100,
                    "started": "2016-01-30T23:50:00+00:00",
                    "finished": "2016-01-30T23:50:00+00:00",
                    "resources": [
                        {"id": 42, "type": "storage_box"},
                        {"id": 42, "type": "storage_box_subaccount"},
                    ],
                    "error": None,
                }
            },
        )

        command = BackupsSyncCommand()
        services_dict = {test_repo: service}
        self.assertEqual(command.sync_data(services_dict), {test_repo})


class DiscoveryTestCase(UserTestCase):
    def test_create_rejects_disallowed_site_url(self) -> None:
        self.login()
        response = self.client.post(
            "/en/subscription/discovery/",
            {
                "site_url": "https://example.com?query",
                "discover_text": "Discover example",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invalid server URL.")
        self.assertFalse(Service.objects.exists())

    def test_website_starts_on_the_instance(self) -> None:
        response = self.client.get("/subscription/discovery/")
        self.assertRedirects(response, "/en/subscription/discovery/")
        response = self.client.post(
            "/en/subscription/discovery/",
            {
                "site_url": "https://instance.example/translations/",
                "discover_text": "Old registration form",
            },
        )
        self.assertContains(response, "Continue to your Weblate")
        self.assertContains(
            response, 'href="https://instance.example/translations/manage/"'
        )
        self.assertFalse(Service.objects.exists())
        self.assertFalse(DiscoveryActivation.objects.exists())

    def test_registration_handoff(self) -> None:
        self.login()
        response = self.client.post(
            "/subscription/discovery/register/",
            {
                "site_url": "https://example.com",
                "state": "state-123",
                "discover_text": "Discover example",
            },
        )
        service = Service.objects.get()
        activation = DiscoveryActivation.objects.get()
        self.assertEqual(service.site_url, "https://example.com")
        self.assertTrue(service.site_url_lock)
        self.assertEqual(activation.service, service)
        self.assertTrue(activation.code.startswith("discovery_"))
        self.assertFalse(service.secret.startswith("discovery_"))
        self.assertRedirects(
            response,
            f"https://example.com/manage/discovery/callback/?code={activation.code}&state=state-123",
            fetch_redirect_response=False,
        )
        self.assertNotIn(service.secret, response["Location"])
        self.assertNotContains(self.client.get("/en/user/"), service.secret)

        response = self.client.post(
            "/api/support/activation/", {"code": activation.code}
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["secret"], service.secret)
        activation = DiscoveryActivation.objects.get(pk=activation.pk)
        self.assertIsNotNone(activation.used_at)

        response = self.client.post(
            "/api/support/activation/", {"code": activation.code}
        )
        self.assertEqual(response.status_code, 400)

    def test_registration_displays_ascii_server_url(self) -> None:
        self.login()
        response = self.client.get(
            "/subscription/discovery/register/",
            {
                "site_url": (
                    "https://\N{CYRILLIC SMALL LETTER ER}"
                    "\N{CYRILLIC SMALL LETTER A}ypal.example/translations"
                ),
                "state": "state-123",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["form"].site_url_for_display,
            "https://xn--ypal-43d9g.example/translations",
        )

    def test_registration_handoff_with_site_path(self) -> None:
        self.login()
        response = self.client.post(
            "/subscription/discovery/register/",
            {
                "site_url": "https://example.com/translations",
                "state": "state-123",
                "discover_text": "Discover example",
            },
        )
        service = Service.objects.get()
        activation = DiscoveryActivation.objects.get()
        self.assertEqual(service.site_url, "https://example.com/translations")
        self.assertRedirects(
            response,
            f"https://example.com/translations/manage/discovery/callback/?code={activation.code}&state=state-123",
            fetch_redirect_response=False,
        )

    def test_registration_rejects_parent_site_path(self) -> None:
        self.login()
        response = self.client.post(
            "/subscription/discovery/register/",
            {
                "site_url": "https://example.com/a/../b",
                "state": "state-123",
                "discover_text": "Discover example",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invalid server URL.")
        self.assertFalse(Service.objects.exists())
        self.assertFalse(DiscoveryActivation.objects.exists())

    def test_registration_rejects_current_site_path(self) -> None:
        self.login()
        response = self.client.post(
            "/subscription/discovery/register/",
            {
                "site_url": "https://example.com/./translations",
                "state": "state-123",
                "discover_text": "Discover example",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invalid server URL.")
        self.assertFalse(Service.objects.exists())
        self.assertFalse(DiscoveryActivation.objects.exists())

    def test_registration_rejects_escaped_parent_site_path(self) -> None:
        self.login()
        response = self.client.post(
            "/subscription/discovery/register/",
            {
                "site_url": "https://example.com/a/%2e%2e/b",
                "state": "state-123",
                "discover_text": "Discover example",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invalid server URL.")
        self.assertFalse(Service.objects.exists())
        self.assertFalse(DiscoveryActivation.objects.exists())

    def test_registration_rejects_escaped_current_site_path(self) -> None:
        self.login()
        response = self.client.post(
            "/subscription/discovery/register/",
            {
                "site_url": "https://example.com/%2E/translations",
                "state": "state-123",
                "discover_text": "Discover example",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invalid server URL.")
        self.assertFalse(Service.objects.exists())
        self.assertFalse(DiscoveryActivation.objects.exists())

    def test_registration_ignores_supplied_callback(self) -> None:
        self.login()
        response = self.client.post(
            "/subscription/discovery/register/",
            {
                "site_url": "https://example.com",
                "callback_url": "https://evil.example/manage/discovery/callback/",
                "state": "state-123",
                "discover_text": "Discover example",
            },
        )
        service = Service.objects.get()
        activation = DiscoveryActivation.objects.get()
        self.assertEqual(service.site_url, "https://example.com")
        self.assertRedirects(
            response,
            f"https://example.com/manage/discovery/callback/?code={activation.code}&state=state-123",
            fetch_redirect_response=False,
        )
        self.assertNotIn("evil.example", response["Location"])

    def test_registration_normalizes_default_site_port(self) -> None:
        self.login()
        response = self.client.post(
            "/subscription/discovery/register/",
            {
                "site_url": "https://example.com:443",
                "state": "state-123",
                "discover_text": "Discover example",
            },
        )
        service = Service.objects.get()
        activation = DiscoveryActivation.objects.get()
        self.assertEqual(service.site_url, "https://example.com")
        self.assertRedirects(
            response,
            f"https://example.com/manage/discovery/callback/?code={activation.code}&state=state-123",
            fetch_redirect_response=False,
        )

    def test_registration_rejects_server_url_fragment(self) -> None:
        self.login()
        response = self.client.post(
            "/subscription/discovery/register/",
            {
                "site_url": "https://example.com/#fragment",
                "state": "state-123",
                "discover_text": "Discover example",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invalid server URL.")
        self.assertFalse(Service.objects.exists())
        self.assertFalse(DiscoveryActivation.objects.exists())

    def test_registration_rejects_bare_server_url_fragment(self) -> None:
        self.login()
        response = self.client.post(
            "/subscription/discovery/register/",
            {
                "site_url": "https://example.com/#",
                "state": "state-123",
                "discover_text": "Discover example",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invalid server URL.")
        self.assertFalse(Service.objects.exists())
        self.assertFalse(DiscoveryActivation.objects.exists())

    def test_registration_ignores_fragmented_callback_parameter(self) -> None:
        self.login()
        response = self.client.post(
            "/subscription/discovery/register/",
            {
                "site_url": "https://example.com",
                "callback_url": "https://evil.example/manage/discovery/callback/#",
                "state": "state-123",
                "discover_text": "Discover example",
            },
        )
        service = Service.objects.get()
        activation = DiscoveryActivation.objects.get()
        self.assertEqual(service.site_url, "https://example.com")
        self.assertRedirects(
            response,
            f"https://example.com/manage/discovery/callback/?code={activation.code}&state=state-123",
            fetch_redirect_response=False,
        )
        self.assertNotIn("#", response["Location"])

    def test_registration_exchange_rejects_expired_code(self) -> None:
        user = self.login()
        customer = Customer.objects.create(
            user_id=user.id, origin=PAYMENTS_ORIGIN, email=user.email
        )
        customer.owners.add(user)
        service = Service.objects.create(
            customer=customer,
            site_url="https://example.com",
            site_url_lock=True,
        )
        activation = DiscoveryActivation.create_for_service(
            service,
            state="state-123",
        )
        activation.expires = timezone.now() - timedelta(minutes=1)
        activation.save(update_fields=["expires"])

        response = self.client.post(
            "/api/support/activation/", {"code": activation.code}
        )
        self.assertEqual(response.status_code, 400)
        activation = DiscoveryActivation.objects.get(pk=activation.pk)
        self.assertIsNone(activation.used_at)
