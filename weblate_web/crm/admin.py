from __future__ import annotations

from django.contrib import admin
from django.utils.translation import gettext_lazy as _

from .models import Interaction


@admin.register(Interaction)
class InteractionAdmin(admin.ModelAdmin):
    list_display = ("display_summary", "customer", "timestamp", "origin", "user")
    search_fields = ("custumer__name",)
    date_hierarchy = "timestamp"
    autocomplete_fields = ("customer", "user")

    @admin.display(description=_("Summary"), ordering="summary")
    def display_summary(self, obj: Interaction) -> str:
        return obj.display_summary
