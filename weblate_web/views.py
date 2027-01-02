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

import random
import re
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, cast
from urllib.parse import urlencode

import django.views.defaults
import sentry_sdk
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import (
    BadRequest,
    PermissionDenied,
    SuspiciousOperation,
    ValidationError,
)
from django.core.mail import mail_admins
from django.core.signing import BadSignature, SignatureExpired, loads
from django.db import DataError, IntegrityError, connection, transaction
from django.db.models import Exists, F, OuterRef, Prefetch, Q, Subquery
from django.http import (
    FileResponse,
    Http404,
    HttpResponseForbidden,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import patch_vary_headers
from django.utils.decorators import method_decorator
from django.utils.formats import date_format
from django.utils.http import parse_http_date_safe
from django.utils.translation import get_language, gettext, override
from django.views.decorators.cache import cache_control
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST
from django.views.generic import DetailView, TemplateView
from django.views.generic.dates import ArchiveIndexView
from django.views.generic.detail import SingleObjectMixin
from django.views.generic.edit import FormView, UpdateView

from weblate_web import hosted_checkout, hosted_recurring
from weblate_web.activity import record_activity
from weblate_web.categories import ServiceCategory
from weblate_web.conference_donations import (
    CONFERENCE_DONATIONS,
    CONFERENCE_DONATIONS_BY_ORIGIN,
    ConferenceDonation,
)
from weblate_web.crm.models import Interaction
from weblate_web.forms import (
    AgreementForm,
    DiscoveryRegistrationForm,
    DiscoveryStartForm,
    DonateForm,
    EditDiscoveryForm,
    EditImageForm,
    EditLinkForm,
    EditNameForm,
    InvoiceRequestForm,
    MethodForm,
    SupportReportForm,
    get_discovery_callback_url,
)
from weblate_web.hosted_association import (
    HostedAssociationConflict,
    registration_evidence,
)
from weblate_web.hosted_release import checkout_release, parse_release
from weblate_web.hosted_services import (
    synchronize_hosted_service,
    validate_hosted_snapshot,
    validate_lookup_billings,
)
from weblate_web.hosted_users import sync_hosted_payload
from weblate_web.invoice_requests import submit_invoice_request
from weblate_web.invoices.models import Invoice, InvoiceKind
from weblate_web.invoices.views import invoice_xml_response
from weblate_web.legal.models import Agreement, AgreementKind
from weblate_web.models import (
    REWARD_LEVELS,
    TOPIC_DICT,
    DiscoveryActivation,
    DiscoveryVerification,
    Package,
    Post,
    Project,
    Service,
    ServiceActivity,
    Subscription,
    UnprocessablePaymentError,
    get_donation_package_verbose,
    get_donation_reward_package_names,
    normalize_site_url_for_lock,
    process_development_payment,
    process_donation,
    process_subscription,
)
from weblate_web.models import process_payment as settle_payment
from weblate_web.packages import (
    DEDICATED_LIMIT,
    DEDICATED_PREFIX,
    PACKAGE_NAMES,
    PACKAGES,
)
from weblate_web.payments.backends import (
    HostedPaymentUnavailable,
    PaymentError,
    PaymentMethodUnavailable,
    get_backend,
    list_backends,
)
from weblate_web.payments.forms import CustomerForm, CustomerOwnerInvitationForm
from weblate_web.payments.invitations import (
    accept_invitation,
    check_invitation_rate_limit,
    create_invitation,
    invitation_matches_user,
    resolve_invitation,
    revoke_invitation,
)
from weblate_web.payments.models import Customer, CustomerOwnerInvitation, Payment
from weblate_web.payments.notifications import (
    enqueue_thepay_notification,
    is_thepay_payment,
)
from weblate_web.payments.validators import cache_vies_data
from weblate_web.remote import get_activity
from weblate_web.schema import get_blog_post_schema
from weblate_web.templatetags.prices import price_format
from weblate_web.utils import (
    AUTO_ORIGIN,
    HOSTED_ORIGIN,
    PAYMENTS_ORIGIN,
    has_payment_secret,
    show_form_errors,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django import forms
    from django.contrib.auth.models import AnonymousUser, User
    from django.core.paginator import Page
    from django.http import HttpRequest, HttpResponse, HttpResponseBase

    from weblate_web.payments.backends import Backend
    from weblate_web.utils import AuthenticatedHttpRequest

ON_EACH_SIDE = 3
ON_ENDS = 2
DOT = "."
USER_AGENT_RE = re.compile(r"Weblate/([0-9.]{3,32}(?:dev[0-9]{1,32})?)")


def get_page_range(page_obj: Page) -> list[int | str]:
    paginator = page_obj.paginator
    page_num = page_obj.number - 1
    num_pages = paginator.num_pages

    page_range: Iterable[int | str]

    # If there are 10 or fewer pages, display links to every page.
    # Otherwise, do some fancy
    if num_pages <= 10:
        page_range = range(num_pages)
    else:
        # Insert "smart" pagination links, so that there are always ON_ENDS
        # links at either end of the list of pages, and there are always
        # ON_EACH_SIDE links at either end of the "current page" link.
        page_range = []
        if page_num > (ON_EACH_SIDE + ON_ENDS):
            page_range += [
                *range(ON_ENDS),
                DOT,
                *range(page_num - ON_EACH_SIDE, page_num + 1),
            ]
        else:
            page_range.extend(range(page_num + 1))
        if page_num < (num_pages - ON_EACH_SIDE - ON_ENDS - 1):
            page_range += [
                *range(page_num + 1, page_num + ON_EACH_SIDE + 1),
                DOT,
                *range(num_pages - ON_ENDS, num_pages),
            ]
        else:
            page_range.extend(range(page_num + 1, num_pages))
    return [page + 1 if isinstance(page, int) else page for page in page_range]


def get_customer(
    request: AuthenticatedHttpRequest,
    obj: Service | None = None,
    *,
    origin: str | None = None,
) -> Customer:
    # Get from service objects
    if obj and obj.pk and obj.customer:
        return obj.customer

    # Use existing customer for user
    customers = Customer.objects.for_owner(request.user).exclude(
        service__hosted_billing__gt=0
    )
    if origin is not None:
        customers = customers.filter(origin=origin)
    if len(customers) == 1:
        return customers[0]

    # When the user owns several customers, prefer the one they originally created.
    customer = customers.filter(origin=PAYMENTS_ORIGIN, user_id=request.user.id).first()
    if customer is not None:
        return customer

    customer = Customer.objects.create(
        origin=PAYMENTS_ORIGIN, user_id=request.user.id, email=request.user.email
    )
    customer.owners.add(request.user)
    return customer


def get_api_signing_key() -> str:
    key = settings.PAYMENT_SECRET
    if not isinstance(key, str) or not key.strip():
        raise BadRequest("Invalid signature")
    return key


def get_support_payload(service: Service, *, in_limits: bool) -> dict[str, object]:
    return {
        "name": service.status,
        "package": service.current_subscription.package.verbose
        if service.current_subscription
        else "",
        "expiry": service.expires,
        "backup_repository": service.backup_repository,
        "in_limits": in_limits,
        "limits": service.get_limits(),
        "has_subscription": service.latest_subscription is not None,
    }


@require_POST
@csrf_exempt
def api_user(request: HttpRequest) -> JsonResponse:
    try:
        payload = loads(
            request.POST.get("payload", ""),
            key=get_api_signing_key(),
            max_age=300,
            salt="weblate.user",
        )
    except (BadSignature, SignatureExpired) as error:
        sentry_sdk.capture_exception()
        raise BadRequest("Invalid signature") from error
    if not isinstance(payload, dict):
        raise BadRequest("Invalid user payload")

    try:
        user, created = sync_hosted_payload(payload)
    except (
        KeyError,
        TypeError,
        ValueError,
        DataError,
        IntegrityError,
    ) as error:
        sentry_sdk.capture_exception()
        raise BadRequest("Invalid user payload") from error

    if user is None:
        raise BadRequest("User could not be synchronized")
    return JsonResponse({"status": f"User {'created' if created else 'updated'}"})


def extract_weblate_version(request: HttpRequest) -> str:
    user_agent = request.headers.get("User-Agent", "")
    match = USER_AGENT_RE.match(user_agent)
    if match:
        return match[1][:32]
    raise BadRequest("Invalid User-Agent")


@require_POST
@csrf_exempt
def api_hosted(request: HttpRequest) -> JsonResponse:
    try:
        payload = loads(
            request.POST.get("payload", ""),
            key=get_api_signing_key(),
            max_age=300,
            salt="weblate.hosted",
        )
    except (BadSignature, SignatureExpired) as error:
        sentry_sdk.capture_exception()
        raise BadRequest("Invalid signature") from error

    if isinstance(payload, dict) and {
        "check_checkout_release",
        "release_checkout",
        "resolve_checkout_release",
    }.intersection(payload):
        try:
            reservation, receipt, snapshot_data = parse_release(payload)
        except (KeyError, TypeError, ValueError) as error:
            raise BadRequest("Invalid Hosted checkout release") from error
        try:
            return JsonResponse(
                checkout_release(
                    reservation,
                    receipt,
                    snapshot_data,
                    resolve="resolve_checkout_release" in payload,
                )
            )
        except HostedAssociationConflict as error:
            return JsonResponse(
                {"billing": reservation.billing, **error.details}, status=409
            )

    if isinstance(payload, dict) and "lookup_billings" in payload:
        if len(payload) != 1:
            raise BadRequest("Invalid Hosted lookup")
        try:
            ids = validate_lookup_billings(payload["lookup_billings"])
        except (TypeError, ValueError) as error:
            raise BadRequest("Invalid Hosted lookup") from error
        return JsonResponse({"evidence": registration_evidence(ids)})

    try:
        snapshot = validate_hosted_snapshot(payload)
    except (KeyError, TypeError, ValueError) as error:
        raise BadRequest("Invalid Hosted snapshot") from error

    try:
        result = synchronize_hosted_service(snapshot)
    except HostedAssociationConflict as error:
        return JsonResponse({"billing": snapshot.billing, **error.details}, status=409)
    if result is None:
        return JsonResponse(
            {"deleted": True, "snapshot_at": snapshot.timestamp.isoformat()}
        )
    service_id, customer_id, snapshot_at = result
    return JsonResponse(
        {
            "service_id": service_id,
            "customer_id": customer_id,
            "snapshot_at": snapshot_at.isoformat(),
        }
    )


@require_POST
@csrf_exempt
@transaction.atomic
def api_support(request: HttpRequest) -> JsonResponse:
    service = get_object_or_404(
        Service.objects.select_for_update(), secret=request.POST.get("secret", "")
    )
    version = extract_weblate_version(request)
    form = SupportReportForm(request.POST)
    if not form.is_valid():
        error_messages = [
            str(message)
            for field_errors in form.errors.values()
            for message in field_errors
        ]
        return JsonResponse({"error": error_messages}, status=400)

    report = form.save(commit=False)
    report.service = service
    report.version = version
    service.update_status()
    report.save()
    is_valid_site_url = report.is_valid_site_url()
    if is_valid_site_url:
        if (
            report.discoverable
            and not service.discoverable
            and form.cleaned_data["discovery_verification"]
            and report.site_url.startswith("https://")
            and not service.is_donation
        ):
            DiscoveryVerification.objects.update_or_create(
                service=service, defaults={"report": report}
            )
        else:
            DiscoveryVerification.objects.filter(service=service).delete()
    if is_valid_site_url and form.cleaned_data["activity"]:
        record_activity(report, form.cleaned_data["activity"])
    service.create_backup()
    if (
        is_valid_site_url
        and (projects := form.cleaned_data["public_projects"]) is not None
    ):
        remaining_projects = {
            (project["name"], project["url"], project["web"]): project
            for project in projects
        }
        existing_projects = service.project_set.order_by("pk").values_list(
            "pk", "name", "url", "web"
        )
        stale_projects = [
            pk
            for pk, name, url, web in existing_projects
            if remaining_projects.pop((name, url, web), None) is None
        ]
        if stale_projects:
            service.project_set.filter(pk__in=stale_projects).delete()
        if remaining_projects:
            service.project_set.bulk_create(
                [
                    Project(service=service, **project)
                    for project in remaining_projects.values()
                ]
            )

    return JsonResponse(
        data=get_support_payload(
            service, in_limits=is_valid_site_url and service.check_in_limits()
        )
    )


@require_POST
@csrf_exempt
def api_support_activation(request: HttpRequest) -> JsonResponse:
    code = request.POST.get("code", "")
    if not code:
        raise Http404
    try:
        activation = DiscoveryActivation.exchange(code)
    except DiscoveryActivation.DoesNotExist as error:
        raise Http404 from error
    except ValidationError as error:
        return JsonResponse({"error": error.messages}, status=400)

    service = activation.service
    payload = get_support_payload(service, in_limits=service.check_in_limits())
    payload["secret"] = service.secret
    return JsonResponse(data=payload)


@require_POST
@login_required
def fetch_vat(request: AuthenticatedHttpRequest) -> JsonResponse:
    if "vat" not in request.POST:
        raise SuspiciousOperation("Missing needed parameters")
    _vatin, vies_data = cache_vies_data(request.POST["vat"])
    return JsonResponse(data=vies_data)


class PaymentObjectMixin(SingleObjectMixin):
    model = Payment

    def get_queryset(self):
        return super().get_queryset().select_related("customer", "draft_invoice")


def requires_hosted_owner(payment: Payment) -> bool:
    if hosted_checkout.marked(payment):
        return True
    if (
        payment.customer.origin != HOSTED_ORIGIN
        or str(payment.pk) in settings.PAYMENT_LEGACY_PAYMENT_IDS
    ):
        return False
    if (
        settings.PAYMENT_HOSTED_PRE_CUTOVER_COMPATIBILITY
        and payment.customer.user_id > 0
        and not payment.repeat_id
    ):
        return "hosted_purchaser" in payment.extra or "hosted_renewal" in payment.extra
    return True


def owns_payment_customer(payment: Payment, user: User | AnonymousUser) -> bool:
    return user.is_authenticated and payment.customer.owners.filter(pk=user.pk).exists()


def hosted_access_denied(request: HttpRequest) -> HttpResponse:
    if not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    return HttpResponseForbidden(
        gettext(
            "You must be an administrator of this customer account. If your Hosted Weblate access just changed, try again after synchronization."
        ),
        content_type="text/plain; charset=utf-8",
    )


def can_edit_payment_customer(payment: Payment, user: User | AnonymousUser) -> bool:
    """Return whether user can edit customer through a payment."""
    if payment.state != Payment.NEW:
        return False
    if is_payment_customer_locked(payment):
        return False
    if payment.customer.origin == HOSTED_ORIGIN:
        return not requires_hosted_owner(payment) or owns_payment_customer(
            payment, user
        )
    return payment.customer.is_conference_guest or owns_payment_customer(payment, user)


def is_payment_customer_locked(payment: Payment) -> bool:
    """Return whether invoice state prevents changing the payment customer."""
    invoice = payment.draft_invoice
    return invoice is not None and (invoice.is_final or invoice.is_paid)


def hosted_payment_unavailable_message() -> str:
    return gettext("This Hosted payment is unavailable. Please contact support.")


class PaymentView(FormView, PaymentObjectMixin):
    form_class: type[forms.BaseForm] = MethodForm
    template_name = "payment/payment.html"
    check_customer = True

    def redirect_cancelled_payment(self) -> HttpResponse:
        messages.info(self.request, gettext("This payment has been cancelled."))
        return redirect("home")

    def redirect_origin(self) -> HttpResponse:
        if hosted_checkout.marked(self.object):
            if self.object.state == Payment.ACCEPTED:
                settle_payment(self.object)
                self.object.refresh_from_db()
            if self.object.details.get("hosted_checkout_review"):
                messages.warning(
                    self.request,
                    gettext("Your payment was received and requires manual review."),
                )
            elif self.object.state == Payment.ACCEPTED:
                messages.info(
                    self.request,
                    gettext("Your payment was received and is awaiting processing."),
                )
            elif self.object.state == Payment.PROCESSED:
                messages.success(
                    self.request, gettext("Thank you for your subscription.")
                )
            else:
                messages.info(self.request, gettext("The payment was not completed."))
            return redirect("user")
        if self.object.state == Payment.CANCELLED:
            return self.redirect_cancelled_payment()
        if (
            self.object.customer.origin == HOSTED_ORIGIN
            and self.object.extra.get("hosted_renewal") is True
            and self.object.state in {Payment.ACCEPTED, Payment.PROCESSED}
        ):
            if self.object.state == Payment.ACCEPTED:
                messages.info(
                    self.request,
                    gettext(
                        "Payment received. Your Hosted renewal requires manual review."
                    )
                    if self.object.hosted_payment_blocked
                    or self.object.extra.get("hosted_reconciliation_required")
                    else gettext(
                        "Payment received. Hosted Weblate is processing your renewal."
                    ),
                )
            return redirect("user")
        return self.redirect_customer_origin()

    def redirect_customer_origin(self) -> HttpResponse:
        if self.object.customer.origin in {PAYMENTS_ORIGIN, AUTO_ORIGIN}:
            return HttpResponseRedirect(
                f"{reverse('donate-process')}?payment={self.object.pk}"
            )
        conference = CONFERENCE_DONATIONS_BY_ORIGIN.get(self.object.customer.origin)
        if conference is not None:
            if self.object.state == Payment.ACCEPTED:
                self.object.state = Payment.PROCESSED
                self.object.save(update_fields=["state"])
            if self.object.state == Payment.PROCESSED:
                messages.info(
                    self.request,
                    gettext(conference.thank_you),
                )
            elif self.object.state == Payment.REJECTED:
                messages.error(
                    self.request,
                    gettext("The payment was rejected: {}").format(
                        self.object.get_reject_reason() or gettext("Unknown reason")
                    ),
                )
            else:
                return redirect(self.object.get_complete_url())
            return HttpResponseRedirect(
                reverse(conference.return_view)
                if conference.return_view
                else conference.origin
            )
        return HttpResponseRedirect(
            f"{self.object.customer.origin}?payment={self.object.pk}"
        )

    def is_draft_invoice_paid(self) -> bool:
        draft_invoice = self.object.draft_invoice
        return draft_invoice is not None and draft_invoice.is_paid

    def redirect_paid_draft_invoice(self) -> HttpResponse:
        messages.info(
            self.request,
            gettext(
                "This invoice has already been paid. Please sign in to view details."
            ),
        )
        return redirect("home")

    def get_context_data(self, **kwargs):
        kwargs = super().get_context_data(**kwargs)
        kwargs["can_pay"] = self.can_pay
        kwargs["can_edit_customer"] = can_edit_payment_customer(
            self.object, self.request.user
        )
        kwargs["backends"] = [
            backend(self.object)
            for backend in list_backends(
                exclude_names=self.object.extra.get("exclude_backends"),
                currency=self.object.get_currency_display(),
            )
        ]
        return kwargs

    def validate_customer(self, customer: Customer) -> HttpResponse | None:
        if not self.check_customer:
            return None
        if customer.is_empty:
            if customer.is_conference_guest:
                messages.info(
                    self.request,
                    gettext(
                        "Please provide your name to complete the payment. Include other billing information if you need it on the receipt."
                    ),
                )
            else:
                messages.info(
                    self.request,
                    gettext(
                        "Please provide your billing information to complete the payment."
                    ),
                )
            return redirect("payment-customer", pk=self.object.pk)
        # This should not happen, but apparently validation service is
        # often broken, so all repeating payments without a validation
        if customer.vat and not self.object.repeat:
            try:
                customer.prepayment_validation()
            except ValidationError:
                messages.warning(
                    self.request,
                    gettext("The VAT ID is no longer valid, please update it."),
                )
                return redirect("payment-customer", pk=self.object.pk)
        return None

    def dispatch(
        self, request: HttpRequest, *args: object, **kwargs: object
    ) -> HttpResponseBase:
        with transaction.atomic():
            self.object = self.get_object()
            if requires_hosted_owner(self.object):
                if request.method == "POST" and "secret" in request.POST:
                    if not (
                        self.object.repeat_id
                        and self.object.backend
                        and request.POST.get("method") == self.object.backend
                        and has_payment_secret(request)
                    ):
                        raise PermissionDenied
                elif not owns_payment_customer(self.object, request.user):
                    return hosted_access_denied(request)
            if self.object.state == Payment.NEW and self.object.hosted_payment_blocked:
                messages.error(request, hosted_payment_unavailable_message())
                return redirect("home")
            if self.object.state == Payment.NEW and self.is_draft_invoice_paid():
                return self.redirect_paid_draft_invoice()
            if self.object.state == Payment.CANCELLED:
                return self.redirect_cancelled_payment()
            customer = self.object.customer
            customer_locked = is_payment_customer_locked(self.object)
            self.can_pay = customer_locked or not customer.is_empty
            result = None if customer_locked else self.validate_customer(customer)
            if result is not None:
                return result
            return super().dispatch(request, *args, **kwargs)

    def form_invalid(self, form):
        messages.error(self.request, gettext("Please choose a payment method."))
        return super().form_invalid(form)

    def get(self, request, *args, **kwargs) -> HttpResponse:
        if self.object.state != Payment.NEW:
            return redirect(self.object.get_complete_url())
        return super().get(request, *args, **kwargs)

    @staticmethod
    def payment_error_message(error: PaymentError, fallback: str) -> str:
        if isinstance(error, PaymentMethodUnavailable):
            return (
                hosted_payment_unavailable_message()
                if isinstance(error, HostedPaymentUnavailable)
                else gettext(
                    "This payment method is unavailable. Please choose another payment method."
                )
            )
        match error.status_code:
            case HTTPStatus.CONFLICT:
                return gettext(
                    "A payment may already have been started. Contact us before trying again."
                )
            case HTTPStatus.TOO_MANY_REQUESTS:
                return gettext(
                    "The payment service is busy. Please try again in a few minutes."
                )
            case HTTPStatus.SERVICE_UNAVAILABLE:
                retry_at = parse_http_date_safe(error.unavailable_until or "")
                if retry_at is not None and retry_at > timezone.now().timestamp():
                    return gettext(
                        "The payment service is temporarily unavailable. Please try again after %(time)s UTC."
                    ) % {
                        "time": date_format(
                            datetime.fromtimestamp(retry_at, tz=UTC), "DATETIME_FORMAT"
                        )
                    }
                return gettext(
                    "The payment service is temporarily unavailable. Please try again later."
                )
            case _:
                return fallback

    def form_valid(self, form):
        if not self.can_pay:
            return redirect("payment", pk=self.object.pk)
        # Actually call the payment backend
        method = form.cleaned_data["method"]
        backend = get_backend(method)(self.object)
        # Use the payment the backend locked and will update during completion.
        self.object = backend.payment
        if self.object.state != Payment.NEW:
            return redirect(self.object.get_complete_url())
        try:
            result = backend.initiate(
                self.request,
                self.object.get_payment_url(),
                self.object.get_complete_url(),
            )
        except PaymentError as error:
            sentry_sdk.capture_exception(error)
            messages.error(
                self.request,
                self.payment_error_message(
                    error, gettext("Could not start your payment.")
                ),
            )
            return super().form_invalid(form)
        if result is not None:
            return result
        try:
            backend.complete_initiation(self.request)
        except PaymentError as error:
            sentry_sdk.capture_exception(error)
            messages.error(
                self.request,
                self.payment_error_message(
                    error, gettext("Could not check your payment status.")
                ),
            )
            return super().form_invalid(form)
        return self.redirect_origin()


class CustomerView(FormView, PaymentObjectMixin):
    form_class: type[forms.BaseForm] = CustomerForm
    template_name = "payment/customer.html"

    def get_queryset(self):
        # Payment backends lock this same row before changing payment state.
        # Do not join related objects here: the lock must target just Payment.
        return Payment.objects.select_for_update()

    def dispatch(
        self, request: HttpRequest, *args: object, **kwargs: object
    ) -> HttpResponseBase:
        with transaction.atomic():
            payment = get_object_or_404(Payment, pk=kwargs["pk"])
            self.locked_invoices = {
                invoice.pk: invoice
                for invoice in Invoice.objects.select_for_update()
                .filter(pk__in=(payment.draft_invoice_id, payment.paid_invoice_id))
                .order_by("pk")
            }
            self.object = self.get_object()
            if requires_hosted_owner(self.object) and not owns_payment_customer(
                self.object, request.user
            ):
                return hosted_access_denied(request)
            if not can_edit_payment_customer(self.object, request.user):
                raise Http404("Payment customer is not editable")
            return super().dispatch(request, *args, **kwargs)

    def form_invalid(self, form):
        messages.error(
            self.request,
            gettext("Please provide your billing information to complete the payment."),
        )
        return super().form_invalid(form)

    def form_valid(self, form):
        customer = form.save()
        if self.object.draft_invoice_id:
            invoice = self.locked_invoices.get(self.object.draft_invoice_id)
            if invoice is None:
                raise Http404("Payment invoice changed during customer edit")
            if invoice.kind == InvoiceKind.DRAFT:
                invoice.vat_rate = customer.vat_rate
                invoice.save(update_fields=["vat_rate"])
                self.object.amount = invoice.total_amount
                self.object.requested_amount = invoice.total_amount
                self.object.save(update_fields=["amount", "requested_amount"])
        elif self.object.amount_fixed:
            self.object.normalize_fixed_amount()
            self.object.save(update_fields=["amount", "requested_amount"])
        return redirect("payment", pk=self.object.pk)

    def get_form_kwargs(self):
        """Return the keyword arguments for instantiating the form."""
        kwargs = super().get_form_kwargs()
        kwargs["instance"] = self.object.customer
        return kwargs


class CustomerBaseView(DetailView):
    model = Customer
    request: AuthenticatedHttpRequest

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .filter(pk__in=Customer.objects.for_owner(self.request.user))
        )


@method_decorator(login_required, name="dispatch")
class EditCustomerView(CustomerBaseView, UpdateView):  # type: ignore[misc]
    # Unlike CustomerView, this is not bound to one payment and returns to /user.
    template_name = "payment/customer.html"
    success_url = "/user/"
    form_class = CustomerForm

    def get_open_payments(self):
        return Payment.objects.filter(
            customer=self.object,
            state__in=(
                Payment.NEW,
                Payment.PENDING,
                Payment.REJECTED,
                Payment.ACCEPTED,
            ),
        )

    @staticmethod
    def payment_locks_billing_edit(payment: Payment) -> bool:
        return is_payment_customer_locked(payment) or (
            payment.draft_invoice_id is not None and payment.state != Payment.NEW
        )

    def is_billing_edit_locked(self) -> bool:
        return any(
            self.payment_locks_billing_edit(payment)
            for payment in self.get_open_payments()
            .filter(draft_invoice__isnull=False)
            .select_related("draft_invoice")
        )

    def get_form(self, form_class=None):
        if self.request.method == "POST" and self.is_billing_edit_locked():
            raise Http404("Payment customer is not editable")
        return super().get_form(form_class)

    @transaction.atomic
    def form_valid(self, form):
        # Payment backends lock invoices before payments. Follow that order
        # while also locking drafts that do not have a payment yet.
        open_payments = self.get_open_payments()
        invoice_ids = [
            invoice_id
            for draft_id, paid_id in open_payments.values_list(
                "draft_invoice_id", "paid_invoice_id"
            )
            for invoice_id in (draft_id, paid_id)
            if invoice_id is not None
        ]
        list(
            Invoice.objects.select_for_update()
            .filter(customer=self.object)
            .filter(Q(kind=InvoiceKind.DRAFT) | Q(pk__in=invoice_ids))
            .order_by("pk")
        )
        payments = list(open_payments.select_for_update().order_by("pk"))
        if any(self.payment_locks_billing_edit(payment) for payment in payments):
            raise Http404("Payment customer is not editable")

        response = super().form_valid(form)
        # A draft can be created while the earlier rows are being locked.
        # Include it before committing the customer change.
        for invoice in (
            Invoice.objects.select_for_update()
            .filter(customer=self.object, kind=InvoiceKind.DRAFT)
            .order_by("pk")
        ):
            invoice.vat_rate = self.object.vat_rate
            invoice.save(update_fields=["vat_rate"])
            for payment in invoice.draft_payment_set.select_for_update().filter(
                state=Payment.NEW
            ):
                payment.amount = invoice.total_amount
                payment.requested_amount = invoice.total_amount
                payment.save(update_fields=["amount", "requested_amount"])
        return response


@method_decorator(login_required, name="dispatch")
class CustomerDPAView(CustomerBaseView, FormView):
    template_name = "payment/customer-agreement.html"
    form_class = AgreementForm

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        return super().post(request, *args, **kwargs)

    @transaction.atomic
    def form_valid(self, form):
        customer = self.object
        if customer.agreement_set.filter(
            kind=AgreementKind.DPA, signed__gte=timezone.now() - timedelta(days=30)
        ).exists():
            messages.error(
                self.request,
                gettext(
                    "Please use already generated agreement, you can generate new one after 30 days."
                ),
            )
        else:
            customer.agreement_set.create(kind=AgreementKind.DPA)
            messages.info(
                self.request,
                gettext("New agreement created, you can download it below."),
            )
        return redirect("customer-agreement", pk=customer.pk)


@login_required
def agreement_download_view(request: AuthenticatedHttpRequest, pk: int):
    if request.user.is_staff and request.user.has_perm("invoices.view_invoice"):
        agreement = get_object_or_404(Agreement, pk=pk)
    else:
        agreement = get_object_or_404(
            Agreement, pk=pk, customer__in=Customer.objects.for_owner(request.user)
        )
    return FileResponse(
        agreement.path.open("rb"),
        as_attachment=True,
        filename=agreement.filename,
        content_type="application/pdf",
    )


class CompleteView(PaymentView):
    def dispatch(self, request, *args, **kwargs):
        if (
            request.method == "GET"
            and "type" in request.GET
            and is_thepay_payment(kwargs["pk"])
        ):
            return enqueue_thepay_notification(
                request, kwargs["pk"], legacy_language=get_language() or ""
            )
        return self._browser_return(request)

    def _browser_return(self, request: HttpRequest) -> HttpResponse:
        with transaction.atomic():
            self.object = self.get_object()

            if hosted_checkout.marked(self.object) and not owns_payment_customer(
                self.object, request.user
            ):
                raise PermissionDenied
            # User should choose method for new payment
            if self.object.state == Payment.NEW or (
                self.object.state == Payment.CANCELLED and not self.object.backend
            ):
                if self.object.state == Payment.NEW and self.is_draft_invoice_paid():
                    return self.redirect_paid_draft_invoice()
                return (
                    self.redirect_cancelled_payment()
                    if self.object.state == Payment.CANCELLED
                    else redirect("payment", pk=self.object.pk)
                )

            # Get backend and refetch payment from the database
            try:
                backend: Backend = get_backend(self.object.backend)(self.object)
            except KeyError as error:
                raise Http404("Non-existing backend") from error

            # Make sure we use the processed object
            self.object = backend.payment

            # Allow reprocessing of rejected payments. User might choose
            # to retry in the payment gateway and previously rejected payment
            # can be now completed.
            if backend.payment.state not in {
                Payment.PENDING,
                Payment.REJECTED,
                Payment.CANCELLED,
            }:
                return self.redirect_origin()

            backend.complete(self.request)
            # If payment is still pending, display info page
            if backend.payment.state == Payment.PENDING:
                if self.is_draft_invoice_paid():
                    return self.redirect_paid_draft_invoice()
                if backend.name == "fio-bank":
                    messages.info(
                        request,
                        gettext(
                            "New company, new bank details! Pay with attention to the current invoice."
                        ),
                    )
                return render(
                    request,
                    "payment/pending.html",
                    {
                        "object": backend.payment,
                        "backend": backend,
                        "can_download_invoice": can_download_payment_invoice(
                            request, backend.payment
                        ),
                    },
                )
            return self.redirect_origin()


@method_decorator(login_required, name="dispatch")
class DonateView(FormView):
    form_class = DonateForm
    template_name = "donate/form.html"
    request: AuthenticatedHttpRequest

    def get_form_kwargs(self):
        result = super().get_form_kwargs()
        result["initial"] = self.request.GET
        return result

    def get_context_data(self, **kwargs):
        result = super().get_context_data(**kwargs)
        result["reward_levels"] = REWARD_LEVELS
        return result

    def form_invalid(self, form):
        show_form_errors(self.request, form)
        return super().form_invalid(form)

    def form_valid(self, form):
        data = form.cleaned_data
        with override("en"):
            description = get_donation_package_verbose(int(data["reward"] or "0"))
        payment = Payment.objects.create(
            amount=data["amount"],
            amount_fixed=True,
            description=description,
            recurring=data["recurring"],
            extra={"reward": data["reward"], "category": "donate"},
            customer=get_customer(self.request),
        )
        return redirect(payment.get_payment_url())


@login_required
@transaction.atomic
def process_payment(request):
    try:
        payment = Payment.objects.select_for_update().get(
            pk=request.GET["payment"],
            customer__in=Customer.objects.filter(
                origin=PAYMENTS_ORIGIN, owners=request.user
            ),
        )
    except (KeyError, Payment.DoesNotExist):
        return redirect(reverse("user"))

    if hosted_checkout.marked(payment):
        if payment.state == Payment.ACCEPTED:
            settle_payment(payment)
        return redirect("user")
    # Create donation
    if payment.state in {Payment.NEW, Payment.PENDING}:
        messages.error(request, gettext("Payment not yet processed, please retry."))
    elif payment.state == Payment.CANCELLED:
        messages.info(request, gettext("This payment has been cancelled."))
    elif payment.state == Payment.REJECTED:
        messages.error(
            request,
            gettext("The payment was rejected: {}").format(
                payment.get_reject_reason() or gettext("Unknown reason")
            ),
        )
    elif payment.state == Payment.ACCEPTED:
        if process_development_payment(payment):
            return redirect("user")
        if "subscription" in payment.extra or "subscription_upgrade" in payment.extra:
            try:
                process_subscription(payment)
            except UnprocessablePaymentError as error:
                sentry_sdk.capture_exception(error)
                messages.error(
                    request,
                    gettext(
                        "Payment was processed, but the subscription could not be "
                        "updated. Please contact us."
                    ),
                )
            else:
                messages.success(request, gettext("Thank you for your subscription."))
        else:
            messages.success(
                request,
                # Translators: This is shown after a successful donation. You can use
                # a culturally natural, poetic compliment instead of translating this
                # literally; keep it short and use original or public-domain wording.
                gettext("You are the heart of Weblate. Thank you for your donation."),
            )
            donation = process_donation(payment)
            subscription = donation.donation_subscription
            if subscription is not None and subscription.package.donation_reward:
                return redirect(donation)

    return redirect(reverse("user"))


def can_download_payment_invoice(request: HttpRequest, payment: Payment) -> bool:
    user = request.user
    if not user.is_authenticated:
        return False
    if payment.customer.owners.filter(pk=user.pk).exists():
        return True

    return Service.objects.filter(
        Q(customer__owners=user)
        & (Q(subscription__payment=payment) | Q(subscription__past_payments=payment))
    ).exists()


@login_required
def download_payment_invoice(
    request: AuthenticatedHttpRequest, pk, *, xml: bool = False
):
    payment = get_object_or_404(
        Payment.objects.select_related("customer", "draft_invoice", "paid_invoice"),
        pk=pk,
    )

    if not can_download_payment_invoice(request, payment):
        raise Http404("Invoice not accessible to current user!")

    invoice = payment.paid_invoice or payment.draft_invoice
    if xml:
        return invoice_xml_response(invoice)

    # New invoice model
    if invoice:
        try:
            if payment.paid_invoice and "receipt" in request.GET:
                if not invoice.is_paid:
                    raise Http404("Receipt not available")
                return FileResponse(
                    invoice.receipt_path.open("rb"),
                    as_attachment=True,
                    filename=invoice.receipt_filename,
                    content_type="application/pdf",
                )
            return FileResponse(
                invoice.path.open("rb"),
                as_attachment=True,
                filename=invoice.filename,
                content_type="application/pdf",
            )
        except (OSError, ValueError) as error:
            raise Http404("Invoice document not available") from error

    # Legacy payments storage
    if not payment.invoice_filename_valid:
        raise Http404(f"File {payment.invoice_filename} does not exist!")

    return FileResponse(
        open(payment.invoice_full_filename, "rb"),
        as_attachment=True,
        filename=payment.invoice,
        content_type="application/pdf",
    )


@require_POST
@login_required
def disable_repeat(request, pk):
    donation = get_object_or_404(
        Service.objects.donations(),
        pk=pk,
        customer__owners=request.user,
    )
    subscription = donation.donation_subscription
    if subscription is None:
        raise Http404("Nothing to disable")
    payment = subscription.payment_obj
    if payment is None:
        raise Http404("Nothing to disable")
    payment.recurring = ""
    payment.save()
    return redirect(reverse("user"))


@method_decorator(login_required, name="dispatch")
class EditLinkView(UpdateView):
    template_name = "donate/edit.html"
    success_url = "/user/"
    request: AuthenticatedHttpRequest

    def get_form_class(self):
        subscription = self.object.donation_subscription
        reward = 0 if subscription is None else subscription.package.donation_reward
        if reward == 2:
            return EditLinkForm
        if reward == 3:
            return EditImageForm
        return EditNameForm

    def get_queryset(self):
        return (
            Service.objects.donations()
            .filter(
                customer__owners=self.request.user,
                subscription__package__name__in=get_donation_reward_package_names(),
            )
            .distinct()
        )

    def form_valid(self, form):
        """If the form is valid, save the associated model."""
        link_url = form.cleaned_data.get("donation_link_url", "N/A")
        link_text = form.cleaned_data.get("donation_link_text", "N/A")
        mail_admins(
            "Weblate: link changed",
            f"New link: {link_url}\nNew text: {link_text}\n",
        )
        return super().form_valid(form)


@method_decorator(login_required, name="dispatch")
class EditDiscoveryView(UpdateView):
    template_name = "subscription/discovery.html"
    success_url = "/user/"
    form_class = EditDiscoveryForm
    request: AuthenticatedHttpRequest

    def get_queryset(self):
        return Service.objects.customer_services().filter(
            customer__owners=self.request.user,
        )

    def form_valid(self, form):
        """If the form is valid, save the associated model."""
        discover_url = form.instance.site_url
        discover_text = form.cleaned_data.get("discover_text", "N/A")
        mail_admins(
            "Weblate: discovery description changed",
            f"Service link: {discover_url}\nNew text: {discover_text}\n",
        )
        return super().form_valid(form)


class AddDiscoveryView(FormView):
    template_name = "subscription/discovery-add.html"
    form_class = DiscoveryStartForm

    def form_valid(self, form):
        return self.render_to_response(
            self.get_context_data(
                form=form, management_url=f"{form.cleaned_data['site_url']}/manage/"
            )
        )


@method_decorator(login_required, name="dispatch")
class DiscoveryRegistrationView(FormView):
    template_name = "subscription/discovery-register.html"
    form_class = DiscoveryRegistrationForm
    request: AuthenticatedHttpRequest

    def get_initial(self):
        initial = super().get_initial()
        initial.update(
            {
                "site_url": self.request.GET.get("site_url", ""),
                "state": self.request.GET.get("state", ""),
            }
        )
        return initial

    def form_valid(self, form):
        """Create the discovery service and return a one-time code."""
        instance = form.save(commit=False)
        instance.customer = get_customer(self.request, instance)
        instance.site_url = normalize_site_url_for_lock(instance.site_url)
        instance.site_url_lock = True
        discover_url = instance.site_url
        discover_text = form.cleaned_data.get("discover_text", "N/A")
        mail_admins(
            "Weblate: discovery registered",
            f"Service link: {discover_url}\nNew text: {discover_text}\n",
        )
        instance.save()
        form.save_m2m()
        instance.customer.owners.add(self.request.user)
        activation = DiscoveryActivation.create_for_service(
            instance,
            state=form.cleaned_data["state"],
        )
        query = urlencode({"code": activation.code, "state": activation.state})
        return redirect(f"{get_discovery_callback_url(instance.site_url)}?{query}")


class NewsArchiveView(ArchiveIndexView):
    model = Post
    date_field = "timestamp"
    paginate_by = 10
    ordering = ("-timestamp",)

    def get_context_data(self, **kwargs):
        result = super().get_context_data(**kwargs)
        result["page_range"] = get_page_range(result["page_obj"])
        return result


class NewsView(NewsArchiveView):
    paginate_by = 5
    template_name = "news.html"


class TopicArchiveView(NewsArchiveView):
    def get_queryset(self):
        return super().get_queryset().filter(topic=self.kwargs["slug"])

    # pylint: disable=arguments-differ
    def get_context_data(self, **kwargs):
        result = super().get_context_data(**kwargs)
        result["topic"] = TOPIC_DICT[self.kwargs["slug"]]
        return result


class MilestoneArchiveView(NewsArchiveView):
    def get_queryset(self):
        return super().get_queryset().filter(milestone=True)

    # pylint: disable=arguments-differ
    def get_context_data(self, **kwargs):
        result = super().get_context_data(**kwargs)
        result["topic"] = gettext("Milestones")
        return result


class PostView(DetailView):
    model = Post

    def get_object(self, queryset=None):
        result = super().get_object(queryset)
        if not self.request.user.is_staff and result.timestamp >= timezone.now():
            raise Http404("Future entry")
        return result

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["related"] = (
            Post.objects.filter(topic=self.object.topic)
            .exclude(pk=self.object.pk)
            .order_by("-timestamp")[:3]
        )
        context["extra_schema_json_ld"] = [get_blog_post_schema(self.object)]
        return context


# pylint: disable=unused-argument
def not_found(request, exception=None):
    """Error handler showing list of available projects."""
    return render(request, "404.html", status=404)


def server_error(request):
    # pylint: disable=broad-except
    """Error handler for server errors."""
    try:
        return render(
            request,
            "500.html",
            {"sentry_event_id": sentry_sdk.last_event_id()},
            status=500,
        )
    except Exception:
        return django.views.defaults.server_error(request)


@cache_control(max_age=3600)
def activity_svg(request):
    bars = []
    opacities = {0: ".1", 1: ".3", 2: ".5", 3: ".7"}
    data = get_activity()
    top_count = max(data) if data else 0
    for i, count in enumerate(data):
        height = int(76 * count / top_count) if top_count else 0
        item = {
            "rx": 2,
            "width": 6,
            "height": height,
            "id": f"b{i}",
            "x": 10 * i,
            "y": 86 - height,
        }
        if height < 20:
            item["fill"] = "#f6664c"
        elif height < 45:
            item["fill"] = "#38f"
        else:
            item["fill"] = "#2eccaa"
        if i in opacities:
            item["opacity"] = opacities[i]

        bars.append(item)

    return render(
        request,
        "svg/activity.svg",
        {"bars": bars},
        content_type="image/svg+xml; charset=utf-8",
    )


@require_POST
@login_required
def subscription_disable_repeat(request, pk):
    subscription = get_object_or_404(
        Subscription, pk=pk, service__customer__owners=request.user
    )
    if subscription.service.is_hosted_workspace:
        return hosted_destination(subscription.service)
    payment = subscription.payment_obj
    payment.recurring = ""
    payment.save()
    return redirect(reverse("user"))


@require_POST
@login_required
def service_token(request, pk):
    service = get_object_or_404(Service, pk=pk, customer__owners=request.user)
    service.regenerate()
    return redirect(reverse("user"))


@require_POST
@login_required
@transaction.atomic
def customer_owner(request, pk):
    customer = get_object_or_404(
        Customer.objects.select_for_update(), pk=pk, owners=request.user
    )
    if customer.hosted_workspaces:
        raise Http404
    if "remove" in request.POST:
        owner = get_object_or_404(customer.owners, pk=request.POST.get("owner"))
        if owner == request.user:
            messages.error(request, gettext("You cannot remove yourself."))
        else:
            with transaction.atomic():
                customer.owners.remove(owner)
                customer.interaction_set.create(
                    origin=Interaction.Origin.CUSTOMER_OWNER,
                    summary="Removed account administrator",
                    content=f"Removed {owner.email} as an account administrator.",
                    details={
                        "action": "remove",
                        "owner": owner.pk,
                        "email": owner.email,
                    },
                    user=request.user,
                )
    elif "revoke" in request.POST:
        invitation = get_object_or_404(
            customer.owner_invitations,
            pk=request.POST.get("invitation"),
        )
        revoke_invitation(invitation, request.user)
    else:
        form = CustomerOwnerInvitationForm(request.POST)
        if not form.is_valid():
            show_form_errors(request, form)
        elif not check_invitation_rate_limit(request.user):
            messages.error(
                request,
                gettext("Too many administrator invitations. Please try again later."),
            )
        else:
            create_invitation(customer, form.cleaned_data["email"], request.user)
            messages.info(
                request,
                gettext(
                    "If the address is valid, an invitation to manage this customer account has been sent."
                ),
            )
    return redirect(reverse("user"))


@login_required
@require_http_methods(["GET", "POST"])
def customer_owner_invitation(request, token):
    invitation = resolve_invitation(token)
    if (
        invitation is None
        or bool(invitation.customer.hosted_workspaces)
        or invitation.status != CustomerOwnerInvitation.Status.PENDING
        or invitation.expires_at <= timezone.now()
        or not invitation_matches_user(invitation, request.user)
    ):
        messages.error(
            request, gettext("This invitation to manage a customer account is invalid.")
        )
        return redirect("user")
    if request.method == "POST":
        if accept_invitation(invitation, request.user) is None:
            messages.error(
                request,
                gettext("This invitation is not available for your account."),
            )
        else:
            messages.success(
                request,
                gettext("You are now an administrator of this customer account."),
            )
        return redirect("user")
    return render(
        request,
        "customer-owner-invitation.html",
        {"invitation": invitation, "token": token},
    )


@login_required
@user_passes_test(lambda u: u.is_superuser)
def subscription_view(request, pk):
    service = get_object_or_404(Service, pk=pk)
    return render(request, "service.html", {"service": service})


@login_required
@require_http_methods(["GET", "POST"])
def subscription_invoice_request(request: AuthenticatedHttpRequest, pk: int):
    subscription = get_object_or_404(
        Subscription.operational.select_related("service__customer", "package"),
        pk=pk,
        service__customer__owners=request.user,
    )
    if subscription.service.is_hosted_workspace:
        decision = hosted_checkout.authority(
            subscription.service, financial=request.method == "POST"
        )
        if not decision.available or decision.subscription != subscription:
            return hosted_destination(subscription.service)
    if not subscription.can_request_invoice():
        raise Http404
    form = InvoiceRequestForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        if not request.user.email:
            form.add_error(
                None, gettext("An email address is required to request an invoice.")
            )
        else:
            try:
                status = submit_invoice_request(
                    subscription, request.user, form.cleaned_data["customer_reference"]
                )
            except Exception:  # pylint: disable=broad-exception-caught
                sentry_sdk.capture_exception()
                form.add_error(
                    None,
                    gettext(
                        "Could not send your invoice request. Please try again or contact customer care."
                    ),
                )
            else:
                if status in {"submitted", "existing"}:
                    messages.success(
                        request,
                        gettext(
                            "Customer care has received your invoice request. Please allow 24 hours before requesting again."
                        ),
                    )
                    return redirect("user")
                form.add_error(
                    None,
                    gettext(
                        "Your invoice request is being processed. Please contact customer care if you need assistance."
                    ),
                )
    return render(
        request,
        "invoice-request.html",
        {
            "form": form,
            "subscription": subscription,
            "billing_interval": gettext("Monthly")
            if subscription.package.get_repeat() == "m"
            else gettext("Annual"),
        },
    )


@require_POST
@login_required
def subscription_pay(request, pk):
    subscription = get_object_or_404(
        Subscription, pk=pk, service__customer__owners=request.user
    )
    if subscription.service.is_hosted_workspace:
        return hosted_destination(subscription.service)
    renewal_invoices = list(subscription.get_renewal_invoices())
    if any(not invoice.can_be_paid() for invoice in renewal_invoices):
        messages.info(
            request,
            gettext(
                "Your renewal payment has been received and is awaiting processing."
            ),
        )
        return redirect("user")
    if renewal_invoices:
        invoice = renewal_invoices[0]
        if "switch_yearly" in request.POST:
            message = gettext(
                "Please pay outstanding invoice %(invoice)s before switching to annual billing."
            )
        else:
            message = gettext("Please pay outstanding invoice %(invoice)s to renew.")
        messages.info(request, message % {"invoice": invoice.number})
        return redirect("invoice-pay", pk=invoice.pk)
    yearly_package = (
        subscription.yearly_package if "switch_yearly" in request.POST else None
    )
    with override("en"):
        invoice = subscription.create_invoice(
            kind=InvoiceKind.DRAFT,
            package=yearly_package,
        )
        payment = invoice.create_payment(
            recurring=(yearly_package or subscription.package).get_repeat()
        )
    return redirect(payment.get_payment_url())


@require_POST
@login_required
def subscription_upgrade(request, pk):
    subscription = get_object_or_404(
        Subscription, pk=pk, service__customer__owners=request.user
    )
    if subscription.service.is_hosted_workspace:
        return hosted_destination(subscription.service)
    package = None
    if package_name := request.POST.get("package"):
        package = Package.objects.filter(name=package_name).first()
        if package is None:
            messages.error(
                request,
                gettext(
                    "This subscription can not be upgraded to the selected package."
                ),
            )
            return redirect("user")
    try:
        if not subscription.upgrade_requires_payment(package):
            subscription.upgrade_without_payment(package)
            return redirect("user")
    except ValueError:
        messages.error(
            request,
            gettext("This subscription can not be upgraded to the selected package."),
        )
        return redirect("user")
    with override("en"):
        try:
            invoice = subscription.create_upgrade_invoice(
                kind=InvoiceKind.DRAFT, package=package
            )
        except ValueError:
            messages.error(
                request,
                gettext(
                    "This subscription can not be upgraded to the selected package."
                ),
            )
            return redirect("user")
        payment = invoice.create_payment(recurring=subscription.package.get_repeat())
    return redirect(payment.get_payment_url())


@require_POST
@login_required
def donate_pay(request, pk):
    donation = get_object_or_404(
        Service.objects.donations(),
        pk=pk,
        customer__owners=request.user,
    )
    subscription = donation.donation_subscription
    if subscription is None or subscription.payment is None:
        raise Http404("Nothing to pay")
    with override("en"):
        payment = Payment.objects.create(
            amount=donation.get_donation_amount(),
            description=donation.get_donation_payment_description(),
            recurring=subscription.payment_obj.recurring,
            extra={"donation_service": donation.pk, "category": "donate"},
            customer=get_customer(request, donation),
            amount_fixed=True,
        )
    return redirect(payment.get_payment_url())


@require_http_methods(["GET", "POST"])
@login_required
def subscription_new(request):
    data = request.POST if request.method == "POST" else request.GET
    plan = data.get("plan")
    try:
        package = Package.objects.get(name=plan)
    except Package.DoesNotExist:
        return redirect("support")
    if package.hidden:
        return redirect("support")

    service: Service | None
    if "service" in data:
        service = get_object_or_404(
            Service, pk=data["service"], customer__owners=request.user
        )
    else:
        service = None

    if service is not None and service.is_hosted_workspace:
        return hosted_destination(service)

    if request.method == "GET":
        return render(
            request,
            "subscription/confirm.html",
            {"package": package, "service": service},
        )

    customer = get_customer(request, service)
    recurring = package.get_repeat()
    with override("en"):
        if service:
            for subscription in service.support_subscriptions:
                if subscription.can_upgrade_to(package):
                    if not subscription.upgrade_requires_payment(package):
                        messages.info(
                            request,
                            gettext(
                                "Please confirm the upgrade from your account page."
                            ),
                        )
                        return redirect("user")
                    invoice = subscription.create_upgrade_invoice(
                        kind=InvoiceKind.DRAFT, package=package
                    )
                    recurring = subscription.package.get_repeat()
                    break
            else:
                existing = (
                    service.hosted_subscriptions
                    if package.category == ServiceCategory.DEDICATED
                    else service.shared_subscriptions
                    if package.category == ServiceCategory.SHARED
                    else None
                )
                if existing and not existing[0].allows_new_package(package):
                    raise Http404("Package cannot replace active subscription")
                invoice = Subscription.new_subscription_invoice(
                    kind=InvoiceKind.DRAFT,
                    customer=customer,
                    package=package,
                    service=service,
                )
        else:
            invoice = Subscription.new_subscription_invoice(
                kind=InvoiceKind.DRAFT,
                customer=customer,
                package=package,
                service=service,
            )
        payment = invoice.create_payment(recurring=recurring)
    return redirect(payment.get_payment_url())


class DiscoverView(TemplateView):
    template_name = "discover.html"

    def get_context_data(self, **kwargs):
        data = super().get_context_data(**kwargs)
        services: Iterable[Service]
        projects: Iterable[Project]

        last_month = (timezone.localdate().replace(day=1) - timedelta(days=1)).replace(
            day=1
        )
        discoverable_services = (
            Service.objects.customer_services()
            .filter(discoverable=True, discovery_verified_url=F("site_url"))
            .exclude(discovery_verified_url="")
            .annotate(
                monthly_changes=Subquery(
                    ServiceActivity.objects.filter(
                        service_id=OuterRef("pk"), month=last_month
                    ).values("changes")[:1]
                )
            )
            .order_by(
                F("monthly_changes").desc(nulls_last=True),
                "site_title",
                "site_url",
                "pk",
            )
        )
        services = discoverable_services.prefetch_related("project_set")
        query = self.request.GET.get("q", "").strip().lower()
        if query:
            projects = Project.objects.filter(
                service__in=discoverable_services,
            ).prefetch_related("service")
            if connection.vendor == "mysql":
                projects = projects.filter(name__search=query.replace("*", ""))
            else:
                projects = projects.filter(name__icontains=query)
            services_dict: dict[int, Service] = {}
            for project in projects:
                service = services_dict[project.service_id] = project.service
                if not hasattr(service, "matched_projects"):
                    service.matched_projects = []
                service.matched_projects.append(project)

            services = list(discoverable_services.filter(pk__in=services_dict))
            for service in services:
                service.matched_projects = services_dict[service.pk].matched_projects
        else:
            for service in services:
                projects = list(service.project_set.all())
                if len(projects) > 20:
                    projects = random.sample(projects, 20)
                service.matched_projects = projects
        for service in services:
            service.non_matched_projects_count = service.site_projects - len(
                service.matched_projects
            )

        data["discoverable_services"] = services
        data["query"] = query
        if self.request.user.is_authenticated:
            data["user_services"] = set(
                Service.objects.customer_services()
                .filter(
                    customer__owners=self.request.user,
                )
                .values_list("pk", flat=True)
            )
        else:
            data["user_services"] = set()

        return data


@method_decorator(login_required, name="dispatch")
class UserView(TemplateView):
    template_name = "user.html"
    request: AuthenticatedHttpRequest

    def get_context_data(self, **kwargs):
        data = super().get_context_data(**kwargs)
        data["user_services"] = Service.objects.customer_services().filter(
            customer__owners=self.request.user,
        )
        invoice_payments = Payment.objects.filter(
            Q(draft_invoice__isnull=False)
            | Q(paid_invoice__isnull=False)
            | ~Q(invoice="")
        )
        data["hosted_invoice_customers"] = (
            Customer.objects.for_owner(self.request.user)
            .filter(
                Exists(invoice_payments.filter(customer_id=OuterRef("pk"))),
                service__hosted_billing__gt=0,
            )
            .prefetch_related(
                Prefetch(
                    "payment_set",
                    queryset=invoice_payments.select_related(
                        "draft_invoice", "paid_invoice"
                    ),
                    to_attr="invoice_payments",
                )
            )
        )
        data["user_donations"] = Service.objects.donations().filter(
            customer__owners=self.request.user,
        )
        return data


class HostingView(TemplateView):
    template_name = "hosting.html"

    def get_context_data(self, **kwargs):
        data = super().get_context_data(**kwargs)
        data["calculator_packages"] = {
            "dedicated_minimum": DEDICATED_LIMIT,
            "plans": [
                {
                    "limit": limit,
                    "name": PACKAGE_NAMES[limit],
                    "yearly_price": price_format(price),
                    "monthly_price": price_format(price // 10),
                    "dedicated_plan": (
                        f"{DEDICATED_PREFIX}{PACKAGE_NAMES[limit].lower()}"
                    ),
                }
                for limit, price in sorted(PACKAGES.items())
            ],
        }

        data["hosted_package"] = (
            Package.objects.filter(category=ServiceCategory.SHARED)
            .filter(name__regex="^hosted:[0-9.]+[km]$")
            .order_by("price")[0]
        )
        data["dedicated_package"] = (
            Package.objects.filter(category=ServiceCategory.DEDICATED)
            .filter(name__regex="^dedicated:[0-9.]+[km]$")
            .order_by("price")[0]
        )
        data["basic_support_package"] = Package.objects.get(name="basic")
        data["extended_support_package"] = Package.objects.get(name="extended")
        return data


class SupportView(TemplateView):
    template_name = "support.html"

    def get_context_data(self, **kwargs):
        data = super().get_context_data(**kwargs)
        for package in Package.objects.filter(
            Q(category=ServiceCategory.SUPPORT) | Q(name="install:linux")
        ):
            if package.name == "install:linux":
                data["install_package"] = package
            else:
                data[f"{package.name}_support_package"] = package
        return data


class DonationLandingView(TemplateView):
    template_name = "donate.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["conference_donations"] = [
            conference for conference in CONFERENCE_DONATIONS if conference.is_active()
        ]
        return context


@require_http_methods(["GET", "POST"])
def redirect_fosdem_donation(request: HttpRequest) -> HttpResponse:
    target = reverse("fosdem-donate")
    query = request.META.get("QUERY_STRING")
    if query:
        target = f"{target}?{query}"
    response = redirect(target, permanent=True, preserve_request=True)
    if not request.path_info.startswith(f"/{get_language()}/"):
        patch_vary_headers(response, ("Accept-Language", "Cookie"))
    return response


@require_http_methods(["GET", "POST"])
def conference_donation(
    request: HttpRequest, conference: ConferenceDonation
) -> HttpResponse:
    amount_str = (
        request.POST.get("amount")
        if request.method == "POST"
        else request.GET.get("amount", str(conference.default_amount))
    )

    try:
        amount = int(amount_str or "")
    except ValueError as error:
        raise BadRequest("Invalid amount parameter") from error

    if amount < 5 or amount > 100:
        raise BadRequest("Invalid amount parameter")

    if request.method == "GET":
        return render(
            request,
            "donate/conference-confirm.html",
            {"amount": amount, "conference": conference},
        )

    with transaction.atomic():
        if request.user.is_authenticated:
            customer = get_customer(
                cast("AuthenticatedHttpRequest", request), origin=PAYMENTS_ORIGIN
            )
        else:
            customer = Customer.objects.create(
                origin=conference.origin, user_id=-1, country=conference.country
            )
        payment = Payment.objects.create(
            customer=customer,
            description=conference.description,
            amount_fixed=True,
            amount=amount,
            extra={"category": "donate"},
        )
    return redirect(payment.get_absolute_url())


def hosted_destination(service: Service) -> HttpResponse:
    if service.hosted_checkout_state == "local":
        return redirect(f"https://hosted.weblate.org/billing/{service.hosted_billing}/")
    return redirect("subscription-hosted", billing=service.hosted_billing)


@login_required
@require_http_methods(["GET", "POST"])
@transaction.atomic
def subscription_hosted(
    request: AuthenticatedHttpRequest, billing: int
) -> HttpResponse:
    if request.method == "POST" and "cancel_draft" in request.POST:
        return cancel_hosted_draft(request, billing)
    service = get_object_or_404(
        Service.objects.select_for_update()
        if request.method == "POST"
        else Service.objects.all(),
        hosted_billing=billing,
        customer__owners=request.user,
    )
    renewal = hosted_recurring.management(service)
    if request.method == "POST" and "cancel_renewal" in request.POST:
        result = hosted_recurring.revoke(
            service, renewal, request.POST["cancel_renewal"], request.user.pk
        )
        if result == hosted_recurring.Revocation.STALE:
            messages.warning(
                request,
                gettext(
                    "Renewal settings have changed. Review the current authorization and pending consent before trying again."
                ),
            )
        else:
            messages.success(
                request,
                gettext(
                    "Pending consent withdrawn. Your existing automatic renewal remains active."
                )
                if renewal and renewal.source_id
                else gettext(
                    "Automatic renewal is off. Your purchased coverage is unchanged."
                ),
            )
        return redirect("subscription-hosted", billing=billing)
    pending = hosted_recurring.pending_consent(service)
    decision = hosted_checkout.authority(service, financial=request.method == "POST")
    if decision.state == "local":
        return hosted_destination(service)
    context: dict[str, object] = {
        "service": service,
        "subscription": decision.subscription
        or (renewal.subscription if renewal else None),
        "renewal": renewal,
        "pending_consent": pending,
        "disable_token": hosted_recurring.disable_token(renewal, pending)
        if renewal
        else None,
        "pending_token": hosted_recurring.pending_token(pending) if pending else None,
        "can_authorize": hosted_recurring.selected(service),
        "renewal_ready": renewal and hosted_recurring.chargeable(renewal),
        "renewal_amount": hosted_recurring.estimate(renewal.subscription)
        if renewal
        else None,
    }
    if decision.subscription and decision.subscription.enabled:
        context["periods"] = (
            decision.subscription.hostedplanperiod_set.filter(until__gt=timezone.now())
            .select_related("package")
            .order_by("until")
        )
    template = "subscription/hosted.html"
    outstanding = hosted_checkout.checkout_obligations(service, decision)
    if outstanding is not None:
        invoice, payment = outstanding
        if payment or invoice:
            if payment and request.method == "POST" and payment.state == Payment.NEW:
                return redirect(payment)
            context.update(invoice=invoice, payment=payment)
        else:
            choices = hosted_checkout.offers(decision.subscription)
            version = hosted_checkout.offer_version(
                service, decision.subscription, choices
            )
            if request.method == "POST":
                if request.POST.get("version") != version:
                    messages.warning(
                        request,
                        gettext(
                            "Your subscription or pricing has changed. Please review the current options."
                        ),
                    )
                else:
                    return purchase_hosted(
                        service,
                        decision.subscription,
                        choices,
                        request.POST.get("plan"),
                        authorize=request.POST.get("authorize") == "yes",
                    )
            context.update(offers=choices, version=version)
    return render(request, template, context)


def purchase_hosted(
    service: Service,
    subscription: Subscription | None,
    choices: list[hosted_checkout.Offer],
    plan: str | None,
    *,
    authorize: bool = False,
) -> HttpResponse:
    choice = next((offer for offer in choices if offer.package.name == plan), None)
    if choice is None:
        raise Http404
    if choice.upgrade and not choice.price and subscription:
        subscription.upgrade_without_payment(choice.package)
        return redirect("user")
    with override("en"):
        invoice = hosted_checkout.checkout_invoice(
            service, subscription, choice, kind=InvoiceKind.DRAFT
        )
        if authorize and hosted_recurring.selected(service):
            invoice.extra["hosted_consent"] = choice.package.get_repeat()
            renewal = hosted_recurring.management(service)
            invoice.extra["hosted_consent_generation"] = (
                renewal.generation
                if renewal
                else hosted_recurring.pending_generation(service)
            )
            invoice.save(update_fields=["extra"])
        payment = invoice.create_payment()
    return redirect(payment)


def cancel_hosted_draft(
    request: AuthenticatedHttpRequest, billing: int
) -> HttpResponse:
    """Release an abandoned draft before it has contacted a provider."""
    # Match the backend's invoice → payment → service lock order. Recheck
    # the draft link and eligibility after any concurrent initiation finishes.
    try:
        draft = get_object_or_404(
            Payment,
            pk=request.POST["cancel_draft"],
            customer__owners=request.user,
            extra__hosted_checkout=True,
            extra__hosted_billing=billing,
        )
    except ValidationError as error:
        raise Http404 from error
    invoice = get_object_or_404(
        Invoice.objects.select_for_update(),
        pk=draft.draft_invoice_id,
        kind=InvoiceKind.DRAFT,
    )
    payment = get_object_or_404(
        Payment.objects.select_for_update(),
        pk=draft.pk,
        draft_invoice=invoice,
        state=Payment.NEW,
        backend="",
        paid_invoice=None,
        customer_id=invoice.customer_id,
        extra__hosted_checkout=True,
        extra__hosted_billing=billing,
    )
    service = get_object_or_404(
        Service.objects.select_for_update(),
        hosted_billing=billing,
        customer=payment.customer,
    )
    if (
        not owns_payment_customer(payment, request.user)
        or payment.extra.get("service") != service.pk
        or invoice.extra.get("service") != service.pk
        or not hosted_checkout.authority(service, financial=True).available
        or payment.is_under_settlement_review
    ):
        raise Http404
    payment.state = Payment.CANCELLED
    payment.save(update_fields=["state"])
    return redirect("subscription-hosted", billing=billing)
