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

from decimal import Decimal
from typing import cast
from uuid import uuid4

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy

from weblate_web.invoices.corrections import is_settled
from weblate_web.invoices.forms import CustomerReferenceForm
from weblate_web.invoices.models import Invoice, InvoiceKind, QuoteStatus
from weblate_web.models import Package, Service, Subscription
from weblate_web.payments.mailboxes import mailbox_address
from weblate_web.payments.models import Customer, CustomerFollowUp, Payment
from weblate_web.payments.utils import InvoiceEmailFormat, validate_email

FINAL_INVOICE_CONFIRMATION_ERROR = gettext_lazy(
    "Please confirm that you want to issue a final invoice."
)
INVALID_UPGRADE_PACKAGE_ERROR = gettext_lazy(
    "This subscription can not be upgraded to the selected package."
)


class InvoiceConfirmationForm(forms.Form):
    confirm_invoice = forms.BooleanField(required=False)

    def clean(self):
        super().clean()
        if not self.cleaned_data.get("confirm_invoice"):
            raise ValidationError(FINAL_INVOICE_CONFIRMATION_ERROR)
        return self.cleaned_data


class InvoiceDeliveryForm(forms.Form):
    recipient = forms.EmailField(
        label=gettext_lazy("Invoice submission email"),
        help_text=gettext_lazy("This form sends invoices by email only."),
        validators=[validate_email],
    )
    attachment = forms.TypedChoiceField(
        label=gettext_lazy("Invoice format"),
        choices=InvoiceEmailFormat.choices,
        coerce=InvoiceEmailFormat,
        help_text=gettext_lazy(
            "Choose XML only if the recipient accepts standalone EN 16931 CII by email."
        ),
    )

    def clean_recipient(self) -> str:
        address = mailbox_address(self.cleaned_data["recipient"])
        if address is None:
            raise ValidationError(
                gettext_lazy("Enter a valid e-mail address."), code="invalid"
            )
        return address

    def __init__(self, *args, invoice: Invoice, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        preferred = InvoiceEmailFormat(invoice.customer.invoice_email_format)
        if invoice.has_en_16931_xml:
            self.initial["attachment"] = preferred
            return

        attachment = cast("forms.TypedChoiceField", self.fields["attachment"])
        attachment.choices = [(InvoiceEmailFormat.PDF, InvoiceEmailFormat.PDF.label)]
        attachment.help_text = gettext_lazy("XML is unavailable for this invoice.")
        if preferred == InvoiceEmailFormat.XML:
            attachment.choices = [
                ("", gettext_lazy("Select a format")),
                *attachment.choices,
            ]
            self.initial["attachment"] = ""
        else:
            self.initial["attachment"] = InvoiceEmailFormat.PDF


class CRMSearchForm(forms.Form):
    q = forms.CharField(
        label=gettext_lazy("Search"),
        required=False,
        widget=forms.TextInput(attrs={"type": "search"}),
    )


class CustomerMergeForm(forms.Form):
    merge = forms.ModelChoiceField(
        label=gettext_lazy("Merge with following customer object"),
        queryset=Customer.objects.none(),
        widget=forms.NumberInput(),
        error_messages={
            "invalid_choice": gettext_lazy("Select a valid customer to merge into.")
        },
    )

    def __init__(self, *args, customer: Customer, hidden: bool = False, **kwargs):
        self.customer = customer
        super().__init__(*args, **kwargs)
        merge_field = cast("forms.ModelChoiceField", self.fields["merge"])
        merge_field.queryset = Customer.objects.all()
        if hidden:
            merge_field.widget = forms.HiddenInput()

    def clean_merge(self) -> Customer:
        merge = self.cleaned_data["merge"]
        if merge == self.customer:
            raise ValidationError(
                gettext_lazy("A customer can not be merged into itself.")
            )
        return merge


class ServiceSubscriptionActionForm(CustomerReferenceForm):
    ACTION_RENEWAL = "renewal"
    ACTION_UPGRADE = "upgrade"
    ACTION_DISABLE = "disable"

    DOCUMENT_ACTIONS = (
        ACTION_RENEWAL,
        ACTION_UPGRADE,
    )

    action = forms.ChoiceField(
        choices=(
            (ACTION_RENEWAL, gettext_lazy("Renewal")),
            (ACTION_UPGRADE, gettext_lazy("Upgrade")),
        ),
        required=False,
        widget=forms.HiddenInput,
    )
    kind = forms.TypedChoiceField(
        choices=(
            (InvoiceKind.QUOTE, gettext_lazy("Quote")),
            (InvoiceKind.INVOICE, gettext_lazy("Invoice")),
        ),
        coerce=InvoiceKind.from_str,
        initial=InvoiceKind.QUOTE,
        required=False,
        widget=forms.RadioSelect,
    )
    subscription = forms.ModelChoiceField(queryset=Subscription.objects.none())
    package = forms.ModelChoiceField(
        queryset=Package.objects.all(),
        required=False,
        to_field_name="name",
        error_messages={"invalid_choice": INVALID_UPGRADE_PACKAGE_ERROR},
    )
    confirm_invoice = forms.BooleanField(required=False)

    def __init__(self, *args, service: Service, **kwargs):
        self.service = service
        super().__init__(*args, **kwargs)
        subscription_field = cast("forms.ModelChoiceField", self.fields["subscription"])
        subscription_field.queryset = service.subscription_set.all()

    def clean(self):
        super().clean()
        if self.ACTION_DISABLE in self.data:
            if self.cleaned_data.get("action"):
                raise ValidationError(gettext_lazy("Missing action."))
            self.cleaned_data["action"] = self.ACTION_DISABLE
            return self.cleaned_data

        action = self.cleaned_data.get("action")
        if action not in self.DOCUMENT_ACTIONS:
            raise ValidationError(gettext_lazy("Missing action."))
        self.cleaned_data["action"] = action
        kind = self.cleaned_data.get("kind") or InvoiceKind.QUOTE
        if kind == InvoiceKind.INVOICE and not self.cleaned_data.get("confirm_invoice"):
            raise ValidationError(FINAL_INVOICE_CONFIRMATION_ERROR)
        self.cleaned_data["kind"] = kind
        return self.cleaned_data


class RefundConfirmationForm(forms.Form):
    description = forms.CharField(
        label=gettext_lazy("Refund description"),
        required=False,
        max_length=200,
        help_text=gettext_lazy("Optional note describing how the refund was done."),
        widget=forms.TextInput(),
    )


class QuoteStatusForm(forms.Form):
    quote_status = forms.TypedChoiceField(
        label=gettext_lazy("Quote status"),
        help_text=gettext_lazy("Why this quote should no longer be followed up."),
        choices=(
            (QuoteStatus.LOST, QuoteStatus.LOST.label),
            (QuoteStatus.SUPERSEDED, QuoteStatus.SUPERSEDED.label),
            (QuoteStatus.ACCEPTED_ELSEWHERE, QuoteStatus.ACCEPTED_ELSEWHERE.label),
            (QuoteStatus.ARCHIVED, QuoteStatus.ARCHIVED.label),
        ),
        coerce=QuoteStatus.from_str,
    )
    quote_status_note = forms.CharField(
        label=gettext_lazy("Quote status note"),
        help_text=gettext_lazy(
            "Optional internal note, such as a rejection reason or accepted "
            "alternative invoice."
        ),
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )


class ManualInteractionForm(forms.Form):
    note = forms.CharField(
        label=gettext_lazy("Note"),
        widget=forms.Textarea(attrs={"rows": 4}),
    )


class CustomerFollowUpForm(forms.Form):
    follow_up_at = forms.DateTimeField(
        label=gettext_lazy("Follow-up date"),
        input_formats=("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"),
        widget=forms.DateTimeInput(
            attrs={"type": "datetime-local"},
            format="%Y-%m-%dT%H:%M",
        ),
    )
    follow_up_note = forms.CharField(
        label=gettext_lazy("Follow-up note"),
        max_length=200,
        required=False,
        widget=forms.TextInput(),
    )

    def __init__(self, *args, customer: Customer, **kwargs):
        self.customer = customer
        super().__init__(*args, **kwargs)

    def save(self, *, commit: bool = True) -> CustomerFollowUp:
        followup = CustomerFollowUp(
            customer=self.customer,
            follow_up_at=self.cleaned_data["follow_up_at"],
            note=self.cleaned_data["follow_up_note"],
            type=CustomerFollowUp.Type.MANUAL,
        )
        if commit:
            followup.save()
        return followup


class CustomerOwnerForm(forms.Form):
    email = forms.EmailField(label=gettext_lazy("E-mail"))
    full_name = forms.CharField(label=gettext_lazy("Full name"), max_length=150)


class ServiceMaintenanceWindowForm(forms.ModelForm):
    class Meta:
        model = Service
        fields = ("maintenance_window",)


class BaseInvoiceCorrectionForm(forms.Form):
    token = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    issue_date = forms.DateField(
        label=gettext_lazy("Issue date"),
        initial=timezone.localdate,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    tax_date = forms.DateField(
        label=gettext_lazy("Correction date"),
        initial=timezone.localdate,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    confirm_invoice = forms.BooleanField(
        widget=forms.HiddenInput,
        error_messages={
            "required": gettext_lazy(
                "Please confirm that you want to issue a credit note."
            )
        },
    )

    def __init__(self, *args, invoice: Invoice, **kwargs):
        super().__init__(*args, **kwargs)
        self.invoice = invoice


class InvoiceCorrectionForm(BaseInvoiceCorrectionForm):
    note = forms.CharField(
        label=gettext_lazy("Explanation for the customer"),
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    amount = forms.DecimalField(
        label=gettext_lazy("Amount including VAT"),
        min_value=Decimal("0.01"),
        max_digits=14,
        decimal_places=2,
    )

    def __init__(self, *args, invoice: Invoice, **kwargs):
        super().__init__(*args, invoice=invoice, **kwargs)
        self.fields["amount"].initial = invoice.remaining_amount

    def clean(self):
        super().clean()
        data = self.cleaned_data
        if not is_settled(self.invoice):
            raise ValidationError(gettext_lazy("Only paid invoices can be refunded."))
        data["reason"] = "price"
        return data


class DuplicateInvoiceForm(BaseInvoiceCorrectionForm):
    cancel_payments = forms.BooleanField(
        label=gettext_lazy("Mark related unresolved payments as cancelled."),
        help_text=gettext_lazy(
            "This only cancels payments in Weblate. Cancel any active payment with "
            "the payment provider separately. Money received later will require "
            "manual reconciliation."
        ),
        required=False,
    )
    duplicate = forms.ModelChoiceField(
        label=gettext_lazy("Correct paid invoice"),
        queryset=Invoice.objects.none(),
    )
    note = forms.CharField(
        label=gettext_lazy("Explanation for the customer"),
        widget=forms.Textarea(attrs={"rows": 3}),
        required=False,
    )

    def __init__(self, *args, invoice: Invoice, **kwargs):
        super().__init__(*args, invoice=invoice, **kwargs)
        if not Payment.objects.filter(
            Q(draft_invoice=invoice) | Q(paid_invoice=invoice),
            state__in=[Payment.NEW, Payment.PENDING, Payment.REJECTED],
        ).exists():
            del self.fields["cancel_payments"]
        field = cast("forms.ModelChoiceField", self.fields["duplicate"])
        candidates = (
            Invoice.objects.filter(
                Q(prepaid=True)
                | Q(paid_payment_set__state__in=[Payment.ACCEPTED, Payment.PROCESSED]),
                customer=invoice.customer,
                kind=InvoiceKind.INVOICE,
                correction_of=None,
                fully_credited=False,
            )
            .exclude(pk=invoice.pk)
            .distinct()
        )

        field.queryset = candidates.filter(
            pk__in=[
                candidate.pk for candidate in candidates if candidate.total_amount > 0
            ]
        )

    def clean(self):
        super().clean()
        data = self.cleaned_data
        data["reason"] = "duplicate"
        data["amount"] = self.invoice.remaining_amount
        return data


class UncollectibleInvoiceForm(forms.Form):
    note = forms.CharField(
        label=gettext_lazy("Internal explanation"),
        widget=forms.Textarea(attrs={"rows": 3}),
    )
