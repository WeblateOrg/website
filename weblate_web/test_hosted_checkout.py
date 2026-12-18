# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override

from weblate_web.categories import ServiceCategory
from weblate_web.crm.renewals import reconcile_renewal_follow_ups
from weblate_web.hosted_association import billing_alias, payment_billing_id
from weblate_web.hosted_checkout import authority, renewal_invoice
from weblate_web.hosted_entitlements import Outcome, deliver, refresh
from weblate_web.invoices.models import Discount, Invoice, InvoiceKind
from weblate_web.management.commands.recurring_payments import Command as Renew
from weblate_web.models import (
    ExternalSyncState,
    HostedCheckoutActivation,
    HostedEntitlementPublication,
    HostedReconstruction,
    Package,
    Service,
    Subscription,
    get_period_delta,
    process_payment,
)
from weblate_web.payments.backends import FioBank, HostedPaymentUnavailable
from weblate_web.payments.models import CustomerFollowUp, Payment
from weblate_web.test_hosted_reconstruction import ReconstructionTestCase
from weblate_web.test_hosted_services import post_snapshot


class CheckoutTestCase(ReconstructionTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(override("en"))
        self.user = User.objects.create_user(username="owner")
        self.customer.owners.add(self.user)
        self.client.force_login(self.user)
        self.url = reverse("subscription-hosted", args=[42])
        self.year = Package.objects.create(
            name="hosted:40k",
            price=700,
            category=ServiceCategory.SHARED,
            verbose="Annual 40k",
        )
        self.snapshot.update(
            website_checkout_service=self.service.pk, workspace_name="Sandbox"
        )
        self.service.save(update_fields=["hosted_snapshot"])

    def activate(self, *, apply=True):
        self.data["generated_at"] = timezone.now().isoformat()
        self.path.write_text(json.dumps(self.data))
        output = StringIO()
        call_command(
            "activate_hosted_checkout",
            hosted_inventory=self.path,
            billing=42,
            service=self.service.pk,
            reason="Test",
            apply=apply,
            format="json",
            stdout=output,
        )
        return json.loads(output.getvalue())["results"][0]["status"]

    def enable(self, *others):
        pairs = {
            (service.pk, service.hosted_billing) for service in (self.service, *others)
        }
        self.enterContext(
            self.settings(
                HOSTED_CHECKOUT_ENABLED=True,
                HOSTED_CHECKOUT_ALLOWLIST=pairs,
                HOSTED_ENTITLEMENTS_ENABLED=True,
                HOSTED_ENTITLEMENTS_ALLOWLIST=pairs,
            )
        )

    def reserve(self, *, libre=False, plan="libre"):
        if libre:
            self.data["plans"]["4"] = plan
            self.row.update(plan_id=4, plan=plan, is_libre=True)
            self.snapshot["plan"] = plan
        else:
            self.row["state"] = self.snapshot["state"] = "trial"
        self.service.save(update_fields=["hosted_snapshot"])
        self.assertEqual(self.activate(apply=False), "would_activate")
        self.assertFalse(HostedCheckoutActivation.objects.exists())
        self.assertEqual(self.activate(), "activated")
        self.enable()

    def buy(self, package):
        version = self.client.get(self.url).context.get("version", "")
        response = self.client.post(
            self.url, {"plan": package.name, "version": version}
        )
        self.assertEqual(response.status_code, 302)
        payment = Payment.objects.get(state=Payment.NEW)
        self.assertRedirects(
            response, payment.get_absolute_url(), fetch_redirect_response=False
        )
        self.assertNotIn("billing", payment.extra)
        self.assertFalse(payment.recurring)
        self.assertFalse(payment.hosted_payment_blocked)
        return payment

    def accept(self, payment):
        payment.paid_invoice = payment.draft_invoice.duplicate(
            kind=InvoiceKind.INVOICE, prepaid=True
        )
        payment.state = Payment.ACCEPTED
        payment.save()

    def settle(self, payment):
        self.accept(payment)
        with self.captureOnCommitCallbacks(execute=True):
            process_payment(payment)
            process_payment(payment)
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.PROCESSED)
        return Subscription.operational.get()

    def acknowledge(self):
        refresh(self.service.pk)
        publication = HostedEntitlementPublication.objects.get()
        publication.acknowledged_revision = publication.revision
        publication.status = "acknowledged"
        publication.save()
        self.snapshot.update(
            payment_mode="external", state="active", plan=publication.desired["plan"]
        )
        self.service.save(update_fields=["hosted_snapshot"])
        return publication


class BillingAliasTest(CheckoutTestCase):
    def test_payment_billing_id(self):
        for tag in (42, "42", "042", "0000000042", "４２", "٠4٢"):
            self.assertEqual(payment_billing_id(tag), 42)
            self.assertEqual(billing_alias(tag), None if tag in {42, "42"} else 42)
        for invalid in (
            None,
            True,
            0,
            -1,
            42.0,
            " 42",
            "+42",
            "42.0",
            "²",
            2**31,
            "00000000042",
        ):
            self.assertIsNone(payment_billing_id(invalid))
        self.assertEqual(billing_alias("٠" * 5000 + "42"), 42)
        self.assertIsNone(billing_alias("10000000042"))

    def test_legacy_payment_after_activation(self):
        self.reserve()
        version = self.client.get(self.url).context["version"]
        for state in (Payment.PENDING, Payment.ACCEPTED):
            with self.subTest(state=state):
                legacy = Payment.objects.create(
                    customer=self.customer,
                    amount=70,
                    state=state,
                    extra={"billing": "042"},
                )
                response = self.client.post(
                    self.url, {"plan": self.package.name, "version": version}
                )
                self.assertContains(response, "temporarily unavailable")
                self.assertFalse(Invoice.objects.exists())
                self.assertEqual(Payment.objects.count(), 1)
                legacy.refresh_from_db()
                self.assertEqual(legacy.extra, {"billing": "042"})
                self.assertEqual(legacy.state, state)
                legacy.delete()

    def test_alias_before_initiation(self):
        self.reserve()
        payment = self.buy(self.package)
        other = post_snapshot(self.client, billing=43).json()["customer_id"]
        legacy = Payment.objects.create(
            customer_id=other,
            amount=70,
            state=Payment.PENDING,
            extra={"billing": "043"},
        )
        self.assertFalse(payment.hosted_payment_blocked)
        for tag in ("042", "４２", "٠4٢", "٠" * 5000 + "42"):
            legacy.extra = {"billing": tag}
            legacy.save(update_fields=["extra"])
            self.assertFalse(payment.hosted_payment_blocked)
            with self.assertRaises(HostedPaymentUnavailable):
                FioBank(payment).initiate(None, "", "")
            legacy.refresh_from_db()
            self.assertEqual(legacy.extra, {"billing": tag})
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.NEW)
        self.assertFalse(Subscription.objects.exists())

    def test_merged_alias(self):
        self.merge()
        self.execute("--apply")
        alias = Payment.objects.create(
            customer=self.customer,
            amount=70,
            state=Payment.PROCESSED,
            extra={"billing": "041"},
        )
        with self.assertRaises(CommandError):
            self.activate()
        self.assertFalse(HostedCheckoutActivation.objects.exists())
        alias.delete()
        self.assertEqual(self.activate(), "activated")
        self.enable()
        self.acknowledge()
        payment = self.buy(self.year)
        Payment.objects.create(
            customer=self.customer,
            amount=70,
            state=Payment.ACCEPTED,
            extra={"billing": "040"},
        )
        self.assertFalse(payment.hosted_payment_blocked)
        with self.assertRaises(HostedPaymentUnavailable):
            FioBank(payment).initiate(None, "", "")

    def prepare_payment(self) -> Payment:
        self.reserve()
        self.customer.name = "Checkout owner"
        self.customer.address = "Test 1"
        self.customer.city = "Prague"
        self.customer.postcode = "11000"
        self.customer.country = "CZ"
        self.customer.save()
        return self.buy(self.package)

    def test_alias_after_payment_preview(self):
        payment = self.prepare_payment()
        url = payment.get_absolute_url()
        self.assertContains(self.client.get(url), 'id="pay-fio-bank"')
        legacy = Payment.objects.create(
            customer=self.customer,
            amount=70,
            state=Payment.PENDING,
            extra={"billing": "042"},
        )
        with patch("weblate_web.hosted_checkout.has_billing_alias") as scan:
            for method in (self.client.get, self.client.head):
                self.assertEqual(method(url).status_code, 200)
            scan.assert_not_called()
        with patch.object(FioBank, "perform") as perform:
            response = self.client.post(url, {"method": "fio-bank"})
            perform.assert_not_called()
        self.assertContains(
            response, "This Hosted payment is unavailable. Please contact support."
        )
        self.assertNotContains(response, "Please choose another payment method.")
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.NEW)
        self.assertFalse(payment.backend)
        self.assertFalse(Subscription.objects.exists())
        legacy.refresh_from_db()
        self.assertEqual(legacy.extra, {"billing": "042"})
        self.assertEqual(legacy.state, Payment.PENDING)

    def test_read_only_availability(self):
        payment = self.prepare_payment()
        workspace = uuid4()
        other = Service.objects.create(
            customer=self.customer,
            hosted_billing=43,
            hosted_snapshot_at=timezone.now(),
        )
        other.hosted_snapshot = {
            **self.snapshot,
            "workspace_id": str(workspace),
            "website_checkout_service": other.pk,
        }
        other.save(update_fields=["hosted_snapshot"])
        HostedCheckoutActivation.objects.create(
            service=other,
            billing=43,
            customer_id=self.customer.pk,
            workspace_id=workspace,
            reason="Test",
            evidence=HostedCheckoutActivation.objects.get().evidence,
        )
        self.enable(other)
        with patch("weblate_web.hosted_checkout.has_billing_alias") as scan:
            self.assertEqual(self.service.hosted_checkout_state, "reserved")
            self.assertEqual(other.hosted_checkout_state, "reserved")
            self.assertEqual(self.client.get(reverse("user")).status_code, 200)
            self.assertEqual(self.client.get(self.url).status_code, 200)
            self.assertFalse(payment.hosted_payment_blocked)
            for method in (self.client.get, self.client.head):
                self.assertEqual(method(payment.get_absolute_url()).status_code, 200)
            scan.assert_not_called()

    def test_alias_during_invoice_checkout(self):
        self.reserve()
        sub = self.settle(self.buy(self.year))
        self.acknowledge()
        legacy = Payment.objects.create(
            customer=self.customer,
            amount=70,
            state=Payment.PENDING,
            extra={"billing": "042"},
        )
        with self.assertRaises(ValueError):
            renewal_invoice(self.service, sub, InvoiceKind.QUOTE, "", "")
        legacy.delete()
        with patch.object(Invoice, "generate_files"):
            invoice = renewal_invoice(self.service, sub, InvoiceKind.INVOICE, "", "")
        url = reverse("invoice-pay", args=[invoice.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        Payment.objects.create(
            customer=self.customer,
            amount=70,
            state=Payment.ACCEPTED,
            extra={"billing": "042"},
        )
        self.assertEqual(self.client.post(url).status_code, 404)
        with self.assertRaises(ValueError):
            invoice.create_payment()
        self.assertFalse(invoice.draft_payment_set.exists())

    def test_alias_before_settlement(self):
        self.reserve()
        payment = self.buy(self.package)
        self.accept(payment)
        Payment.objects.create(
            customer=self.customer,
            amount=70,
            state=Payment.PENDING,
            extra={"billing": "042"},
        )
        process_payment(payment)
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.ACCEPTED)
        self.assertIn("hosted_checkout_review", payment.details)
        self.assertFalse(Subscription.objects.exists())


class HostedCheckoutTest(CheckoutTestCase):
    def test_cleanup_preserves_reservation(self):
        self.reserve()
        Service.objects.filter(pk=self.service.pk).update(
            created=timezone.now() - timedelta(days=31)
        )
        call_command("cleanup_services", "--delete", stdout=StringIO())
        self.service.refresh_from_db()
        self.assertTrue(authority(self.service).available)

    def expire_reservation(self):
        self.snapshot.update(state="terminated", paid=False)
        self.service.hosted_snapshot_at = timezone.now()
        self.service.save(update_fields=["hosted_snapshot", "hosted_snapshot_at"])

    def test_initially_terminated_purchase(self):
        self.row.update(state="terminated", paid=False)
        self.snapshot.update(state="terminated", paid=False)
        self.service.save(update_fields=["hosted_snapshot"])
        self.assertEqual(self.activate(), "activated")
        self.enable()
        self.assertEqual(self.settle(self.buy(self.year)).package, self.year)

    def test_expired_trial_purchase(self):
        self.reserve()
        self.expire_reservation()
        self.assertEqual(self.activate(), "already_activated")
        self.assertEqual(
            HostedCheckoutActivation.objects.get().evidence["state"], "trial"
        )
        self.assertEqual(self.settle(self.buy(self.year)).package, self.year)

    def test_trial_expires_during_checkout(self):
        self.reserve()
        payment = self.buy(self.package)
        self.expire_reservation()
        self.assertFalse(payment.hosted_payment_blocked)
        self.assertEqual(self.buy(self.package), payment)
        self.assertEqual(self.settle(payment).package, self.package)

    def test_trial_expires_during_pending_payment(self):
        self.reserve()
        payment = self.buy(self.package)
        payment.state = Payment.PENDING
        payment.save()
        self.expire_reservation()
        self.assertFalse(Subscription.objects.exists())
        self.assertEqual(self.settle(payment).package, self.package)

    def test_libre_cleanup_purchase(self):
        self.reserve(libre=True)
        self.snapshot["state"] = "trial"
        self.service.save(update_fields=["hosted_snapshot"])
        self.assertEqual(self.settle(self.buy(self.year)).package, self.year)

    def test_libre_cleanup_during_payment(self):
        self.reserve(libre=True, plan="libre-2-5m")
        payment = self.buy(self.package)
        self.snapshot["state"] = "trial"
        self.service.save(update_fields=["hosted_snapshot"])
        self.assertEqual(self.buy(self.package), payment)
        payment.state = Payment.PENDING
        payment.save()
        self.expire_reservation()
        self.assertEqual(self.settle(payment).package, self.package)
        self.assertEqual(
            HostedCheckoutActivation.objects.get().evidence["state"], "active"
        )

    def test_trial_cannot_change_to_active(self):
        self.reserve()
        self.snapshot["state"] = "active"
        self.assertFalse(authority(self.service).available)

    def test_expired_libre_requires_unchanged_plan_and_history(self):
        self.reserve(libre=True)
        self.expire_reservation()
        self.assertTrue(authority(self.service).available)
        self.snapshot["plan"] = "40k"
        self.assertFalse(authority(self.service).available)
        self.snapshot["plan"] = "libre"
        Payment.objects.create(
            customer=self.customer,
            amount=70,
            state=Payment.PROCESSED,
            extra={"billing": 42},
        )
        self.assertFalse(authority(self.service).available)

    def test_renewal_waits_for_expiry_reconciliation(self):
        self.reserve()
        sub = self.settle(self.buy(self.package))
        publication = self.acknowledge()
        renewal = self.buy(self.year)
        self.accept(renewal)
        later = sub.expires + timedelta(hours=1)
        with patch("django.utils.timezone.now", return_value=later):
            with self.captureOnCommitCallbacks(execute=True):
                process_payment(renewal)
            publication.refresh_from_db()
            self.assertEqual(publication.desired["state"], "expired")
            self.assertEqual(publication.status, "pending")
            with patch(
                "weblate_web.hosted_entitlements.send_snapshot",
                return_value=Outcome("retry", "timeout"),
            ):
                deliver(self.service.pk, 42)
            call_command("process_payments")
            renewal.refresh_from_db()
            self.assertEqual(renewal.state, Payment.ACCEPTED)
            self.assertNotIn("hosted_checkout_review", renewal.details)
            self.assertEqual(
                renewal.details["hosted_checkout_retry"], "entitlement_sync"
            )
            self.assertEqual(Subscription.objects.get().expires, sub.expires)
            publication.refresh_from_db()
            publication.next_attempt = later
            publication.save()
            with patch(
                "weblate_web.hosted_entitlements.send_snapshot",
                return_value=Outcome("acknowledged", "applied"),
            ):
                deliver(self.service.pk, 42)
            with self.captureOnCommitCallbacks(execute=True):
                call_command("process_payments")
                process_payment(renewal)
            renewal.refresh_from_db()
            self.assertEqual(renewal.state, Payment.PROCESSED)
            self.assertNotIn("hosted_checkout_retry", renewal.details)
            self.assertEqual(renewal.start, timezone.localdate(sub.expires))
            self.assertEqual(
                Subscription.objects.get().expires, sub.expires + get_period_delta("y")
            )
            publication.refresh_from_db()
            self.assertEqual(publication.desired["state"], "active")

    def test_failed_publication_waits_until_acknowledged(self):
        self.reserve()
        self.settle(self.buy(self.package))
        publication = self.acknowledge()
        renewal = self.buy(self.year)
        renewal.backend = "fio-bank"
        self.accept(renewal)
        publication.status = "failed"
        publication.save()
        response = self.client.get(reverse("payment-complete", args=[renewal.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertIn(
            "Your payment was received and is awaiting processing.",
            [str(message) for message in get_messages(response.wsgi_request)],
        )
        publication.status = "acknowledged"
        publication.acknowledged_revision = publication.revision - 1
        publication.save()
        call_command("process_payments")
        renewal.refresh_from_db()
        self.assertEqual(renewal.state, Payment.ACCEPTED)
        self.assertIn("hosted_checkout_retry", renewal.details)
        self.acknowledge()
        call_command("process_payments")
        renewal.refresh_from_db()
        self.assertEqual(renewal.state, Payment.PROCESSED)

    def test_conflict_after_retry_requires_review(self):
        self.reserve()
        self.settle(self.buy(self.package))
        publication = self.acknowledge()
        renewal = self.buy(self.year)
        self.accept(renewal)
        publication.status = "pending"
        publication.save()
        process_payment(renewal)
        renewal.refresh_from_db()
        self.assertIn("hosted_checkout_retry", renewal.details)
        publication.status = "conflict"
        publication.save()
        process_payment(renewal)
        self.acknowledge()
        call_command("process_payments")
        renewal.refresh_from_db()
        self.assertEqual(renewal.state, Payment.ACCEPTED)
        self.assertNotIn("hosted_checkout_retry", renewal.details)
        self.assertIn("hosted_checkout_review", renewal.details)

    def test_pending_publication_does_not_hide_conflicts(self):
        self.reserve()
        self.settle(self.buy(self.package))
        publication = self.acknowledge()
        renewal = self.buy(self.year)
        self.accept(renewal)
        publication.status = "pending"
        publication.save()
        renewal.amount += 1
        renewal.save()
        process_payment(renewal)
        renewal.refresh_from_db()
        self.assertIn("hosted_checkout_review", renewal.details)
        self.assertNotIn("hosted_checkout_retry", renewal.details)

    def test_renewal_waits_for_scheduled_plan_snapshot(self):
        self.reserve()
        sub = self.settle(self.buy(self.package))
        self.acknowledge()
        smaller = Package.objects.create(
            name="hosted:10k-m", price=40, category=ServiceCategory.SHARED
        )
        self.settle(self.buy(smaller))
        self.acknowledge()
        renewal = self.buy(smaller)
        self.accept(renewal)
        with patch(
            "django.utils.timezone.now", return_value=sub.expires + timedelta(hours=1)
        ):
            publication = self.acknowledge()
            self.snapshot["plan"] = "40k"
            self.service.save(update_fields=["hosted_snapshot"])
            process_payment(renewal)
            renewal.refresh_from_db()
            self.assertIn("hosted_checkout_retry", renewal.details)
            self.snapshot["plan"] = publication.desired["plan"]
            self.service.save(update_fields=["hosted_snapshot"])
            call_command("process_payments")
            renewal.refresh_from_db()
            self.assertEqual(renewal.state, Payment.PROCESSED)

    def test_trial(self):
        self.reserve()
        response = self.client.get(self.url)
        self.assertContains(response, "Sandbox")
        self.assertContains(
            response,
            f'aria-describedby="offer-{self.package.pk} price-{self.package.pk}"',
        )
        self.assertContains(response, f'id="price-{self.package.pk}"')
        payment = self.buy(self.package)
        self.assertEqual(self.buy(self.package), payment)
        self.assertEqual(Invoice.objects.count(), 1)
        self.assertFalse(Subscription.objects.exists())
        self.assertFalse(HostedEntitlementPublication.objects.exists())
        sub = self.settle(payment)
        self.assertFalse(sub.uses_payment_lifecycle())
        self.assertEqual(sub.expires, sub.hosted_starts_at + get_period_delta("m"))
        self.assertEqual(HostedEntitlementPublication.objects.get().status, "pending")
        self.assertFalse(authority(self.service).available)
        self.acknowledge()
        renewal = self.buy(self.year)
        renewed = self.settle(renewal)
        self.assertEqual(renewed.pk, sub.pk)
        self.assertEqual(renewed.expires, sub.expires + get_period_delta("y"))
        self.assertEqual(renewed.package, self.year)
        self.assertIn(payment, renewed.past_payments.all())

    def test_libre_and_pause(self):
        self.reserve(libre=True)
        with self.settings(HOSTED_CHECKOUT_ALLOWLIST={(self.service.pk, 43)}):
            self.assertContains(self.client.get(self.url), "temporarily unavailable")
        payment = self.buy(self.year)
        with self.settings(HOSTED_CHECKOUT_ENABLED=False):
            self.assertTrue(payment.hosted_payment_blocked)
            sub = self.settle(payment)
        self.assertEqual(sub.package, self.year)

    def test_reconstruct(self):
        original = self.purchase()
        with self.assertRaises(CommandError):
            self.activate()
        self.execute("--apply")
        sub = Subscription.objects.get()
        evidence = HostedReconstruction.objects.get().evidence
        self.assertEqual(self.activate(), "activated")
        self.assertEqual(self.activate(), "already_activated")
        self.assertEqual(HostedReconstruction.objects.get().evidence, evidence)
        self.assertEqual(Subscription.operational.get(), sub)
        self.execute("--apply", blocked=True)
        self.enable()
        self.acknowledge()
        self.package.hidden = True
        self.package.save()
        payment = self.buy(self.package)
        renewed = self.settle(payment)
        self.assertGreater(renewed.hosted_starts_at, sub.expires)
        self.assertIn(original, renewed.past_payments.all())

    def test_conflicts(self):
        self.reserve()
        payment = self.buy(self.package)
        self.customer.owners.remove(self.user)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.get(payment.get_absolute_url()).status_code, 403)
        ExternalSyncState.objects.create(key="hosted-deleted-42")
        self.assertTrue(payment.hosted_payment_blocked)
        payment.state = Payment.ACCEPTED
        payment.save()
        call_command("process_payments")
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.ACCEPTED)
        self.assertIn("hosted_checkout_review", payment.details)
        self.assertFalse(Subscription.objects.exists())

    def test_stale_upgrade_draft(self):
        self.reserve()
        self.settle(self.buy(self.package))
        self.acknowledge()
        larger = Package.objects.create(
            name="hosted:160k-m", price=150, category=ServiceCategory.SHARED
        )
        upgrade = self.buy(larger)
        Package.objects.filter(pk=self.package.pk).update(price=80)
        self.assertTrue(upgrade.hosted_payment_blocked)
        # A transfer already accepted at the original price can still settle.
        self.assertEqual(self.settle(upgrade).package, larger)

    def test_upgrade_and_downgrade(self):
        self.reserve()
        sub = self.settle(self.buy(self.package))
        self.acknowledge()
        larger = Package.objects.create(
            name="hosted:160k-m", price=150, category=ServiceCategory.SHARED
        )
        upgrade = self.buy(larger)
        self.assertEqual(upgrade.extra["subscription_upgrade"], sub.pk)
        upgraded = self.settle(upgrade)
        self.assertEqual(upgraded.expires, sub.expires)
        self.acknowledge()
        changed = self.settle(self.buy(self.package))
        self.assertEqual(changed.hostedplanperiod_set.get().until, sub.expires)
        self.assertFalse(changed.can_upgrade_to(larger))
        self.acknowledge()
        self.assertContains(self.client.get(self.url), "applies until")
        prepaid = self.settle(self.buy(self.year))
        self.assertEqual(prepaid.hostedplanperiod_set.get().until, sub.expires)
        self.assertEqual(prepaid.expires, changed.expires + get_period_delta("y"))

    def test_outstanding(self):
        self.purchase()
        self.execute("--apply")
        Invoice.objects.create(
            kind=InvoiceKind.DRAFT,
            category=ServiceCategory.SHARED,
            customer=self.customer,
            extra={"service": self.service.pk},
        )
        with self.assertRaises(CommandError):
            self.activate()
        self.assertFalse(HostedCheckoutActivation.objects.exists())
        self.assertFalse(Subscription.operational.exists())

    def test_delivery_retry(self):
        self.reserve()
        sub = self.settle(self.buy(self.package))
        with patch(
            "weblate_web.hosted_entitlements.send_snapshot",
            return_value=Outcome("retry", "offline"),
        ):
            deliver(self.service.pk, 42)
        publication = HostedEntitlementPublication.objects.get()
        self.assertEqual(publication.desired["subscription"], sub.pk)
        self.assertEqual(publication.attempts, 1)
        self.assertEqual(Subscription.objects.get().expires, sub.expires)

        publication.next_attempt = timezone.now() - timedelta(seconds=1)
        publication.save()
        with patch(
            "weblate_web.hosted_entitlements.send_snapshot",
            return_value=Outcome("acknowledged", "applied"),
        ):
            deliver(self.service.pk, 42)
        publication.refresh_from_db()
        self.assertEqual(publication.acknowledged_revision, 1)

    def test_signed_lock(self):
        for invalid in [True, 0, "42", None]:
            self.assertEqual(
                post_snapshot(
                    self.client, website_checkout_service=invalid
                ).status_code,
                400,
            )
        self.assertEqual(
            post_snapshot(
                self.client,
                website_checkout_service=self.service.pk,
                snapshot_at=timezone.now().isoformat(),
            ).status_code,
            200,
        )
        self.service.refresh_from_db()
        self.assertEqual(
            self.service.hosted_snapshot["website_checkout_service"], self.service.pk
        )
        self.assertTrue(self.service.hosted_renewal_blocked)
        self.assertFalse(authority(self.service).available)

    def test_disabled_and_inconsistent(self):
        self.row["state"] = self.snapshot["state"] = "trial"
        self.service.save(update_fields=["hosted_snapshot"])
        self.activate()
        self.assertContains(self.client.get(self.url), "temporarily unavailable")
        self.enable()
        self.snapshot["website_checkout_service"] = 9999
        self.service.save(update_fields=["hosted_snapshot"])
        response = self.client.post(self.url, {"plan": self.package.name})
        self.assertContains(response, "temporarily unavailable")
        self.assertFalse(Payment.objects.exists())

    def test_cancelled_and_superseded(self):
        self.reserve()
        payment = self.buy(self.package)
        self.assertRedirects(
            self.client.post(self.url, {"cancel_draft": payment.pk}), self.url
        )
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.CANCELLED)
        replacement = self.buy(self.year)
        self.assertFalse(Subscription.objects.exists())
        self.settle(replacement)
        payment.state = Payment.ACCEPTED
        payment.save()
        process_payment(payment)
        payment.refresh_from_db()
        self.assertIn("hosted_checkout_review", payment.details)
        self.assertEqual(Subscription.objects.get().payment, replacement)

    def test_late_bank_transfer(self):
        self.reserve()
        sub = self.settle(self.buy(self.year))
        self.acknowledge()
        with patch.object(Invoice, "generate_files"):
            invoice = renewal_invoice(self.service, sub, InvoiceKind.INVOICE, "PO", "")
        url = reverse("invoice-pay", args=[invoice.pk])
        self.assertContains(self.client.get(self.url), "Pay invoice")
        for method in (self.client.get, self.client.head):
            with (
                CaptureQueriesContext(connection) as queries,
                patch("weblate_web.hosted_checkout.has_billing_alias") as scan,
            ):
                self.assertEqual(method(url).status_code, 200)
                scan.assert_not_called()
            self.assertFalse(any("FOR UPDATE" in query["sql"] for query in queries))
        with self.settings(HOSTED_CHECKOUT_ENABLED=False):
            self.assertEqual(self.client.post(url).status_code, 404)
            payment = FioBank.get_invoice_payment(invoice)
            self.assertFalse(payment.recurring)
            payment.paid_invoice = invoice
            payment.state = Payment.ACCEPTED
            payment.save()
            call_command("process_payments")
        sub.refresh_from_db()
        self.assertEqual(sub.payment, payment)

    def test_nonprofit_correction(self):
        self.purchase()
        path = self.path.with_name("discount.json")
        approval = {
            "service": self.service.pk,
            "billing": 42,
            "customer": self.customer.pk,
            "plan": "40k",
            "current_percent": 0,
            "percent": 50,
        }
        path.write_text(json.dumps([approval]))
        option = f"--discount-approvals={path}"
        self.execute("--apply", option)
        with self.assertRaises(CommandError):
            self.activate()
        self.customer.refresh_from_db()
        self.assertIsNone(self.customer.discount_id)
        self.customer.discount = Discount.objects.create(
            percents=50, description="Reviewed"
        )
        self.customer.save(update_fields=["discount"])
        with self.assertRaises(CommandError):
            self.activate()
        path.write_text(json.dumps([{**approval, "current_percent": 50}]))
        self.execute("--apply", option)
        self.assertEqual(self.execute("--verify")["discount"]["action"], "retain")
        self.assertEqual(self.activate(), "activated")
        self.assertEqual(
            HostedReconstruction.objects.get().evidence["previous_discount_approval"],
            approval,
        )
        self.enable()
        self.acknowledge()
        payment = self.buy(self.package)
        self.assertEqual(payment.draft_invoice.discount, self.customer.discount)

    def test_tampering_and_legacy_routing(self):
        self.reserve()
        payment = self.buy(self.package)
        legacy = Payment.objects.create(
            customer=self.customer,
            state=Payment.ACCEPTED,
            amount=70,
            extra={"billing": 42},
        )
        payment.extra["hosted_billing"] = 43
        payment.state = Payment.ACCEPTED
        payment.save()
        self.assertTrue(payment.hosted_payment_blocked)
        call_command("process_payments")
        payment.refresh_from_db()
        legacy.refresh_from_db()
        self.assertIn("hosted_checkout_review", payment.details)
        self.assertEqual(legacy.state, Payment.ACCEPTED)
        self.assertFalse(legacy.details)
        self.assertFalse(Subscription.objects.exists())

    def test_no_automation(self):
        self.purchase()
        self.execute("--apply")
        self.activate()
        with (
            patch.object(Subscription, "send_notification") as notify,
            patch.object(Payment, "trigger_recurring") as charge,
        ):
            Renew.notify_expiry()
            Renew.handle_subscriptions()
            reconcile_renewal_follow_ups()
        notify.assert_not_called()
        charge.assert_not_called()
        self.assertFalse(Subscription.operational.get().uses_payment_lifecycle())

        self.assertFalse(CustomerFollowUp.objects.exists())

    def test_mixed_customer_and_ambiguous_attempt(self):
        independent = Service.objects.create(customer=self.customer)
        package = Package.objects.create(
            name="basic", category=ServiceCategory.SUPPORT, price=600
        )
        sub = Subscription.objects.create(
            service=independent, package=package, expires=timezone.now()
        )
        attempt = Payment.objects.create(
            customer=self.customer, amount=600, state=Payment.PENDING
        )
        self.purchase()
        self.execute("--apply")
        with self.assertRaises(CommandError):
            self.activate()
        attempt.extra = {"subscription": sub.pk}
        attempt.save()
        self.assertEqual(self.activate(), "activated")
        self.enable()
        self.acknowledge()
        self.buy(self.package)
        sub.refresh_from_db()
        self.assertEqual(sub.package, package)
        self.assertFalse(attempt.hosted_payment_blocked)

    def test_stale_first_purchase_and_workspace_change(self):
        self.reserve()
        version = self.client.get(self.url).context["version"]
        self.settle(self.buy(self.package))
        self.acknowledge()
        response = self.client.post(
            self.url, {"plan": self.package.name, "version": version}
        )
        self.assertContains(response, "Please review the current options")
        self.assertEqual(Payment.objects.count(), 1)
        self.snapshot["workspace_id"] = "00000000-0000-0000-0000-000000000001"
        self.service.save(update_fields=["hosted_snapshot"])
        self.assertEqual(authority(self.service).state, "inconsistent")
        self.assertEqual(refresh(self.service.pk).status, "conflict")
        self.assertContains(self.client.get(self.url), "temporarily unavailable")

    def test_pending_and_hidden(self):
        self.reserve()
        self.package.hidden = True
        self.package.save()
        version = self.client.get(self.url).context["version"]
        self.assertEqual(
            self.client.post(
                self.url, {"plan": self.package.name, "version": version}
            ).status_code,
            404,
        )
        payment = self.buy(self.year)
        payment.state = Payment.PENDING
        payment.save()
        self.assertContains(
            self.client.post(self.url, {"plan": self.year.name, "version": version}),
            "awaiting processing",
        )
        self.assertEqual(Payment.objects.count(), 1)
        self.assertFalse(Subscription.objects.exists())
