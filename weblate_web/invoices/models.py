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

import datetime
import uuid
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

import qrcode
import qrcode.image.svg
from django.conf import settings
from django.contrib.staticfiles import finders
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models.functions import Cast, Concat, Extract, LPad
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.functional import cached_property
from django.utils.safestring import mark_safe
from django.utils.timezone import localdate, now
from django.utils.translation import gettext, gettext_lazy, override, pgettext_lazy
from lxml import etree
from pycheval import (
    BankAccount,
    DocumentAllowance,
    EN16931Invoice,
    EN16931LineItem,
    IncludedNote,
    Money,
    PaymentMeans,
    PaymentTerms,
    PostalAddress,
    Tax,
    TradeContact,
    TradeParty,
    generate_xml,
)
from pycheval.quantities import QuantityCode
from pycheval.type_codes import DocumentTypeCode, PaymentMeansCode, TaxCategoryCode
from weasyprint import Attachment

from weblate_web.categories import ServiceCategory
from weblate_web.const import (
    COMPANY_ADDRESS,
    COMPANY_CITY,
    COMPANY_COUNTRY,
    COMPANY_COUNTRY_CODE,
    COMPANY_ID,
    COMPANY_NAME,
    COMPANY_SALES_EMAIL,
    COMPANY_VAT_ID,
    COMPANY_ZIP,
)
from weblate_web.exchange_rates import ExchangeRates
from weblate_web.pdf import count_pdf_pages, render_pdf
from weblate_web.utils import HOSTED_ORIGIN, get_site_url, hosted_id

if TYPE_CHECKING:
    from collections.abc import Generator
    from io import BytesIO

    from django_stubs_ext import StrOrPromise

    from weblate_web.models import Package
    from weblate_web.payments.models import Payment

INVOICES_URL = "invoices:"
STATIC_URL = "static:"
TEMPLATES_PATH = Path(__file__).parent / "templates"
MONEY_QUANTUM = Decimal("0.01")


def date_format(value: datetime.datetime | datetime.date) -> str:
    return value.strftime("%-d %b %Y")


def round_decimal(num: Decimal, max_decimals: int = 3) -> Decimal:
    if num % Decimal("0.01"):
        return round(num, max_decimals)
    if not num % Decimal(1):
        return round(num, 0)
    if not num % Decimal("0.1"):
        return round(num, 1)
    return round(num, 2)


def round_money(num: Decimal) -> Decimal:
    """Round a document monetary amount to cents."""
    return num.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)


def url_fetcher(url: str) -> dict[str, str | bytes]:
    path_obj: Path
    result: dict[str, str | bytes]
    if url.startswith(INVOICES_URL):
        path_obj = TEMPLATES_PATH / url.removeprefix(INVOICES_URL)
    elif url.startswith(STATIC_URL):
        fullname = url.removeprefix(STATIC_URL)
        match = finders.find(fullname)
        if match is None:
            raise ValueError(f"Could not find {fullname}")
        path_obj = Path(match)
    else:
        raise ValueError(f"Unsupported URL: {url}")
    result = {
        "filename": path_obj.name,
        "string": path_obj.read_bytes(),
    }
    if path_obj.suffix == ".css":
        result["mime_type"] = "text/css"
        result["encoding"] = "utf-8"
    return result


class QuantityUnit(models.IntegerChoices):
    BLANK = 0, ""
    HOURS = 1, "hours"


class HostedRenewalValidationError(ValueError):
    """The invoice or payment does not match the Hosted renewal."""


class Currency(models.IntegerChoices):
    EUR = 0, "EUR"
    CZK = 1, "CZK"
    USD = 2, "USD"
    GBP = 3, "GBP"

    @staticmethod
    def from_str(value: str) -> Currency:
        return Currency(int(value))


# Map Currency object to currencies used by the payments
# TODO: payments model should be migrated to use Currency
CURRENCY_MAP: dict[Currency, int] = {
    Currency.EUR: 0,
    Currency.CZK: 3,
    Currency.USD: 2,
    Currency.GBP: 4,
}
CURRENCY_MAP_FROM_PAYMENT: dict[int, Currency] = {
    value: key for key, value in CURRENCY_MAP.items()
}


InfoType = Literal["number", "short_number", "iban", "bic", "bank", "holder"]


class BankAccountInfo:
    def __init__(  # ruff:ignore[too-many-parameters]
        self,
        *,
        number: str,
        bank: str,
        iban: str,
        bic: str,
        holder: str = COMPANY_NAME,
        short_list: tuple[InfoType, ...],
    ) -> None:
        self._number = number
        self._bank = bank
        self._iban = iban
        self._bic = bic
        self._holder = holder
        self._short_list = short_list

    @property
    def number(self) -> str:
        return self._number

    @property
    def short_number(self) -> str:
        return self._number.split("/")[0].strip()

    @property
    def bank(self) -> str:
        return self._bank

    @property
    def iban(self) -> str:
        return self._iban

    @property
    def raw_iban(self) -> str:
        return self._iban.replace(" ", "")

    @property
    def bic(self) -> str:
        return self._bic

    @property
    def holder(self) -> str:
        return self._holder

    def get_info(self, *items: InfoType) -> Generator[tuple[StrOrPromise, str]]:
        for item in items:
            if item == "iban":
                yield (gettext("IBAN"), self._iban)
            elif item == "number":
                yield (gettext("Account number"), self._number)
            elif item == "short_number":
                yield (gettext("Account number"), self.short_number)
            elif item == "bic":
                yield (gettext("BIC/SWIFT"), self._bic)
            elif item == "bank":
                yield (gettext("Issuing bank"), self._bank)
            elif item == "holder":
                yield (gettext("Account holder"), self._holder)
            else:
                raise ValueError(f"Unknown info type: {item}")

    def get_full_info(self) -> list[tuple[StrOrPromise, str]]:
        return list(self.get_info("iban", "number", "bic", "bank", "holder"))

    def get_short_info(self) -> list[tuple[StrOrPromise, str]]:
        return list(self.get_info(*self._short_list))


FIO_BANK: str = "Fio banka, a.s., Na Florenci 2139/2, 11000 Praha, Czechia"
FIO_BIC: str = "FIOBCZPPXXX"


BANK_ACCOUNTS: dict[Currency, BankAccountInfo] = {
    Currency.EUR: BankAccountInfo(
        number="2302907395 / 2010",
        bank=FIO_BANK,
        iban="CZ30 2010 0000 0023 0290 7395",
        bic=FIO_BIC,
        short_list=("iban",),
    ),
    Currency.CZK: BankAccountInfo(
        number="2002907393 / 2010",
        bank=FIO_BANK,
        iban="CZ49 2010 0000 0020 0290 7393",
        bic=FIO_BIC,
        short_list=("number",),
    ),
    Currency.USD: BankAccountInfo(
        number="2603015278 / 2010",
        bank=FIO_BANK,
        iban="CZ37 2010 0000 0026 0301 5278",
        bic=FIO_BIC,
        short_list=("short_number", "bic"),
    ),
    Currency.GBP: BankAccountInfo(
        number="2803015280 / 2010",
        bank=FIO_BANK,
        iban="CZ71 2010 0000 0028 0301 5280",
        bic=FIO_BIC,
        short_list=("short_number", "bic"),
    ),
}


class InvoiceKind(models.IntegerChoices):
    DRAFT = 0, "Draft"
    INVOICE = 10, "Invoice"
    PROFORMA = 50, "Pro Forma Invoice"
    QUOTE = 90, "Quote"

    @staticmethod
    def from_str(value: str) -> InvoiceKind:
        return InvoiceKind(int(value))


class InvoiceCalculationVersion(models.IntegerChoices):
    LEGACY = 0, "Legacy"
    EN_16931 = 1, "EN 16931"


class QuoteStatus(models.IntegerChoices):
    OPEN = 0, pgettext_lazy("Quote status", "Open")
    LOST = 10, pgettext_lazy("Quote status", "Lost")
    SUPERSEDED = 20, pgettext_lazy("Quote status", "Superseded")
    ACCEPTED_ELSEWHERE = 30, pgettext_lazy("Quote status", "Accepted elsewhere")
    ARCHIVED = 40, pgettext_lazy("Quote status", "Archived")

    @staticmethod
    def from_str(value: str) -> QuoteStatus:
        return QuoteStatus(int(value))


QUOTE_STATUS_BADGE_CLASS = {
    QuoteStatus.OPEN: "warning",
    QuoteStatus.LOST: "danger",
    QuoteStatus.SUPERSEDED: "muted",
    QuoteStatus.ACCEPTED_ELSEWHERE: "muted",
    QuoteStatus.ARCHIVED: "muted",
}


@dataclass(frozen=True)
class InvoiceStatusBadge:
    label: object
    css_class: str
    show_due_date: bool = False


@dataclass(frozen=True)
class _EN16931TaxDetails:
    category: TaxCategoryCode
    rate: Decimal | None
    exemption_reason: str | None
    money_s3_code: str


@dataclass(frozen=True)
class _InvoiceAmounts:
    items: Decimal
    positive_items: Decimal
    discount: Decimal
    line_total: Decimal
    allowance_total: Decimal
    tax_basis: Decimal
    vat: Decimal
    grand_total: Decimal


class Discount(models.Model):
    description = models.CharField(max_length=200, unique=True)
    percents = models.IntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(99)]
    )

    def __str__(self) -> str:
        return f"{self.description}: {self.display_percents}"

    @property
    def display_percents(self) -> str:
        return f"{self.percents}%"


class InvoiceQuerySet(models.QuerySet["Invoice", "Invoice"]):
    def order(self) -> InvoiceQuerySet:
        return self.order_by("-issue_date", "-number")


class PendingInvoiceUpload(models.Model):
    destination = models.CharField(max_length=128, primary_key=True)
    content = models.BinaryField()
    revision = models.UUIDField(default=uuid.uuid4, editable=False)

    def __str__(self) -> str:
        return self.destination


class Invoice(models.Model):  # ruff:ignore[too-many-public-methods]
    uuid = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    sequence = models.IntegerField(editable=False)
    number = models.GeneratedField(
        expression=Concat(
            LPad(Cast("kind", models.CharField()), 2, models.Value("0")),
            Cast(Extract("issue_date", "year") % 2000, models.CharField()),
            LPad(Cast("sequence", models.CharField()), 6, models.Value("0")),
        ),
        output_field=models.CharField(max_length=20),
        db_persist=True,
        unique=True,
        help_text="Invoice number is automatically generated",
    )
    issue_date = models.DateField(default=datetime.date.today)
    due_date = models.DateField(
        blank=True,
        help_text="Due date / Quote validity, keep blank unless specific terms are needed",
    )
    tax_date = models.DateField(
        blank=True,
        help_text="Date of taxable supply, keep blank for issue date",
    )

    kind = models.IntegerField(choices=InvoiceKind)
    category = models.IntegerField(
        choices=ServiceCategory, help_text="Helps to categorize income"
    )
    customer = models.ForeignKey("payments.Customer", on_delete=models.deletion.PROTECT)
    customer_reference = models.CharField(
        max_length=100,
        blank=True,
        help_text="Text will be shown on the generated invoice",
    )
    customer_note = models.TextField(
        blank=True,
        help_text="Text will be shown on the generated invoice",
    )
    quote_status = models.IntegerField(
        choices=QuoteStatus,
        default=QuoteStatus.OPEN,
        verbose_name=gettext_lazy("Quote status"),
        help_text=gettext_lazy("CRM status for quote follow-up."),
    )
    quote_status_note = models.TextField(
        blank=True,
        verbose_name=gettext_lazy("Quote status note"),
        help_text=gettext_lazy("Internal note explaining why the quote was closed."),
    )
    discount = models.ForeignKey(
        Discount,
        on_delete=models.deletion.PROTECT,
        blank=True,
        null=True,
        help_text="Automatically applied to all invoice items",
    )
    vat_rate = models.IntegerField(
        default=0,
        verbose_name="VAT rate",
        help_text="VAT rate in percents to apply on the invoice",
    )
    currency = models.IntegerField(choices=Currency, default=Currency.EUR)
    calculation_version = models.IntegerField(
        choices=InvoiceCalculationVersion,
        default=InvoiceCalculationVersion.EN_16931,
        editable=False,
    )

    # Invoice chaining Proforma -> Invoice, or Draft -> Invoice
    parent = models.ForeignKey(
        "Invoice",
        on_delete=models.deletion.PROTECT,
        blank=True,
        null=True,
        verbose_name="Parent invoice",
        help_text="Invoices tracking, use for issuing invoice from quote",
    )

    prepaid = models.BooleanField(
        default=False,
        verbose_name="Already paid",
        help_text="Invoices paid in advance (card payment, invoices issued after paying pro forma)",
    )

    correction_of = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="corrections",
        editable=False,
    )
    correction_token = models.UUIDField(null=True, unique=True, editable=False)
    correction_reason = models.CharField(max_length=20, blank=True, editable=False)
    correction_note = models.TextField(blank=True, editable=False)
    duplicate_of = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="duplicate_corrections",
        editable=False,
    )
    correction_net = models.DecimalField(
        max_digits=14, decimal_places=2, default=0, editable=False
    )
    correction_vat = models.DecimalField(
        max_digits=14, decimal_places=2, default=0, editable=False
    )
    correction_rounding = models.DecimalField(
        max_digits=14, decimal_places=2, default=0, editable=False
    )
    credited_amount = models.DecimalField(
        max_digits=14, decimal_places=2, default=0, editable=False
    )
    fully_credited = models.BooleanField(default=False, editable=False)
    uncollectible = models.BooleanField(default=False, editable=False)
    uncollectible_note = models.TextField(blank=True, editable=False)

    # Passed to payment
    extra = models.JSONField(default=dict, blank=True, encoder=DjangoJSONEncoder)

    objects = InvoiceQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                "sequence", Extract("issue_date", "year"), "kind", name="unique_number"
            )
        ]
        ordering = ["-issue_date"]
        permissions = [
            ("view_income", "Can view income tracking"),
            (
                "manage_invoice_corrections",
                "Can manage invoice corrections and refunds",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.number}: {self.customer} {self.total_amount}"

    def save(  # type: ignore[override]
        self,
        *,
        force_insert: bool = False,
        force_update: bool = False,
        using=None,
        update_fields=None,
    ) -> None:
        self.__dict__.pop("_amounts", None)
        if self.extra is None:
            self.extra = {}
        extra_fields: list[str] = []
        if self._derive_initial_vat_rate():
            extra_fields.append("vat_rate")
        if not self.tax_date:
            self.tax_date = self.issue_date
            extra_fields.append("tax_date")
        if not self.due_date:
            self.due_date = self.issue_date + datetime.timedelta(
                days=self.get_due_delta()
            )
            extra_fields.append("due_date")
        if not self.sequence:
            try:
                self.sequence = (
                    Invoice.objects.filter(
                        kind=self.kind, issue_date__year=self.issue_date.year
                    )
                    .order_by("-sequence")[0]
                    .sequence
                    + 1
                )
            except IndexError:
                self.sequence = 1
            extra_fields.append("sequence")

        if extra_fields and update_fields is not None:
            update_fields = tuple(set(update_fields).union(extra_fields))

        super().save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )

    def get_absolute_url(self) -> str:
        return reverse("crm:invoice-detail", kwargs={"pk": self.pk})

    def clean(self) -> None:
        super().clean()
        self._derive_initial_vat_rate()
        if self.customer_id and self.kind in {
            InvoiceKind.INVOICE,
            InvoiceKind.PROFORMA,
            InvoiceKind.QUOTE,
        }:
            self.get_tax_details()

    def _derive_initial_vat_rate(self) -> bool:
        if (
            not self._state.adding
            or self.parent_id
            or self.correction_of_id
            or not self.customer_id
        ):
            return False
        if (
            self.customer.is_eu
            and self.customer.country_code != "CZ"
            and self.customer.vat
            and not self.customer.has_valid_vat
        ):
            raise ValidationError(
                {
                    "vat_rate": gettext(
                        "EU reverse-charge invoices require a valid buyer VAT ID."
                    )
                }
            )
        if not self.vat_rate:
            vat_rate = self.customer.vat_rate
            if vat_rate != self.vat_rate:
                self.vat_rate = vat_rate
                return True
        return False

    @property
    def remaining_amount(self) -> Decimal:
        return self.total_amount - self.credited_amount

    @property
    def is_credited(self) -> bool:
        return self.fully_credited

    @property
    def document_title(self) -> str:
        return "Credit note" if self.correction_of_id else self.get_kind_display()

    def is_editable(self) -> bool:
        if self.correction_of_id or self.credited_amount:
            return False
        if self.kind == InvoiceKind.INVOICE:
            return self.issue_date.month == now().month
        return not self.invoice_set.exists()

    def get_due_delta(self) -> int:
        if self.prepaid:
            return 0
        if self.is_draft:
            return 30
        return 14

    @property
    def is_draft(self):
        return self.kind in {InvoiceKind.DRAFT, InvoiceKind.QUOTE}

    def get_package(self) -> Package | None:
        if not self.all_items:
            return None
        return self.all_items[0].package

    def render_amount(self, amount: int | Decimal) -> str:
        if self.currency == Currency.EUR:
            return f"€{amount}"
        return f"{amount} {self.get_currency_display()}"

    @cached_property
    def exchange_rate_czk(self) -> Decimal:
        """Exchange rate from currency to CZK."""
        if self.correction_of_id:
            return Decimal(self.extra["correction"]["exchange_rate_czk"])
        return ExchangeRates.get(self.get_currency_display(), self.tax_date)

    @cached_property
    def bank_account(self) -> BankAccountInfo:
        return BANK_ACCOUNTS[cast("Currency", self.currency)]

    @cached_property
    def exchange_rate_eur(self) -> Decimal:
        """Exchange rate from currency to EUR."""
        return ExchangeRates.get("EUR", self.tax_date) / self.exchange_rate_czk

    def _get_legacy_amounts(self) -> _InvoiceAmounts:
        invoice_items = list(self.all_items)
        raw_item_amounts = [item.unit_price * item.quantity for item in invoice_items]
        items = sum(raw_item_amounts, start=Decimal(0))
        positive_items = sum(
            (amount for amount in raw_item_amounts if amount > 0),
            start=Decimal(0),
        )
        negative_allowances = -sum(
            (
                item.total_price
                for item, amount in zip(invoice_items, raw_item_amounts, strict=True)
                if amount < 0
            ),
            start=Decimal(0),
        )
        discount = (
            round(positive_items * self.discount.percents / Decimal(100), 0)
            if self.discount
            else Decimal(0)
        )
        allowance_total = negative_allowances + discount
        tax_basis = round_decimal(items - discount)
        if not self.vat_rate:
            vat = Decimal(0)
        else:
            vat = round_decimal(tax_basis * Decimal(self.vat_rate) / Decimal(100))
        grand_total = round_decimal(tax_basis + vat, max_decimals=2)
        return _InvoiceAmounts(
            items=items,
            positive_items=positive_items,
            discount=discount,
            line_total=tax_basis + allowance_total,
            allowance_total=allowance_total,
            tax_basis=tax_basis,
            vat=vat,
            grand_total=grand_total,
        )

    def _get_en_16931_amounts(self) -> _InvoiceAmounts:
        item_amounts = [item.total_price for item in self.all_items]
        items = sum(item_amounts, start=Decimal("0.00"))
        positive_items = sum(
            (amount for amount in item_amounts if amount > 0),
            start=Decimal("0.00"),
        )
        negative_allowances = -sum(
            (amount for amount in item_amounts if amount < 0),
            start=Decimal("0.00"),
        )
        discount = (
            round_money(positive_items * self.discount.percents / Decimal(100))
            if self.discount
            else Decimal("0.00")
        )
        allowance_total = negative_allowances + discount
        tax_basis = round_money(positive_items - allowance_total)
        if not self.vat_rate:
            vat = Decimal("0.00")
            grand_total = tax_basis
        else:
            vat = round_money(tax_basis * Decimal(self.vat_rate) / Decimal(100))
            grand_total = tax_basis + vat
        return _InvoiceAmounts(
            items=items,
            positive_items=positive_items,
            discount=discount,
            line_total=positive_items,
            allowance_total=allowance_total,
            tax_basis=tax_basis,
            vat=vat,
            grand_total=grand_total,
        )

    @cached_property
    def _amounts(self) -> _InvoiceAmounts:
        if self.correction_of_id:
            return replace(
                self._get_en_16931_amounts(),
                tax_basis=self.correction_net,
                vat=self.correction_vat,
                grand_total=self.correction_net
                + self.correction_vat
                + self.correction_rounding,
            )
        if self.calculation_version == InvoiceCalculationVersion.LEGACY:
            return self._get_legacy_amounts()
        return self._get_en_16931_amounts()

    @property
    def total_items_amount(self) -> Decimal:
        return self._amounts.items

    @property
    def total_plus_items_amount(self) -> Decimal:
        return self._amounts.positive_items

    @property
    def total_discount(self) -> Decimal:
        return -self._amounts.discount

    @property
    def display_total_discount(self) -> str:
        return self.render_amount(self.total_discount)

    @property
    def total_amount_no_vat(self) -> Decimal:
        return self._amounts.tax_basis

    @property
    def total_amount_no_vat_czk(self) -> Decimal:
        if self.calculation_version == InvoiceCalculationVersion.LEGACY:
            return round(self.total_amount_no_vat * self.exchange_rate_czk, 2)
        return round_money(self.total_amount_no_vat * self.exchange_rate_czk)

    @property
    def display_total_amount_no_vat(self) -> str:
        return self.render_amount(self.total_amount_no_vat)

    @property
    def total_vat(self) -> Decimal:
        return self._amounts.vat

    @property
    def total_vat_czk(self) -> Decimal:
        if self.calculation_version == InvoiceCalculationVersion.LEGACY:
            return round_decimal(
                self.total_vat * self.exchange_rate_czk, max_decimals=2
            )
        return round_money(self.total_vat * self.exchange_rate_czk)

    @property
    def display_total_vat(self) -> str:
        return self.render_amount(self.total_vat)

    @property
    def total_amount(self) -> Decimal:
        return self._amounts.grand_total

    @property
    def total_amount_czk(self) -> Decimal:
        if self.calculation_version == InvoiceCalculationVersion.LEGACY:
            return round_decimal(
                self.total_amount * self.exchange_rate_czk, max_decimals=2
            )
        return round_money(self.total_amount * self.exchange_rate_czk)

    @property
    def display_total_amount(self) -> str:
        return self.render_amount(self.total_amount)

    @cached_property
    def is_converted_quote(self) -> bool:
        if self.kind != InvoiceKind.QUOTE:
            return False
        has_child_invoice = getattr(self, "has_child_invoice", None)
        if has_child_invoice is not None:
            return bool(has_child_invoice)
        return self.invoice_set.exists()

    @cached_property
    def status_badge(self) -> InvoiceStatusBadge:
        if self.kind == InvoiceKind.QUOTE:
            if self.is_converted_quote:
                return InvoiceStatusBadge(gettext("Converted"), "success")
            quote_status = QuoteStatus(self.quote_status)
            return InvoiceStatusBadge(
                self.get_quote_status_display(),
                QUOTE_STATUS_BADGE_CLASS[quote_status],
            )
        return self.invoice_status_badge

    @property
    def invoice_status_badge(self) -> InvoiceStatusBadge:
        for condition, label, css_class in (
            (self.is_credited, gettext("Credited"), "muted"),
            (
                self.is_paid,
                gettext("Refunded") if self.correction_of_id else gettext("Paid"),
                "success",
            ),
            (self.uncollectible, gettext("Uncollectible"), "muted"),
            (
                self.correction_of_id and self.prepaid,
                gettext("Applied to invoice"),
                "success",
            ),
            (self.correction_of_id, gettext("Awaiting refund"), "warning"),
        ):
            if condition:
                return InvoiceStatusBadge(label, css_class)
        if self.is_payable:
            if self.due_date > now().date():
                return InvoiceStatusBadge(gettext("Unpaid"), "warning", True)
            return InvoiceStatusBadge(gettext("Overdue"), "danger", True)
        return InvoiceStatusBadge("", "")

    @property
    def status_badge_label(self) -> object:
        return self.status_badge.label

    @property
    def status_badge_class(self) -> str:
        return self.status_badge.css_class

    @property
    def show_status_due_date(self) -> bool:
        return self.status_badge.show_due_date

    @cached_property
    def all_items(self) -> models.QuerySet[InvoiceItem]:
        return self.invoiceitem_set.order_by("id")

    def get_description(self) -> str:
        if self.all_items:
            return self.all_items[0].description
        return ""

    def render_html(
        self, *, is_receipt: bool = False, show_page_marker: bool = False
    ) -> str:
        with override("en_GB"):
            return render_to_string(
                "invoice-template.html",
                {
                    "invoice": self,
                    "is_receipt": is_receipt,
                    "show_page_marker": show_page_marker,
                    "company_name": COMPANY_NAME,
                    "company_address": COMPANY_ADDRESS,
                    "company_zip": COMPANY_ZIP,
                    "company_city": COMPANY_CITY,
                    "company_country": COMPANY_COUNTRY,
                    "company_vat_id": COMPANY_VAT_ID,
                    "company_sales_email": COMPANY_SALES_EMAIL,
                    "company_sales_email_mailto": f"mailto:{COMPANY_SALES_EMAIL}",
                    "company_id": COMPANY_ID,
                },
            )

    def get_filename(self, extension: str, *, kind_override: str = ""):
        return f"Weblate_{kind_override or self.get_kind_display()}_{self.number}.{extension}".replace(
            " ", "_"
        )

    @property
    def filename(self) -> str:
        """PDF filename."""
        return self.get_filename("pdf")

    @property
    def receipt_filename(self) -> str:
        if not self.is_paid:
            raise ValueError("Unpaid invoices do not have a receipt")
        return self.get_filename("pdf", kind_override="Receipt")

    @property
    def path(self) -> Path:
        """PDF path object."""
        return settings.INVOICES_PATH / self.filename

    @property
    def receipt_path(self) -> Path:
        """PDF receipt path object."""
        return settings.INVOICES_PATH / self.receipt_filename

    @property
    def xml_path(self) -> Path:
        """XML path object."""
        return settings.INVOICES_PATH / self.get_filename("xml")

    @property
    def en_16931_xml_path(self) -> Path:
        """XML path object."""
        return settings.INVOICES_PATH / self.get_filename("einvoice.xml")

    def generate_files(self) -> None:
        # Validate accounting data before any document is written.
        self.get_tax_details()
        self.generate_money_s3_xml()
        einvoice_xml = self.generate_en_16931_xml()
        self.generate_pdf(einvoice_xml=einvoice_xml)
        self.queue_archive_upload()

    def generate_receipt(self) -> None:
        self._generate_pdf(self.receipt_filename, is_receipt=True)

    def queue_archive_upload(self) -> None:
        if self.kind != InvoiceKind.INVOICE or not settings.INVOICES_WEBDAV_URL:
            return

        uploads = PendingInvoiceUpload.objects.using(self._state.db)
        with transaction.atomic(using=self._state.db):
            for path in (self.path, self.xml_path):
                uploads.update_or_create(
                    destination=f"{self.issue_date:%Y/%m}/{path.name}",
                    defaults={"content": path.read_bytes(), "revision": uuid.uuid4()},
                )

    def get_money_s3_xml_tree(self, invoices: etree._Element) -> None:  # ruff:ignore[too-many-statements, complex-structure]
        """Create XML tree for Money S3 invoice XML."""
        tax_details = self.get_tax_details()

        def add_element(root, name: str, text: str | Decimal | int | None = None):
            added = etree.SubElement(root, name)
            if text is not None:
                added.text = str(text)
            return added

        def add_amounts(root, in_czk: bool = False) -> None:
            dph = add_element(root, "SouhrnDPH")
            if in_czk:
                castka_zaklad = self.total_amount_no_vat_czk
                castka_dph = self.total_vat_czk
                castka_celkem = self.total_amount_czk
            else:
                castka_zaklad = self.total_amount_no_vat
                castka_dph = self.total_vat
                castka_celkem = self.total_amount

            fixed_rates: dict[int, int] = {0: 0, 11: 5, 21: 22}
            if self.vat_rate in fixed_rates:
                vat_name = fixed_rates[self.vat_rate]
                add_element(dph, f"Zaklad{vat_name}", castka_zaklad)
                if self.vat_rate > 0:
                    add_element(dph, f"DPH{vat_name}", castka_dph)
                fixed_rates.pop(self.vat_rate)
                for rate in fixed_rates.values():
                    add_element(dph, f"Zaklad{rate}", "0")
                for rate in fixed_rates.values():
                    if rate > 0:
                        add_element(dph, f"DPH{rate}", "0")
            else:
                dalsi = add_element(dph, "SeznamDalsiSazby")
                sazba = add_element(dalsi, "DalsiSazba")
                add_element(sazba, "Sazba", self.vat_rate)
                add_element(sazba, "Zaklad", castka_zaklad)
                add_element(sazba, "DPH", castka_dph)
            add_element(root, "Celkem", castka_celkem)

        output = etree.SubElement(invoices, "FaktVyd")
        add_element(output, "Doklad", self.number)
        add_element(output, "CisRada", self.kind)
        description = self.get_description()
        if self.correction_of:
            description = f"Correction of invoice {self.correction_of.number}"
            add_element(output, "Poznamka", self.correction_note)
        add_element(output, "Popis", description)
        add_element(output, "Vystaveno", self.issue_date.isoformat())
        add_element(output, "DatUcPr", self.tax_date.isoformat())
        add_element(output, "PlnenoDPH", self.tax_date.isoformat())
        add_element(output, "Splatno", self.due_date.isoformat())
        add_element(output, "DatSkPoh", self.tax_date.isoformat())
        add_element(output, "KodDPH", tax_details.money_s3_code)
        add_element(output, "ZjednD", "0")
        add_element(output, "VarSymbol", self.number)

        # Druh (N: normální, L: zálohová, F: proforma, D: doklad k přijaté platbě)
        # All is "N" for now (proformas are not exported and D would require additional
        # invoice to be issued)
        add_element(output, "Druh", "N")
        add_element(output, "Dobropis", "0" if self.total_amount > 0 else "1")
        add_element(output, "ZpVypDPH", "1")
        add_element(output, "SazbaDPH1", "12")
        add_element(output, "SazbaDPH2", "21")
        add_element(output, "Proplatit", self.total_amount_czk)
        add_element(output, "Vyuctovano", "0")
        add_amounts(output, in_czk=True)
        if self.currency != Currency.CZK:
            valuty = add_element(output, "Valuty")
            mena = add_element(valuty, "Mena")
            add_element(mena, "Kod", self.get_currency_display())
            add_element(mena, "Mnozstvi", "1")
            add_element(mena, "Kurs", self.exchange_rate_czk)
            add_amounts(valuty)

        add_element(output, "PriUhrZbyv", "0")
        if self.currency != Currency.CZK:
            add_element(output, "ValutyProp", self.total_amount)
        add_element(output, "SumZaloha", "0")
        add_element(output, "SumZalohaC", "0")

        prijemce = add_element(output, "DodOdb")
        add_element(prijemce, "ObchNazev", self.customer.name)
        adresa = add_element(prijemce, "ObchAdresa")
        add_element(adresa, "Ulice", self.customer.address)
        add_element(adresa, "Misto", self.customer.city)
        add_element(adresa, "PSC", self.customer.postcode)
        add_element(adresa, "Stat", self.customer.country)
        add_element(prijemce, "FaktNazev", self.customer.name)
        if self.customer.tax and self.customer.country == "CZ":
            add_element(prijemce, "ICO", self.customer.tax)
        if buyer_vat := self.customer.vat:
            add_element(prijemce, "DIC", buyer_vat.replace(" ", ""))
        adresa = add_element(prijemce, "FaktAdresa")
        add_element(adresa, "Ulice", self.customer.address)
        add_element(adresa, "Misto", self.customer.city)
        add_element(adresa, "PSC", self.customer.postcode)
        add_element(adresa, "Stat", self.customer.country.code)
        if buyer_vat:
            add_element(prijemce, "PlatceDPH", "1")
            add_element(prijemce, "FyzOsoba", "0")

        seznam = add_element(output, "SeznamPolozek")
        for item in self.all_items:
            polozka = add_element(seznam, "Polozka")
            add_element(polozka, "Popis", item.description)
            add_element(polozka, "PocetMJ", item.quantity)
            if self.currency == Currency.CZK:
                add_element(polozka, "Cena", item.total_price)
            else:
                add_element(polozka, "Valuty", item.total_price)

    @staticmethod
    def get_invoice_xml_root() -> tuple[etree._Element, etree._Element]:
        document = etree.Element("MoneyData")
        invoices = etree.SubElement(document, "SeznamFaktVyd")
        return document, invoices

    @staticmethod
    def save_invoice_xml(document: etree._Element, path: Path | BytesIO) -> None:
        etree.indent(document)
        etree.ElementTree(document).write(path, encoding="utf-8", xml_declaration=True)

    def generate_money_s3_xml(self) -> None:
        """Create XML file for Money S3 invoice XML."""
        document, invoices = self.get_invoice_xml_root()
        self.get_money_s3_xml_tree(invoices)
        settings.INVOICES_PATH.mkdir(exist_ok=True)
        self.save_invoice_xml(document, self.xml_path)

    @property
    def supports_en_16931(self) -> bool:
        return self.is_final or self.is_proforma

    @property
    def has_en_16931_xml(self) -> bool:
        return self.supports_en_16931 and self.en_16931_xml_path.is_file()

    def get_buyer_trade_contact(self) -> TradeContact | None:
        if not self.customer.contact_point and not self.customer.email:
            return None
        return TradeContact(
            person_name=self.customer.contact_point or None,
            email=self.customer.email or None,
        )

    def get_tax_details(self) -> _EN16931TaxDetails:
        if self.vat_rate:
            return _EN16931TaxDetails(
                category=TaxCategoryCode.STANDARD_RATE,
                rate=Decimal(self.vat_rate),
                exemption_reason=None,
                money_s3_code="19Ř01,02",
            )
        if self.customer.country_code == "CZ":
            raise ValidationError(
                {"vat_rate": gettext("Czech invoices cannot use a zero VAT rate.")}
            )
        if self.customer.is_eu:
            if not self.customer.has_valid_vat:
                raise ValidationError(
                    {
                        "vat_rate": gettext(
                            "EU reverse-charge invoices require a valid buyer VAT ID."
                        )
                    }
                )
            return _EN16931TaxDetails(
                category=TaxCategoryCode.REVERSE_CHARGE,
                rate=Decimal(0),
                exemption_reason="Reverse charge",
                money_s3_code="19Ř21",
            )
        return _EN16931TaxDetails(
            category=TaxCategoryCode.OUT_OF_SCOPE,
            rate=None,
            exemption_reason=(
                "Not subject to VAT because the place of supply is outside the EU"
            ),
            money_s3_code="19Ř26",
        )

    def get_prepaid_payment_means(self) -> list[PaymentMeans]:
        """Annotate settled card payments without inferring a method from prepayment."""
        if not self.is_final or self.correction_of_id:
            return []

        from weblate_web.payments.models import Payment  # ruff:ignore[import-outside-top-level]

        # Payment is ACCEPTED when the invoice is first generated.
        backends = set(
            self.paid_payment_set.filter(
                state__in=(Payment.ACCEPTED, Payment.PROCESSED)
            ).values_list("backend", flat=True)
        )
        if backends and backends <= {
            "thepay2-card",
            "thepay2-gpay",
            "thepay2-apay",
        }:
            return [PaymentMeans(type_code=PaymentMeansCode.BANK_CARD)]
        return []

    def get_en_16931_xml(self) -> EN16931Invoice:  # ruff:ignore[too-many-locals]
        if self.correction_of_id:
            type_code = DocumentTypeCode.CREDIT_NOTE
        elif self.kind == InvoiceKind.INVOICE:
            type_code = DocumentTypeCode.INVOICE
        elif self.kind == InvoiceKind.PROFORMA:
            type_code = DocumentTypeCode.PRO_FORMA_INVOICE
        else:
            raise TypeError(f"{self.get_kind_display()} is not supported as EN 16931")

        total_amount = Money(self.total_amount, self.get_currency_display())

        tax_value = self.total_vat
        if self.calculation_version == InvoiceCalculationVersion.LEGACY:
            # Legacy documents quantized the VAT only for Factur-X output.
            tax_value = tax_value.quantize(MONEY_QUANTUM)
        tax_amount = Money(tax_value, self.get_currency_display())
        tax_basis_amount = Money(self.total_amount_no_vat, self.get_currency_display())

        tax_details = self.get_tax_details()
        tax = Tax(
            category_code=tax_details.category,
            calculated_amount=(tax_basis_amount * tax_details.rate / Decimal(100))
            if self.correction_of_id and tax_details.rate is not None
            else tax_amount,
            basis_amount=tax_basis_amount,
            rate_percent=tax_details.rate,
            exemption_reason=tax_details.exemption_reason,
            tax_point_date=self.tax_date if self.is_final else None,
        )

        if self.correction_of_id:
            # Allocate the original VAT cumulatively across partial corrections.
            # pycheval's constructor requires exact per-document rounding, while
            # EN 16931 tolerates the historical/allocation rounding difference.
            tax.calculated_amount = tax_amount

        line_items: list[EN16931LineItem] = []
        allowances: list[DocumentAllowance] = []
        amounts = self._amounts
        line_total_amount = Money(amounts.line_total, self.get_currency_display())
        allowance_total_amount = Money(
            amounts.allowance_total, self.get_currency_display()
        )

        for item in self.all_items:
            if item.total_price < 0:
                # Negative prices must be included as allowances
                allowances.append(
                    DocumentAllowance(
                        reason=item.description,
                        actual_amount=Money(
                            -item.total_price, self.get_currency_display()
                        ),
                        tax_rate=tax_details.rate,
                        tax_category=tax_details.category,
                    )
                )
            else:
                net_price = item.unit_price
                if self.calculation_version == InvoiceCalculationVersion.LEGACY:
                    net_price = item.total_price / item.quantity
                line_items.append(
                    EN16931LineItem(
                        id=item.package.name if item.package else f"ITEM-{item.id}",
                        name=item.description,
                        net_price=Money(net_price, self.get_currency_display()),
                        billed_quantity=(
                            Decimal(item.quantity),
                            QuantityCode.HOUR
                            if item.quantity_unit == QuantityUnit.HOURS
                            else QuantityCode.ONE,
                        ),
                        billed_total=Money(
                            item.total_price, self.get_currency_display()
                        ),
                        tax_rate=tax_details.rate,
                        tax_category=tax_details.category,
                        billing_period=(item.start_date, item.end_date)
                        if item.start_date and item.end_date
                        else None,
                        trade_account_id=self.customer.accounting_reference or None,
                    )
                )

        if not line_items:
            # Negative invoice, add dummy one
            line_items.append(
                EN16931LineItem(
                    id=f"INVOICE-{self.pk}",
                    name="Refund",
                    net_price=Money(Decimal(0), self.get_currency_display()),
                    billed_quantity=(Decimal(0), QuantityCode.ONE),
                    billed_total=Money(Decimal(0), self.get_currency_display()),
                    tax_rate=tax_details.rate,
                    tax_category=tax_details.category,
                    billing_period=None,
                )
            )

        if self.discount:
            allowances.append(
                DocumentAllowance(
                    reason=self.discount.description,
                    basis_amount=line_total_amount,
                    percent=Decimal(self.discount.percents),
                    actual_amount=Money(
                        -self.total_discount, self.get_currency_display()
                    ),
                    tax_rate=tax_details.rate,
                    tax_category=tax_details.category,
                )
            )

        payment_means: list[PaymentMeans] = []
        if self.prepaid:
            prepaid_amount = total_amount
            due_payable_amount = Money(Decimal(0), self.get_currency_display())
            payment_reference = None
            payment_terms = None
            payment_means = self.get_prepaid_payment_means()
        else:
            prepaid_amount = None
            due_payable_amount = total_amount
            payment_reference = self.number
            payment_means = [
                PaymentMeans(
                    type_code=PaymentMeansCode.BANK_PAYMENT,
                    payee_account=BankAccount(
                        name=self.bank_account.holder,
                        bank_id=self.bank_account.number,
                        iban=self.bank_account.raw_iban,
                    ),
                    payee_bic=self.bank_account.bic,
                )
            ]
            payment_terms = PaymentTerms(due_date=self.due_date)

        legal_id = self.customer.tax
        return EN16931Invoice(  # pylint: disable=E1123
            preceding_invoices=[
                (self.correction_of.number, self.correction_of.issue_date)
            ]
            if self.correction_of
            else [],
            notes=[IncludedNote(self.correction_note)] if self.correction_of_id else [],
            rounding_amount=Money(self.correction_rounding, self.get_currency_display())
            if self.correction_rounding
            else None,
            invoice_number=self.number,
            allowances=allowances,
            invoice_date=self.issue_date,
            currency_code=self.get_currency_display(),
            grand_total_amount=Money(
                self.total_amount - self.correction_rounding,
                self.get_currency_display(),
            ),
            tax_basis_total_amount=tax_basis_amount,
            tax_total_amounts=[tax_amount] if self.vat_rate else [],
            due_payable_amount=due_payable_amount,
            prepaid_amount=prepaid_amount,
            payment_reference=payment_reference,
            payment_means=payment_means,
            payment_terms=payment_terms,
            buyer_order_id=self.customer_reference or None,
            line_total_amount=line_total_amount,
            line_items=line_items,
            type_code=type_code,
            allowance_total_amount=allowance_total_amount,
            seller=TradeParty(
                name=COMPANY_NAME,
                address=PostalAddress(
                    country_code=COMPANY_COUNTRY_CODE,
                    post_code=COMPANY_ZIP,
                    city=COMPANY_CITY,
                    line_one=COMPANY_ADDRESS,
                ),
                vat_id=(
                    None
                    if tax_details.category == TaxCategoryCode.OUT_OF_SCOPE
                    else COMPANY_VAT_ID
                ),
                tax_number=(
                    COMPANY_ID
                    if tax_details.category == TaxCategoryCode.OUT_OF_SCOPE
                    else None
                ),
                email=COMPANY_SALES_EMAIL,
            ),
            buyer=TradeParty(
                name=self.customer.name,
                address=PostalAddress(
                    country_code=self.customer.country.code,
                    post_code=self.customer.postcode,
                    city=self.customer.city,
                    line_one=self.customer.address,
                    line_two=self.customer.address_2 or None,
                ),
                vat_id=(
                    None
                    if tax_details.category == TaxCategoryCode.OUT_OF_SCOPE
                    else self.customer.vat or None
                ),
                legal_id=(legal_id, None) if legal_id else None,
                email=self.customer.email or None,
                contact=self.get_buyer_trade_contact(),
            ),
            tax=[tax],
        )

    def get_en_16931_xml_string(self) -> str:
        return generate_xml(self.get_en_16931_xml(), indent=True)

    def generate_en_16931_xml(self) -> str | None:
        if not self.supports_en_16931:
            return None
        einvoice_xml = self.get_en_16931_xml_string()
        self.en_16931_xml_path.write_text(einvoice_xml, encoding="utf-8")
        return einvoice_xml

    def _generate_pdf(
        self,
        filename: str,
        *,
        is_receipt: bool = False,
        attachments: list[Attachment] | None = None,
    ) -> None:
        """Render invoice as PDF."""
        # Create directory to store invoices
        settings.INVOICES_PATH.mkdir(exist_ok=True)
        html = self.render_html(is_receipt=is_receipt)
        if count_pdf_pages(html=html) > 1:
            html = self.render_html(is_receipt=is_receipt, show_page_marker=True)
        render_pdf(
            html=html,
            output=settings.INVOICES_PATH / filename,
            attachments=attachments,
            factur_x=bool(attachments),
        )

    def generate_pdf(self, *, einvoice_xml: str | None = None) -> None:
        """Render invoice as PDF."""
        attachments: list[Attachment] = []
        if self.supports_en_16931:
            attachments = [
                Attachment(
                    string=(
                        self.get_en_16931_xml_string()
                        if einvoice_xml is None
                        else einvoice_xml
                    ),
                    base_url="factur-x.xml",
                    description="Factur-x invoice",
                )
            ]
        self._generate_pdf(
            self.filename,
            attachments=attachments,
        )

    def duplicate(  # ruff:ignore[too-many-parameters]
        self,
        *,
        kind: InvoiceKind,
        prepaid: bool = False,
        start_date: datetime.datetime | None = None,
        end_date: datetime.datetime | None = None,
        extra: dict[str, int] | None = None,
        customer_reference: str | None = None,
        customer_note: str | None = None,
        tax_date: datetime.date | None = None,
    ) -> Invoice:
        """Create a final invoice from draft/proforma upon payment."""
        if self.kind == InvoiceKind.QUOTE and "hosted_checkout" in self.extra:
            from weblate_web.hosted_checkout import validate_quote  # ruff:ignore[import-outside-top-level]

            validate_quote(self)
        if self.kind == InvoiceKind.QUOTE and self.hosted_renewal_blocked:
            raise HostedRenewalValidationError("Hosted renewal is unavailable")
        invoice = Invoice.objects.create(
            kind=kind,
            category=self.category,
            customer=self.customer,
            customer_reference=customer_reference or self.customer_reference,
            customer_note=customer_note or self.customer_note,
            discount=self.discount,
            vat_rate=self.vat_rate,
            currency=self.currency,
            calculation_version=self.calculation_version,
            tax_date=cast("datetime.date", tax_date),
            parent=self,
            prepaid=prepaid,
            extra=extra if extra is not None else self.extra,
        )
        for item in self.all_items:
            if kind == InvoiceKind.DRAFT and item.package:
                # Load description and price from the package
                invoice.invoiceitem_set.create(
                    quantity=item.quantity,
                    quantity_unit=item.quantity_unit,
                    package=item.package,
                    start_date=start_date or item.start_date,
                    end_date=end_date or item.end_date,
                )
            else:
                invoice.invoiceitem_set.create(
                    description=item.description,
                    quantity=item.quantity,
                    quantity_unit=item.quantity_unit,
                    unit_price=item.unit_price,
                    package=item.package,
                    start_date=start_date or item.start_date,
                    end_date=end_date or item.end_date,
                )
        return invoice

    @property
    def hosted_renewal_blocked(self) -> bool:
        if self.extra.get("hosted_renewal") is not True:
            return False
        from weblate_web.hosted_entitlements import legacy_renewal_blocked  # ruff: ignore[import-outside-top-level]

        service = hosted_id(self.extra.get("service"))
        billing = hosted_id(self.extra.get("billing"))
        return (
            service is None
            or billing is None
            or legacy_renewal_blocked(service, billing)
        )

    def get_hosted_renewal_period(self) -> str:
        from weblate_web.models import Service  # ruff: ignore[import-outside-top-level]

        service_id = hosted_id(self.extra.get("service"))
        billing_id = hosted_id(self.extra.get("billing"))
        period = self.extra.get("period")
        if (
            service_id is None
            or billing_id is None
            or not isinstance(period, str)
            or period not in {"m", "y"}
        ):
            raise HostedRenewalValidationError("Invalid Hosted renewal metadata")
        if (
            self.currency != Currency.EUR
            or self.category != ServiceCategory.SHARED
            or self.customer.origin != HOSTED_ORIGIN
            or {"subscription", "subscription_upgrade"} & self.extra.keys()
            or not Service.objects.filter(
                pk=service_id, hosted_billing=billing_id, customer_id=self.customer_id
            ).exists()
        ):
            raise HostedRenewalValidationError("Invalid Hosted renewal invoice")
        return period

    def validate_hosted_renewal_payment(self, payment: Payment) -> None:
        if self.extra.get("hosted_renewal") is not True:
            return
        self.get_hosted_renewal_period()
        if (
            payment.customer_id != self.customer_id
            or payment.currency != CURRENCY_MAP[Currency.EUR]
            or any(
                payment.extra.get(key) != self.extra[key]
                for key in ("hosted_renewal", "billing", "service", "period")
            )
            or {"subscription", "subscription_upgrade"} & payment.extra.keys()
        ):
            raise HostedRenewalValidationError(
                "Payment does not match Hosted renewal invoice"
            )

    @property
    def hosted_checkout_expired(self) -> bool:
        from weblate_web.payments.models import Payment  # ruff:ignore[import-outside-top-level]

        return (
            self.kind in {InvoiceKind.DRAFT, InvoiceKind.PROFORMA}
            and self.draft_payment_set.filter(
                state=Payment.CANCELLED, details__has_key="hosted_invoice_expired"
            ).exists()
        )

    @transaction.atomic
    def create_payment(
        self,
        *,
        recurring: str = "",
        backend: str = "",
        repeat: Payment | None = None,
        received_bank_transfer: bool = False,
    ) -> Payment:
        if self.kind == InvoiceKind.DRAFT:
            # Serialize new attempts with cleanup and bank reconciliation.
            Invoice.objects.select_for_update().only("pk").get(pk=self.pk)
        if not self.can_be_paid(InvoiceKind.DRAFT):
            raise ValueError("Payment already exists for this invoice!")
        if self.extra.get("hosted_renewal") is True:
            recurring = self.get_hosted_renewal_period()
            if not received_bank_transfer and self.hosted_renewal_blocked:
                raise HostedRenewalValidationError("Hosted renewal is unavailable")
        if "hosted_checkout" in self.extra or "hosted_billing" in self.extra:
            from weblate_web.hosted_checkout import validate_invoice  # ruff:ignore[import-outside-top-level]

            if not received_bank_transfer:
                validate_invoice(self)
            recurring = (
                ""
                if received_bank_transfer or repeat
                else self.extra.get("hosted_consent", "")
            )
        return self.draft_payment_set.create(
            amount=self.total_amount,
            requested_amount=self.total_amount,
            amount_fixed=True,
            description=self.get_description(),
            recurring=recurring,
            extra=self.extra,
            customer=self.customer,
            currency=CURRENCY_MAP[cast("Currency", self.currency)],
            backend=backend,
            repeat=repeat,
        )

    def can_be_paid(self, *state: InvoiceKind) -> bool:
        return (
            self.kind in {InvoiceKind.INVOICE, *state}
            and not self.prepaid
            and not self.correction_of_id
            and not self.is_credited
            and not self.is_paid
            and not self.hosted_checkout_expired
        )

    @property
    def is_final(self):
        return self.kind == InvoiceKind.INVOICE

    @property
    def is_proforma(self):
        return self.kind == InvoiceKind.PROFORMA

    def get_payment_url(self) -> str | None:
        if self.can_be_paid():
            return get_site_url("invoice-pay", pk=self.pk)
        return None

    def get_upcoming_payment_url(self) -> str | None:
        if (
            self.correction_of_id
            or self.is_credited
            or self.uncollectible
            or self.hosted_checkout_expired
        ):
            return None
        # ruff:ignore[import-outside-top-level]
        from weblate_web.payments.models import Payment

        payment: Payment | None = None
        if self.kind == InvoiceKind.PROFORMA:
            payments = list(self.draft_payment_set.all())
            if any(item.state == Payment.PROCESSED for item in payments):
                return None
            payment = max(
                (
                    item
                    for item in payments
                    if item.state in {Payment.NEW, Payment.PENDING, Payment.REJECTED}
                ),
                key=lambda item: item.created,
                default=None,
            )
        elif self.kind == InvoiceKind.INVOICE:
            payments = list(self.paid_payment_set.all())
            if any(item.state == Payment.PROCESSED for item in payments):
                return None
            payment = max(
                (
                    item
                    for item in payments
                    if item.state in {Payment.NEW, Payment.PENDING, Payment.REJECTED}
                ),
                key=lambda item: item.created,
                default=None,
            )

        if payment is not None:
            return payment.get_payment_url()

        return self.get_payment_url()

    def get_payment_qrcode(self) -> str:
        if not self.can_be_paid(InvoiceKind.PROFORMA):
            return ""
        if self.currency == Currency.EUR:
            data = f"""BCD
001
1
SCT
{self.bank_account.bic}
{self.bank_account.holder}
{self.bank_account.raw_iban}
EUR{self.total_amount}

{self.number}


"""
        elif self.currency == Currency.CZK:
            data = f"SPD*1.0*ACC:{self.bank_account.raw_iban}*AM:{self.total_amount}*CC:CZK*RF:{self.number}*RN:{self.bank_account.holder}"
        else:
            return ""

        return mark_safe(  # ruff:ignore[suspicious-mark-safe-usage]
            qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage).to_string(
                encoding="unicode"
            )
        )

    @property
    def is_payable(self) -> bool:
        return self.kind == InvoiceKind.INVOICE

    @property
    def is_paid(self) -> bool:
        return self.paid_payment_set.exists()

    def get_payment(self) -> Payment:
        return self.paid_payment_set.all()[0]

    @property
    def has_pdf(self):
        return self.kind != InvoiceKind.DRAFT

    def get_download_url(self) -> str | None:
        if not self.has_pdf:
            return None
        return reverse("invoice-pdf", kwargs={"pk": self.pk})


class InvoiceItem(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.deletion.CASCADE)
    package = models.ForeignKey(
        "weblate_web.Package",
        on_delete=models.deletion.SET_NULL,
        null=True,
        blank=True,
        help_text="Selecting package will automatically fill in description and price",
    )
    description = models.CharField(max_length=200, blank=True)
    quantity = models.IntegerField(
        default=1, validators=[MinValueValidator(1), MaxValueValidator(50)]
    )
    quantity_unit = models.IntegerField(
        choices=QuantityUnit, default=QuantityUnit.BLANK
    )
    unit_price = models.DecimalField(decimal_places=3, max_digits=8, blank=True)
    start_date = models.DateField(blank=True, null=True)
    end_date = models.DateField(blank=True, null=True)

    def __str__(self) -> str:
        return f"{self.description} ({self.display_quantity}) {self.display_price}"

    def save(  # type: ignore[override]
        self,
        *,
        force_insert: bool = False,
        force_update: bool = False,
        using=None,
        update_fields=None,
    ) -> None:
        # ruff:ignore[import-outside-top-level]
        from weblate_web.models import get_period_delta

        extra_fields: list[str] = []

        if self.package:
            if not self.unit_price:
                if self.invoice.currency == Currency.EUR:
                    self.unit_price = self.package.price
                else:
                    self.unit_price = ExchangeRates.convert_from_eur(
                        self.package.price,
                        self.invoice.get_currency_display(),
                        self.invoice.tax_date,
                    )
                extra_fields.append("unit_price")
            if not self.description:
                self.description = self.package.verbose
                extra_fields.append("description")

                if (start_date := self.invoice.extra.get("start_date")) and (
                    repeat := self.package.get_repeat()
                ):
                    # Include subscription period
                    if isinstance(start_date, str):
                        start_date = datetime.datetime.fromisoformat(start_date)
                    end_date = (
                        start_date
                        + get_period_delta(repeat)
                        - datetime.timedelta(days=1)
                    )
                    self.start_date = localdate(start_date)
                    self.end_date = localdate(end_date)
                    extra_fields.extend(("start_date", "end_date"))

        if extra_fields and update_fields is not None:
            update_fields = tuple(set(update_fields).union(extra_fields))

        super().save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )

    @property
    def has_date_range(self) -> bool:
        return self.start_date is not None and self.end_date is not None

    def get_date_range_display(self) -> str:
        if self.start_date is not None and self.end_date is not None:
            return f"{date_format(self.start_date)} - {date_format(self.end_date)}"
        return ""

    def clean(self) -> None:
        if not self.description and not self.package:
            raise ValidationError(
                {"description": "Description needs to be provided if not using package"}
            )
        if not self.unit_price and not self.package:
            raise ValidationError(
                {"unit_price": "Price needs to be provided if not using package"}
            )

    @property
    def total_price(self) -> Decimal:
        amount = self.unit_price * self.quantity
        if self.invoice.calculation_version == InvoiceCalculationVersion.LEGACY:
            return round_decimal(amount)
        return round_money(amount)

    @cached_property
    def total_vat(self) -> Decimal:
        if not self.invoice.vat_rate:
            if self.invoice.calculation_version == InvoiceCalculationVersion.LEGACY:
                return Decimal(0)
            return Decimal("0.00")
        if self.invoice.calculation_version == InvoiceCalculationVersion.LEGACY:
            return round_decimal(
                self.total_price * Decimal(self.invoice.vat_rate) / Decimal(100)
            )
        return round_money(
            self.total_price * Decimal(self.invoice.vat_rate) / Decimal(100)
        )

    @cached_property
    def total_vat_price(self) -> Decimal:
        return self.total_price + self.total_vat

    @property
    def display_price(self) -> str:
        if self.unit_price is None:
            return self.invoice.render_amount(0)
        return self.invoice.render_amount(round_decimal(self.unit_price))

    @property
    def display_total_price(self) -> str:
        return self.invoice.render_amount(self.total_price)

    def get_quantity_unit_display(self) -> str:  # type: ignore[no-redef]
        # Correctly handle singulars
        if self.quantity_unit == QuantityUnit.HOURS and self.quantity == 1:
            return "hour"
        # This is what original get_quantity_unit_display() would have done
        return self._get_FIELD_display(  # type: ignore[attr-defined]
            field=self._meta.get_field("quantity_unit")
        )

    @property
    def display_quantity(self) -> str:
        if self.quantity_unit:
            return f"{self.quantity} {self.get_quantity_unit_display()}"
        return f"{self.quantity}"
