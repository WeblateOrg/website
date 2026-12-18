# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from threading import Barrier
from unittest.mock import Mock, patch
from uuid import uuid4

import requests
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.core.management import CommandError, call_command
from django.core.signing import dumps, loads
from django.db import connection, connections, transaction
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from weblate_web.categories import ServiceCategory
from weblate_web.hosted_checkout import checkout_invoice, offers
from weblate_web.hosted_entitlements import (
    Entitlement,
    Outcome,
    calculate_entitlement,
    deliver,
    refresh,
)
from weblate_web.invoices.models import Discount, Invoice, InvoiceKind
from weblate_web.models import (
    HostedCheckoutActivation,
    Package,
    Service,
    Subscription,
    UnprocessablePaymentError,
    process_payment,
    process_subscription,
)
from weblate_web.models import HostedEntitlementPublication as Publication
from weblate_web.payments.models import Customer, Payment
from weblate_web.test_hosted_services import post_snapshot

COMMAND = "reconcile_hosted_entitlements"


class EntitlementTest(TransactionTestCase):  # ruff:ignore[too-many-public-methods]
    def setUp(self) -> None:
        self.customer = Customer.objects.create(
            user_id=-1,
            discount=Discount.objects.create(description="Nonprofit", percents=50),
        )
        self.service = Service.objects.create(customer=self.customer, hosted_billing=42)
        self.pk = self.service.pk
        Package.objects.create(name="community", price=0)
        self.package = Package.objects.create(
            name="hosted:40k-m", category=ServiceCategory.SHARED, price=70
        )
        self.now = timezone.now()
        self.until = self.now + timedelta(days=7)
        self.sub = Subscription.objects.create(
            service=self.service, package=self.package, expires=self.until
        )
        self.enterContext(
            self.settings(
                HOSTED_ENTITLEMENTS_ENABLED=True,
                HOSTED_ENTITLEMENTS_ALLOWLIST={(self.pk, 42)},
                HOSTED_ENTITLEMENTS_API="https://example.org/entitlements/",
            )
        )
        self.post = self.enterContext(
            patch("weblate_web.hosted_entitlements.requests.post")
        )
        self.post.return_value = self.ack()

    def ack(self, revision=1, status="applied", **changes):
        response = Mock(status_code=200)
        response.json.return_value = {
            "billing": 42,
            "service": self.pk,
            "revision": revision,
            "status": status,
            **changes,
        }
        return response

    def snapshot(self):
        return loads(
            self.post.call_args.kwargs["data"]["payload"],
            key=settings.PAYMENT_SECRET,
            salt="weblate.hosted.entitlement",
            max_age=300,
        )

    def test_lifecycle(self) -> None:
        payment = Payment.objects.create(
            customer=self.customer, amount=35, recurring="m"
        )
        self.sub.payment = payment
        self.sub.save()
        self.post.assert_not_called()
        payment.recurring = ""
        payment.save()
        self.assertEqual(deliver(self.pk, 42).status, "acknowledged")
        self.assertEqual(self.post.call_args.args[0], settings.HOSTED_ENTITLEMENTS_API)
        self.assertEqual(
            self.snapshot(),
            {
                "billing": 42,
                "service": self.pk,
                "subscription": self.sub.pk,
                "revision": 1,
                "version": 1,
                "state": "active",
                "plan": "40k",
                "paid_until": self.until.isoformat().replace("+00:00", "Z"),
            },
        )
        self.assertEqual(
            calculate_entitlement(self.service, self.until),
            Entitlement(42, self.pk, self.sub.pk, "40k", "expired", self.until),
        )
        self.sub.enabled = False
        self.sub.save(update_fields=["enabled"])
        record = Publication.objects.get()
        self.assertEqual(record.revision, 2)
        self.assertEqual(record.desired["state"], "terminated")
        self.assertIsNone(record.desired["paid_until"])
        self.sub.enabled = True
        self.sub.expires += timedelta(days=30)
        self.sub.save()
        self.assertEqual(Publication.objects.get().revision, 3)
        self.sub.expires = self.now
        self.sub.save(update_fields=["expires"])
        self.assertEqual(Publication.objects.get().desired["state"], "expired")
        replacement = Subscription.objects.create(
            service=self.service, package=self.package, expires=self.until
        )
        record = Publication.objects.get()
        self.assertEqual(record.revision, 5)
        self.assertEqual(record.desired["subscription"], replacement.pk)
        self.assertEqual(record.acknowledged_revision, 1)

    def check_activation(self, subscription: Subscription, revision: int) -> None:
        subscription.refresh_from_db()
        self.assertEqual(subscription.hosted_starts_at, self.until)
        before = self.until - timedelta(microseconds=1)
        with patch("django.utils.timezone.now", return_value=before):
            self.assertEqual(deliver(self.pk, 42).status, "scheduled")
        self.post.assert_not_called()
        self.post.return_value = self.ack(revision)
        with patch("django.utils.timezone.now", return_value=self.until):
            call_command(COMMAND, stdout=StringIO())
        self.assertEqual(self.snapshot()["state"], "active")
        self.assertEqual(self.snapshot()["revision"], revision)
        self.assertEqual(self.snapshot()["subscription"], subscription.pk)
        with patch(
            "django.utils.timezone.now", return_value=self.until + timedelta(seconds=1)
        ):
            self.assertEqual(deliver(self.pk, 42).status, "unchanged")
        self.post.assert_called_once()

    def test_future_purchase(self) -> None:
        self.sub.delete()
        payment = Payment.objects.create(
            customer=self.customer,
            amount=70,
            state=Payment.ACCEPTED,
            extra={
                "subscription": self.package.name,
                "service": self.pk,
                "start_date": self.until.isoformat(),
            },
        )
        purchased = process_subscription(payment)
        self.assertFalse(Publication.objects.exists())
        self.check_activation(purchased, 1)

    def test_future_replacement_preserves_active_purchase(self) -> None:
        refresh(self.pk)
        replacement = Subscription.objects.create(
            service=self.service,
            package=self.package,
            hosted_starts_at=self.until,
            expires=self.until + timedelta(days=30),
        )
        self.assertEqual(Publication.objects.get().revision, 1)
        self.assertEqual(
            calculate_entitlement(self.service, self.now),
            Entitlement(42, self.pk, self.sub.pk, "40k", "active", self.until),
        )
        self.assertEqual(
            calculate_entitlement(self.service, self.until),
            Entitlement(
                42, self.pk, replacement.pk, "40k", "active", replacement.expires
            ),
        )

    def schedule_reactivation(self) -> Subscription:
        invoice = Invoice.objects.create(
            kind=InvoiceKind.DRAFT,
            category=ServiceCategory.SHARED,
            customer=self.customer,
        )
        return process_subscription(
            Payment.objects.create(
                customer=self.customer,
                amount=70,
                state=Payment.ACCEPTED,
                draft_invoice=invoice,
                extra={
                    "subscription": self.sub.pk,
                    "start_date": self.until.isoformat(),
                },
            )
        )

    def test_failed_termination_before_reactivation(self) -> None:
        self.assertEqual(deliver(self.pk, 42).status, "acknowledged")
        self.sub.enabled = False
        self.sub.save(update_fields=["enabled"])
        self.post.return_value = Mock(status_code=503)
        for _ in range(6):
            Publication.objects.update(next_attempt=self.now)
            deliver(self.pk, 42)
        failed = Publication.objects.values().get()
        payload = self.snapshot()
        self.assertEqual(payload["state"], "terminated")
        self.assertEqual(payload["revision"], 2)
        renewed = self.schedule_reactivation()
        self.post.reset_mock()
        for options in ([], ["--dry-run"]):
            output = StringIO()
            with self.assertRaises(CommandError):
                call_command(COMMAND, *options, stdout=output)
            self.assertIn("failed HTTP 503", output.getvalue())
            self.assertEqual(Publication.objects.values().get(), failed)
        self.post.assert_not_called()
        self.post.return_value = self.ack(2)
        call_command(COMMAND, "--retry-failed", stdout=StringIO())
        self.post.assert_called_once()
        self.assertEqual(self.snapshot(), payload)
        self.post.reset_mock()
        self.check_activation(renewed, 3)

    def test_legacy_renewal_after_publication_pause(self) -> None:
        with self.settings(HOSTED_ENTITLEMENTS_ENABLED=False):
            self.assertFalse(self.service.hosted_renewal_blocked)
        self.assertTrue(self.service.hosted_renewal_blocked)
        self.post.side_effect = requests.Timeout
        self.assertEqual(deliver(self.pk, 42).status, "retry")
        with self.settings(HOSTED_ENTITLEMENTS_ALLOWLIST=set()):
            self.assertTrue(self.service.hosted_renewal_blocked)

    def test_future_reactivation(self) -> None:
        self.sub.enabled = False
        self.sub.save(update_fields=["enabled"])
        self.post.return_value = Mock(status_code=503)
        self.assertEqual(deliver(self.pk, 42).status, "retry")
        pending = Publication.objects.values().get()
        renewed = self.schedule_reactivation()
        self.assertEqual(deliver(self.pk, 42, retry_failed=True).status, "pending")
        self.assertEqual(Publication.objects.values().get(), pending)
        Publication.objects.update(next_attempt=self.now)
        self.post.return_value = self.ack()
        self.assertEqual(deliver(self.pk, 42).status, "acknowledged")
        self.assertEqual(self.snapshot()["state"], "terminated")
        self.post.reset_mock()
        self.check_activation(renewed, 2)

    def test_commercial_upgrade_waits_for_downgrade(self) -> None:
        self.sub.package = Package.objects.create(
            name="hosted:160k-m", category=ServiceCategory.SHARED, price=114
        )
        self.sub.save(update_fields=["package"])
        self.schedule_downgrade()
        self.assertFalse(self.sub.can_upgrade_to(self.package))
        self.assertEqual(self.sub.get_upgrade_price(self.package), 0)
        with self.assertRaises(ValueError):
            self.sub.upgrade_without_payment(self.package)
        payment = Payment.objects.create(
            customer=self.customer,
            amount=23,
            state=Payment.ACCEPTED,
            extra={"subscription_upgrade": self.sub.pk, "package": self.package.name},
        )
        with self.assertRaises(UnprocessablePaymentError):
            process_subscription(payment)
        self.assertEqual(Publication.objects.get().desired["plan"], "160k")
        with patch("django.utils.timezone.now", return_value=self.until):
            self.assertTrue(self.sub.can_upgrade_to(self.package))
            self.assertGreater(self.sub.get_upgrade_price(self.package), 0)
            process_subscription(payment)
        self.assertEqual(Publication.objects.get().desired["plan"], "40k")

    def test_conflict_precedes_missing_subscription(self) -> None:
        self.post.return_value = self.ack(status="revision_conflict")
        self.assertEqual(deliver(self.pk, 42).status, "conflict")
        self.sub.delete()
        for dry_run in (True, False):
            output = StringIO()
            with self.assertRaises(CommandError):
                call_command(COMMAND, dry_run=dry_run, stdout=output)
            self.assertIn("conflict revision_conflict", output.getvalue())
        self.post.assert_called_once()

    def test_deferred_changes_and_immediate_upgrade(self) -> None:
        refresh(self.pk)
        boundaries = []
        for name, price in (("hosted:10k-m", 30), ("hosted:basic-m", 26)):
            Package.objects.create(
                name=name, category=ServiceCategory.SHARED, price=price
            )
            boundaries.append(self.sub.expires)
            payment = Payment.objects.create(
                customer=self.customer,
                amount=price,
                state=Payment.ACCEPTED,
                extra={"subscription": name, "service": self.pk},
            )
            self.sub = process_subscription(payment)
        self.assertEqual(Publication.objects.get().revision, 1)
        for when, plan, until in (
            (self.now, "40k", boundaries[0]),
            (boundaries[0], "10k", boundaries[1]),
            (boundaries[1], "basic", self.sub.expires),
        ):
            self.assertEqual(
                calculate_entitlement(self.service, when),
                Entitlement(42, self.pk, self.sub.pk, plan, "active", until),
            )
        self.sub.package = Package.objects.create(
            name="hosted:160k-m", category=ServiceCategory.SHARED, price=100
        )
        self.sub.save(update_fields=["package"])
        self.assertEqual(Publication.objects.get().desired["plan"], "160k")
        self.assertFalse(self.sub.hostedplanperiod_set.exists())

    def schedule_downgrade(self) -> None:
        self.sub.package = Package.objects.create(
            name="hosted:10k-m", category=ServiceCategory.SHARED, price=47
        )
        self.sub.expires += timedelta(days=30)
        self.sub.save(deferred_until=self.until)

    def test_shortened_expiry(self) -> None:
        self.schedule_downgrade()
        corrected = self.until - timedelta(days=1)
        self.sub.expires = corrected
        self.sub.save(update_fields=["expires"])
        for moment, state in ((self.now, "active"), (corrected, "expired")):
            self.assertEqual(
                calculate_entitlement(self.service, moment),
                Entitlement(42, self.pk, self.sub.pk, "40k", state, corrected),
            )

    def test_purchase_at_corrected_boundary(self) -> None:
        self.schedule_downgrade()
        self.sub.expires = self.until
        self.sub.save(update_fields=["expires"])
        package = Package.objects.create(
            name="hosted:basic-m", category=ServiceCategory.SHARED, price=26
        )
        process_subscription(
            Payment.objects.create(
                customer=self.customer,
                amount=26,
                state=Payment.ACCEPTED,
                extra={"subscription": package.name, "service": self.pk},
            )
        )
        self.assertEqual(Publication.objects.get().desired["plan"], "40k")
        self.sub.refresh_from_db()
        self.assertEqual(
            calculate_entitlement(self.service, self.until),
            Entitlement(42, self.pk, self.sub.pk, "basic", "active", self.sub.expires),
        )

    def test_toggle_preserves_schedule_until_fresh_settlement(self) -> None:
        self.schedule_downgrade()
        for enabled, state in (
            (False, "terminated"),
            (True, "active"),
            (False, "terminated"),
        ):
            self.sub.enabled = enabled
            self.sub.save(update_fields=["enabled"])
            self.assertEqual(
                calculate_entitlement(self.service, self.now),
                Entitlement(
                    42,
                    self.pk,
                    self.sub.pk,
                    "40k",
                    state,
                    self.until if enabled else None,
                ),
            )
        process_subscription(
            Payment.objects.create(
                customer=self.customer,
                amount=47,
                state=Payment.ACCEPTED,
                extra={"subscription": self.sub.pk},
            )
        )
        self.assertEqual(Publication.objects.get().desired["plan"], "10k")
        self.assertFalse(self.sub.hostedplanperiod_set.exists())

    def test_historical_and_active_selection(self) -> None:
        other = Subscription.objects.create(
            service=self.service,
            package=self.package,
            expires=self.until,
            enabled=False,
        )
        with self.assertNumQueries(2):
            self.assertEqual(
                calculate_entitlement(self.service, self.now),
                Entitlement(42, self.pk, self.sub.pk, "40k", "active", self.until),
            )
        with self.assertNumQueries(2):
            self.assertEqual(
                calculate_entitlement(self.service, self.until), Outcome("ambiguous")
            )
        other.enabled = True
        other.expires += timedelta(days=2)
        other.save()
        self.assertEqual(
            calculate_entitlement(self.service, self.now), Outcome("ambiguous")
        )

    def test_frequency_change_preserves_scheduled_downgrade(self) -> None:
        refresh(self.pk)
        previous_expiry = self.sub.expires
        self.sub.package = Package.objects.create(
            name="hosted:10k-m", category=ServiceCategory.SHARED, price=47
        )
        self.sub.expires += timedelta(days=30)
        self.sub.save(deferred_until=previous_expiry)
        boundary = self.sub.expires
        self.sub.package = Package.objects.create(
            name="hosted:10k", category=ServiceCategory.SHARED, price=470
        )
        self.sub.expires += timedelta(days=365)
        self.sub.save(deferred_until=boundary)
        self.assertEqual(Publication.objects.get().revision, 1)
        self.assertEqual(
            calculate_entitlement(self.service, previous_expiry),
            Entitlement(42, self.pk, self.sub.pk, "10k", "active", self.sub.expires),
        )

    def test_unsafe_inputs(self) -> None:
        refresh(self.pk)
        dedicated = Package.objects.create(
            name="dedicated", category=ServiceCategory.DEDICATED, price=10
        )
        Subscription.objects.create(
            service=self.service, package=dedicated, expires=self.until
        )
        other = Subscription.objects.create(
            service=self.service, package=self.package, expires=self.until
        )
        self.assertEqual(deliver(self.pk, 42), Outcome("ambiguous"))
        other.delete()
        self.package.name = "hosted:unknown"
        self.package.save(update_fields=["name"])
        self.assertEqual(Publication.objects.get().status, "suspended")
        self.assertEqual(deliver(self.pk, 42).status, "unmapped")
        self.sub.delete()
        self.assertEqual(deliver(self.pk, 42), Outcome("missing"))
        self.assertEqual(Publication.objects.get().revision, 1)
        self.post.assert_not_called()

    def test_known_source_wins_over_inactive_history(self) -> None:
        refresh(self.pk)
        for expires in (
            self.until,
            self.until + timedelta(days=1),
            self.until + timedelta(days=1),
        ):
            Subscription.objects.create(
                service=self.service,
                package=self.package,
                enabled=False,
                expires=expires,
            )
        self.sub.enabled = False
        self.sub.save(update_fields=["enabled"])
        record = Publication.objects.get()
        self.assertEqual(record.desired["subscription"], self.sub.pk)
        self.assertEqual(record.desired["state"], "terminated")
        self.assertEqual(record.revision, 2)
        self.assertEqual(
            calculate_entitlement(self.service, self.now), Outcome("ambiguous")
        )

    def test_disappearing_source_never_revokes_from_history(self) -> None:
        older = Subscription.objects.create(
            service=self.service, package=self.package, enabled=False, expires=self.now
        )
        self.assertEqual(deliver(self.pk, 42).status, "acknowledged")
        self.sub.delete()
        self.assertEqual(deliver(self.pk, 42).status, "missing")
        older.enabled = True
        older.save(update_fields=["enabled"])
        output = StringIO()
        call_command(COMMAND, "--dry-run", stdout=output)
        self.assertIn("missing=1", output.getvalue())
        self.assertEqual(deliver(self.pk, 42).status, "missing")
        self.post.assert_called_once()
        record = Publication.objects.get()
        self.assertEqual(record.revision, 1)
        self.assertEqual(record.desired["state"], "active")
        replacement = Subscription.objects.create(
            service=self.service, package=self.package, expires=self.until
        )
        record.refresh_from_db()
        self.assertEqual(record.revision, 2)
        self.assertEqual(record.desired["subscription"], replacement.pk)

    def test_snapshots_and_deletion(self) -> None:
        refresh(self.pk)
        for day in (1, 2):
            response = post_snapshot(
                self.client,
                administrators=[str(day)],
                snapshot_at=f"2026-10-0{day}T00:00:00Z",
                plan="basic",
                paid=False,
            )
            self.assertEqual(response.status_code, 200)
        self.assertEqual(Publication.objects.get().revision, 1)
        self.assertEqual(Publication.objects.get().desired["plan"], "40k")
        response = post_snapshot(
            self.client,
            deleted=True,
            state="terminated",
            registration="existing",
            administrators=[],
            paid=False,
            snapshot_at="2026-10-03T00:00:00Z",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Publication.objects.get().status, "suspended")
        self.assertEqual(deliver(self.pk, 42), Outcome("deleted"))
        self.post.assert_not_called()

    def test_permissions_and_rollback(self) -> None:
        with self.settings(HOSTED_ENTITLEMENTS_ENABLED=False):
            self.sub.save()
            self.assertEqual(deliver(self.pk, 42, resend=True), Outcome("disabled"))
            output = StringIO()
            call_command(COMMAND, "--dry-run", "--billing", "42", stdout=output)
            self.assertIn("disabled", output.getvalue())
        with self.settings(HOSTED_ENTITLEMENTS_ALLOWLIST={(self.pk, 43)}):
            self.assertEqual(deliver(self.pk, 42), Outcome("disabled"))
        with transaction.atomic():
            self.sub.save()
            transaction.set_rollback(True)
        self.assertFalse(Publication.objects.exists())
        self.post.assert_not_called()

    def test_command(self) -> None:
        output = StringIO()
        Service.objects.create(customer=self.customer, hosted_billing=55)
        call_command(COMMAND, "--batch-size", "1", stdout=output)
        self.assertIn("disabled=1", output.getvalue())
        call_command(COMMAND, "--service", str(self.pk), stdout=output)
        self.post.assert_called_once()
        self.post.return_value = self.ack(status="unchanged")
        call_command(COMMAND, "--resend", "--billing", "42", stdout=output)
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(self.snapshot()["revision"], 1)
        self.post.return_value = self.ack(2)
        with patch("django.utils.timezone.now", return_value=self.until):
            call_command(COMMAND, stdout=output)
        self.assertEqual(self.snapshot()["state"], "expired")
        self.assertEqual(self.snapshot()["revision"], 2)

    def test_lost_ack(self) -> None:
        self.post.side_effect = [requests.Timeout(), self.ack(status="unchanged")]
        with patch("weblate_web.hosted_entitlements.dumps", wraps=dumps) as sign:
            self.assertEqual(deliver(self.pk, 42).status, "retry")
            original = self.snapshot()
            self.assertEqual(deliver(self.pk, 42).status, "pending")
            Publication.objects.update(next_attempt=self.now)
            call_command(COMMAND, "--pending-only", stdout=StringIO())
            self.assertEqual(sign.call_count, 2)
        self.assertEqual(original, self.snapshot())
        self.assertEqual(Publication.objects.get().acknowledged_revision, 1)

    def test_renewal_supersedes_backoff(self) -> None:
        self.post.side_effect = requests.Timeout()
        self.assertEqual(deliver(self.pk, 42).status, "retry")
        renewal = Payment.objects.create(
            customer=self.customer,
            amount=35,
            state=Payment.ACCEPTED,
            extra={"subscription": self.sub.pk},
        )
        renewed = process_subscription(renewal)
        self.post.assert_called_once()
        queued = Publication.objects.get()
        self.assertEqual(queued.attempts, 0)
        self.assertEqual(queued.revision, 2)
        self.assertGreater(renewed.expires, self.until)
        self.post.side_effect = None
        self.post.return_value = self.ack(2)
        call_command(COMMAND, "--pending-only", stdout=StringIO())
        self.assertEqual(self.snapshot()["revision"], 2)
        self.assertEqual(
            self.snapshot()["paid_until"],
            renewed.expires.isoformat().replace("+00:00", "Z"),
        )

    def test_reassignment_requires_new_pair(self) -> None:
        deliver(self.pk, 42)
        self.service.hosted_billing = None
        self.service.save(update_fields=["hosted_billing"])
        target = Service.objects.create(customer=self.customer, hosted_billing=42)
        self.sub.service = target
        self.sub.save(update_fields=["service"])
        self.assertEqual(deliver(target.pk, 42), Outcome("disabled"))
        self.assertEqual(deliver(self.pk, 42), Outcome("disabled"))
        self.post.assert_called_once()
        with self.settings(HOSTED_ENTITLEMENTS_ALLOWLIST={(target.pk, 42)}):
            self.post.return_value = Mock(status_code=409)
            self.post.return_value.json.return_value = {
                "error": "service_conflict",
                "retryable": False,
                "current_revision": 1,
            }
            self.assertEqual(
                deliver(target.pk, 42), Outcome("conflict", "service_conflict")
            )
        self.assertEqual(self.snapshot()["service"], target.pk)
        self.assertEqual(self.snapshot()["revision"], 2)
        self.assertEqual(Publication.objects.get().acknowledged_revision, 1)

    def test_dry_run_and_expired_lease(self) -> None:
        refresh(self.pk)
        Publication.objects.update(lease_until=self.now)
        before = Publication.objects.values().get()
        call_command(COMMAND, "--dry-run", "--resend", stdout=StringIO())
        self.assertEqual(Publication.objects.values().get(), before)
        self.post.assert_not_called()
        call_command(COMMAND, "--pending-only", stdout=StringIO())
        self.post.assert_called_once()

    def test_merge_history_changed(self) -> None:
        response = Mock(status_code=503)
        response.json.return_value = {
            "error": "merge_history_changed",
            "retryable": True,
        }
        self.post.side_effect = [response, self.ack()]

        self.assertEqual(
            deliver(self.pk, 42), Outcome("retry", "merge_history_changed")
        )
        publication = Publication.objects.get()
        self.assertEqual(publication.status, "pending")
        self.assertEqual(publication.diagnostic, "merge_history_changed")
        self.assertIsNotNone(publication.next_attempt)
        self.assertEqual(publication.revision, 1)
        self.assertIsNone(publication.acknowledged_revision)

        Publication.objects.update(next_attempt=self.now)
        call_command(COMMAND, "--pending-only", stdout=StringIO())
        publication.refresh_from_db()
        self.assertEqual(publication.acknowledged_revision, 1)
        self.assertEqual(publication.diagnostic, "")
        self.assertIsNone(publication.next_attempt)

    def test_receiver_diagnostics(self) -> None:
        for code, reason, status in (
            (400, "free_plan", "failed"),
            (409, "entitlement_drift", "conflict"),
        ):
            self.post.return_value = Mock(status_code=code)
            self.post.return_value.json.return_value = {"error": reason}
            self.assertEqual(
                deliver(self.pk, 42, retry_failed=True), Outcome(status, reason)
            )
            publication = Publication.objects.get()
            self.assertEqual(publication.diagnostic, reason)
            self.assertEqual(publication.revision, 1)
            self.assertIsNone(publication.next_attempt)
            output = StringIO()
            with self.assertRaises(CommandError):
                call_command(COMMAND, stdout=output)
            self.assertIn(f"{status} {reason}", output.getvalue())
        self.assertEqual(deliver(self.pk, 42, retry_failed=True).status, "conflict")
        self.assertEqual(self.post.call_count, 2)

    def test_conflicting_replay(self) -> None:
        self.post.return_value = self.ack(status="payload_conflict")
        self.assertEqual(deliver(self.pk, 42), Outcome("conflict", "revision_conflict"))
        self.assertEqual(deliver(self.pk, 42, retry_failed=True).status, "conflict")
        self.post.assert_called_once()

    def test_conflict_after_local_edit(self) -> None:
        def change(*args, **kwargs):
            self.sub.expires += timedelta(days=30)
            self.sub.save(update_fields=["expires"])
            self.assertEqual(deliver(self.pk, 42), Outcome("pending"))
            response = Mock(status_code=409)
            response.json.return_value = {
                "error": "revision_conflict",
                "current_revision": 1,
            }
            return response

        self.post.side_effect = change
        conflict = Outcome("conflict", "revision_conflict")
        self.assertEqual(deliver(self.pk, 42), conflict)
        self.assertEqual(deliver(self.pk, 42, retry_failed=True), conflict)
        self.post.assert_called_once()
        record = Publication.objects.get()
        self.assertEqual(record.revision, 2)
        self.assertIsNone(record.acknowledged_revision)
        self.assertIsNone(record.lease_until)

    def test_success_with_service_error(self) -> None:
        self.post.return_value = self.ack(error="service_conflict")
        self.assertEqual(deliver(self.pk, 42), Outcome("conflict", "service_conflict"))
        self.assertIsNone(Publication.objects.get().acknowledged_revision)

    def test_delayed_response(self) -> None:
        def change(*args, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            self.assertEqual(deliver(self.pk, 42).status, "pending")
            self.sub.expires += timedelta(days=30)
            self.sub.save(update_fields=["expires"])
            return self.ack()

        self.post.side_effect = change
        self.assertEqual(deliver(self.pk, 42).status, "superseded")
        record = Publication.objects.get()
        self.assertEqual(record.revision, 2)
        self.assertIsNone(record.acknowledged_revision)
        self.assertEqual(record.status, "pending")
        self.assertIsNone(record.lease_until)

    def test_failures(self) -> None:
        for response in (
            self.ack(True),
            self.ack(2),
            self.ack(service=44),
            self.ack(billing=43),
            self.ack(status="unknown"),
            self.ack(status=[]),
            self.ack(error="unknown_plan"),
        ):
            self.post.return_value = response
            self.assertEqual(
                deliver(self.pk, 42, retry_failed=True),
                Outcome("failed", "invalid_acknowledgement"),
            )
        self.post.return_value = Mock(status_code=503)
        for attempt in range(6):
            Publication.objects.update(next_attempt=self.now)
            self.assertEqual(
                deliver(self.pk, 42, retry_failed=attempt == 0).status,
                "failed" if attempt == 5 else "retry",
            )
        self.post.return_value = Mock(status_code=409)
        self.post.return_value.json.return_value = {
            "error": "stale_revision",
            "current_revision": 300,
        }
        with self.assertRaises(CommandError):
            call_command(COMMAND, "--retry-failed", stdout=StringIO())
        self.sub.expires += timedelta(days=7)
        self.sub.save()
        self.assertEqual(
            deliver(self.pk, 42, resend=True), Outcome("conflict", "stale_revision")
        )
        self.assertEqual(Publication.objects.get().revision, 1)
        output = StringIO()
        with self.assertRaises(CommandError):
            call_command(COMMAND, "--dry-run", stdout=output)
        self.assertIn("conflict stale_revision", output.getvalue())

    @skipUnlessDBFeature("has_select_for_update_nowait")
    def test_purchase_leaves_historical_subscription_unlocked(self) -> None:
        history = Subscription.objects.create(
            service=self.service,
            package=self.package,
            expires=self.now - timedelta(days=30),
        )
        payment = Payment.objects.create(
            customer=self.customer,
            amount=70,
            state=Payment.ACCEPTED,
            extra={"subscription": self.package.name, "service": self.pk},
        )

        def lock_history() -> None:
            try:
                with transaction.atomic():
                    Subscription.objects.select_for_update(nowait=True).get(
                        pk=history.pk
                    )
            finally:
                connections.close_all()

        with transaction.atomic(), ThreadPoolExecutor(max_workers=1) as pool:
            self.assertEqual(process_subscription(payment).pk, self.sub.pk)
            pool.submit(lock_history).result(timeout=10)

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_refresh(self) -> None:
        barrier = Barrier(2)

        def run():
            try:
                barrier.wait(timeout=10)
                return refresh(self.pk)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(run) for _ in range(2)]
            for job in jobs:
                self.assertEqual(job.result(timeout=15), Outcome("pending"))
        self.assertEqual(Publication.objects.get().revision, 1)

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_subscription_changes(self) -> None:
        refresh(self.pk)
        barrier = Barrier(2)

        def extend() -> None:
            try:
                barrier.wait(timeout=10)
                with transaction.atomic():
                    subscription = Subscription.objects.select_for_update().get(
                        pk=self.sub.pk
                    )
                    subscription.expires += timedelta(days=1)
                    subscription.save(update_fields=["expires"])
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(extend) for _ in range(2)]
            for job in jobs:
                job.result(timeout=15)
        record = Publication.objects.get()
        # Both commits may be visible to the first callback.
        self.assertIn(record.revision, {2, 3})
        self.assertEqual(
            record.desired,
            Entitlement(
                42,
                self.pk,
                self.sub.pk,
                "40k",
                "active",
                self.until + timedelta(days=2),
            ).snapshot(),
        )
        self.post.assert_not_called()

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_first_purchases(self) -> None:
        self.sub.delete()
        payments = [
            Payment.objects.create(
                customer=self.customer,
                amount=35,
                state=Payment.ACCEPTED,
                extra={
                    "subscription": self.package.name,
                    "service": self.pk,
                    "start_date": self.now.isoformat(),
                },
            )
            for _ in range(2)
        ]
        self._settle_concurrently(payments)
        subscription = self.service.shared_subscriptions.get()
        self.assertEqual(
            subscription.expires,
            self.now + relativedelta(months=1) + relativedelta(months=1),
        )
        self.assertEqual(
            {subscription.payment_id, subscription.past_payments.get().pk},
            {payment.pk for payment in payments},
        )
        self.assertEqual(
            Publication.objects.get().desired["subscription"], subscription.pk
        )

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_recurring_settlements(self) -> None:
        payment = Payment.objects.create(
            customer=self.customer, amount=35, recurring="m"
        )
        self.sub.payment = payment
        self.sub.save(update_fields=["payment"])
        renewals = [
            Payment.objects.create(
                customer=self.customer,
                amount=35,
                repeat=payment,
                state=Payment.ACCEPTED,
            )
            for _ in range(2)
        ]
        self._settle_concurrently(renewals)
        self.sub.refresh_from_db()
        self.assertEqual(
            self.sub.expires,
            self.until + relativedelta(months=1) + relativedelta(months=1),
        )
        self.assertEqual(
            Publication.objects.get().desired,
            Entitlement(
                42, self.pk, self.sub.pk, "40k", "active", self.sub.expires
            ).snapshot(),
        )

    def _settle_concurrently(self, renewals: list[Payment]) -> None:
        barrier = Barrier(2)

        def renew(renewal: Payment) -> None:
            try:
                barrier.wait(timeout=10)
                process_subscription(renewal)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(renew, renewal) for renewal in renewals]
            for job in jobs:
                job.result(timeout=15)

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_manual_settlement(self):
        self.sub.delete()
        workspace = uuid4()
        self.service.hosted_snapshot = {
            "website_checkout_service": self.pk,
            "workspace_id": str(workspace),
            "state": "trial",
            "plan": "40k",
            "payment_mode": "local",
        }
        self.service.hosted_snapshot_at = self.now
        self.service.save()
        HostedCheckoutActivation.objects.create(
            service=self.service,
            customer_id=self.customer.pk,
            billing=42,
            workspace_id=workspace,
            reason="Concurrency",
            evidence={"first_purchase": True, "state": "trial", "plan": "40k"},
        )
        with (
            self.settings(
                HOSTED_CHECKOUT_ENABLED=True, HOSTED_CHECKOUT_ALLOWLIST={(self.pk, 42)}
            ),
            transaction.atomic(),
        ):
            invoice = checkout_invoice(
                self.service, None, offers(None)[0], kind=InvoiceKind.DRAFT
            )
            payment = invoice.create_payment()
            payment.state = Payment.ACCEPTED
            payment.save()
        barrier = Barrier(2)

        def settle():
            try:
                barrier.wait(timeout=10)
                process_payment(payment)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(settle) for _ in range(2)]
            for job in jobs:
                job.result(timeout=15)
        sub = self.service.shared_subscriptions.get()
        if not sub.hosted_starts_at:
            self.fail("Missing purchased start")
        self.assertEqual(sub.expires, sub.hosted_starts_at + relativedelta(months=1))
        self.assertFalse(sub.past_payments.exists())
