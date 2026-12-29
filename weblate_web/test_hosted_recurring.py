# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
from datetime import timedelta
from importlib import import_module
from io import StringIO
from unittest.mock import Mock, patch

from django.apps import apps
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection
from django.db.models.fields.files import FieldFile
from django.utils import timezone

from weblate_web import hosted_recurring
from weblate_web.crm.models import Interaction
from weblate_web.hosted_checkout import renewal_invoice
from weblate_web.hosted_entitlements import Outcome, deliver
from weblate_web.invoices.models import Discount, Invoice, InvoiceKind
from weblate_web.management.commands.recurring_payments import Command, submit_renewal
from weblate_web.models import (
    HostedEntitlementPublication,
    HostedNoticeArchive,
    HostedRecurringAuthority,
    HostedRenewalAttempt,
    HostedRenewalEvent,
    Service,
    Subscription,
    get_period_delta,
    process_payment,
)
from weblate_web.payments.backends import PaymentError, ThePay2Card
from weblate_web.payments.models import Customer, Payment
from weblate_web.test_hosted_checkout import CheckoutTestCase
from weblate_web.test_hosted_services import post_snapshot


class RecurringTestCase(CheckoutTestCase):
    def setUp(self):
        super().setUp()
        self.user.email = "owner@example.com"
        self.user.save()
        self.enterContext(
            self.settings(
                HOSTED_RECURRING_ALLOWLIST={(self.service.pk, 42)},
                HOSTED_RECURRING_ENABLED=True,
            )
        )

    def sync(self):
        publication = self.acknowledge()
        self.snapshot["recurring_activity"] = {
            "version": 1,
            "service": self.service.pk,
            "subscription": self.sub.pk,
            "revision": publication.revision,
            "has_projects": True,
            "has_project_admin": True,
            "inactive_days": 180,
            "notice_days": 30,
            "findings": {},
            "pending_disable": False,
        }
        self.service.hosted_snapshot_at = timezone.now()
        self.service.save()
        self.row.update(
            payment_mode="external",
            state="active",
            plan=self.snapshot["plan"],
            snapshot_at=self.service.hosted_snapshot_at.isoformat(),
            acknowledged_at=self.service.hosted_snapshot_at.isoformat(),
        )

    def transfer(self, *, apply=True):
        self.data["generated_at"] = timezone.now().isoformat()
        self.path.write_text(json.dumps(self.data))
        output = StringIO()
        try:
            call_command(
                "activate_hosted_recurring",
                hosted_inventory=self.path,
                billing=42,
                service=self.service.pk,
                reason="Test",
                apply=apply,
                format="json",
                stdout=output,
            )
        except CommandError as exc:
            raise CommandError(output.getvalue()) from exc
        self.report = json.loads(output.getvalue())["results"][0]
        return self.report["status"]

    def opt_in(self, package):
        version = self.client.get(self.url).context["version"]
        self.assertEqual(
            self.client.post(
                self.url, {"plan": package.name, "version": version, "authorize": "yes"}
            ).status_code,
            302,
        )
        payment = Payment.objects.get(state=Payment.NEW)
        self.assertEqual(payment.recurring, package.get_repeat())
        payment.backend = "thepay2-card"
        self.sub = self.settle(payment)
        return payment

    def setup_renewal(self):
        self.reserve()
        self.parent = self.opt_in(self.package)
        self.sub.expires = timezone.now() + timedelta(days=2)
        self.sub.save()
        self.sync()
        self.assertEqual(self.transfer(apply=False), "would_activate")
        self.assertFalse(HostedRecurringAuthority.objects.exists())
        self.assertEqual(self.transfer(), "activated")

    def prepare(self):
        prepared = Command.prepare_renewal(self.sub, timezone.now(), None)
        self.assertIsNotNone(prepared)
        return prepared

    def pending_replacement(self):
        version = self.client.get(self.url).context["version"]
        self.client.post(
            self.url,
            {"plan": self.package.name, "version": version, "authorize": "yes"},
        )
        payment = Payment.objects.get(state=Payment.NEW)
        payment.backend = "thepay2-card"
        response = self.client.get(self.url)
        self.assertContains(response, "Withdraw pending consent")
        return payment, response.context["pending_token"]

    def fail_warning(self):
        self.setup_renewal()
        activity = self.snapshot["recurring_activity"]
        assert isinstance(activity, dict)
        activity["findings"] = {"latest_commit": "2020-01-01T00:00:00Z"}
        self.service.save()
        with (
            patch.object(Subscription, "send_notification", side_effect=OSError),
            self.captureOnCommitCallbacks(execute=True),
        ):
            hosted_recurring.check_activity(self.service.pk)
        event = HostedRenewalEvent.objects.get()
        self.assertEqual(event.last_error, "OSError")
        self.assertIsNone(HostedRecurringAuthority.objects.get().disable_at)
        self.assertIsNone(Command.prepare_renewal(self.sub, timezone.now(), None))
        hosted_recurring.retry_notices(timezone.now())
        event.refresh_from_db()
        self.assertEqual(event.failures, 1)
        event.retry_at = timezone.now()
        event.save()
        return event


class RecurringTest(RecurringTestCase):
    def test_existing_monthly(self):
        today = timezone.localdate()
        end = today + timedelta(days=1)
        payment = self.purchase(
            start=(end + timedelta(days=1) - get_period_delta("m")).isoformat(),
            end=end.isoformat(),
            recurring="m",
        )
        Payment.objects.filter(pk=payment.pk).update(backend="thepay2-card")
        self.row["recurring_payment"] = str(payment.pk)
        self.row["references"][str(payment.pk)].append("billing.recurring")
        self.execute("--apply")
        self.activate()
        self.enable()
        self.sub = Subscription.objects.get()
        self.sync()
        self.transfer()
        child, _ = self.prepare()
        self.assertEqual(child.repeat_id, payment.pk)

    def test_settlement(self):
        self.setup_renewal()
        before = self.sub.expires
        with self.settings(HOSTED_CHECKOUT_ENABLED=False):
            child, _ = self.prepare()
            self.assertTrue(hosted_recurring.claim(child))
            self.assertFalse(hosted_recurring.claim(child))
        self.assertNotIn("billing", child.extra)
        self.assertEqual(child.repeat_id, self.parent.pk)
        self.assertIsNone(Command.prepare_renewal(self.sub, timezone.now(), None))
        with self.settings(HOSTED_RECURRING_ENABLED=False):
            renewed = self.settle(child)
        self.assertEqual(renewed.expires, before + get_period_delta("m"))
        self.assertEqual(renewed.payment_id, child.pk)
        self.assertEqual(
            HostedRecurringAuthority.objects.get().source_id, self.parent.pk
        )

    def test_cancel(self):
        self.setup_renewal()
        child, payload = self.prepare()
        with (
            self.settings(
                HOSTED_CHECKOUT_ENABLED=False, HOSTED_RECURRING_ENABLED=False
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            for _ in range(2):
                self.client.post(self.url, {"cancel_renewal": "1"})
        with patch.object(ThePay2Card, "charge_saved_authorization") as charge:
            submit_renewal(child, payload)
            charge.assert_not_called()
        self.assertEqual(self.transfer(), "already_activated")
        self.assertIsNone(HostedRecurringAuthority.objects.get().source_id)
        self.assertEqual(HostedRenewalEvent.objects.count(), 1)
        child.refresh_from_db()
        self.assertEqual(child.state, Payment.CANCELLED)
        self.parent.refresh_from_db()
        self.assertEqual(self.parent.recurring, "m")

    def test_timeout_and_late_success(self):
        self.setup_renewal()
        child, payload = self.prepare()
        with patch.object(
            ThePay2Card,
            "charge_saved_authorization",
            side_effect=PaymentError("timeout"),
        ) as charge:
            with self.assertRaises(PaymentError):
                submit_renewal(child, payload)
            submit_renewal(child, payload)
            charge.assert_called_once()
        self.client.post(self.url, {"cancel_renewal": "1"})
        self.accept(child)
        process_payment(child)
        child.refresh_from_db()
        self.assertEqual(child.state, Payment.ACCEPTED)
        self.assertIn("hosted_checkout_review", child.details)
        self.assertEqual(Subscription.objects.get().expires, self.sub.expires)

    def test_inactive(self):
        self.setup_renewal()
        data = self.snapshot["recurring_activity"]
        assert isinstance(data, dict)
        for key in ("has_projects", "has_project_admin"):
            data[key] = False
            self.service.save()
            self.assertIsNone(Command.prepare_renewal(self.sub, timezone.now(), None))
            data[key] = True
        data["findings"] = {"latest_commit": "2020-01-01T00:00:00Z"}
        self.service.save()
        with self.captureOnCommitCallbacks(execute=True):
            for _ in range(2):
                hosted_recurring.check_activity(self.service.pk)
        self.assertIsNotNone(HostedRecurringAuthority.objects.get().disable_at)
        self.assertEqual(HostedRenewalEvent.objects.count(), 1)
        self.assertIsNone(Command.prepare_renewal(self.sub, timezone.now(), None))
        HostedRecurringAuthority.objects.update(
            disable_at=timezone.now() - timedelta(days=1)
        )
        hosted_recurring.check_activity(self.service.pk)
        self.assertIsNone(HostedRecurringAuthority.objects.get().source_id)

    def test_prepaid_replacement(self):
        self.setup_renewal()
        original = self.sub.expires
        latest = self.opt_in(self.year)
        self.sync()
        self.assertEqual(HostedRecurringAuthority.objects.get().source_id, latest.pk)
        self.assertEqual(self.sub.expires, original + get_period_delta("y"))
        self.assertIsNone(Command.prepare_renewal(self.sub, timezone.now(), None))
        self.settle(self.buy(self.year))
        self.assertIsNone(HostedRecurringAuthority.objects.get().source_id)

    def test_existing_yearly_and_latest_child(self):
        end = timezone.localdate() + timedelta(days=1)
        start = end + timedelta(days=1) - get_period_delta("y")
        parent = self.purchase(
            start=(start - get_period_delta("y")).isoformat(),
            end=(start - timedelta(days=1)).isoformat(),
            period="y",
            plan=2,
            recurring="y",
        )
        latest = self.purchase(
            start=start.isoformat(), end=end.isoformat(), period="y", repeat=parent
        )
        Payment.objects.update(backend="thepay2-card")
        self.row["recurring_payment"] = str(parent.pk)
        self.row["references"][str(parent.pk)].append("billing.recurring")
        self.execute("--apply")
        self.activate()
        self.enable()
        self.sub = Subscription.objects.get()
        self.sync()
        self.transfer()
        record = HostedRecurringAuthority.objects.get()
        self.assertEqual(record.evidence["latest_payment"], str(latest.pk))
        self.customer.discount = Discount.objects.create(
            percents=10, description="Reviewed"
        )
        self.customer.save(update_fields=["discount"])
        self.sub.refresh_from_db()
        child, _ = self.prepare()
        self.assertEqual(child.draft_invoice.get_package(), self.year)
        self.assertEqual(child.repeat_id, parent.pk)
        self.assertEqual(child.amount, hosted_recurring.estimate(self.sub))

    def test_rejection_limit(self):
        self.setup_renewal()
        for number in range(1, 4):
            child, _ = self.prepare()
            self.assertEqual(child.details["recurring_attempt"], number)
            self.assertTrue(hosted_recurring.claim(child))
            backend = ThePay2Card(child)
            backend.failure()
            backend.failure()
            self.assertIsNone(Command.prepare_renewal(self.sub, timezone.now(), None))
            HostedRenewalAttempt.objects.filter(payment=child).update(
                rejected_at=timezone.now() - timedelta(days=1)
            )
        self.assertEqual(
            HostedRenewalEvent.objects.filter(
                key__startswith="payment_failed:"
            ).count(),
            3,
        )
        self.assertIsNone(HostedRecurringAuthority.objects.get().source_id)
        self.assertIsNone(Command.prepare_renewal(self.sub, timezone.now(), None))

    def test_paused_and_stale(self):
        self.setup_renewal()
        configs: tuple[dict[str, object], ...] = (
            {"HOSTED_RECURRING_ENABLED": False},
            {"HOSTED_RECURRING_ALLOWLIST": set()},
        )
        for config in configs:
            with self.settings(**config):
                self.assertIsNone(
                    Command.prepare_renewal(self.sub, timezone.now(), None)
                )
        self.service.hosted_snapshot_at = timezone.now() - timedelta(minutes=16)
        self.service.save()
        self.assertIsNone(Command.prepare_renewal(self.sub, timezone.now(), None))
        self.service.hosted_snapshot_at = timezone.now()
        del self.snapshot["recurring_activity"]
        self.service.save()
        self.assertIsNone(Command.prepare_renewal(self.sub, timezone.now(), None))

    def test_notification_claim_and_recovery(self):
        self.setup_renewal()
        with (
            patch.object(Subscription, "should_notify", return_value=True),
            patch.object(Subscription, "send_notification") as sent,
            self.captureOnCommitCallbacks(execute=True),
        ):
            Command.notify_expiry()
            Command.notify_expiry()
        self.assertEqual(sent.call_count, 2)
        sent.assert_any_call(
            "payment_upcoming",
            audience="customer",
            event_id=HostedRenewalEvent.objects.get().pk,
        )
        data = self.service.hosted_snapshot["recurring_activity"]
        data["findings"] = {"latest_commit": "2020-01-01T00:00:00Z"}
        self.service.save()
        hosted_recurring.check_activity(self.service.pk)
        data["findings"] = {}
        self.service.save()
        hosted_recurring.check_activity(self.service.pk)
        self.assertIsNone(HostedRecurringAuthority.objects.get().disable_at)
        self.prepare()

    def test_unavailable_authorization(self):
        self.setup_renewal()
        child, _ = self.prepare()
        self.assertTrue(hosted_recurring.claim(child))
        backend = ThePay2Card(child)
        response = {"state": "error", "parent": {"recurring_payments_available": False}}
        backend.record_recurring_availability(response, failed=True)
        backend.record_recurring_failure(response)
        backend.failure()
        self.assertIsNone(HostedRecurringAuthority.objects.get().source_id)
        self.parent.refresh_from_db()
        self.assertEqual(self.parent.recurring, "m")

    def test_unsubmitted_restart(self):
        self.setup_renewal()
        child, _ = self.prepare()
        with patch.object(
            ThePay2Card,
            "charge_saved_authorization",
            side_effect=PaymentError("offline"),
        ) as charge:
            Command.handle_subscriptions()
            charge.assert_called_once()
            with patch.object(ThePay2Card, "complete_notification") as lookup:
                Command.handle_subscriptions()
                lookup.assert_called_once()
            charge.assert_called_once()
        child.refresh_from_db()
        self.assertEqual(child.state, Payment.PENDING)

    def test_late_quote_after_restart(self):
        self.setup_renewal()
        child, _ = self.prepare()
        quote = Invoice.objects.create(
            customer=self.customer,
            kind=InvoiceKind.QUOTE,
            category=self.package.category,
            extra={"service": self.service.pk},
        )
        with patch.object(ThePay2Card, "charge_saved_authorization") as charge:
            Command.handle_subscriptions()
            charge.assert_not_called()
        child.refresh_from_db()
        self.assertEqual(child.state, Payment.CANCELLED)
        self.assertTrue(child.hostedrenewalattempt.withdrawn)
        quote.delete()
        retry, _ = self.prepare()
        self.assertEqual(retry.details["recurring_attempt"], 1)

    def test_late_ambiguous_payment(self):
        self.setup_renewal()
        child, payload = self.prepare()
        Payment.objects.create(customer=self.customer, amount=10, state=Payment.PENDING)
        with patch.object(ThePay2Card, "charge_saved_authorization") as charge:
            submit_renewal(child, payload)
            charge.assert_not_called()
        self.assertTrue(child.hostedrenewalattempt.withdrawn)

    def test_late_invoice(self):
        self.setup_renewal()
        child, payload = self.prepare()
        Invoice.objects.create(
            customer=self.customer,
            kind=InvoiceKind.INVOICE,
            category=self.package.category,
            extra={"service": self.service.pk},
        )
        with patch.object(ThePay2Card, "charge_saved_authorization") as charge:
            submit_renewal(child, payload)
            charge.assert_not_called()
        self.assertTrue(child.hostedrenewalattempt.withdrawn)

    def test_closed_preauthorization(self):
        self.setup_renewal()
        child, _ = self.prepare()
        self.assertTrue(hosted_recurring.claim(child))
        with patch.object(
            ThePay2Card, "request", return_value={"state": "preauth_expired"}
        ):
            ThePay2Card(child).complete_notification()
        child.refresh_from_db()
        self.assertEqual(child.state, Payment.REJECTED)
        self.assertIsNotNone(child.hostedrenewalattempt.rejected_at)
        self.assertIsNone(Command.prepare_renewal(self.sub, timezone.now(), None))
        self.assertTrue(
            HostedRenewalEvent.objects.filter(evidence__kind="payment_failed").exists()
        )


class RenewalManagementTest(RecurringTestCase):
    def test_warning_retry_limit(self):
        event = self.fail_warning()
        with patch.object(
            Subscription, "send_notification", side_effect=OSError
        ) as send:
            for days in (2, 4, 7, None):
                now = timezone.now()
                HostedRenewalEvent.objects.filter(pk=event.pk).update(retry_at=now)
                hosted_recurring.retry_notices(now)
                event.refresh_from_db()
                if days:
                    self.assertGreaterEqual(event.retry_at, now + timedelta(days=days))
                else:
                    self.assertIsNone(event.retry_at)
            hosted_recurring.retry_notices(timezone.now())
            self.assertEqual(send.call_count, 4)
        self.assertIsNone(HostedRecurringAuthority.objects.get().disable_at)
        hosted_recurring.deliver_notice(event.pk)
        event.refresh_from_db()
        self.assertIsNotNone(event.delivered)
        self.assertEqual(event.failures, 5)

    def test_no_dispatch_does_not_start_deadline(self):
        event = self.fail_warning()
        with patch("django.core.mail.EmailMultiAlternatives.send", return_value=0):
            hosted_recurring.retry_notices(timezone.now())
        event.refresh_from_db()
        self.assertIsNone(event.customer_sent)
        self.assertEqual(event.failures, 2)
        self.assertIsNone(HostedRecurringAuthority.objects.get().disable_at)

    def test_rejection_then_replacement(self):
        self.setup_renewal()
        boundary = self.sub.expires
        child, _ = self.prepare()
        self.assertTrue(hosted_recurring.claim(child))
        ThePay2Card(child).failure()
        with patch.object(ThePay2Card, "charge_saved_authorization") as charge:
            Command.handle_subscriptions()
            Command.handle_subscriptions()
            charge.assert_not_called()
        self.assertEqual(HostedRenewalAttempt.objects.count(), 1)
        self.opt_in(self.package)
        self.sub.expires = boundary
        self.sub.save()
        self.sync()
        retry, _ = self.prepare()
        self.assertEqual(retry.details["recurring_attempt"], 1)
        self.assertNotEqual(retry.repeat_id, child.repeat_id)

    def test_lifecycle_rechecked(self):
        self.setup_renewal()
        with patch.object(Subscription, "uses_payment_lifecycle", return_value=False):
            self.assertIsNone(Command.prepare_renewal(self.sub, timezone.now(), None))
        child, _ = self.prepare()
        with patch.object(Subscription, "could_be_obsolete", return_value=True):
            self.assertFalse(hosted_recurring.claim(child))
        self.assertTrue(child.hostedrenewalattempt.withdrawn)

    def test_warning_retry(self):
        event = self.fail_warning()
        with patch.object(
            Subscription, "send_notification", side_effect=[None, OSError, None]
        ) as send:
            Command.handle_subscriptions()
            event.refresh_from_db()
            self.assertIsNotNone(event.customer_sent)
            self.assertIsNone(event.delivered)
            self.assertEqual(
                HostedRecurringAuthority.objects.get().disable_at,
                event.customer_sent + timedelta(days=30),
            )
            hosted_recurring.deliver_notice(event.pk)
            hosted_recurring.deliver_notice(event.pk)
            self.assertEqual(send.call_count, 3)
            send.assert_called_with("hosted_inactive", audience="admin")
        event.refresh_from_db()
        self.assertIsNotNone(event.delivered)

    def test_warning_recovery(self):
        event = self.fail_warning()
        activity = self.snapshot["recurring_activity"]
        assert isinstance(activity, dict)
        activity["findings"] = {}
        self.service.save()
        with patch.object(Subscription, "send_notification") as send:
            hosted_recurring.retry_notices(timezone.now())
            send.assert_not_called()
        event.refresh_from_db()
        self.assertIsNotNone(event.superseded)

    def test_warning_replacement(self):
        event = self.fail_warning()
        self.opt_in(self.year)
        event.refresh_from_db()
        self.assertIsNotNone(event.superseded)
        self.assertIsNone(HostedRecurringAuthority.objects.get().disable_at)

    def test_issued_invoice_blocks_renewal(self):
        self.setup_renewal()
        with patch.object(Invoice, "generate_files"):
            renewal_invoice(self.service, self.sub, InvoiceKind.INVOICE, "PO", "")
        self.assertIsNone(Command.prepare_renewal(self.sub, timezone.now(), None))

    def test_draft_blocks_renewal(self):
        self.setup_renewal()
        self.buy(self.year)
        self.assertIsNone(Command.prepare_renewal(self.sub, timezone.now(), None))

    def test_delivery_failure_after_settlement(self):
        self.setup_renewal()
        child, _ = self.prepare()
        self.assertTrue(hosted_recurring.claim(child))
        end = self.settle(child).expires
        with patch(
            "weblate_web.hosted_entitlements.send_snapshot",
            return_value=Outcome("retry", "offline"),
        ):
            deliver(self.service.pk, 42)
        process_payment(child)
        self.assertEqual(Subscription.objects.get().expires, end)
        self.assertEqual(HostedEntitlementPublication.objects.get().attempts, 1)
        self.assertEqual(Payment.objects.filter(repeat=self.parent).count(), 1)

    def test_activation_checks(self):
        self.reserve()
        parent = self.opt_in(self.package)
        self.sync()
        with (
            self.settings(HOSTED_RECURRING_ALLOWLIST=set()),
            self.assertRaisesMessage(CommandError, "not_selected"),
        ):
            self.transfer()
        self.row["recurring_payment"] = str(parent.pk)
        with self.assertRaises(CommandError):
            self.transfer()
        self.row["recurring_payment"] = None
        Payment.objects.filter(pk=parent.pk).update(
            details={"disabled_recurring_period": "m"}
        )
        with self.assertRaisesMessage(CommandError, "invalid_authorization"):
            self.transfer()
        self.assertFalse(HostedRecurringAuthority.objects.exists())

    def test_cancel_before_authorized_replacement_settles(self):
        self.setup_renewal()
        version = self.client.get(self.url).context["version"]
        self.client.post(
            self.url, {"plan": self.year.name, "version": version, "authorize": "yes"}
        )
        payment = Payment.objects.get(state=Payment.NEW)
        payment.backend = "thepay2-card"
        token = self.client.get(self.url).context["disable_token"]
        self.client.post(self.url, {"cancel_renewal": token})
        self.settle(payment)
        self.assertIsNone(HostedRecurringAuthority.objects.get().source_id)

    def test_pending_revocation(self):
        self.reserve()
        payment = self.opt_in(self.package)
        payment.card_info = {"number": "4111111111111234"}
        payment.save()
        self.sync()
        with self.settings(
            HOSTED_RECURRING_ENABLED=False, HOSTED_CHECKOUT_ENABLED=False
        ):
            response = self.client.get(self.url)
            self.assertContains(response, "•••• 1234")
            self.assertNotContains(response, "411111111111")
            token = response.context["pending_token"]
            for _ in range(2):
                self.client.post(self.url, {"cancel_renewal": token})
        self.assertEqual(hosted_recurring.pending_generation(self.service), 1)
        self.transfer()
        record = HostedRecurringAuthority.objects.get()
        self.assertIsNone(record.source_id)
        self.assertEqual(record.evidence["status"], "activated")
        self.assertEqual(record.subscription.expires, self.sub.expires)
        payment.refresh_from_db()
        self.assertEqual(payment.recurring, "m")

    def test_revocation_before_settlement(self):
        self.reserve()
        version = self.client.get(self.url).context["version"]
        self.client.post(
            self.url,
            {"plan": self.package.name, "version": version, "authorize": "yes"},
        )
        payment = Payment.objects.get(state=Payment.NEW)
        token = self.client.get(self.url).context["pending_token"]
        self.assertTrue(token)
        self.client.post(self.url, {"cancel_renewal": token})
        payment.backend = "thepay2-card"
        self.sub = self.settle(payment)
        self.sync()
        self.transfer()
        self.assertIsNone(HostedRecurringAuthority.objects.get().source_id)

    def test_transfer_between_form_and_post(self):
        self.reserve()
        self.opt_in(self.package)
        self.sync()
        token = self.client.get(self.url).context["pending_token"]
        self.transfer()
        self.client.post(self.url, {"cancel_renewal": token})
        self.assertIsNone(HostedRecurringAuthority.objects.get().source_id)

    def test_withdraw_disabled_consent(self):
        self.setup_renewal()
        self.client.post(self.url, {"cancel_renewal": "1"})
        payment, token = self.pending_replacement()
        end = self.sub.expires
        with self.settings(
            HOSTED_RECURRING_ENABLED=False,
            HOSTED_CHECKOUT_ENABLED=False,
            HOSTED_RECURRING_ALLOWLIST=set(),
        ):
            for _ in range(2):
                self.client.post(self.url, {"cancel_renewal": token})
            self.assertNotContains(
                self.client.get(self.url), "Withdraw pending consent"
            )
        self.assertEqual(
            HostedRenewalEvent.objects.filter(key=f"withdrawn:{payment.pk}").count(), 1
        )
        self.sub = self.settle(payment)
        self.assertGreater(self.sub.expires, end)
        self.assertIsNone(HostedRecurringAuthority.objects.get().source_id)
        self.sync()
        fresh = self.opt_in(self.package)
        self.client.post(self.url, {"cancel_renewal": token})
        self.assertEqual(HostedRecurringAuthority.objects.get().source_id, fresh.pk)

    def test_withdraw_replacement(self):
        self.setup_renewal()
        payment, token = self.pending_replacement()
        self.assertContains(
            self.client.get(self.url),
            "Disable automatic renewal and withdraw pending consent",
        )
        self.client.post(self.url, {"cancel_renewal": token})
        self.sub = self.settle(payment)
        self.assertEqual(
            HostedRecurringAuthority.objects.get().source_id, self.parent.pk
        )
        self.assertEqual(self.sub.payment_id, payment.pk)

    def test_generation_validation(self):
        for value in (True, False, None, "1", 1.0, 2):
            self.assertFalse(hosted_recurring.matches_generation(value, 1))
        self.assertTrue(hosted_recurring.matches_generation(0, 0))
        self.assertTrue(hosted_recurring.matches_generation(1, 1))

    def expire(self):
        self.setup_renewal()
        self.sub.expires = timezone.now() - timedelta(hours=1)
        self.sub.save()
        self.sync()

    def assert_expired_notice(self):
        with self.captureOnCommitCallbacks(execute=True):
            Command.notify_expiry()
            Command.notify_expiry()
        event = HostedRenewalEvent.objects.get(evidence__kind="payment_expired")
        self.assertIsNotNone(event.delivered)
        self.assertIsNotNone(event.customer_sent)
        self.assertIsNotNone(event.hostednoticearchive.completed)

    def test_expired_retry_interval(self):
        self.expire()
        child, _ = self.prepare()
        self.assertTrue(hosted_recurring.claim(child))
        hosted_recurring.reminders(self.sub, timezone.now())
        self.assertFalse(HostedRenewalEvent.objects.exists())
        with self.captureOnCommitCallbacks(execute=True):
            ThePay2Card(child).failure()
        self.assertIsNone(Command.prepare_renewal(self.sub, timezone.now(), None))
        self.assertTrue(
            hosted_recurring.chargeable(HostedRecurringAuthority.objects.get())
        )
        self.assert_expired_notice()
        self.assertIsNotNone(
            HostedRenewalEvent.objects.get(
                evidence__kind="payment_failed"
            ).hostednoticearchive.completed
        )

    def test_expired_paid_before_dispatch(self):
        self.expire()
        hosted_recurring.reminders(self.sub, timezone.now())
        event = HostedRenewalEvent.objects.get(evidence__kind="payment_expired")
        self.sub.expires = timezone.now() + timedelta(days=30)
        self.sub.save()
        hosted_recurring.deliver_notice(event.pk)
        event.refresh_from_db()
        self.assertIsNone(event.customer_sent)
        self.assertIsNotNone(event.superseded)

    def test_expired_payment_pending_at_dispatch(self):
        self.expire()
        hosted_recurring.reminders(self.sub, timezone.now())
        event = HostedRenewalEvent.objects.get(evidence__kind="payment_expired")
        self.prepare()
        hosted_recurring.deliver_notice(event.pk)
        event.refresh_from_db()
        self.assertIsNone(event.customer_sent)
        self.assertIsNotNone(event.superseded)

    def test_expired_without_source(self):
        self.expire()
        self.client.post(self.url, {"cancel_renewal": "1"})
        self.assert_expired_notice()

    def test_late_conflicting_link(self):
        self.setup_renewal()
        child, payload = self.prepare()
        other = Service.objects.create(customer=self.customer, hosted_billing=100)
        sub = Subscription.objects.create(
            service=other, package=self.package, expires=self.sub.expires
        )
        sub.past_payments.add(child)
        with patch.object(ThePay2Card, "charge_saved_authorization") as charge:
            submit_renewal(child, payload)
            charge.assert_not_called()
        self.assertTrue(child.hostedrenewalattempt.withdrawn)

    def test_warning_missing_activity(self):
        event = self.fail_warning()
        self.snapshot.pop("recurring_activity")
        self.service.save()
        hosted_recurring.retry_notices(timezone.now())
        event.refresh_from_db()
        self.assertEqual(event.failures, 2)
        self.assertIsNone(event.superseded)
        self.assertIsNone(event.customer_sent)

    def test_warning_without_projects(self):
        event = self.fail_warning()
        data = self.snapshot["recurring_activity"]
        assert isinstance(data, dict)
        data["has_projects"] = False
        self.service.save()
        hosted_recurring.retry_notices(timezone.now())
        event.refresh_from_db()
        self.assertIsNotNone(event.superseded)
        self.assertEqual(event.failures, 1)

    def test_legacy_warning_repair(self):
        self.setup_renewal()
        record = HostedRecurringAuthority.objects.get()
        deadline = timezone.now() + timedelta(days=30)
        record.disable_at = deadline
        record.save()
        active, obsolete = [
            HostedRenewalEvent.objects.create(
                authority=record,
                key=f"hosted_inactive:{stamp.isoformat()}",
                evidence={"kind": "hosted_inactive"},
                delivered=timezone.now(),
            )
            for stamp in (deadline, timezone.now())
        ]
        migration = import_module("weblate_web.migrations.0071_hosted_notice_archive")
        with self.subTest("legacy"):
            editor = Mock(connection=connection)
            migration.retire_legacy_warnings(apps, editor)
            self.assertEqual(list(hosted_recurring.warnings_for(record)), [active])
            record.disable_at = None
            record.save()
            migration.retire_legacy_warnings(apps, editor)
        self.assertFalse(hosted_recurring.warnings_for(record).exists())
        obsolete.refresh_from_db()
        self.assertIsNotNone(obsolete.delivered)

    def test_signed_activity(self):
        self.setup_renewal()
        response = post_snapshot(
            self.client, **{**self.snapshot, "snapshot_at": timezone.now().isoformat()}
        )
        self.assertEqual(response.status_code, 200)
        self.service.refresh_from_db()
        self.assertIsNotNone(hosted_recurring.activity(self.service, self.sub))
        payload = self.service.hosted_snapshot.copy()
        del payload["recurring_activity"]
        payload.update(payment_ids=[], administrators=[])
        child, request = self.prepare()
        self.assertEqual(
            post_snapshot(
                self.client, **payload, snapshot_at=timezone.now().isoformat()
            ).status_code,
            200,
        )
        self.service.refresh_from_db()
        self.assertIsNone(hosted_recurring.activity(self.service, self.sub))
        with patch.object(ThePay2Card, "charge_saved_authorization") as charge:
            submit_renewal(child, request)
            charge.assert_not_called()
        self.assertTrue(child.hostedrenewalattempt.withdrawn)


class ArchiveTest(RecurringTestCase):
    def archive_failure(self, failure):
        event = self.fail_warning()
        before = len(mail.outbox)
        with failure, self.captureOnCommitCallbacks(execute=True):
            hosted_recurring.retry_notices(timezone.now())
        event.refresh_from_db()
        archive = event.hostednoticearchive
        self.assertEqual(archive.failures, 1)
        self.assertEqual(self.transfer(), "already_activated")
        self.assertEqual(
            self.report["pending_archives"],
            [
                {
                    "id": event.pk,
                    "failures": 1,
                    "error": archive.last_error,
                    "retry_at": archive.retry_at.isoformat(),
                }
            ],
        )
        self.assertEqual(self.report["undelivered_notices"], [])
        self.assertIsNotNone(archive.retry_at)
        self.assertTrue(archive.message)
        self.assertIsNotNone(event.delivered)
        self.assertGreater(len(mail.outbox), before)
        self.assertEqual(
            HostedRecurringAuthority.objects.get().disable_at,
            event.customer_sent + timedelta(days=30),
        )
        count = len(mail.outbox)
        hosted_recurring.deliver_notice(event.pk)
        hosted_recurring.retry_notices(timezone.now())
        self.assertEqual(len(mail.outbox), count)
        return archive

    def merge_archive(self, archive):
        target = Customer.objects.create(user_id=-1, origin=self.customer.origin)
        before = HostedNoticeArchive.objects.values().get(pk=archive.pk)
        authority = HostedRecurringAuthority.objects.get()
        original = self.customer.pk
        count = len(mail.outbox)
        target.merge(self.customer)
        self.assertEqual(
            HostedNoticeArchive.objects.values().get(pk=archive.pk),
            {**before, "customer_id": target.pk},
        )
        self.assertFalse(Customer.objects.filter(pk=original).exists())
        self.service.refresh_from_db()
        self.assertIsNone(hosted_recurring.management(self.service))
        current = HostedRecurringAuthority.objects.get()
        self.assertEqual(current.activation.customer_id, original)
        self.assertEqual(current.evidence, authority.evidence)
        self.assertEqual(current.source_id, authority.source_id)
        with self.assertRaisesRegex(CommandError, "activation_conflict"):
            self.transfer()
        pending = hosted_recurring.archive_status(self.service.pk)
        if archive.completed:
            self.assertEqual(pending, [])
        else:
            self.assertEqual(
                pending,
                [
                    {
                        "event_id": archive.pk,
                        "service_id": self.service.pk,
                        "customer_id": target.pk,
                        "stage": "attachment"
                        if archive.interaction_id
                        else "interaction",
                        "status": "pending" if archive.retry_at else "exhausted",
                        "failures": archive.failures,
                        "last_error": archive.last_error,
                        "retry_at": archive.retry_at,
                        "completed": None,
                    }
                ],
            )
        hosted_recurring.archive_notice(archive.pk)
        archive.refresh_from_db()
        self.assertIsNotNone(archive.completed)
        self.assertEqual(archive.interaction.customer_id, target.pk)
        self.assertEqual(hosted_recurring.archive_status(self.service.pk), [])
        reports = hosted_recurring.archive_status(self.service.pk, event_id=archive.pk)
        self.assertEqual(len(reports), 1)
        status = reports[0]
        self.assertEqual(status["status"], "completed")
        self.assertEqual(status["completed"], archive.completed)
        self.assertIsNone(status["stage"])
        self.assertTrue(archive.interaction.attachment)
        self.assertEqual(len(mail.outbox), count)
        if before["interaction_id"]:
            self.assertEqual(archive.interaction_id, before["interaction_id"])

    def test_merge_completed(self):
        event = self.fail_warning()
        with self.captureOnCommitCallbacks(execute=True):
            hosted_recurring.deliver_notice(event.pk)
        archive = event.hostednoticearchive
        self.assertIsNotNone(archive.completed)
        self.merge_archive(archive)

    def test_merge_before_interaction(self):
        archive = self.archive_failure(
            patch.object(Interaction.objects, "create", side_effect=IntegrityError)
        )
        self.assertIsNone(archive.interaction_id)
        self.merge_archive(archive)

    def test_merge_before_attachment(self):
        archive = self.archive_failure(
            patch.object(FieldFile, "save", side_effect=OSError)
        )
        self.assertIsNotNone(archive.interaction_id)
        self.merge_archive(archive)

    def test_merge_exhausted(self):
        archive = self.archive_failure(
            patch.object(FieldFile, "save", side_effect=OSError)
        )
        with patch.object(FieldFile, "save", side_effect=OSError):
            for _ in range(4):
                hosted_recurring.archive_notice(archive.pk)
        archive.refresh_from_db()
        self.assertIsNone(archive.retry_at)
        self.merge_archive(archive)

    def test_merge_prohibited(self):
        archive = self.archive_failure(
            patch.object(FieldFile, "save", side_effect=OSError)
        )
        target = Customer.objects.create(user_id=-1, origin=self.customer.origin)
        Subscription.objects.create(
            service=Service.objects.create(customer=target),
            package=self.package,
            expires=self.sub.expires,
        )
        with self.assertRaises(ValidationError):
            target.merge(self.customer, confirm_migration=True)
        archive.refresh_from_db()
        self.assertEqual(archive.customer_id, self.customer.pk)
        self.assertEqual(archive.interaction.customer_id, self.customer.pk)
        self.assertIsNotNone(hosted_recurring.management(self.service))

    def test_interaction_retry(self):
        archive = self.archive_failure(
            patch.object(Interaction.objects, "create", side_effect=IntegrityError)
        )
        self.assertIsNone(archive.interaction_id)
        self.assertEqual(archive.last_error, "interaction:IntegrityError")
        count = len(mail.outbox)
        HostedNoticeArchive.objects.update(retry_at=timezone.now())
        hosted_recurring.retry_notices(timezone.now())
        archive.refresh_from_db()
        self.assertIsNotNone(archive.completed)
        self.assertFalse(archive.message)
        self.assertEqual(len(mail.outbox), count)

    def test_missed_archive_callback(self):
        event = self.fail_warning()
        # Simulate exit after the dispatch transaction but before on_commit.
        with self.captureOnCommitCallbacks(execute=False):
            hosted_recurring.deliver_notice(event.pk)
        archive = HostedNoticeArchive.objects.get(pk=event.pk)
        self.assertIsNone(archive.completed)
        self.assertTrue(archive.message)
        count = len(mail.outbox)
        for _ in range(2):
            hosted_recurring.retry_notices(timezone.now())
        archive.refresh_from_db()
        self.assertIsNotNone(archive.completed)
        self.assertEqual(len(mail.outbox), count)

    def test_admin_failure_after_customer_mail(self):
        event = self.fail_warning()
        with (
            patch("weblate_web.models.send_notification", side_effect=OSError),
            self.captureOnCommitCallbacks(execute=True),
        ):
            hosted_recurring.deliver_notice(event.pk)
        event.refresh_from_db()
        self.assertIsNone(event.delivered)
        self.assertIsNotNone(event.hostednoticearchive.completed)
        deadline = HostedRecurringAuthority.objects.get().disable_at
        self.assertEqual(deadline, event.customer_sent + timedelta(days=30))
        with patch.object(Subscription, "send_notification") as sent:
            hosted_recurring.deliver_notice(event.pk)
            hosted_recurring.deliver_notice(event.pk)
            sent.assert_called_once_with("hosted_inactive", audience="admin")
        self.assertEqual(HostedRecurringAuthority.objects.get().disable_at, deadline)

    def test_attachment_retry(self):
        archive = self.archive_failure(
            patch.object(FieldFile, "save", side_effect=OSError)
        )
        self.assertEqual(archive.last_error, "attachment:OSError")
        pk = archive.interaction_id
        self.assertIsNotNone(pk)
        count = len(mail.outbox)
        for _ in range(2):
            hosted_recurring.archive_notice(archive.pk)
        archive.refresh_from_db()
        self.assertEqual(archive.interaction_id, pk)
        self.assertIsNotNone(archive.completed)
        self.assertEqual(len(mail.outbox), count)


class DisableAllTest(RecurringTestCase):
    def disable_after(self, state):
        self.setup_renewal()
        payment, pending = self.pending_replacement()
        token = self.client.get(self.url).context["disable_token"]
        if state is None:
            for _ in range(2):
                self.client.post(self.url, {"cancel_renewal": pending})
        else:
            Payment.objects.filter(pk=payment.pk).update(state=state)
        record = HostedRecurringAuthority.objects.get()
        self.assertEqual(record.source_id, self.parent.pk)
        with self.settings(
            HOSTED_CHECKOUT_ENABLED=False,
            HOSTED_RECURRING_ENABLED=False,
            HOSTED_RECURRING_ALLOWLIST=set(),
        ):
            for _ in range(2):
                response = self.client.post(
                    self.url, {"cancel_renewal": token}, follow=True
                )
                self.assertContains(response, "Automatic renewal is off.")
                self.assertNotContains(response, "Renewal settings have changed.")
        updated = HostedRecurringAuthority.objects.get()
        self.assertIsNone(updated.source_id)
        self.assertEqual(updated.generation, record.generation + 1)
        self.assertEqual(updated.subscription.expires, self.sub.expires)
        if state is None:
            self.settle(payment)
            updated.refresh_from_db()
            self.assertIsNone(updated.source_id)

    def test_rejected(self):
        self.disable_after(Payment.REJECTED)

    def test_cancelled(self):
        self.disable_after(Payment.CANCELLED)

    def test_withdrawn(self):
        self.disable_after(None)

    def test_removed_draft(self):
        self.setup_renewal()
        payment, _ = self.pending_replacement()
        token = self.client.get(self.url).context["disable_token"]
        payment.delete()
        response = self.client.post(
            self.url, {"cancel_renewal": token + "x"}, follow=True
        )
        self.assertContains(response, "Renewal settings have changed.")
        self.assertEqual(
            HostedRecurringAuthority.objects.get().source_id, self.parent.pk
        )
        self.client.post(self.url, {"cancel_renewal": token})
        self.assertIsNone(HostedRecurringAuthority.objects.get().source_id)

    def test_previous_form_after_rejection(self):
        self.setup_renewal()
        payment, pending = self.pending_replacement()
        Payment.objects.filter(pk=payment.pk).update(state=Payment.REJECTED)
        self.client.post(self.url, {"cancel_renewal": f"all:{pending}"})
        self.assertIsNone(HostedRecurringAuthority.objects.get().source_id)

    def test_invalid_token(self):
        self.setup_renewal()
        for token in (
            "all:pending:invalid:1",
            "all:pending:00000000-0000-0000-0000-000000000000:1",
            "all:pending:invalid:2",
        ):
            response = self.client.post(
                self.url, {"cancel_renewal": token}, follow=True
            )
            self.assertContains(response, "Renewal settings have changed.")
        self.assertEqual(
            HostedRecurringAuthority.objects.get().source_id, self.parent.pk
        )

    def test_disable_all_after_settlement(self):
        self.setup_renewal()
        payment, _ = self.pending_replacement()
        token = self.client.get(self.url).context["disable_token"]
        self.sub = self.settle(payment)
        self.client.post(self.url, {"cancel_renewal": token})
        self.assertIsNone(HostedRecurringAuthority.objects.get().source_id)

    def test_stale_pending_form(self):
        self.setup_renewal()
        payment, token = self.pending_replacement()
        both = self.client.get(self.url).context["disable_token"]
        Payment.objects.filter(pk=payment.pk).update(state=Payment.CANCELLED)
        fresh, _ = self.pending_replacement()
        for stale in (token, both):
            response = self.client.post(
                self.url, {"cancel_renewal": stale}, follow=True
            )
            self.assertContains(response, "Renewal settings have changed.")
        self.assertEqual(
            HostedRecurringAuthority.objects.get().source_id, self.parent.pk
        )
        self.settle(fresh)
        self.assertEqual(HostedRecurringAuthority.objects.get().source_id, fresh.pk)
        response = self.client.post(self.url, {"cancel_renewal": both}, follow=True)
        self.assertContains(response, "Renewal settings have changed.")
        self.assertEqual(HostedRecurringAuthority.objects.get().source_id, fresh.pk)
