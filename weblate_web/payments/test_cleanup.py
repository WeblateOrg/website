# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from datetime import timedelta
from io import StringIO
from typing import Any
from unittest.mock import patch

from django.core import mail
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from weblate_web.categories import ServiceCategory
from weblate_web.invoices.models import Invoice, InvoiceKind
from weblate_web.models import Package, Service, Subscription
from weblate_web.utils import FOSDEM_ORIGIN, HOSTED_ORIGIN, PAYMENTS_ORIGIN

from .backends import PaymentError, ThePay2Card
from .models import Customer, Payment, ThePayNotification


class CleanupTest(TestCase):
    def setUp(self) -> None:
        self.now = timezone.now()
        self.customer = Customer.objects.create(user_id=-1, origin=HOSTED_ORIGIN)

    def checkout(self, days: int = 90, **kwargs: Any) -> Payment:
        payment = Payment.objects.create(customer=self.customer, amount=10, **kwargs)
        payment.created = self.now - timedelta(days=days)
        payment.save(update_fields=["created"])
        return payment

    def pending(
        self, days: int = 14, backend: str = "thepay2-card", **kwargs: Any
    ) -> Payment:
        return self.checkout(days, backend=backend, state=Payment.PENDING, **kwargs)

    def cleanup(self, *, apply: bool = True, only: bool = True) -> str:
        stdout = StringIO()
        with patch("django.utils.timezone.now", return_value=self.now):
            call_command(
                "cleanup_services", delete=apply, payments_only=only, stdout=stdout
            )
        return stdout.getvalue()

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
            self.cleanup()
            request.assert_called_once()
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
