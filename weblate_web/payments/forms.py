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
from typing import cast

from django import forms
from django.utils.translation import gettext, gettext_lazy
from vies.types import VIES_OPTIONS

from .mailboxes import MAX_ADDRESS_LENGTH, mailbox_address
from .models import EU_VAT_RATES, VAT_COUNTRY_CODE_ALIASES, Customer

BILLING_PREFERENCE_FIELDS = (
    "contact_point",
    "accounting_reference",
    "invoice_email_format",
)


class CustomerOwnerInvitationForm(forms.Form):
    email = forms.EmailField(
        label=gettext_lazy("E-mail"), max_length=MAX_ADDRESS_LENGTH
    )

    def clean_email(self) -> str:
        email = self.cleaned_data["email"]
        if mailbox_address(email) is None:
            raise forms.ValidationError(
                gettext("Enter an e-mail address supported for invitations."),
                code="invalid_invitation_address",
            )
        return email


class CustomerForm(forms.ModelForm):
    class Meta:
        model = Customer
        fields = (
            "name",
            "vat",
            "tax",
            "address",
            "address_2",
            "postcode",
            "city",
            "country",
            "email",
            *BILLING_PREFERENCE_FIELDS,
        )
        widgets = {"country": forms.Select(attrs={"class": "custom-select"})}

    @property
    def is_conference_guest(self) -> bool:
        return self.instance.is_conference_guest

    @property
    def billing_details_fields(self) -> list[forms.BoundField]:
        return [
            field
            for field in self.visible_fields()
            if field.name not in BILLING_PREFERENCE_FIELDS
        ]

    @property
    def billing_preference_fields(self) -> list[forms.BoundField]:
        return [self[name] for name in BILLING_PREFERENCE_FIELDS]

    def clean_invoice_email_format(self) -> str:
        return (
            self.cleaned_data["invoice_email_format"]
            or self.instance.invoice_email_format
        )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fields["invoice_email_format"].required = False
        country_field = cast("forms.ChoiceField", self.fields["country"])
        country_field.choices = [
            ("", gettext_lazy("Select a country")),
            *Customer._meta.get_field("country").get_choices(include_blank=False),
        ]
        self.fields["vat"].widget.attrs["data-eu-countries"] = ",".join(EU_VAT_RATES)
        self.fields["vat"].widget.attrs["data-eu-vat-patterns"] = json.dumps(
            {
                prefix: options[1].pattern
                for prefix, options in VIES_OPTIONS.items()
                if VAT_COUNTRY_CODE_ALIASES.get(prefix, prefix) in EU_VAT_RATES
            }
        )
        if self.is_conference_guest:
            self.fields["address"].required = False
            self.fields["postcode"].required = False
            self.fields["city"].required = False
            self.fields["email"].help_text = gettext(
                "You will receive your billing documents here."
            )
            self.fields["email"].label = gettext("E-mail address")
            self.fields["invoice_email_format"].help_text = gettext(
                "Choose which invoice files to receive. For another format, contact customer care."
            )
