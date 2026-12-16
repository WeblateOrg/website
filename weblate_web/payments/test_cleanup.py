# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import Decimal
from io import StringIO
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from django.core import mail
from django.core.management import CommandError, call_command
from django.db import DatabaseError, connections, transaction
from django.db.models import Q
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from django.utils.http import http_date

from weblate_web.categories import ServiceCategory
from weblate_web.crm.models import Interaction
from weblate_web.hosted_reconciliation import unpaid_invoices
from weblate_web.invoices.models import Invoice, InvoiceKind
from weblate_web.models import Package, Service, Subscription
from weblate_web.utils import (
    AUTO_ORIGIN,
    FOSDEM_ORIGIN,
    FOST_ORIGIN,
    HOSTED_ORIGIN,
    PAYMENTS_ORIGIN,
)

from .backends import FioBank, PaymentError, ThePay2Card
from .cleanup import CANCEL, apply_result, manual_candidate
from .cleanup_invoices import CANCEL_AGED, CANCEL_MERGED, CANCEL_PROFORMA
from .models import Customer, Payment, ThePayNotification


class CleanupTestCase(TestCase):
    def setUp(self) -> None:
        self.elapsed = 0.0
        self.enterContext(
            patch(
                "weblate_web.payments.cleanup.monotonic",
                side_effect=lambda: self.elapsed,
            )
        )
        self.sleep = self.enterContext(
            patch("weblate_web.payments.cleanup.sleep", side_effect=self.advance)
        )
        self.now = timezone.now().replace(microsecond=0)
        self.customer = Customer.objects.create(user_id=-1, origin=HOSTED_ORIGIN)

    def advance(self, seconds: float) -> None:
        self.elapsed += seconds

    def checkout(self, days: int = 90, **kwargs: Any) -> Payment:
        payment = Payment.objects.create(customer=self.customer, amount=10, **kwargs)
        payment.created = self.now - timedelta(days=days)
        payment.save(update_fields=["created"])
        return payment

    def pending(
        self, days: int = 14, backend: str = "thepay2-card", **kwargs: Any
    ) -> Payment:
        return self.checkout(days, backend=backend, state=Payment.PENDING, **kwargs)

    def cleanup(
        self, *, apply: bool = True, only: bool = True, verbosity: int = 1
    ) -> str:
        stdout = StringIO()
        with patch("django.utils.timezone.now", return_value=self.now):
            call_command(
                "cleanup_services",
                delete=apply,
                payments_only=only,
                verbosity=verbosity,
                stdout=stdout,
            )
        return stdout.getvalue()


class CleanupTest(CleanupTestCase):
    def test_retention(self) -> None:
        for origin in (HOSTED_ORIGIN, PAYMENTS_ORIGIN, FOSDEM_ORIGIN):
            with self.subTest(origin=origin):
                self.customer.origin = origin
                self.customer.save(update_fields=["origin"])
                recent = self.checkout(89)
                eligible = self.checkout(recurring="y")
                old = self.checkout(91)
                self.assertIn("Delete abandoned checkout", self.cleanup(apply=False))
                self.assertTrue(Payment.objects.filter(pk=eligible.pk).exists())
                self.cleanup()
                self.assertFalse(
                    Payment.objects.filter(pk__in=[eligible.pk, old.pk]).exists()
                )
                self.assertTrue(Payment.objects.filter(pk=recent.pk).exists())

    def test_protected(self) -> None:
        invoice = Invoice.objects.create(
            customer=self.customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.SHARED,
        )
        self.checkout(draft_invoice=invoice)
        self.checkout(invoice="I-42")
        self.checkout(backend="manual")
        self.checkout(details={"pay_url": "https://example.com/"})
        self.checkout(extra={"hosted_renewal": True})
        self.checkout(repeat=self.checkout())
        legacy = self.checkout()
        ThePayNotification.enqueue(self.checkout().pk)
        self.pending(backend="fio-bank")
        self.pending(paid_invoice=invoice)
        self.pending(details={"settlement_review": {"reason": "refund"}})
        self.pending(repeat=self.checkout())
        self.pending(details={"response": {"state": "paid"}})
        self.pending(details={"recurring_attempt": 1})
        ThePayNotification.enqueue(self.pending().pk)
        Package.objects.create(name="community", price=0)
        Subscription.objects.create(
            service=Service.objects.create(customer=self.customer),
            package=Package.objects.create(
                name="hosted:10k", price=10, category=ServiceCategory.SHARED
            ),
            expires=self.now,
            payment=self.checkout(),
        )
        count = Payment.objects.count()
        with (
            self.settings(PAYMENT_LEGACY_PAYMENT_IDS=(str(legacy.pk),)),
            patch.object(ThePay2Card, "request") as request,
        ):
            self.cleanup()
            request.assert_not_called()
        self.assertEqual(Payment.objects.count(), count)

    def test_existing_cleanup(self) -> None:
        service = Service.objects.create(customer=self.customer)
        stale = Customer.objects.create(user_id=-1, origin=PAYMENTS_ORIGIN)
        Service.objects.filter(pk=service.pk).update(
            created=self.now - timedelta(days=31)
        )
        Customer.objects.filter(pk=stale.pk).update(
            created=self.now - timedelta(days=366)
        )
        self.cleanup()
        self.cleanup(apply=False, only=False)
        self.assertTrue(Service.objects.filter(pk=service.pk).exists())
        self.assertTrue(Customer.objects.filter(pk=stale.pk).exists())
        self.cleanup(only=False)
        self.assertFalse(Service.objects.filter(pk=service.pk).exists())
        self.assertFalse(Customer.objects.filter(pk=stale.pk).exists())

    def test_expiry(self) -> None:
        self.pending(13)
        self.customer.origin = PAYMENTS_ORIGIN
        self.customer.save(update_fields=["origin"])
        for days, backend in enumerate(("card", "bitcoin", "gpay", "apay"), 14):
            with (
                self.subTest(backend=backend),
                patch.object(
                    ThePay2Card, "request", return_value={"state": "expired"}
                ) as request,
            ):
                payment = self.pending(
                    days, backend=f"thepay2-{backend}", details={"existing": True}
                )
                preview = self.cleanup(apply=False)
                request.assert_called_once_with("get", f"payments/{payment.pk}")
                self.assertIn(
                    f"thepay2-{backend} / Reject (expired): 1", preview.splitlines()
                )
                self.assertNotIn(str(payment.pk), preview)
                payment.refresh_from_db()
                self.assertEqual(payment.state, Payment.PENDING)
                self.cleanup()
                self.cleanup()
                self.assertEqual(request.call_count, 2)
                payment.refresh_from_db()
                self.assertEqual(payment.state, Payment.REJECTED)
                self.assertEqual(
                    payment.details, {"existing": True, "reject_reason": "expired"}
                )
        self.assertFalse(mail.outbox)
        self.assertFalse(Invoice.objects.exists())

    def test_provider_states(self) -> None:
        for state in (
            "cancelled",
            "error",
            "preauth_expired",
            "waiting_for_payment",
            "paid",
            "refunded",
            "unknown",
            "not_found",
        ):
            with (
                self.subTest(state=state),
                patch.object(
                    ThePay2Card, "request", return_value={"state": state}
                ) as request,
                patch("sentry_sdk.capture_message") as capture,
            ):
                payment = self.pending()
                if state == "not_found":
                    request.side_effect = PaymentError("missing", status_code=404)
                with self.captureOnCommitCallbacks(execute=True):
                    self.cleanup()
                    self.cleanup()
                payment.refresh_from_db()
                if state in {"cancelled", "error", "preauth_expired"}:
                    self.assertEqual(payment.state, Payment.REJECTED)
                    self.assertEqual(
                        payment.details["reject_reason"],
                        {
                            "error": "Payment error",
                            "cancelled": "Payment cancelled",
                        }.get(state, state),
                    )
                else:
                    self.assertEqual(payment.state, Payment.PENDING)
                    if state == "waiting_for_payment":
                        self.assertEqual(payment.details, {})
                        payment.delete()
                    else:
                        capture.assert_called_once()
                        self.assertEqual(payment.details["cleanup_review"], state)
                        request.assert_called_once()
        self.assertFalse(Invoice.objects.exists())
        self.assertFalse(mail.outbox)

    def test_concurrent_settlement(self) -> None:
        payment = self.pending()

        def during_lookup(*args: object) -> dict[str, str]:
            Payment.objects.filter(pk=payment.pk).update(state=Payment.ACCEPTED)
            return {"state": "expired"}

        with patch.object(ThePay2Card, "request", side_effect=during_lookup):
            self.assertIn("Changed during cleanup", self.cleanup())
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.ACCEPTED)

    def test_outage(self) -> None:
        for _ in range(5):
            self.pending()
        with patch.object(
            ThePay2Card, "request", side_effect=PaymentError("busy", status_code=429)
        ) as request:
            output = self.cleanup(verbosity=2)
            self.assertIn("Deferred or failed checks: 5", output)
            self.assertIn("Inspected: 5", output)
            self.assertEqual(request.call_count, 2)
            self.sleep.assert_called_once_with(60)
            self.assertIn("Provider rate limited: 1", output)
        with patch.object(
            ThePay2Card, "request", side_effect=PaymentError("down", status_code=503)
        ) as request:
            self.cleanup()
            self.assertEqual(request.call_count, 3)
        self.assertEqual(Payment.objects.filter(state=Payment.PENDING).count(), 5)

    def test_recheck(self) -> None:
        payment = self.pending()

        def during_lookup(*args: object) -> dict[str, str]:
            ThePayNotification.enqueue(payment.pk)
            return {"state": "expired"}

        with patch.object(ThePay2Card, "request", side_effect=during_lookup):
            self.assertIn("Changed during cleanup", self.cleanup())
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.PENDING)
        self.assertTrue(ThePayNotification.objects.filter(pk=payment.pk).exists())

    def test_retired_thepay(self) -> None:
        payments = [
            self.pending(900, backend=backend, details={"state": "7"})
            for backend in ("thepay-card", "thepay-bitcoin")
        ]
        with patch.object(ThePay2Card, "request") as request:
            preview = self.cleanup(apply=False)
            self.assertIn("Retired ThePay expiry: 2", preview)
            self.assertIn("Provider rejection: 0", preview)
            self.assertEqual(Payment.objects.filter(state=Payment.PENDING).count(), 2)
            result = self.cleanup(verbosity=2)
            for payment in payments:
                self.assertIn(
                    f"{payment.backend} / Expire retired ThePay attempt: 1", result
                )
                payment.refresh_from_db()
                self.assertEqual(payment.state, Payment.REJECTED)
                self.assertEqual(
                    payment.details, {"state": "7", "reject_reason": "expired"}
                )
            self.assertIn("Inspected: 0", self.cleanup())
            request.assert_not_called()
        self.assertFalse(mail.outbox)
        self.assertFalse(Invoice.objects.exists())

    def test_retired_protections(self) -> None:
        for details in (
            {"state": 2},
            {"status": "6"},
            {"paymentStatus": "9"},
            {"reject_reason": "Underpaid"},
            {"response": {"state": "paid"}},
            {"settlement_review": {"reason": "refund"}},
        ):
            self.pending(900, backend="thepay-card", details=details)
        self.pending(900, backend="thepay-card", invoice="old")
        self.pending(900, backend="thepay-card", repeat=self.checkout(1))
        ThePayNotification.enqueue(self.pending(900, backend="thepay-card").pk)
        legacy = self.pending(900, backend="thepay-bitcoin")
        self.pending(900, backend="thepay-unknown")
        self.pending(13, backend="thepay-card")
        self.checkout(900, backend="thepay-card")
        with (
            self.settings(PAYMENT_LEGACY_PAYMENT_IDS=(str(legacy.pk),)),
            patch.object(ThePay2Card, "request") as request,
        ):
            output = self.cleanup(verbosity=2)
            request.assert_not_called()
        self.assertIn("Retired ThePay expiry: 0", output)
        self.assertIn("thepay-card / Review settlement: 6", output)
        self.assertIn("Queued notification: 1", output)
        self.assertIn("Legacy access exception: 1", output)
        self.assertFalse(Payment.objects.filter(state=Payment.REJECTED).exists())

    def test_verbose_origins(self) -> None:
        origins = {
            FOSDEM_ORIGIN: "FOSDEM",
            FOST_ORIGIN: "FOST",
            AUTO_ORIGIN: "Automatic",
            HOSTED_ORIGIN: "Hosted",
            PAYMENTS_ORIGIN: "Website",
            "https://example.com/": "Other",
        }
        for origin in origins:
            self.customer = Customer.objects.create(user_id=-1, origin=origin)
            self.checkout()
        output = self.cleanup(apply=False, verbosity=2)
        for label in origins.values():
            self.assertIn(f"{label} / Delete abandoned checkout: 1", output)
        self.assertNotIn("https://example.com/", output)

    def test_verbose_summary(self) -> None:
        self.customer.name = "Sensitive name"
        self.customer.email = "secret@example.com"
        self.customer.save(update_fields=["name", "email"])
        old = self.checkout(365)
        self.checkout(90)
        self.checkout(180)
        self.pending(backend="")
        self.pending(backend="thepay-card")
        self.pending(30, backend="unknown-value")
        self.pending(730, backend="fio-bank")
        self.pending(1825, backend="fio-bank")
        self.pending(14)
        with patch.object(
            ThePay2Card, "request", return_value={"state": "expired"}
        ) as request:
            normal = self.cleanup(apply=False)
            with self.assertNumQueries(1):
                verbose = self.cleanup(apply=False, verbosity=2)
            self.assertEqual(request.call_count, 2)
        self.assertTrue(verbose.startswith(normal))
        self.assertIn("Inspected: 9", normal)
        self.assertIn("Delete: 3", normal)
        self.assertIn("Provider rejection: 1", normal)
        self.assertIn("Retired ThePay expiry: 1", normal)
        self.assertIn("Retain or review: 4", normal)
        self.assertIn("missing-backend / Review missing backend: 1", normal)
        self.assertIn("unknown-backend / Reconcile with provider: 1", normal)
        self.assertNotIn("Hosted /", normal)
        self.assertIn("Hosted / Delete abandoned checkout: 3", verbose)
        self.assertIn("Unstarted at least 365 days old: 1", verbose)
        for label in (
            "14-29 days",
            "30-89 days",
            "90-179 days",
            "180-364 days",
            "1-2 years",
            "2-5 years",
            "5+ years",
        ):
            self.assertIn(label, verbose)
        for value in (
            str(old.pk),
            self.customer.name,
            self.customer.email,
            "unknown-value",
        ):
            self.assertNotIn(value, verbose)

    def test_verbose_renewals(self) -> None:
        parent = self.checkout(1)
        self.pending(repeat=parent, extra={"billing": 42}, invoice="protected")
        self.pending(repeat=parent)
        self.customer = Customer.objects.create(user_id=-1, origin=PAYMENTS_ORIGIN)
        for key in ("subscription", "donation_service"):
            self.pending(
                repeat=parent, details={"recurring_attempt": 1}, extra={key: 1}
            )
        self.pending(repeat=parent, extra={"subscription": 2})
        with patch.object(ThePay2Card, "request") as request:
            result = self.cleanup(verbosity=2)
            request.assert_not_called()
        self.assertIn(
            "Hosted / outside website job / thepay2-card / Hosted / PENDING / 14-29 days: 1",
            result,
        )
        self.assertIn("Website subscription / website job", result)
        self.assertIn("Website donation / website job", result)
        self.assertIn(
            "Unclassified / outside website job / thepay2-card / Website", result
        )
        self.assertIn("Retain or review: 5", result)
        self.assertEqual(Payment.objects.filter(state=Payment.PENDING).count(), 5)

    def test_verbose_invoices(self) -> None:
        def make_invoice(kind: InvoiceKind, **kwargs: Any) -> Invoice:
            return Invoice.objects.create(
                customer=self.customer,
                kind=kind,
                category=ServiceCategory.SHARED,
                **kwargs,
            )

        draft = make_invoice(InvoiceKind.DRAFT)
        final = make_invoice(InvoiceKind.INVOICE, parent=draft)
        paid = make_invoice(InvoiceKind.PROFORMA)
        self.checkout(
            1, draft_invoice=paid, paid_invoice=final, state=Payment.PROCESSED
        )
        for invoice in (
            draft,
            paid,
            make_invoice(InvoiceKind.QUOTE),
            make_invoice(InvoiceKind.INVOICE, fully_credited=True),
            make_invoice(InvoiceKind.INVOICE, uncollectible=True),
            make_invoice(
                InvoiceKind.PROFORMA, due_date=self.now.date() - timedelta(days=2)
            ),
        ):
            self.checkout(draft_invoice=invoice)
        self.checkout(invoice="I-OLD")
        with self.assertNumQueries(1):
            result = self.cleanup(apply=False, verbosity=2)
        for label in (
            "Draft / Superseded",
            "Pro Forma Invoice / Paid through another payment",
            "Quote / Outstanding",
            "Invoice / Credited or corrected",
            "Invoice / Uncollectible",
            "Pro Forma Invoice / Overdue",
            "Historical reference without invoice",
        ):
            self.assertIn(label, result)
        self.assertIn("Retain or review: 6", result)
        self.assertIn("Cancel redundant invoice checkout: 1", result)

    def test_superseded_checkout(self) -> None:
        same = self.checkout(1, extra={"billing": "42", "plan": 1})
        changed = self.checkout(100, extra={"billing": 42, "plan": 2}, recurring="y")
        self.customer = Customer.objects.create(user_id=-1, origin=HOSTED_ORIGIN)
        self.checkout(0, state=Payment.PROCESSED, extra={"billing": 42, "plan": 1})
        with patch.object(ThePay2Card, "request") as request:
            with self.assertNumQueries(2):
                preview = self.cleanup(apply=False, verbosity=2)
            self.assertIn("Cancel superseded checkout: 2", preview)
            self.assertIn("0-13 days", preview)
            self.assertEqual(Payment.objects.filter(state=Payment.NEW).count(), 2)
            result = self.cleanup()
            self.assertIn("Cancel superseded checkout: 2", result)
            self.assertIn("Inspected: 0", self.cleanup())
            request.assert_not_called()
        for payment in (same, changed):
            payment.refresh_from_db()
            self.assertEqual(payment.state, Payment.CANCELLED)
            self.assertEqual(payment.details, {})
        self.assertFalse(mail.outbox)
        self.assertFalse(Invoice.objects.exists())

    def test_supersession_requires_later_hosted_purchase(self) -> None:
        self.checkout(1)
        self.checkout(1, extra={"billing": None})
        self.checkout(1, extra={"billing": True})
        self.checkout(1, extra={"billing": "01"})
        self.checkout(1, extra={"billing": 2})
        self.checkout(1, extra={"billing": 3})
        self.checkout(1, state=Payment.PROCESSED, extra={"billing": "2"})
        self.checkout(2, state=Payment.PROCESSED, extra={"billing": 2})
        self.checkout(0, state=Payment.ACCEPTED, extra={"billing": 3})
        self.checkout(0, state=Payment.PROCESSED, extra={"billing": 1})
        self.checkout(0, state=Payment.PROCESSED)
        self.customer = Customer.objects.create(user_id=-1, origin=PAYMENTS_ORIGIN)
        self.checkout(1, extra={"billing": 1})
        self.checkout(0, state=Payment.PROCESSED, extra={"billing": 3})
        self.assertIn("Inspected: 0", self.cleanup())
        self.assertEqual(Payment.objects.filter(state=Payment.NEW).count(), 7)

    def test_superseded_protected_attempts(self) -> None:
        extra = {"billing": 42}
        parent = self.checkout(100, state=Payment.PROCESSED, extra=extra)
        self.checkout(1, repeat=parent, extra=extra)
        self.checkout(1, invoice="INV-42", extra=extra)
        self.checkout(1, extra=extra, backend="thepay2-card")
        self.checkout(1, extra=extra, details={"pay_url": "https://example.com"})
        self.pending(1, extra=extra)
        self.pending(20, backend="fio-bank", extra=extra)
        ThePayNotification.enqueue(self.checkout(1, extra=extra).pk)
        legacy = self.checkout(1, extra=extra)
        self.checkout(0, state=Payment.PROCESSED, extra=extra)
        with (
            self.settings(PAYMENT_LEGACY_PAYMENT_IDS=(str(legacy.pk),)),
            patch.object(ThePay2Card, "request") as request,
        ):
            report = self.cleanup(verbosity=2)
            request.assert_not_called()
        self.assertIn("Later processed Hosted purchase", report)
        self.assertIn("Reconcile recurring attempt", report)
        self.assertIn("Review invoice", report)
        self.assertIn("Retain or review: 8", report)
        self.assertFalse(Payment.objects.filter(state=Payment.CANCELLED).exists())

    def test_supersession_rechecked_under_lock(self) -> None:
        checkout = self.checkout(5, extra={"billing": 42})
        later = self.checkout(1, extra={"billing": 42}, state=Payment.PROCESSED)
        Payment.objects.filter(pk=later.pk).update(extra={"billing": 43})
        self.assertEqual(
            apply_result(checkout, CANCEL, "", self.now, later),
            "Changed during cleanup",
        )
        Payment.objects.filter(pk=later.pk).update(extra={"billing": 42})
        ThePayNotification.enqueue(checkout.pk)
        self.assertEqual(
            apply_result(checkout, CANCEL, "", self.now, later),
            "Changed during cleanup",
        )
        checkout.refresh_from_db()
        self.assertEqual(checkout.state, Payment.NEW)

    def recurring_candidate(self, days: int = 90, **kwargs: Any) -> Payment:
        parent = self.checkout(200, state=Payment.PROCESSED, backend="thepay2-card")
        kwargs.setdefault("extra", {"billing": "42", "plan": 1})
        return self.checkout(days, repeat=parent, backend="thepay2-card", **kwargs)

    def test_recurring_provider_results(self) -> None:
        self.checkout(1, state=Payment.PROCESSED, extra={"billing": 42, "plan": 2})
        closed = (
            ThePay2Card.failed_payment_states
            | ThePay2Card.closed_preauthorization_states
        )
        for previous, state in product(
            (False, True),
            closed
            | {
                "paid",
                "refunded",
                "partially_refunded",
                "not_found",
                "unknown",
                "waiting_for_payment",
            },
        ):
            with (
                self.subTest(previous=previous, state=state),
                patch.object(
                    ThePay2Card, "request", return_value={"state": state}
                ) as request,
            ):
                details = {"cleanup_review": "not_found"} if previous else {}
                attempt = self.recurring_candidate(details=details)
                parent = attempt.repeat_id
                if state == "not_found":
                    request.side_effect = PaymentError("missing", status_code=404)
                preview = self.cleanup(apply=False)
                request.assert_called_once_with("get", f"payments/{attempt.pk}")
                attempt.refresh_from_db()
                self.assertEqual(attempt.state, Payment.NEW)
                self.assertEqual(attempt.details, details)
                result = self.cleanup()
                self.assertIn(f"({state})", preview)
                self.assertIn(f"({state})", result)
                attempt.refresh_from_db()
                self.assertEqual(attempt.repeat_id, parent)
                if state in closed or state == "not_found":
                    self.assertEqual(attempt.details, {})
                    self.assertIn("Cancel stale recurring attempt: 1", result)
                    self.assertEqual(attempt.state, Payment.CANCELLED)
                else:
                    self.assertEqual(attempt.state, Payment.NEW)
                    self.assertEqual(attempt.details, {"cleanup_review": state})
                self.cleanup()
                self.assertEqual(request.call_count, 2)
        self.assertFalse(mail.outbox)
        self.assertFalse(Invoice.objects.exists())

    def test_recurring_same_plan(self) -> None:
        attempt = self.recurring_candidate(91)
        self.checkout(1, state=Payment.PROCESSED, extra=attempt.extra)
        with patch.object(ThePay2Card, "request", return_value={"state": "expired"}):
            self.cleanup()
        attempt.refresh_from_db()
        self.assertEqual(attempt.state, Payment.CANCELLED)

    def test_recurring_exclusions(self) -> None:
        self.checkout(1, state=Payment.PROCESSED, extra={"billing": 42})
        self.recurring_candidate(89)
        self.recurring_candidate(extra={})
        self.recurring_candidate(extra={"billing": "invalid"})
        self.recurring_candidate(extra={"billing": 42, "subscription": 99})
        self.recurring_candidate(details={"recurring_attempt": 1})
        self.recurring_candidate(details={"repeat_response": {"state": "error"}})
        self.recurring_candidate(details={"settlement_review": {"reason": "refund"}})
        self.recurring_candidate(invoice="INV-42")
        self.recurring_candidate(13, state=Payment.PENDING)
        self.checkout(1, repeat=self.recurring_candidate())
        ThePayNotification.enqueue(self.recurring_candidate().pk)
        legacy = self.recurring_candidate()
        self.customer = Customer.objects.create(user_id=-1, origin=PAYMENTS_ORIGIN)
        self.recurring_candidate()
        with (
            self.settings(PAYMENT_LEGACY_PAYMENT_IDS=(str(legacy.pk),)),
            patch.object(ThePay2Card, "request") as request,
        ):
            self.cleanup()
            request.assert_not_called()
        self.assertFalse(Payment.objects.filter(state=Payment.CANCELLED).exists())

    def test_verbose_recurring_exclusions(self) -> None:
        self.checkout(1, state=Payment.PROCESSED, extra={"billing": 42})
        self.recurring_candidate(89)
        self.recurring_candidate(extra={"billing": "invalid"})
        self.recurring_candidate(extra={"billing": "invalid"})
        self.recurring_candidate(details={"repeat_response": {"state": "error"}})
        self.recurring_candidate(
            details={
                "cleanup_review": "not_found",
                "repeat_response": {"state": "error"},
            }
        )
        self.recurring_candidate()
        with patch.object(
            ThePay2Card, "request", return_value={"state": "expired"}
        ) as request:
            normal = self.cleanup(apply=False)
            with self.assertNumQueries(2):
                verbose = self.cleanup(apply=False, verbosity=2)
            self.assertEqual(request.call_count, 2)
        self.assertIn("Reconcile recurring attempt: 4", normal)
        self.assertNotIn("Recurring exclusions", normal)
        self.assertNotIn("Less than 90 days old", normal)
        self.assertIn("Recurring exclusions", verbose)
        self.assertIn("Hosted / Less than 90 days old: 1", verbose)
        self.assertIn("Hosted / Missing Hosted billing or recurring parent: 2", verbose)
        self.assertIn("Hosted / Review initiation evidence: 1", verbose)
        self.assertIn("Hosted / Review ThePay result (not_found): 1", verbose)
        self.assertIn("Cancel stale recurring attempt: 1", verbose)

    def test_recurring_revalidation(self) -> None:
        attempt = self.recurring_candidate()
        other = self.checkout(200, state=Payment.PROCESSED)

        def change_parent(method: str, url: str) -> dict[str, str]:
            Payment.objects.filter(pk=attempt.pk).update(repeat=other)
            return {"state": "expired"}

        def change_billing(method: str, url: str) -> dict[str, str]:
            Payment.objects.filter(pk=attempt.pk).update(extra={"billing": 43})
            return {"state": "expired"}

        for change in (change_parent, change_billing):
            with patch.object(ThePay2Card, "request", side_effect=change):
                self.assertIn("Changed during cleanup", self.cleanup())
                attempt.refresh_from_db()
                self.assertEqual(attempt.state, Payment.NEW)

    def test_recurring_rate_limit(self) -> None:
        self.checkout(1, state=Payment.PROCESSED, extra={"billing": 42, "plan": 1})
        self.recurring_candidate()
        self.recurring_candidate()
        with patch.object(
            ThePay2Card, "request", side_effect=PaymentError("busy", status_code=429)
        ) as request:
            self.assertIn("Deferred or failed checks: 2", self.cleanup())
            self.assertEqual(request.call_count, 2)
        self.assertEqual(Payment.objects.filter(state=Payment.NEW).count(), 2)

    def test_invoice_purchase_groups(self) -> None:
        self.checkout(1, state=Payment.PROCESSED, extra={"billing": 42})
        for billing in (42, 43):
            self.pending(
                100, backend="fio-bank", invoice="old", extra={"billing": billing}
            )
        with self.assertNumQueries(2):
            report = self.cleanup(verbosity=2)
        self.assertIn("Invoices with later Hosted purchase", report)
        self.assertIn("Invoices without later Hosted purchase", report)
        self.assertEqual(
            report.count(
                "Hosted / fio-bank / Historical reference without invoice / 90-179 days: 1"
            ),
            2,
        )
        self.assertEqual(Payment.objects.filter(state=Payment.PENDING).count(), 2)

    def test_provider_pacing(self) -> None:
        self.checkout(1, state=Payment.PROCESSED, extra={"billing": 42})
        self.recurring_candidate()
        self.pending()
        self.pending()
        starts: list[float] = []

        def lookup(method: str, url: str) -> dict[str, str]:
            starts.append(self.elapsed)
            self.advance(0.3 if len(starts) == 1 else 2.0)
            return {"state": "expired"}

        with patch.object(ThePay2Card, "request", side_effect=lookup):
            self.cleanup(apply=False)
        self.assertEqual(starts, [0.0, 1.1, 3.1])
        self.sleep.assert_called_once_with(0.8)

    def test_rate_limit_retry(self) -> None:
        self.checkout(1, state=Payment.PROCESSED, extra={"billing": 42})
        for header, delay in (
            ("7", 7),
            (http_date(self.now.timestamp() + 15), 15),
            ("invalid", 60),
            (None, 60),
            ("0", 1.1),
        ):
            with self.subTest(header=header):
                self.elapsed = 0.0
                attempt = self.recurring_candidate(
                    details={"cleanup_review": "not_found"}
                )
                with patch.object(
                    ThePay2Card,
                    "request",
                    side_effect=[
                        PaymentError("busy", status_code=429, retry_after=header),
                        PaymentError("missing", status_code=404),
                    ],
                ) as request:
                    self.cleanup()
                self.assertEqual(request.call_count, 2)
                self.assertEqual(self.elapsed, delay)
                attempt.refresh_from_db()
                self.assertEqual(attempt.state, Payment.CANCELLED)
                self.assertEqual(attempt.details, {})

    def test_long_retry_keeps_review_flag(self) -> None:
        self.checkout(1, state=Payment.PROCESSED, extra={"billing": 42})
        attempts = [
            self.recurring_candidate(details={"cleanup_review": "not_found"})
            for _ in range(2)
        ]
        with patch.object(
            ThePay2Card,
            "request",
            side_effect=PaymentError("busy", status_code=429, retry_after="121"),
        ) as request:
            result = self.cleanup()
            request.assert_called_once()
            self.sleep.assert_not_called()
        self.assertIn("Provider rate limited: 1", result)
        self.assertIn("Deferred provider checks: 1", result)
        for attempt in attempts:
            attempt.refresh_from_db()
            self.assertEqual(attempt.details, {"cleanup_review": "not_found"})
            self.assertEqual(attempt.state, Payment.NEW)
        with patch.object(
            ThePay2Card, "request", side_effect=PaymentError("missing", status_code=404)
        ):
            self.assertIn("Cancel stale recurring attempt: 2", self.cleanup())

    def test_missing_recheck_notification(self) -> None:
        self.checkout(1, state=Payment.PROCESSED, extra={"billing": 42})
        attempt = self.recurring_candidate(details={"cleanup_review": "not_found"})

        def enqueue(method: str, url: str) -> None:
            ThePayNotification.enqueue(attempt.pk)
            raise PaymentError("missing", status_code=404)

        with patch.object(ThePay2Card, "request", side_effect=enqueue):
            self.assertIn("Changed during cleanup", self.cleanup())
        attempt.refresh_from_db()
        self.assertEqual(attempt.state, Payment.NEW)
        self.assertEqual(attempt.details, {"cleanup_review": "not_found"})

    def test_historical_fio(self) -> None:
        with TemporaryDirectory() as root, self.settings(PAYMENT_FAKTURACE=root):
            directory = Path(root) / "proforma"
            reference = "P202300001"
            payment = self.pending(
                730,
                backend="fio-bank",
                invoice=reference,
                details={"proforma": reference},
            )
            self.assertIn("Historical archive unavailable", self.cleanup())
            directory.mkdir()
            self.assertIn("Historical pro forma missing", self.cleanup())
            document = directory / f"{reference}.ini"
            document.write_text("[invoice]\ncontact=other\n")
            self.assertIn("Conflicting historical customer", self.cleanup())
            document.write_text(f"[invoice]\ncontact=web-{self.customer.pk}\n")
            marker = document.with_suffix(".paid")
            marker.write_text("partial")
            self.assertIn("Historical payment marker found", self.cleanup())
            marker.unlink()
            self.assertIn(
                "Cancel historical bank transfer: 1", self.cleanup(apply=False)
            )
            payment.refresh_from_db()
            self.assertEqual(payment.state, Payment.PENDING)
            self.cleanup()
            payment.refresh_from_db()
            self.assertEqual(payment.state, Payment.CANCELLED)
            self.assertEqual(payment.invoice, reference)
            self.assertEqual(payment.details, {"proforma": reference})
            self.assertIn("Inspected: 0", self.cleanup())

    def test_merged_historical_fio(self) -> None:
        with TemporaryDirectory() as root, self.settings(PAYMENT_FAKTURACE=root):
            directory = Path(root) / "proforma"
            directory.mkdir()
            for number in range(2):
                reference = f"P20230000{number}"
                self.pending(900, backend="fio-bank", invoice=reference)
                document = directory / f"{reference}.ini"
                document.write_text(f"[invoice]\ncontact=web-{self.customer.pk}\n")
                survivor = Customer.objects.create(user_id=-1, origin=HOSTED_ORIGIN)
                with patch("django.db.models.fields.files.FieldFile.save"):
                    survivor.merge(self.customer)
                self.customer = survivor
            with self.assertNumQueries(3):
                preview = self.cleanup(apply=False, verbosity=2)
            self.assertIn(f"{CANCEL_MERGED}: 2", preview)
            marker = document.with_suffix(".paid")
            marker.write_text("partial")
            result = self.cleanup()
            self.assertIn("Historical payment marker found", result)
            self.assertIn(f"{CANCEL_MERGED}: 1", result)
            marker.unlink()
            payment = Payment.objects.get(state=Payment.PENDING)
            survivor.interaction_set.all().delete()
            self.assertEqual(
                apply_result(payment, CANCEL_MERGED, "", self.now),
                "Changed during cleanup",
            )
            self.assertIn("Conflicting historical customer", self.cleanup())
            self.assertEqual(Payment.objects.get(pk=payment.pk).state, Payment.PENDING)

    def test_unverified_historical_customer(self) -> None:
        other = Customer.objects.create(user_id=-1, origin=HOSTED_ORIGIN)
        with TemporaryDirectory() as root, self.settings(PAYMENT_FAKTURACE=root):
            directory = Path(root) / "proforma"
            directory.mkdir()
            for number, (owner, origin, source) in enumerate(
                (
                    (self.customer, Interaction.Origin.MERGE, other.pk),
                    (other, Interaction.Origin.MERGE, 987654),
                    (self.customer, Interaction.Origin.MANUAL_NOTE, 987655),
                    (self.customer, Interaction.Origin.MERGE, "987656"),
                )
            ):
                owner.interaction_set.create(
                    origin=origin, details={"merged_customer_id": source}
                )
                reference = f"P20230000{number}"
                self.pending(900, backend="fio-bank", invoice=reference)
                (directory / f"{reference}.ini").write_text(
                    f"[invoice]\ncontact=web-{source}\n"
                )
            self.assertIn("Conflicting historical customer: 4", self.cleanup())
            self.assertEqual(Payment.objects.filter(state=Payment.PENDING).count(), 4)

    def test_historical_fio_exclusions(self) -> None:
        reference = "P202300001"
        details: dict[str, Any]
        for details in (
            {"proforma": "P202300002"},
            {"transaction": {}},
            {"settlement_review": {"reason": "partial"}},
        ):
            self.pending(900, backend="fio-bank", invoice=reference, details=details)
        self.pending(900, backend="fio-bank", invoice="../unsafe")
        self.pending(729, backend="fio-bank", invoice=reference)
        self.customer = Customer.objects.create(user_id=-1, origin=PAYMENTS_ORIGIN)
        self.pending(900, backend="fio-bank", invoice=reference)
        with patch("weblate_web.payments.cleanup_invoices.archive_status") as check:
            self.cleanup()
            check.assert_not_called()
        self.assertEqual(Payment.objects.filter(state=Payment.PENDING).count(), 6)

    def test_recurring_without_later_purchase(self) -> None:
        attempt = self.recurring_candidate()
        with patch.object(
            ThePay2Card, "request", side_effect=PaymentError("missing", status_code=404)
        ):
            self.cleanup()
        attempt.refresh_from_db()
        self.assertEqual(attempt.state, Payment.CANCELLED)

    def test_pending_hosted_repeat(self) -> None:
        self.recurring_candidate(13, state=Payment.PENDING)
        self.recurring_candidate(
            30, state=Payment.PENDING, details={"repeat_response": {"state": "paid"}}
        )
        for state in (
            "expired",
            "not_found",
            "paid",
            "refunded",
            "waiting_for_confirmation",
        ):
            with (
                self.subTest(state=state),
                patch.object(
                    ThePay2Card, "request", return_value={"state": state}
                ) as request,
            ):
                attempt = self.recurring_candidate(14, state=Payment.PENDING)
                if state == "not_found":
                    request.side_effect = PaymentError("missing", status_code=404)
                self.cleanup()
                request.assert_called_once_with("get", f"payments/{attempt.pk}")
                attempt.refresh_from_db()
                if state == "expired":
                    self.assertEqual(attempt.state, Payment.REJECTED)
                else:
                    self.assertEqual(attempt.state, Payment.PENDING)
                    if state == "waiting_for_confirmation":
                        self.assertEqual(attempt.details, {})
                    else:
                        self.assertEqual(attempt.details["cleanup_review"], state)
        self.assertFalse(Invoice.objects.exists())
        self.assertFalse(mail.outbox)


class InvoiceCleanupTest(CleanupTestCase):
    def overdue_invoice(
        self, kind: InvoiceKind, days: int = 90, **kwargs: Any
    ) -> Invoice:
        return Invoice.objects.create(
            customer=self.customer,
            kind=kind,
            category=ServiceCategory.SHARED,
            due_date=self.now.date() - timedelta(days=days),
            **kwargs,
        )

    def test_proforma_thresholds(self) -> None:
        self.checkout(1, state=Payment.PROCESSED, extra={"billing": 42})
        for days, later in product((89, 90, 364, 365), (False, True)):
            with self.subTest(days=days, later=later):
                invoice = self.overdue_invoice(InvoiceKind.PROFORMA, days)
                payment = self.pending(
                    500,
                    backend="fio-bank",
                    draft_invoice=invoice,
                    extra={"billing": 42 if later else 43},
                )
                self.cleanup()
                payment.refresh_from_db()
                if days >= (90 if later else 365):
                    self.assertEqual(payment.state, Payment.CANCELLED)
                    self.assertEqual(
                        payment.details["cleanup_reason"],
                        CANCEL_PROFORMA if later else CANCEL_AGED,
                    )
                else:
                    self.assertEqual(payment.state, Payment.PENDING)

    def test_aged_initial_purchase(self) -> None:
        invoice = self.overdue_invoice(InvoiceKind.PROFORMA, 365)
        payment = self.pending(400, backend="fio-bank", draft_invoice=invoice)
        self.assertIn(f"{CANCEL_AGED}: 1", self.cleanup(apply=False))
        self.assertTrue(unpaid_invoices(Q(pk=invoice.pk)).exists())
        self.cleanup()
        self.assertIn("Inspected: 0", self.cleanup())
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.CANCELLED)
        self.assertTrue(invoice.hosted_checkout_expired)
        self.assertFalse(unpaid_invoices(Q(pk=invoice.pk)).exists())
        for _ in range(2):
            FioBank.reconcile_bank_transfer(
                {
                    "variable_symbol": invoice.number,
                    "amount": Decimal(10),
                    "transaction_id": 46,
                    "date": self.now.date(),
                },
                "EUR",
            )
        self.assertEqual(self.customer.followups.count(), 1)
        self.assertEqual(Payment.objects.count(), 1)

    def test_proforma_revalidation(self) -> None:
        invoice = self.overdue_invoice(InvoiceKind.PROFORMA, 365)
        payment = self.pending(
            400, backend="fio-bank", draft_invoice=invoice, extra={"billing": 42}
        )
        Invoice.objects.filter(pk=invoice.pk).update(
            due_date=self.now.date() - timedelta(days=100)
        )
        self.assertEqual(
            apply_result(payment, CANCEL_AGED, "", self.now), "Changed during cleanup"
        )
        later = self.checkout(1, state=Payment.PROCESSED, extra={"billing": 42})
        Payment.objects.filter(pk=later.pk).update(state=Payment.CANCELLED)
        self.assertEqual(
            apply_result(payment, CANCEL_PROFORMA, "", self.now, later),
            "Changed during cleanup",
        )
        invoice.save(update_fields=["due_date"])
        Payment.objects.filter(pk=payment.pk).update(details={"transaction": {}})
        self.assertEqual(
            apply_result(payment, CANCEL_AGED, "", self.now), "Changed during cleanup"
        )
        self.assertIn("Review settlement", self.cleanup())
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.PENDING)

    def test_aged_proforma_exclusions(self) -> None:
        for extra in (
            {"billing": None},
            {"billing": "malformed"},
            {"hosted_renewal": True},
        ):
            self.pending(
                400,
                backend="fio-bank",
                draft_invoice=self.overdue_invoice(InvoiceKind.PROFORMA, 365),
                extra=extra,
            )
        for invoice in (
            self.overdue_invoice(InvoiceKind.PROFORMA, 365, extra={"billing": 2}),
            self.overdue_invoice(InvoiceKind.PROFORMA, 365, extra={"subscription": 42}),
            self.overdue_invoice(InvoiceKind.PROFORMA, 365, prepaid=True),
            self.overdue_invoice(InvoiceKind.PROFORMA, 365, fully_credited=True),
        ):
            self.pending(
                400, backend="fio-bank", draft_invoice=invoice, extra={"billing": 1}
            )
        original = self.overdue_invoice(InvoiceKind.PROFORMA, 365)
        self.overdue_invoice(InvoiceKind.INVOICE, parent=original)
        self.pending(400, backend="fio-bank", draft_invoice=original)
        self.assertIn("Retain or review: 8", self.cleanup())
        self.assertEqual(Payment.objects.filter(state=Payment.PENDING).count(), 8)

    def test_renewal_evidence(self) -> None:
        Package.objects.create(name="community", price=0)
        service = Service.objects.create(
            customer=self.customer,
            hosted_billing=42,
            hosted_snapshot={"state": "terminated"},
        )
        subscription = Subscription.objects.create(
            service=service,
            package=Package.objects.create(
                name="hosted:10k", price=10, category=ServiceCategory.SHARED
            ),
            expires=self.now - timedelta(days=1),
        )
        other = Service.objects.create(
            customer=Customer.objects.create(origin=HOSTED_ORIGIN, user_id=-1)
        )
        metadata = {"hosted_renewal": True, "service": service.pk, "billing": 42}
        self.checkout(
            400,
            draft_invoice=self.overdue_invoice(InvoiceKind.DRAFT, 365, extra=metadata),
            extra=metadata,
        )
        self.checkout(
            400,
            draft_invoice=self.overdue_invoice(
                InvoiceKind.PROFORMA,
                365,
                extra={"subscription_upgrade": subscription.pk},
            ),
        )
        for extra in (
            {"subscription": subscription.pk},
            {"subscription": "private-package"},
            {"donation_service": other.pk},
            {"subscription": 987654},
            {"donation_service": None},
            {"subscription": True},
            {**metadata, "billing": 43},
            {**metadata, "service": 987654},
            {**metadata, "subscription": subscription.pk},
        ):
            self.checkout(400, extra=extra)
        self.checkout(1, state=Payment.PROCESSED, extra={"billing": 42})
        with self.assertNumQueries(4):
            preview = self.cleanup(apply=False, verbosity=2)
        for label in (
            "Payment and invoice / CRM renewal / Service terminated / Draft / 1-2 years overdue / Later purchase",
            "Invoice / Subscription upgrade / Expired subscription",
            "Payment / Subscription renewal / Expired subscription",
            "Payment / New subscription purchase",
            "Payment / Donation / Customer mismatch",
            "Payment / Subscription renewal / Missing subscription",
            "Payment / Donation / Invalid reference",
            "Payment / Subscription renewal / Invalid reference",
            "Payment / CRM renewal / Billing mismatch",
            "Payment / CRM renewal / Missing service",
            "Payment / Conflicting metadata",
        ):
            self.assertIn(label, preview)
        self.assertNotIn("private-package", preview)
        self.assertNotIn("Hosted renewal evidence", self.cleanup())
        self.assertEqual(Payment.objects.filter(state=Payment.NEW).count(), 11)

    def test_renewal_invoice_status_precedes_overdue_age(self) -> None:
        draft = self.overdue_invoice(InvoiceKind.DRAFT)
        self.overdue_invoice(InvoiceKind.INVOICE, parent=draft)
        paid = self.overdue_invoice(InvoiceKind.INVOICE)
        self.checkout(1, state=Payment.PROCESSED, paid_invoice=paid)
        for invoice in (
            draft,
            paid,
            self.overdue_invoice(InvoiceKind.INVOICE, prepaid=True),
            self.overdue_invoice(InvoiceKind.INVOICE, fully_credited=True),
            self.overdue_invoice(InvoiceKind.INVOICE, uncollectible=True),
            self.overdue_invoice(InvoiceKind.DRAFT, 0),
            self.overdue_invoice(InvoiceKind.DRAFT, -1),
        ):
            self.checkout(draft_invoice=invoice, extra={"subscription": "package"})
        report = self.cleanup(apply=False, verbosity=2)
        for label in (
            "Draft / Superseded",
            "Invoice / Paid through another payment",
            "Invoice / Paid or prepaid",
            "Invoice / Credited or corrected",
            "Invoice / Uncollectible",
            "Draft / Due today",
            "Draft / Outstanding",
        ):
            self.assertIn(
                f"New subscription purchase / {label} / No later purchase", report
            )
        self.assertNotIn("days overdue / No later purchase", report)

    def test_expired_proforma_late_transfer(self) -> None:
        invoice = self.overdue_invoice(InvoiceKind.PROFORMA)
        payment = self.pending(
            120, backend="fio-bank", draft_invoice=invoice, extra={"billing": 42}
        )
        self.assertIn("Review invoice", self.cleanup())
        self.checkout(1, state=Payment.PROCESSED, extra={"billing": "42"})
        self.assertIn("Expire overdue Hosted pro forma: 1", self.cleanup(apply=False))
        self.assertTrue(unpaid_invoices(Q(pk=invoice.pk)).exists())
        self.cleanup()
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.CANCELLED)
        self.assertTrue(invoice.hosted_checkout_expired)
        self.assertIsNone(invoice.get_upcoming_payment_url())
        self.assertFalse(unpaid_invoices(Q(pk=invoice.pk)).exists())
        entry = {
            "variable_symbol": invoice.number,
            "amount": Decimal(10),
            "transaction_id": 45,
            "date": self.now.date(),
        }
        for _ in range(2):
            FioBank.reconcile_bank_transfer(entry, "EUR")
        self.assertEqual(invoice.draft_payment_set.count(), 1)
        self.assertFalse(invoice.paid_payment_set.exists())
        self.assertEqual(self.customer.interaction_set.count(), 1)
        self.assertEqual(self.customer.followups.count(), 1)
        self.assertFalse(mail.outbox)

    def test_expired_proforma_paid_before_late_transfer(self) -> None:
        invoice = self.overdue_invoice(InvoiceKind.PROFORMA)
        invoice.invoiceitem_set.create(description="Hosting", unit_price=Decimal(10))
        self.pending(
            120, backend="fio-bank", draft_invoice=invoice, extra={"billing": 42}
        )
        self.checkout(1, state=Payment.PROCESSED, extra={"billing": 42})
        self.cleanup()
        self.assertTrue(invoice.hosted_checkout_expired)
        final = self.overdue_invoice(InvoiceKind.INVOICE, parent=invoice, prepaid=True)
        paid = self.checkout(
            1, state=Payment.PROCESSED, draft_invoice=invoice, paid_invoice=final
        )
        entry = {
            "variable_symbol": invoice.number,
            "amount": invoice.total_amount,
            "transaction_id": 45,
            "date": self.now.date(),
        }
        for _ in range(2):
            FioBank.reconcile_bank_transfer(entry, "EUR")
        followup = self.customer.followups.get()
        self.assertIn("Duplicate bank transfer", followup.note)
        self.assertEqual(followup.details["existing_payment_id"], str(paid.pk))
        self.assertEqual(invoice.draft_payment_set.count(), 2)
        FioBank.reconcile_bank_transfer({**entry, "transaction_id": 46}, "USD")
        self.assertEqual(
            self.customer.followups.filter(
                note__startswith="Duplicate bank transfer"
            ).count(),
            1,
        )
        self.assertEqual(
            self.customer.followups.filter(
                note__startswith="Unapplied bank transfer"
            ).count(),
            1,
        )

    def test_prepaid_duplicate_requires_processed_payment(self) -> None:
        invoice = self.overdue_invoice(InvoiceKind.INVOICE, prepaid=True)
        pending = self.pending(120, draft_invoice=invoice)
        with patch.object(
            ThePay2Card, "request", return_value={"state": "paid"}
        ) as request:
            self.cleanup()
            request.assert_not_called()
            paid = self.checkout(1, state=Payment.PROCESSED, paid_invoice=invoice)
            self.cleanup()
            self.cleanup()
            request.assert_called_once_with("get", f"payments/{pending.pk}")
        self.assertEqual(
            self.customer.followups.get().details["existing_payment_id"], str(paid.pk)
        )
        pending.refresh_from_db()
        self.assertEqual(pending.state, Payment.PENDING)
        self.assertEqual(pending.details["cleanup_review"], "paid")

    def test_matching_invoice_number(self) -> None:
        invoice = self.overdue_invoice(InvoiceKind.PROFORMA)
        payment = self.pending(900, backend="fio-bank", invoice=invoice.number)
        self.assertIn("Existing invoice found", self.cleanup())
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.PENDING)

    def test_expired_draft(self) -> None:
        invoice = self.overdue_invoice(InvoiceKind.DRAFT)
        self.checkout(100, draft_invoice=invoice)
        self.assertIn("Expire overdue Hosted draft: 1", self.cleanup())
        with self.assertRaises(ValueError):
            invoice.create_payment()
        self.assertFalse(unpaid_invoices(Q(pk=invoice.pk)).exists())
        self.checkout(1, draft_invoice=invoice)
        self.assertTrue(unpaid_invoices(Q(pk=invoice.pk)).exists())

    def test_protected_invoice_checkout(self) -> None:
        for invoice in (
            self.overdue_invoice(InvoiceKind.DRAFT, 89),
            self.overdue_invoice(InvoiceKind.INVOICE),
            self.overdue_invoice(InvoiceKind.DRAFT, extra={"hosted_renewal": True}),
            self.overdue_invoice(InvoiceKind.DRAFT, extra={"subscription_upgrade": 42}),
            self.overdue_invoice(InvoiceKind.DRAFT, fully_credited=True),
            self.overdue_invoice(InvoiceKind.DRAFT, prepaid=True),
        ):
            self.checkout(100, draft_invoice=invoice)
        competing = self.overdue_invoice(InvoiceKind.DRAFT)
        self.checkout(100, draft_invoice=competing)
        self.checkout(1, draft_invoice=competing)
        self.cleanup()
        self.assertFalse(Payment.objects.filter(state=Payment.CANCELLED).exists())

    def test_invoice_provider_check(self) -> None:
        for duplicate, state in product(
            (False, True), ("expired", "paid", "not_found")
        ):
            with (
                self.subTest(duplicate=duplicate, state=state),
                patch.object(
                    ThePay2Card, "request", return_value={"state": state}
                ) as request,
            ):
                kind = InvoiceKind.INVOICE if duplicate else InvoiceKind.DRAFT
                invoice = self.overdue_invoice(kind)
                if duplicate:
                    self.checkout(1, paid_invoice=invoice, state=Payment.PROCESSED)
                payment = self.pending(120, draft_invoice=invoice)
                if state == "not_found":
                    request.side_effect = PaymentError("missing", status_code=404)
                self.cleanup()
                request.assert_called_once_with("get", f"payments/{payment.pk}")
                payment.refresh_from_db()
                if state == "expired":
                    self.assertEqual(payment.state, Payment.CANCELLED)
                else:
                    self.assertEqual(payment.state, Payment.PENDING)
                    self.assertEqual(payment.details["cleanup_review"], state)
                self.assertEqual(
                    invoice.hosted_checkout_expired,
                    not duplicate and state == "expired",
                )
        self.assertFalse(mail.outbox)

        self.assertEqual(self.customer.followups.count(), 1)

    def test_concurrent_invoice_change(self) -> None:
        invoice = self.overdue_invoice(InvoiceKind.DRAFT)
        payment = self.pending(100, draft_invoice=invoice)

        def renew(method: str, url: str) -> dict[str, str]:
            Invoice.objects.filter(pk=invoice.pk).update(due_date=self.now.date())
            return {"state": "expired"}

        with patch.object(ThePay2Card, "request", side_effect=renew):
            self.assertIn("Changed during cleanup", self.cleanup())
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.PENDING)


class ManualReviewTest(CleanupTestCase):
    def cancel(
        self,
        payment: Payment,
        *,
        apply: bool = True,
        reason: str = "Checked bank records",
    ) -> str:
        output = StringIO()
        call_command(
            "cancel_hosted_payment",
            str(payment.pk),
            reason=reason,
            apply=apply,
            stdout=output,
        )
        return output.getvalue()

    def test_manual_cancellation(self) -> None:
        attempt = self.pending(730, backend="")
        self.assertIn("Dry run", self.cancel(attempt, apply=False))
        attempt.refresh_from_db()
        self.assertEqual(attempt.state, Payment.PENDING)
        with self.assertRaises(CommandError):
            self.cancel(attempt, reason="  ")
        self.cancel(attempt)
        attempt.refresh_from_db()
        self.assertEqual(attempt.state, Payment.CANCELLED)
        self.assertEqual(
            attempt.details["manual_cancellation"]["reason"], "Checked bank records"
        )
        self.assertIn("at", attempt.details["manual_cancellation"])
        with self.assertRaises(CommandError):
            self.cancel(attempt)
        self.assertFalse(mail.outbox)

    def test_protected_manual_cancellation(self) -> None:
        queued = self.pending(900, backend="")
        ThePayNotification.enqueue(queued.pk)
        flagged = self.pending(900, backend="")
        self.customer.followups.create(
            follow_up_at=self.now,
            details={"settlement_review_payment": str(flagged.pk)},
        )
        legacy = self.pending(900, backend="")
        attempts = [
            queued,
            flagged,
            legacy,
            self.pending(729, backend=""),
            self.pending(900),
            self.pending(900, backend="", details={"transaction": {}}),
            self.checkout(900, state=Payment.ACCEPTED),
            self.checkout(900, state=Payment.PROCESSED),
            self.pending(900, backend="", invoice="old"),
        ]
        self.customer = Customer.objects.create(user_id=-1, origin=PAYMENTS_ORIGIN)
        attempts.append(self.pending(900, backend=""))
        with self.settings(PAYMENT_LEGACY_PAYMENT_IDS=(str(legacy.pk),)):
            for attempt in attempts:
                with self.subTest(pk=attempt.pk), self.assertRaises(CommandError):
                    self.cancel(attempt)
        self.assertFalse(Payment.objects.filter(state=Payment.CANCELLED).exists())

    def test_review_summary(self) -> None:
        payment = self.pending(
            details={"settlement_review": {"reason": "underpayment"}}
        )
        self.customer.followups.create(
            follow_up_at=self.now,
            details={"settlement_review_payment": str(payment.pk)},
        )
        self.pending(details={"settlement_review": {"reason": "private text"}})
        result = self.cleanup(verbosity=2)
        self.assertIn("thepay2-card / underpayment / CRM follow-up: 1", result)
        self.assertIn("thepay2-card / Other / No CRM follow-up: 1", result)
        self.assertNotIn("private text", result)
        self.assertNotIn(str(payment.pk), result)


@skipUnlessDBFeature("has_select_for_update_nowait")
class ManualCancellationConcurrencyTest(TransactionTestCase):
    def test_customer_and_followups_locked_during_review(self) -> None:
        customer = Customer.objects.create(user_id=-1, origin=HOSTED_ORIGIN)
        followup = customer.followups.create(follow_up_at=timezone.now())
        payment = Payment.objects.create(
            customer=customer, amount=10, state=Payment.PENDING
        )
        Payment.objects.filter(pk=payment.pk).update(
            created=timezone.now() - timedelta(days=800)
        )

        def probe_locks() -> None:
            try:
                for row in (customer, followup):
                    with self.assertRaises(DatabaseError), transaction.atomic():
                        type(row).objects.select_for_update(nowait=True).get(pk=row.pk)
            finally:
                connections.close_all()

        def verify(attempt: Payment, now: datetime) -> bool:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(probe_locks).result(timeout=10)
            return manual_candidate(attempt, now)

        with patch(
            "weblate_web.management.commands.cancel_hosted_payment.manual_candidate",
            side_effect=verify,
        ) as check:
            call_command(
                "cancel_hosted_payment",
                str(payment.pk),
                reason="Checked history",
                apply=True,
                stdout=StringIO(),
            )
            check.assert_called_once()
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.CANCELLED)
