# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Links for the private Hosted cutover reports."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from uuid import UUID

from django import template
from django.utils.html import format_html, format_html_join

if TYPE_CHECKING:
    from collections.abc import Iterable

register = template.Library()


@register.filter
def billing_link(value: object) -> str:
    if value is None:
        return ""
    if not re.fullmatch(r"[1-9][0-9]*", str(value)):
        return str(value)
    return format_html(
        '<a href="https://hosted.weblate.org/billing/{}/" target="_blank" rel="noreferrer">{}</a>',
        value,
        value,
    )


@register.filter
def billing_links(values: Iterable[int]) -> str:
    return format_html_join(", ", "{}", ((billing_link(value),) for value in values))


@register.filter
def payment_link(value: object) -> str:
    try:
        payment = UUID(str(value))
    except ValueError:
        return str(value)
    return format_html(
        '<a href="https://weblate.org/admin/payments/payment/{}/change/" target="_blank" rel="noreferrer">{}</a>',
        payment,
        payment,
    )
