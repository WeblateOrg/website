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
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
#

from __future__ import annotations

from base64 import b64encode
from secrets import token_bytes
from typing import TYPE_CHECKING

from django.conf import settings
from django.urls import reverse
from django.utils.translation import get_language
from weblate_language_data.docs import DOCUMENTATION_LANGUAGES

from weblate_web.utils import has_payment_secret

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.http import HttpRequest, HttpResponseBase


SENTRY_KEY = "5eb5194266692a262a4f8a6aad7a25b6"
SENTRY_URL = f"https://o4507304895905792.ingest.de.sentry.io/api/4507486269866064/security/?sentry_key={SENTRY_KEY}"


CSP_TEMPLATE = (
    "default-src 'self'; "
    "style-src {style}; "
    "img-src {image}; "
    "script-src {script}; "
    "connect-src {connect}; "
    "object-src 'none'; "
    "font-src {font}; "
    "frame-src 'none'; "
    "frame-ancestors 'none'; "
    "form-action {form};"
    "report-uri {report}"
)


def add_agent_discovery_link_header(request, response) -> None:
    """Add RFC 8288 links for agent discovery on homepage responses."""
    language = getattr(request, "LANGUAGE_CODE", get_language())
    if request.path_info not in {"/", f"/{language}/"}:
        return

    links = ", ".join(
        (
            f'<{reverse("support")}>; rel="help"',
            f'<{reverse("privacy")}>; rel="privacy-policy"',
            f'<{reverse("terms")}>; rel="terms-of-service"',
            '</site.webmanifest>; rel="manifest"',
        )
    )
    if "Link" in response:
        response["Link"] = f"{response['Link']}, {links}"
    else:
        response["Link"] = links


class SecurityMiddleware:
    """
    Middleware that sets various security related headers.

    - Content-Security-Policy
    - X-XSS-Protection
    """

    def __init__(self, get_response=None) -> None:
        self.get_response = get_response

    def __call__(self, request):
        request.csp_nonce = b64encode(token_bytes(16)).decode("ascii")
        response = self.get_response(request)
        add_agent_discovery_link_header(request, response)

        # No CSP for debug mode (to allow djdt or error pages)
        if settings.DEBUG:
            return response

        style = ["'self'"]
        script = ["'self'", f"'nonce-{request.csp_nonce}'"]
        connect = ["'self'"]
        image = ["'self'", "data:"]
        font = ["'self'"]
        form = ["'self'", "weblate.org", "hosted.weblate.org"]

        # Sentry/Raven
        script.append("browser.sentry-cdn.com")
        connect.append("de.sentry.io")
        script.append("de.sentry.io")

        # Hosted Weblate widget
        image.append("hosted.weblate.org")

        # Old blog entries
        image.append("blog.cihar.com")

        # The Pay
        image.append("gate.thepay.cz")
        form.append("gate.thepay.cz")
        form.append("thepay.cz")

        # GitHub avatars
        image.append("*.githubusercontent.com")

        response["Content-Security-Policy"] = CSP_TEMPLATE.format(
            style=" ".join(style),
            image=" ".join(image),
            script=" ".join(script),
            font=" ".join(font),
            connect=" ".join(connect),
            form=" ".join(form),
            report=SENTRY_URL,
        )
        response["Expect-CT"] = f'max-age=86400, enforce, report-uri="{SENTRY_URL}"'
        response["X-XSS-Protection"] = "1; mode=block"
        # Opt-out from Google FLoC
        response["Permissions-Policy"] = "interest-cohort=()"
        return response


class CSRFSecurityMiddleware:
    """Middleware that disables CSRF for automated payment processing."""

    def __init__(self, get_response=None) -> None:
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(
        self,
        request: HttpRequest,
        _view_func: Callable[..., HttpResponseBase] | None,
        _view_args: tuple[object, ...],
        _view_kwargs: dict[str, object],
    ) -> None:
        """Skip CSRF validation for automatic payment requests."""
        if (
            request.method == "POST"
            and request.resolver_match is not None
            and request.resolver_match.view_name == "payment"
            and has_payment_secret(request)
        ):
            request._dont_enforce_csrf_checks = True  # type: ignore[attr-defined]  # pylint: disable=protected-access


class LocalizedDocumentationMiddleware:
    """Middleware that adjust documentation links to localized ones."""

    def __init__(self, get_response=None) -> None:
        self.get_response = get_response

    def adjust_doc_links(self, response) -> None:
        lang = get_language()
        if lang in DOCUMENTATION_LANGUAGES:
            response.content = response.content.replace(
                b"https://docs.weblate.org/en/",
                f"https://docs.weblate.org/{DOCUMENTATION_LANGUAGES[lang]}/".encode(),
            )

    def __call__(self, request):
        response = self.get_response(request)
        if response["Content-Type"] == "text/html; charset=utf-8":
            self.adjust_doc_links(response)
        return response
