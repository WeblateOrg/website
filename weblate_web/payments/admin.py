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

from typing import TYPE_CHECKING
from uuid import UUID

from django.contrib import admin
from django.utils.translation import gettext_lazy

from .forms import BILLING_PREFERENCE_FIELDS
from .models import Customer, CustomerFollowUp, Payment

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from django.http import HttpRequest


@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "contact_point",
        "email",
        "country",
        "vat",
        "origin",
    )
    list_filter = ("country", "origin")
    search_fields = (
        "name",
        "contact_point",
        "accounting_reference",
        "email",
        "owners__email",
        "end_client",
    )
    ordering = ("name",)
    autocomplete_fields = ("owners",)
    readonly_fields = (
        "created",
        "vat_validated",
        "vat_validation_state",
        "vat_validation_error",
    )

    def get_fieldsets(self, request: HttpRequest, obj: Customer | None = None):
        fields = self.get_fields(request, obj)
        return [
            (
                None,
                {
                    "fields": [
                        field
                        for field in fields
                        if field not in BILLING_PREFERENCE_FIELDS
                    ]
                },
            ),
            (
                gettext_lazy("Billing preferences"),
                {"fields": BILLING_PREFERENCE_FIELDS},
            ),
        ]


@admin.register(CustomerFollowUp)
class CustomerFollowUpAdmin(admin.ModelAdmin):
    list_display = ("customer", "type", "follow_up_at", "note", "service")
    list_filter = ("type", "follow_up_at")
    search_fields = (
        "customer__name",
        "customer__email",
        "customer__end_client",
        "note",
    )
    autocomplete_fields = ("customer", "service")
    readonly_fields = ("details",)
    ordering = ("follow_up_at", "customer__name", "pk")


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = (
        "description",
        "amount",
        "requested_amount",
        "customer",
        "state",
        "backend",
        "repeat",
        "start",
        "end",
        "created",
        "uuid",
    )
    list_filter = ("state", "backend")
    search_fields = (
        "description",
        "customer__name",
        "customer__email",
        "invoice",
        "draft_invoice__number",
        "paid_invoice__number",
    )
    readonly_fields = ("created",)
    date_hierarchy = "created"
    ordering = ("-created",)
    autocomplete_fields = ("customer", "draft_invoice", "paid_invoice", "repeat")

    def get_search_results(
        self, request: HttpRequest, queryset: QuerySet[Payment], search_term: str
    ) -> tuple[QuerySet[Payment], bool]:
        try:
            payment_uuid = UUID(search_term.strip())
        except ValueError:
            return super().get_search_results(request, queryset, search_term)
        return queryset.filter(uuid=payment_uuid), False
