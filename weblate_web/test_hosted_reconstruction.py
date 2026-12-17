# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from io import StringIO
from operator import itemgetter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from weblate_web.categories import ServiceCategory
from weblate_web.crm.models import Interaction
from weblate_web.crm.renewals import reconcile_renewal_follow_ups
from weblate_web.crm.views import IncomeView
from weblate_web.hosted_entitlements import Outcome, calculate_entitlement
from weblate_web.hosted_obligations import renewal_obligations
from weblate_web.hosted_purchases import midnight
from weblate_web.hosted_reconstruction import apply_plan
from weblate_web.invoices.models import Discount, Invoice, InvoiceKind
from weblate_web.management.commands.recurring_payments import Command as Renew
from weblate_web.models import (
    HostedEntitlementPublication,
    HostedPlanPeriod,
    HostedReconstruction,
    Package,
    Service,
    Subscription,
)
from weblate_web.packages import HOSTED_PACKAGE_LIMITS, LEGACY_HOSTED_PACKAGES
from weblate_web.payments.backends import Backend
from weblate_web.payments.cleanup import protected_payment
from weblate_web.payments.models import Customer, Payment
from weblate_web.utils import HOSTED_ORIGIN

HOSTED_ZONE = ZoneInfo("Europe/Prague")
COMMAND = "reconstruct_hosted_subscriptions"


class ReconstructionTestCase(TestCase):
    def setUp(self) -> None:
        directory = self.enterContext(TemporaryDirectory())  # pylint: disable=consider-using-with
        self.path = Path(directory) / "inventory.json"
        self.customer = Customer.objects.create(origin=HOSTED_ORIGIN, user_id=-1)
        self.snapshot = {
            "workspace_id": str(uuid4()),
            "state": "active",
            "plan": "40k",
            "paid": True,
            "payment_mode": "local",
        }
        stamp = timezone.now()
        self.service = Service.objects.create(
            customer=self.customer,
            hosted_billing=42,
            hosted_snapshot=self.snapshot,
            hosted_snapshot_at=stamp,
        )
        self.row: dict = {
            **self.snapshot,
            "id": 42,
            "plan_id": 1,
            "customer_id": self.customer.pk,
            "snapshot_at": stamp.isoformat(),
            "acknowledged_at": stamp.isoformat(),
            "expiry": None,
            "removal": None,
            "is_libre": False,
            "recurring_payment": None,
            "references": {},
            "received": [],
            "invalid_sources": [],
            "unresolved_sources": [],
            "invoices": [],
            "events": [],
        }
        self.data: dict = {
            "version": 1,
            "time_zone": "Europe/Prague",
            "snapshots_enabled": True,
            "plans": {"1": "40k", "2": "basic", "3": "basic-for-non-profit"},
            "billings": [self.row],
        }
        Package.objects.create(name="community", price=0)
        self.package = Package.objects.create(
            name="hosted:40k-m", price=70, category=ServiceCategory.SHARED
        )
        Package.objects.create(
            name="hosted:basic", price=260, category=ServiceCategory.SHARED
        )

    def purchase(
        self, start="2024-02-01", end="2024-02-29", plan=1, period="m", **fields
    ):
        payment = Payment.objects.create(
            customer=self.customer,
            amount=70,
            state=Payment.PROCESSED,
            backend="card",
            extra={"plan": plan, "period": period},
            **fields,
        )
        key = str(payment.pk)
        number = len(self.row["invoices"]) + 1
        self.row["invoices"].append(
            {
                "id": number,
                "start": start,
                "end": end,
                "amount": 70,
                "currency": "EUR",
                "ref": "",
                "payment": key,
            }
        )
        self.row["references"][key] = ["billing.all", f"invoice:{number}"]
        return payment

    def execute(self, *args, blocked=False):
        self.data.setdefault("generated_at", timezone.now().isoformat())
        self.path.write_text(json.dumps(self.data))
        output = StringIO()
        try:
            call_command(
                COMMAND,
                "--hosted-inventory",
                str(self.path),
                "--format=json",
                *args,
                stdout=output,
            )
        except CommandError:
            if not blocked:
                self.fail(output.getvalue())
        else:
            self.assertFalse(blocked, output.getvalue())
        return json.loads(output.getvalue())["results"][0]

    def merge(self):
        payment = self.purchase()
        Payment.objects.filter(pk=payment.pk).update(
            extra={**payment.extra, "billing": 40}
        )
        self.row["events"] = [
            {
                "timestamp": "2024-03-01T12:00:00Z",
                "id": i,
                "event": "merged",
                "source_billing_id": i,
                "target_billing_id": i + 1,
            }
            for i in (40, 41)
        ]
        self.data["billings"].append(
            {**self.row, "id": 40, "references": {}, "invoices": [], "events": []}
        )


class ReconstructionTest(ReconstructionTestCase):
    def test_isolation_and_idempotence(self):
        self.purchase()
        before = list(Payment.objects.values())
        with (
            patch.object(Subscription, "send_notification") as notify,
            patch.object(Payment, "trigger_recurring") as charge,
            patch("weblate_web.hosted_entitlements.requests.post") as post,
        ):
            self.assertEqual(self.execute()["status"], "would_create")
            self.assertFalse(HostedReconstruction.objects.exists())
            self.execute("--verify", blocked=True)
            self.assertFalse(Subscription.objects.exists())
            result = self.execute("--apply", "--service", str(self.service.pk))
            self.assertEqual(result["status"], "created")
            sub = Subscription.objects.get()
            self.assertEqual(sub.expires, datetime(2024, 2, 29, 23, tzinfo=UTC))
            self.assertTrue(sub.enabled)
            self.assertFalse(Subscription.objects.payment_lifecycle().exists())
            self.assertFalse(self.service.subscription_set.exists())
            self.assertFalse(sub.uses_payment_lifecycle())
            self.assertEqual(
                calculate_entitlement(self.service, timezone.now()), Outcome("missing")
            )
            with CaptureQueriesContext(connection) as queries:
                for mode in ("--apply", "--verify"):
                    self.assertEqual(self.execute(mode)["status"], "synchronized")
            self.assertFalse(
                [
                    q
                    for q in queries
                    if q["sql"].startswith(("UPDATE", "INSERT", "DELETE"))
                ]
            )
            Renew.notify_expiry()
            Renew.handle_subscriptions()
            reconcile_renewal_follow_ups()
            self.service.update_status()
            self.assertEqual(self.service.status, "community")
            notify.assert_not_called()
            charge.assert_not_called()
            post.assert_not_called()
        self.assertFalse(HostedEntitlementPublication.objects.exists())
        self.assertFalse(Invoice.objects.exists())
        self.assertEqual(list(Payment.objects.values()), before)

    def test_incremental_repeat_cancel(self):
        original = self.purchase(recurring="m")
        key = str(original.pk)
        self.row["recurring_payment"] = key
        self.row["references"][key].append("billing.recurring")
        self.execute("--apply")
        repeat = self.purchase("2024-03-01", "2024-03-31", repeat=original)
        Payment.objects.filter(pk=repeat.pk).update(extra={"period": "m"})
        self.execute("--apply", blocked=True)
        self.data.pop("generated_at")
        self.assertEqual(self.execute("--apply")["status"], "updated")
        sub = Subscription.objects.get()
        self.assertEqual(sub.payment, original)
        self.assertEqual(sub.past_payments.get(), repeat)
        self.row["recurring_payment"] = None
        self.row["references"][key].remove("billing.recurring")
        self.assertEqual(self.execute("--apply")["recurring"]["status"], "cancelled")
        sub.refresh_from_db()
        self.assertTrue(sub.enabled)
        self.assertEqual(sub.payment, repeat)
        self.assertEqual(sub.past_payments.get(), original)
        self.execute("--verify")

    def test_future_and_legacy(self):
        self.purchase("2090-01-01", "2090-12-31", 2, "y")
        self.purchase("2091-01-01", "2091-01-31")
        self.assertEqual(self.execute("--apply")["entitlement"]["state"], "scheduled")
        self.assertEqual(HostedPlanPeriod.objects.get().package.name, "hosted:basic")
        for day, slug in ((date(2090, 12, 31), "basic"), (date(2091, 1, 1), "40k")):
            entitlement = calculate_entitlement(
                self.service, midnight(day, HOSTED_ZONE), include_reconstructed=True
            )
            if isinstance(entitlement, Outcome):
                self.fail(entitlement.status)
            self.assertEqual(entitlement.plan, slug)

    def test_dst(self):
        for day, hours in ((date(2024, 3, 31), 23), (date(2024, 10, 27), 25)):
            end = midnight(day + timedelta(days=1), HOSTED_ZONE)
            self.assertEqual(end - midnight(day, HOSTED_ZONE), timedelta(hours=hours))
            for now in (end - timedelta(microseconds=1), end):
                self.assertEqual(day >= now.astimezone(HOSTED_ZONE).date(), now < end)

    def test_gap_and_termination(self):
        self.purchase()
        self.purchase("2024-05-01", "2024-05-31")
        self.row["state"] = self.snapshot["state"] = "terminated"
        self.service.save(update_fields=["hosted_snapshot"])
        self.assertEqual(self.execute("--apply")["entitlement"]["state"], "terminated")
        self.assertEqual(Subscription.objects.count(), 2)
        self.assertFalse(Subscription.objects.latest("expires").enabled)

    def test_terminated_prepaid_episodes(self):
        self.purchase()
        self.purchase("2090-01-01", "2090-01-31")
        self.purchase("2090-03-01", "2090-03-31")
        self.row["state"] = self.snapshot["state"] = "terminated"
        self.service.save(update_fields=["hosted_snapshot"])
        with patch(
            "django.utils.timezone.now", return_value=datetime(2090, 1, 15, tzinfo=UTC)
        ):
            for event in ("terminated", "automatic_termination", None):
                with self.subTest(event=event):
                    self.row["events"] = (
                        [{"timestamp": "2089-12-15T10:00:00Z", "id": 3, "event": event}]
                        if event
                        else []
                    )
                    self.execute("--apply")
                    self.assertEqual(
                        list(
                            Subscription.objects.order_by("expires").values_list(
                                "enabled", flat=True
                            )
                        ),
                        [True, False, False],
                    )
                    self.assertEqual(
                        self.execute("--verify")["entitlement"]["state"], "scheduled"
                    )
        with patch(
            "django.utils.timezone.now", return_value=datetime(2090, 3, 15, tzinfo=UTC)
        ):
            self.assertEqual(
                self.execute("--verify")["entitlement"]["state"], "terminated"
            )

    def test_inferred_termination_survives_fresh_export(self):
        self.purchase("2090-01-01", "2090-01-31")
        self.purchase("2090-03-01", "2090-03-31")
        self.row["state"] = self.snapshot["state"] = "terminated"
        self.service.save(update_fields=["hosted_snapshot"])
        with patch(
            "django.utils.timezone.now", return_value=datetime(2090, 1, 15, tzinfo=UTC)
        ):
            self.execute("--apply")
        january = self.data.pop("generated_at")
        with patch(
            "django.utils.timezone.now", return_value=datetime(2090, 3, 15, tzinfo=UTC)
        ):
            self.assertEqual(self.execute("--apply")["status"], "synchronized")
            self.assertNotEqual(self.data["generated_at"], january)
            self.execute("--verify")
            self.assertFalse(Subscription.objects.filter(enabled=True).exists())
            # A real update must carry the original cutoff into the new evidence.
            self.purchase("2090-05-01", "2090-05-31")
            self.assertEqual(self.execute("--apply")["status"], "updated")
            evidence = HostedReconstruction.objects.get().evidence
            self.assertEqual(evidence["generated_at"], self.data["generated_at"])
            self.assertEqual(evidence["termination_cutoff"], january)
            self.execute("--verify")
            self.assertFalse(Subscription.objects.filter(enabled=True).exists())
            self.row["events"] = [
                {"timestamp": "2090-02-15T10:00:00Z", "id": 3, "event": "terminated"}
            ]
            self.assertEqual(self.execute("--apply")["status"], "updated")
            self.assertTrue(Subscription.objects.earliest("expires").enabled)
            self.execute("--verify")

    def test_legacy_termination_cutoff(self):
        self.purchase("2090-01-01", "2090-01-31")
        self.purchase("2090-03-01", "2090-03-31")
        self.row["state"] = self.snapshot["state"] = "terminated"
        self.service.save(update_fields=["hosted_snapshot"])
        with patch(
            "django.utils.timezone.now", return_value=datetime(2090, 3, 15, tzinfo=UTC)
        ):
            self.data["generated_at"] = "2090-01-15T00:00:00+00:00"
            self.execute("--apply")
            record = HostedReconstruction.objects.get()
            record.evidence.pop("termination_cutoff")
            record.save(update_fields=["evidence"])
            january = self.data.pop("generated_at")
            self.execute("--apply")
            record.refresh_from_db()
            self.assertEqual(record.evidence["termination_cutoff"], january)
            self.assertFalse(Subscription.objects.filter(enabled=True).exists())
            self.execute("--verify")

    def test_active_projection_for_terminated_billing_rolls_back(self):
        self.purchase("2090-01-01", "2090-01-31")
        self.row["state"] = self.snapshot["state"] = "terminated"
        self.service.save(update_fields=["hosted_snapshot"])
        # Simulate both the projection and the database agreeing on active access.
        with (
            patch(
                "django.utils.timezone.now",
                return_value=datetime(2090, 1, 15, tzinfo=UTC),
            ),
            patch(
                "weblate_web.hosted_purchases.termination_history",
                return_value=([], None),
            ),
        ):
            result = self.execute("--apply", blocked=True)
        self.assertEqual(result["findings"][0]["code"], "entitlement_mismatch")
        self.assertFalse(Subscription.objects.exists())

    def test_historical_termination_refresh(self):
        self.purchase()
        self.purchase("2024-06-01", "2024-06-30")
        self.execute("--apply")
        self.row["events"] = [
            {
                "timestamp": "2024-03-01T10:00:00Z",
                "id": 3,
                "event": "automatic_termination",
            }
        ]
        self.data.pop("generated_at")
        self.assertEqual(
            self.execute("--verify", blocked=True)["status"], "would_update"
        )
        self.assertEqual(self.execute("--apply")["status"], "updated")
        self.assertFalse(Subscription.objects.earliest("expires").enabled)
        self.assertEqual(self.execute("--apply")["status"], "synchronized")
        self.row["events"].clear()
        self.assertEqual(self.execute("--apply")["status"], "updated")
        self.assertTrue(Subscription.objects.earliest("expires").enabled)

    def test_termination_splits_purchases(self):
        first = self.purchase()
        second = self.purchase("2024-03-01", "2024-03-31")
        third = self.purchase("2024-04-01", "2024-04-30")
        self.execute("--apply")
        self.row["events"] = [
            {"timestamp": "2024-02-25T10:00:00Z", "id": 3, "event": "terminated"}
        ]
        self.assertEqual(self.execute("--apply")["status"], "updated")
        old, new = Subscription.objects.order_by("expires")
        self.assertFalse(old.enabled)
        self.assertEqual(old.payment, first)
        self.assertFalse(old.past_payments.exists())
        self.assertEqual(new.payment, third)
        self.assertEqual(list(new.past_payments.all()), [second])
        self.assertEqual(self.execute("--verify")["status"], "synchronized")

    def test_manual(self):
        self.row["invoices"] = [
            {
                "id": 1,
                "start": "2024-02-01",
                "end": "2024-02-29",
                "ref": "",
                "payment": None,
                "amount": 0,
                "currency": "EUR",
            }
        ]
        self.row["unresolved_sources"] = ["invoice:1"]
        self.execute("--apply", blocked=True)
        self.row["events"] = [
            {
                "id": 2,
                "timestamp": "2024-02-01T12:00:00Z",
                "event": "plan_changed",
                "new_plan_id": 1,
            }
        ]
        self.execute("--apply")
        self.assertIsNone(Subscription.objects.get().payment)

    def test_discount(self):
        self.purchase("2023-02-01", "2024-01-31", 3, "y")
        self.purchase()
        result = self.execute("--apply", blocked=True)
        self.assertEqual(result["status"], "created")
        self.assertTrue(result["findings"][0]["mixed"])
        self.customer.refresh_from_db()
        self.assertIsNone(self.customer.discount)

    def test_existing(self):
        payment = self.purchase()
        sub = Subscription.objects.create(
            service=self.service,
            package=self.package,
            payment=payment,
            expires=midnight(date(2024, 3, 1), HOSTED_ZONE),
        )
        self.assertEqual(self.execute("--apply")["subscriptions"], [sub.pk])
        self.assertEqual(Subscription.operational.get(), sub)
        self.execute("--verify")

    def test_manual_correction(self):
        self.purchase()
        self.execute("--apply")
        Subscription.objects.update(enabled=False)
        self.execute("--apply", blocked=True)
        self.assertFalse(Subscription.objects.get().enabled)

    def test_revalidate(self):
        payment = self.purchase()

        def change(*args):
            Payment.objects.filter(pk=payment.pk).update(extra={"plan": 2})
            return apply_plan(*args)

        with patch(
            "weblate_web.management.commands.reconstruct_hosted_subscriptions.apply_plan",
            change,
        ):
            self.execute("--apply", blocked=True)
        self.assertFalse(Subscription.objects.exists())

    def test_outstanding(self):
        self.purchase()
        Payment.objects.create(customer=self.customer, amount=70, extra={"billing": 42})
        result = self.execute("--apply", blocked=True)
        self.assertEqual(result["findings"][0]["code"], "outstanding_payment")

    def test_partial(self):
        self.purchase()
        self.data["billings"].append(
            {**self.row, "id": 43, "references": {}, "invoices": []}
        )
        self.assertEqual(
            self.execute("--apply", "--batch-size=1", blocked=True)["status"], "created"
        )
        self.execute("--billing=42", "--verify")

    def test_duplicate(self):
        self.purchase()
        self.data["billings"].append({**self.row, "id": 43})
        self.execute("--apply", blocked=True)
        self.assertFalse(Subscription.objects.exists())

    def test_receipt_plan_and_legacy_invoice_number(self):
        payment = self.purchase()
        key = str(payment.pk)
        Payment.objects.filter(pk=payment.pk).update(extra={}, invoice="12345")
        self.row["invoices"][0].update(payment=None, ref="12345")
        self.row["unresolved_sources"] = ["invoice:1"]
        self.row["references"][key] = ["event:5"]
        self.row["received"] = [key]
        self.row["events"] = [
            {
                "timestamp": "2024-02-01T10:00:00Z",
                "id": 5,
                "event": "payment",
                "payment_id": key,
                "plan_id": "1",
            }
        ]
        self.execute("--apply")
        self.assertEqual(Subscription.objects.get().payment, payment)
        self.row["events"][0]["plan_id"] = 2
        self.execute("--verify", blocked=True)

    def test_unchanged_legacy_renewals(self):
        self.data["plans"]["4"] = "medium"
        for name in ("hosted:medium", "hosted:medium-m"):
            Package.objects.create(name=name, price=68, category=ServiceCategory.SHARED)
        first = self.purchase("2021-01-01", "2021-12-31", 4, "y")
        second = self.purchase("2022-01-01", "2022-12-31", 4, "y")
        third = self.purchase("2023-01-01", "2023-01-31", 4)
        Payment.objects.filter(pk__in=[second.pk, third.pk]).update(extra={})
        self.row["events"] = [
            {
                "id": 1,
                "event": "payment",
                "payment_id": str(first.pk),
                "timestamp": "2021-01-01T10:00:00Z",
            },
            {
                "id": 2,
                "event": "payment",
                "payment_id": str(second.pk),
                "timestamp": "2022-01-01T10:00:00Z",
            },
        ]
        self.row["received"] = [str(first.pk), str(second.pk)]
        self.purchase("2023-02-01", "2023-02-28")
        renewal = self.purchase("2023-03-01", "2023-03-31")
        Payment.objects.filter(pk=renewal.pk).update(extra={"period": "m"})
        result = self.execute("--apply")
        self.assertEqual(
            [p["package"] for p in result["purchases"]],
            [
                "hosted:medium",
                "hosted:medium",
                "hosted:medium-m",
                "hosted:40k-m",
                "hosted:40k-m",
            ],
        )
        self.assertEqual(self.execute("--verify")["status"], "synchronized")

    def test_renewal_receipt_order(self):
        first = self.purchase()
        second = self.purchase("2024-03-01", "2024-03-31")
        Payment.objects.filter(pk=second.pk).update(extra={})
        self.row["received"] = [str(first.pk), str(second.pk)]
        for sequence in (
            (second, None, first),
            (second, first),
            (first, None, second),
            (first, first, second),
            (first, second, second),
        ):
            with self.subTest(sequence=sequence):
                self.row["events"] = [
                    {
                        "id": i,
                        "timestamp": "2024-02-20T10:00:00Z",
                        "event": "payment" if payment else "plan_changed",
                        "payment_id": str(payment.pk) if payment else None,
                    }
                    for i, payment in enumerate(sequence, 1)
                ]
                finding = self.execute("--apply", blocked=True)["findings"][0]
                self.assertEqual(finding["code"], "missing_plan")
                self.assertFalse(Subscription.objects.exists())

    def test_missing_renewal_evidence(self):
        first = self.purchase()
        Payment.objects.filter(pk=first.pk).update(extra={})
        self.assertEqual(self.execute()["inferred_plans"], {"1": "40k"})
        Payment.objects.filter(pk=first.pk).update(extra=first.extra)
        second = self.purchase("2024-03-01", "2024-03-31")
        self.data.pop("generated_at")
        Payment.objects.filter(pk=second.pk).update(extra={"plan": 999})
        self.assertEqual(self.execute(blocked=True)["findings"][0]["plan_ids"], ["999"])
        Payment.objects.filter(pk=second.pk).update(extra={})
        self.row["events"] = [
            {"id": 1, "event": "plan_changed", "timestamp": "2024-02-25T10:00:00Z"}
        ]
        self.assertEqual(
            self.execute(blocked=True)["findings"][0]["code"], "missing_plan"
        )
        self.row["events"].clear()
        self.row["invoices"][1].update(start="2024-05-01", end="2024-05-31")
        self.assertEqual(
            self.execute(blocked=True)["findings"][0]["code"], "missing_plan"
        )

    def test_expiry_boundary(self):
        self.purchase()
        self.execute("--apply")
        until = midnight(date(2024, 3, 1), HOSTED_ZONE)
        for now, state in (
            (until - timedelta(microseconds=1), "active"),
            (until, "expired"),
        ):
            result = calculate_entitlement(
                self.service, now, include_reconstructed=True
            )
            if isinstance(result, Outcome):
                self.fail(result.status)
            self.assertEqual(result.state, state)
            self.assertEqual(result.paid_until, until)

    def test_plan_conflict(self):
        payment = self.purchase()
        key = str(payment.pk)
        self.row["events"] = [
            {
                "timestamp": "2024-02-01T10:00:00Z",
                "id": 5,
                "event": "payment",
                "payment_id": key,
                "plan_id": "2",
            }
        ]
        self.row["received"] = [key]
        result = self.execute("--apply", blocked=True)
        self.assertEqual(result["findings"][0]["code"], "plan_conflict")

    def test_reactivation(self):
        self.purchase()
        self.purchase("2024-06-01", "2024-06-30")
        self.row["events"] = [
            {"timestamp": "2024-03-01T10:00:00Z", "id": 3, "event": "terminated"}
        ]
        self.execute("--apply")
        self.assertFalse(Subscription.objects.earliest("expires").enabled)
        self.assertTrue(Subscription.objects.latest("expires").enabled)

    def test_reconciliation_guard(self):
        self.purchase()
        with self.settings(
            HOSTED_ENTITLEMENTS_ENABLED=True,
            HOSTED_ENTITLEMENTS_ALLOWLIST={(self.service.pk, 42)},
        ):
            self.execute("--apply", blocked=True)
        self.assertFalse(HostedReconstruction.objects.exists())
        self.assertFalse(HostedEntitlementPublication.objects.exists())

    def test_wrong_owner_and_billing(self):
        payment = self.purchase()
        other = Customer.objects.create(origin=HOSTED_ORIGIN, user_id=-1)
        Payment.objects.filter(pk=payment.pk).update(customer=other)
        self.execute("--apply", blocked=True)
        Payment.objects.filter(pk=payment.pk).update(
            customer=self.customer, extra={"billing": 45}
        )
        self.execute("--apply", blocked=True)
        self.assertFalse(Subscription.objects.exists())

    def test_snapshot(self):
        self.purchase()
        self.row["acknowledged_at"] = None
        self.assertEqual(
            self.execute("--apply", blocked=True)["findings"][0]["code"],
            "stale_inventory",
        )

    def test_migration(self):
        self.purchase()
        self.snapshot["state"] = self.row["state"] = "terminated"
        self.snapshot["historical_migration"] = {"reason": "customer_merge"}
        self.service.save(update_fields=["hosted_snapshot"])
        self.assertEqual(self.execute("--apply")["status"], "historical_migration")
        self.assertFalse(Subscription.objects.exists())

    def test_unpaid(self):
        self.row.update(
            state="trial",
            customer_id=None,
            acknowledged_at=None,
            snapshot_at=None,
            id=81,
        )
        self.assertEqual(self.execute("--apply")["status"], "deferred")

    def test_recurring_conflict(self):
        payment = self.purchase(recurring="y")
        self.row["recurring_payment"] = str(payment.pk)
        self.row["references"][str(payment.pk)].append("billing.recurring")
        self.assertEqual(
            self.execute("--apply", blocked=True)["findings"][0]["code"],
            "recurring_conflict",
        )

    def test_rollback(self):
        self.purchase()
        with patch(
            "weblate_web.hosted_reconstruction.calculate_entitlement",
            return_value=Outcome("ambiguous"),
        ):
            self.execute("--apply", blocked=True)
        self.assertFalse(HostedReconstruction.objects.exists())
        self.assertFalse(Subscription.objects.exists())

    def test_invalid_export_before_apply(self):
        self.purchase()
        self.data["billings"].append({"id": 43})
        self.data["generated_at"] = timezone.now().isoformat()
        self.path.write_text(json.dumps(self.data))
        with self.assertRaises(CommandError):
            call_command(COMMAND, "--hosted-inventory", str(self.path), "--apply")
        self.assertFalse(Subscription.objects.exists())

    def test_existing_discount_mixed_services(self):
        self.customer.discount = Discount.objects.create(
            percents=50, description="Nonprofit"
        )
        self.customer.save(update_fields=["discount"])
        self.row["plan_id"] = 3
        self.snapshot["plan"] = self.row["plan"] = "basic-for-non-profit"
        self.service.save(update_fields=["hosted_snapshot"])
        payment = self.purchase("2023-02-01", "2024-01-31", 3, "y")
        Payment.objects.filter(pk=payment.pk).update(amount=130)
        self.execute("--apply")
        other = Service.objects.create(
            customer=self.customer, hosted_billing=43, hosted_snapshot={"plan": "40k"}
        )
        result = self.execute("--verify", blocked=True)
        self.assertTrue(result["findings"][0]["mixed_services"])
        self.assertEqual(result["findings"][0]["other_services"], [other.pk])

    def test_refresh_and_stale_export(self):
        self.purchase()
        self.execute("--apply")
        first = self.data.pop("generated_at")
        self.assertEqual(self.execute("--apply")["status"], "synchronized")
        self.purchase("2024-03-01", "2024-03-31")
        self.data.pop("generated_at")
        self.execute("--apply")
        self.data["generated_at"] = first
        self.assertEqual(
            self.execute("--verify", blocked=True)["findings"][0]["code"],
            "stale_inventory",
        )

    def test_unavailable_package(self):
        self.purchase()
        self.package.delete()
        self.assertEqual(
            self.execute("--apply", blocked=True)["findings"][0]["code"],
            "missing_package",
        )

    def test_rejected_invoice(self):
        payment = self.purchase()
        Payment.objects.filter(pk=payment.pk).update(state=Payment.REJECTED)
        self.assertEqual(
            self.execute("--apply", blocked=True)["findings"][0]["code"],
            "payment_unavailable",
        )

    def test_inconsistent_dates(self):
        self.purchase()
        self.purchase("2024-02-15", "2024-03-14")
        self.assertEqual(
            self.execute("--apply", blocked=True)["findings"][0]["code"],
            "overlapping_periods",
        )


class ReconstructionEvidenceTest(ReconstructionTestCase):
    def prepaid(self, first: int, second: int, *, receipt: bool) -> None:
        self.data["plans"]["4"] = "160k"
        Package.objects.create(
            name="hosted:160k-m", price=120, category=ServiceCategory.SHARED
        )
        self.row["plan_id"] = second
        self.snapshot["plan"] = self.row["plan"] = self.data["plans"][str(second)]
        self.service.save(update_fields=["hosted_snapshot"])
        self.purchase("2090-12-01", "2090-12-31", first)
        payment = self.purchase("2091-01-01", "2091-01-31", second)
        if receipt:
            self.row["received"] = [str(payment.pk)]
            self.row["events"] = [
                {
                    "id": 8,
                    "event": "payment",
                    "payment_id": str(payment.pk),
                    "timestamp": "2090-12-10T00:00:00Z",
                    "old_plan_id": first,
                    "new_plan_id": second,
                }
            ]
        self.data["generated_at"] = "2090-12-14T00:00:00Z"
        with patch(
            "django.utils.timezone.now", return_value=datetime(2090, 12, 15, tzinfo=UTC)
        ):
            for mode in ([], ["--apply"], ["--verify"]):
                result = self.execute(*mode, blocked=True)
                finding = result["findings"][0]
                self.assertEqual(finding["code"], "effective_plan_mismatch")
                self.assertEqual(
                    finding["website_plan"], self.data["plans"][str(first)]
                )
                self.assertEqual(finding["hosted_plan"], self.row["plan"])
            self.assertEqual(finding["subscription"], Subscription.objects.get().pk)
        with patch(
            "django.utils.timezone.now", return_value=datetime(2091, 1, 1, tzinfo=UTC)
        ):
            self.execute("--verify")

    def test_legacy_package_limits(self):
        for slug, (_, _, strings, _, _) in LEGACY_HOSTED_PACKAGES.items():
            for suffix in ("", "-m"):
                self.assertEqual(
                    HOSTED_PACKAGE_LIMITS[f"hosted:{slug}{suffix}"], strings
                )

    def test_prepaid_legacy_upgrade(self):
        self.data["plans"]["4"] = "10k"
        Package.objects.create(
            name="hosted:10k", price=470, category=ServiceCategory.SHARED
        )
        self.row.update(plan_id=4, plan="10k")
        self.snapshot["plan"] = "10k"
        self.service.save(update_fields=["hosted_snapshot"])
        self.purchase("2090-01-01", "2090-12-31", 2, "y")
        upgrade = self.purchase("2091-01-01", "2091-12-31", 4, "y")
        received = datetime(2090, 12, 12, tzinfo=UTC)
        self.row["received"] = [str(upgrade.pk)]
        self.row["events"] = [
            {
                "id": 8,
                "event": "payment",
                "payment_id": str(upgrade.pk),
                "timestamp": received.isoformat(),
                "old_plan_id": 2,
                "new_plan_id": 4,
            }
        ]
        with patch(
            "django.utils.timezone.now", return_value=received + timedelta(days=1)
        ):
            self.assertEqual(self.execute("--apply")["entitlement"]["plan"], "10k")
            self.assertEqual(HostedPlanPeriod.objects.get().until, received)
            self.assertEqual(self.execute("--verify")["status"], "synchronized")

    def test_prepaid_upgrade_at_receipt(self):
        for key, name in (("4", "10k"), ("5", "160k")):
            self.data["plans"][key] = name
            Package.objects.create(
                name=f"hosted:{name}", price=120, category=ServiceCategory.SHARED
            )
        self.row.update(plan_id=5, plan="160k")
        self.snapshot["plan"] = "160k"
        self.service.save(update_fields=["hosted_snapshot"])
        self.purchase("2090-02-19", "2091-02-18", 4, "y")
        upgrade = self.purchase("2091-02-19", "2092-02-18", 5, "y")
        received = datetime(2090, 12, 12, 12, 34, 56, tzinfo=UTC)
        with patch(
            "django.utils.timezone.now", return_value=received + timedelta(days=1)
        ):
            # An earlier import may have retained the invoice boundary.
            self.execute("--apply", blocked=True)
            self.row["received"] = [str(upgrade.pk)]
            self.row["events"] = [
                {
                    "id": 8,
                    "event": "payment",
                    "payment_id": str(upgrade.pk),
                    "timestamp": received.isoformat(),
                    "old_plan_id": 4,
                    "new_plan_id": 5,
                }
            ]
            self.data.pop("generated_at")
            self.row["events"][0]["old_plan_id"] = 1
            self.assertFalse(self.execute(blocked=True)["immediate_upgrades"])
            self.row["events"][0]["old_plan_id"] = 4
            self.row["events"].append({**self.row["events"][0], "id": 9})
            self.assertFalse(self.execute(blocked=True)["immediate_upgrades"])
            self.row["events"].pop()
            self.assertEqual(self.execute()["status"], "would_update")
            report = self.execute("--apply")
            self.assertEqual(report["status"], "updated")
            self.assertEqual(report["entitlement"]["plan"], "160k")
            self.assertEqual(
                report["immediate_upgrades"][0]["effective_at"], received.isoformat()
            )
            self.assertEqual(
                report["purchases"][1]["start"], "2091-02-18T23:00:00+00:00"
            )
            self.assertEqual(self.execute("--verify")["status"], "synchronized")
            self.assertEqual(self.execute("--apply")["status"], "synchronized")
        sub = Subscription.objects.get()
        self.assertEqual(sub.expires, midnight(date(2092, 2, 19), HOSTED_ZONE))
        self.assertEqual(HostedPlanPeriod.objects.get().until, received)
        for now, plan in (
            (received - timedelta(microseconds=1), "10k"),
            (received, "160k"),
        ):
            entitlement = calculate_entitlement(
                self.service, now, include_reconstructed=True
            )
            if isinstance(entitlement, Outcome):
                self.fail(entitlement.status)
            self.assertEqual(entitlement.plan, plan)

    def test_prepaid_upgrade(self):
        self.prepaid(1, 4, receipt=False)

    def test_prepaid_downgrade(self):
        self.prepaid(4, 1, receipt=True)

    def test_duplicate_recovered_number(self):
        payment = self.purchase()
        Payment.objects.filter(pk=payment.pk).update(invoice="INV777")
        Service.objects.create(
            customer=self.customer,
            hosted_billing=43,
            hosted_snapshot=self.snapshot,
            hosted_snapshot_at=self.service.hosted_snapshot_at,
        )
        other = {
            **self.row,
            "id": 43,
            "references": {},
            "invoices": [{**self.row["invoices"][0], "payment": None, "ref": "INV777"}],
        }
        self.data["billings"].append(other)
        for _ in range(2):
            for args in (
                [],
                ["--apply", "--batch-size=1"],
                ["--billing=42", "--apply"],
                ["--billing=43", "--verify"],
            ):
                result = self.execute(*args, blocked=True)
                self.assertEqual(
                    result["findings"][0],
                    {"code": "ambiguous_payment", "payments": [str(payment.pk)]},
                )
            self.data["billings"].reverse()
        self.assertFalse(Subscription.objects.exists())

    def test_recovered_repeat_family(self):
        original = self.purchase()
        repeat = self.purchase("2024-03-01", "2024-03-31", repeat=original)
        Payment.objects.filter(pk=repeat.pk).update(extra={"billing": 43})
        self.data["billings"].append(
            {**self.row, "id": 43, "references": {}, "invoices": []}
        )
        finding = self.execute("--billing=42", "--apply", blocked=True)["findings"][0]
        self.assertEqual(
            finding["payments"], sorted([str(original.pk), str(repeat.pk)])
        )
        self.assertFalse(Subscription.objects.exists())

    def test_timezone_required(self):
        self.purchase()
        self.data.pop("time_zone")
        self.data["generated_at"] = timezone.now().isoformat()
        for zone in (None, "Invalid/Zone"):
            if zone:
                self.data["time_zone"] = zone
            self.path.write_text(json.dumps(self.data))
            with self.assertRaises(CommandError):
                call_command(COMMAND, "--hosted-inventory", str(self.path), "--apply")
        self.assertFalse(Subscription.objects.exists())

    def test_export_timezone(self):
        self.purchase("2024-03-01", "2024-03-31")
        self.assertEqual(
            self.execute()["purchases"][0]["end"], "2024-03-31T22:00:00+00:00"
        )
        self.data["time_zone"] = "UTC"
        self.execute("--apply")
        self.assertEqual(
            Subscription.objects.get().expires, datetime(2024, 4, 1, tzinfo=UTC)
        )

    def test_historical_monthly_period(self):
        first = self.purchase("2019-01-31", "2019-02-28")
        Payment.objects.filter(pk=first.pk).update(extra={"plan": 1})
        self.purchase("2019-03-01", "2019-03-31")
        result = self.execute("--apply")
        self.assertEqual([p["period"] for p in result["purchases"]], ["m", "m"])
        self.assertEqual(result["purchases"][0]["end"], "2019-02-28T23:00:00+00:00")
        self.assertEqual(result["purchases"][0]["end"], result["purchases"][1]["start"])
        self.assertEqual(
            Subscription.objects.get().expires, datetime(2019, 3, 31, 22, tzinfo=UTC)
        )
        self.assertEqual(self.execute("--apply")["status"], "synchronized")
        self.execute("--verify")

    def test_historical_yearly_period(self):
        self.row.update(plan_id=2, plan="basic")
        self.snapshot["plan"] = "basic"
        self.service.save(update_fields=["hosted_snapshot"])
        self.purchase("2016-02-29", "2017-02-28", 2, "y")
        result = self.execute("--apply")
        self.assertEqual(result["purchases"][0]["period"], "y")
        self.assertEqual(
            Subscription.objects.get().expires, datetime(2017, 2, 28, 23, tzinfo=UTC)
        )
        self.execute("--verify")

    def test_historical_period_conflicting_metadata(self):
        self.purchase("2018-01-01", "2018-02-01", period="y")
        finding = self.execute("--apply", blocked=True)["findings"][0]
        self.assertEqual(finding["code"], "conflicting_period")
        self.assertEqual(finding["derived"], "m")
        self.assertEqual(finding["periods"], ["y"])
        self.assertFalse(Subscription.objects.exists())

    def test_historical_negative_invoice(self):
        self.purchase("2018-01-01", "2018-02-01")
        self.row["invoices"][0]["amount"] = -70
        finding = self.execute("--apply", blocked=True)["findings"][0]
        self.assertEqual(finding["code"], "conflicting_period")
        self.assertTrue(finding["negative_amount"])
        self.assertFalse(Subscription.objects.exists())

    def test_historical_period_overlap(self):
        self.purchase("2018-01-01", "2018-02-01")
        self.purchase("2018-02-01", "2018-02-28")
        self.assertEqual(
            self.execute("--apply", blocked=True)["findings"][0]["code"],
            "overlapping_periods",
        )

    def test_partial_period(self):
        self.purchase(end="2024-02-15")
        for end in ("2024-02-15", "2024-03-02"):
            with self.subTest(end=end):
                self.row["invoices"][0]["end"] = end
                finding = self.execute("--apply", blocked=True)["findings"][0]
                self.assertEqual(finding["code"], "conflicting_period")
                self.assertIsNone(finding["derived"])
                self.assertEqual(finding["start"], "2024-02-01")
                self.assertEqual(finding["end"], end)
                self.assertEqual(
                    finding["expected_ends"]["m"], ["2024-02-29", "2024-03-01"]
                )
                self.assertEqual(
                    finding["expected_ends"]["y"], ["2025-01-31", "2025-02-01"]
                )

    def test_mysql_insert_without_returned_ids(self):
        self.purchase("2023-02-01", "2024-01-31", 2, "y")
        self.purchase()
        insert = Subscription.objects.bulk_create

        def no_ids(rows):
            insert(rows)
            for item in rows:
                item.pk = None

        with patch.object(Subscription.objects, "bulk_create", no_ids):
            self.execute("--apply")
        sub = Subscription.objects.get()
        self.assertEqual(sub.past_payments.count(), 1)
        self.assertEqual(sub.hostedplanperiod_set.count(), 1)
        self.execute("--verify")

    def schedule(self):
        key = str(self.purchase(recurring="m").pk)
        self.row["references"][key].append("billing.recurring")
        self.row.update(
            recurring_payment=key,
            inactive_recurring_notification="2024-02-01T12:00:00Z",
            inactive_recurring_disable="2024-02-15T12:00:00Z",
        )
        self.row["events"] = [
            {
                "timestamp": "2024-02-01T12:00:00Z",
                "id": 1,
                "event": "inactive_recurring_scheduled",
                "planned_disable": self.row["inactive_recurring_disable"],
            }
        ]
        return key

    def test_pending_then_cleared(self):
        self.schedule()
        result = self.execute("--apply", blocked=True)
        self.assertTrue(result["findings"][0]["overdue"])
        self.assertEqual(result["recurring"]["status"], "pending_cancellation")
        self.assertEqual(
            HostedReconstruction.objects.get().evidence["recurring"],
            result["recurring"],
        )
        self.execute("--verify", blocked=True)
        self.row.update(
            inactive_recurring_notification=None, inactive_recurring_disable=None
        )
        self.row["events"].append(
            {
                "timestamp": "2024-02-10T12:00:00Z",
                "id": 2,
                "event": "inactive_recurring_cleared",
            }
        )
        self.assertEqual(self.execute("--apply")["recurring"]["status"], "active")

    def test_pending_then_disabled(self):
        key = self.schedule()
        self.row["events"][0]["planned_disable"] = "2024-02-16T12:00:00Z"
        self.execute("--apply", blocked=True)
        self.assertFalse(Subscription.objects.exists())
        self.row.update(
            inactive_recurring_notification=None,
            inactive_recurring_disable=None,
            recurring_payment=None,
        )
        self.row["references"][key].remove("billing.recurring")
        self.row["events"].append(
            {
                "timestamp": "2024-02-16T12:00:00Z",
                "id": 2,
                "event": "disabled_recurring",
            }
        )
        self.assertEqual(self.execute("--apply")["recurring"]["status"], "cancelled")

    def test_merge_chain(self):
        self.merge()
        self.assertEqual(self.execute("--apply")["merged_billings"], [40, 41])
        self.assertEqual(self.execute("--billing=40")["status"], "merged")
        self.execute("--verify")

    def test_verify_merged_source(self):
        self.merge()
        source = Service.objects.create(customer=self.customer, hosted_billing=40)
        self.assertEqual(self.execute("--billing=40", "--apply")["status"], "merged")
        self.assertFalse(Subscription.objects.exists())
        for selector in ("--billing=40", f"--service={source.pk}"):
            result = self.execute(selector, "--verify", blocked=True)
            self.assertEqual(result["billing"], 42)
            self.assertEqual(result["findings"][0]["code"], "reconstruction_required")
        self.execute("--apply")
        self.assertEqual(
            self.execute("--billing=40", "--verify")["status"], "synchronized"
        )
        Subscription.objects.update(enabled=False)
        result = self.execute("--billing=40", "--verify", blocked=True)
        self.assertEqual(
            result["findings"][0]["code"], "existing_subscription_conflict"
        )

    def test_invalid_merge(self):
        self.merge()
        self.row["events"][0]["source_billing_id"] = 42
        finding = self.execute("--apply", blocked=True)["findings"][0]
        self.assertEqual(finding["reason"], "invalid_merge_chain")
        self.row["events"][0].pop("source_billing_id")
        finding = self.execute("--apply", blocked=True)["findings"][0]
        self.assertEqual(finding["reason"], "missing_merge_identifiers")
        self.assertEqual(finding["event"], 40)
        self.assertFalse(Subscription.objects.exists())

    def test_merge_other_payer(self):
        self.merge()
        other = Customer.objects.create(origin=HOSTED_ORIGIN, user_id=-1)
        Payment.objects.update(customer=other)
        self.assertEqual(
            self.execute("--apply", blocked=True)["findings"][0]["code"],
            "payment_customer_conflict",
        )

    def test_automatic_termination(self):
        self.purchase()
        self.row["events"] = [
            {
                "timestamp": "2024-03-01T10:00:00Z",
                "id": 3,
                "event": "automatic_termination",
            }
        ]
        self.execute("--apply", blocked=True)
        self.purchase("2024-06-01", "2024-06-30")
        self.data.pop("generated_at")
        self.execute("--apply")
        self.assertFalse(Subscription.objects.earliest("expires").enabled)

    def test_batched_deferral(self):
        self.data["billings"] = [
            {
                **self.row,
                "id": i,
                "state": "trial",
                "customer_id": None,
                "snapshot_at": None,
                "acknowledged_at": None,
            }
            for i in range(100, 300)
        ]
        with self.assertNumQueries(8):
            self.assertEqual(self.execute()["status"], "deferred")

    def test_numeric_package(self):
        sub = Subscription.objects.create(
            service=self.service, package=self.package, expires=timezone.now()
        )
        payment = Payment.objects.create(
            customer=self.customer, amount=10, extra={"subscription": str(sub.pk)}
        )
        invoice = Invoice.objects.create(
            customer=self.customer,
            kind=InvoiceKind.PROFORMA,
            category=ServiceCategory.SHARED,
            extra={"subscription": str(sub.pk)},
        )
        invoices, match = renewal_obligations(self.service)
        self.assertNotIn(invoice.pk, invoices)
        Invoice.objects.filter(pk=invoice.pk).update(extra={"subscription": sub.pk})
        self.assertIn(invoice.pk, renewal_obligations(self.service)[0])
        self.assertFalse(Payment.objects.filter(match).exists())
        Payment.objects.filter(pk=payment.pk).update(extra={"subscription": sub.pk})
        self.assertTrue(Payment.objects.filter(match).exists())

    def test_category_resolution(self):
        self.purchase()
        self.purchase("2024-03-01", "2024-03-31")
        self.execute("--apply")
        sub = Subscription.objects.get()
        Payment.objects.update(extra={})
        payment = Payment.objects.create(
            customer=self.customer,
            amount=50,
            state=Payment.PROCESSED,
            extra={"subscription": sub.pk},
        )
        Payment.objects.update(created=datetime(2023, 1, 1, tzinfo=UTC))
        rows = IncomeView()._get_payment_summary_rows(  # pylint: disable=protected-access
            year=2023, period="month"
        )
        self.assertEqual(
            [row["category"] for row in rows], [ServiceCategory.SHARED] * 3
        )
        with (
            patch.object(Invoice, "generate_files"),
            patch.object(Invoice, "generate_receipt"),
        ):
            Backend(payment).generate_invoice()
        self.assertEqual(Invoice.objects.get().category, ServiceCategory.SHARED)

    def test_equivalent_nonprofit_plan(self):
        self.row.update(plan_id=2, plan="basic")
        self.snapshot["plan"] = "basic"
        self.service.save(update_fields=["hosted_snapshot"])
        self.customer.discount = Discount.objects.create(
            percents=50, description="Nonprofit"
        )
        self.customer.save(update_fields=["discount"])
        payment = self.purchase("2090-01-01", "2090-12-31", 3, "y")
        Payment.objects.filter(pk=payment.pk).update(amount=130)
        with patch(
            "django.utils.timezone.now", return_value=datetime(2090, 2, 1, tzinfo=UTC)
        ):
            self.execute("--apply")
            self.execute("--verify")

    def test_merge_source_with_obligation(self):
        self.merge()
        Payment.objects.create(
            customer=self.customer, amount=10, extra={"billing": "40"}
        )
        self.assertEqual(
            self.execute("--apply", blocked=True)["findings"][0]["code"],
            "outstanding_payment",
        )

    def test_merge_source_customer(self):
        self.merge()
        self.data["billings"][1]["customer_id"] = self.customer.pk + 1
        self.assertEqual(
            self.execute("--apply", blocked=True)["findings"][0]["code"],
            "merge_conflict",
        )

    def test_deferred_candidate_with_payment(self):
        self.row.update(id=100, customer_id=None, state="trial")
        Payment.objects.create(
            customer=self.customer, amount=10, extra={"billing": 100}
        )
        self.assertEqual(
            self.execute("--apply", blocked=True)["findings"][0]["code"],
            "outstanding_payment",
        )

    def test_cancel_deadline_in_future(self):
        self.schedule()
        self.row["inactive_recurring_disable"] = self.row["events"][0][
            "planned_disable"
        ] = "2090-02-15T12:00:00Z"
        self.assertFalse(
            self.execute("--apply", blocked=True)["findings"][0]["overdue"]
        )

    def test_deferred_candidate_with_unresolved_cancellation(self):
        self.row.update(id=100, customer_id=None, state="trial")
        root = Payment.objects.create(
            customer=self.customer, amount=10, state=Payment.PROCESSED
        )
        Payment.objects.create(
            customer=self.customer,
            amount=10,
            extra={"billing": 100},
            repeat=root,
            backend="thepay2-card",
            state=Payment.CANCELLED,
            details={"recurring_attempt": 1},
        )
        self.assertEqual(
            self.execute("--apply", blocked=True)["findings"][0]["code"],
            "outstanding_payment",
        )


class ReconstructionDiscountTest(ReconstructionTestCase):
    def approve_discount(self, **overrides):
        path = self.path.with_name("discounts.json")
        approval = {
            "billing": self.row["id"],
            "customer": self.customer.pk,
            "service": self.service.pk,
            "plan": self.row["plan"],
            "percent": 50,
            "current_percent": 0,
            **overrides,
        }
        path.write_text(json.dumps([approval]))
        return f"--discount-approvals={path}"

    def test_discount_at_transfer(self):
        self.purchase("2023-02-01", "2024-01-31", 2, "y")
        self.purchase("2024-02-01", "2025-01-31", 3, "y")
        self.row.update(plan_id=3, plan="basic-for-non-profit", state="terminated")
        self.snapshot.update(plan=self.row["plan"], state="terminated")
        self.service.save(update_fields=["hosted_snapshot"])
        option = self.approve_discount()
        before = list(Payment.objects.values())
        self.assertEqual(
            self.execute(option)["discount"]["action"], "apply_at_transfer"
        )
        self.assertFalse(HostedReconstruction.objects.exists())
        self.execute("--apply", blocked=True)
        self.execute("--verify", option, blocked=True)
        self.assertEqual(self.execute("--apply", option)["status"], "updated")
        result = self.execute("--verify")
        self.assertTrue(result["discount"]["mixed"])
        self.assertTrue(result["discount"]["price_differences"])
        self.assertEqual(result["discount"]["required_percent"], 50)
        self.assertEqual(self.execute("--apply")["status"], "synchronized")
        self.customer.refresh_from_db()
        self.assertIsNone(self.customer.discount_id)
        self.assertEqual(before, list(Payment.objects.values()))
        self.assertEqual(
            HostedReconstruction.objects.get().evidence["discount_approval"][
                "customer"
            ],
            self.customer.pk,
        )

    def test_retain_approved_regular_discount(self):
        self.purchase()
        discount = Discount.objects.create(percents=50, description="Reviewed")
        self.customer.discount = discount
        self.customer.save(update_fields=["discount"])
        self.execute("--verify", blocked=True)
        result = self.execute("--apply", self.approve_discount(current_percent=50))
        self.assertEqual(result["discount"]["action"], "retain")
        self.assertEqual(self.execute("--verify")["discount"]["required_percent"], 50)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.discount_id, discount.pk)
        self.customer.discount = None
        self.customer.save(update_fields=["discount"])
        self.assertEqual(
            self.execute("--apply", blocked=True)["findings"][0]["code"],
            "discount_approval_conflict",
        )

    def test_retain_discount_with_inactive_service(self):
        self.purchase()
        self.customer.discount = Discount.objects.create(
            percents=50, description="Reviewed"
        )
        self.customer.save(update_fields=["discount"])
        other = Service.objects.create(
            customer=self.customer,
            hosted_billing=43,
            hosted_snapshot={"state": "terminated"},
        )
        result = self.execute("--apply", self.approve_discount(current_percent=50))
        self.assertEqual(result["inactive_services"], [other.pk])
        self.assertEqual(result["discount"]["action"], "retain")
        self.execute("--verify")
        Payment.objects.create(customer=self.customer, amount=70, extra={"billing": 43})
        self.assertEqual(
            self.execute("--verify", blocked=True)["findings"][0]["code"],
            "discount_approval_conflict",
        )

    def test_discount_approval_conflicts(self):
        self.purchase()
        for change in (
            {"service": self.service.pk + 1},
            {"customer": self.customer.pk + 1},
            {"plan": "basic"},
            {"current_percent": 50},
        ):
            with self.subTest(change=change):
                result = self.execute(
                    "--apply", self.approve_discount(**change), blocked=True
                )
                self.assertEqual(
                    result["findings"][0]["code"], "discount_approval_conflict"
                )
        Service.objects.create(customer=self.customer, hosted_billing=43)
        self.execute("--apply", self.approve_discount(), blocked=True)
        self.assertFalse(HostedReconstruction.objects.exists())

    def test_invalid_discount_approval(self):
        self.purchase()
        self.path.write_text(
            json.dumps({**self.data, "generated_at": timezone.now().isoformat()})
        )
        with self.assertRaisesMessage(
            CommandError, "Invalid Hosted discount approvals"
        ):
            call_command(
                COMMAND,
                "--hosted-inventory",
                str(self.path),
                "--apply",
                self.approve_discount(percent=100),
            )
        self.assertFalse(HostedReconstruction.objects.exists())


class ReconstructionMergeTest(ReconstructionTestCase):
    def setUp(self):
        super().setUp()
        self.merge()
        self.old = self.customer.pk + 100
        self.source = self.data["billings"][1]
        self.source["customer_id"] = self.old
        self.interaction = self.proof(self.old)

    def proof(self, old, customer=None):
        return Interaction.objects.create(
            customer=customer or self.customer,
            origin=Interaction.Origin.MERGE,
            details={"merged_customer_id": old},
        )

    def conflict(self, reason):
        result = self.execute("--apply", blocked=True)
        finding = result["findings"][0]
        self.assertEqual(finding["code"], "merge_conflict")
        self.assertEqual(finding["reason"], reason)
        self.assertFalse(Subscription.objects.exists())
        return finding

    def test_deleted_customer(self):
        Service.objects.create(customer=self.customer, hosted_billing=40)
        expected = [
            {
                "billing": 40,
                "customer": self.old,
                "survivor": self.customer.pk,
                "interaction": self.interaction.pk,
            }
        ]
        self.assertEqual(self.execute("--billing=40")["crm_merges"], expected)
        self.assertEqual(self.execute("--apply")["crm_merges"], expected)
        self.assertEqual(
            HostedReconstruction.objects.get().evidence["crm_merges"], expected
        )
        self.assertEqual(self.execute("--verify")["status"], "synchronized")
        self.assertEqual(self.execute("--apply")["status"], "synchronized")
        self.assertEqual(Payment.objects.get().customer_id, self.customer.pk)

    def test_chain_with_old_destination_customer(self):
        self.row["customer_id"] = self.old + 1
        moved = self.proof(self.old + 1)
        result = self.execute("--apply")
        self.assertEqual(result["customer"], self.customer.pk)
        self.assertEqual(
            [proof["interaction"] for proof in result["crm_merges"]],
            [self.interaction.pk, moved.pk],
        )
        self.execute("--verify")

    def test_other_survivor(self):
        other = Customer.objects.create(origin=HOSTED_ORIGIN, user_id=-1)
        Interaction.objects.update(customer=other)
        self.conflict("customer_mismatch")

    def test_source_service_owner(self):
        other = Customer.objects.create(origin=HOSTED_ORIGIN, user_id=-1)
        source = Service.objects.create(customer=other, hosted_billing=40)
        self.assertEqual(self.conflict("customer_mismatch")["service"], source.pk)

    def test_unstructured_merge(self):
        Interaction.objects.update(details={"merged_customer_id": str(self.old)})
        self.conflict("customer_mismatch")

    def test_live_customer(self):
        Customer.objects.create(pk=self.old, origin=HOSTED_ORIGIN, user_id=-1)
        self.conflict("customer_mismatch")

    def test_duplicate_claim(self):
        other = Customer.objects.create(origin=HOSTED_ORIGIN, user_id=-1)
        second = self.proof(self.old, other)
        finding = self.conflict("ambiguous_customer_merge")
        self.assertEqual(finding["interactions"], [self.interaction.pk, second.pk])

    def test_merge_after_export(self):
        self.data["generated_at"] = timezone.now().isoformat()
        Interaction.objects.update(timestamp=timezone.now() + timedelta(days=1))
        self.conflict("merge_after_export")

    def test_merge_proof_revalidated(self):
        def change(*args):
            Interaction.objects.filter(pk=self.interaction.pk).delete()
            return apply_plan(*args)

        with patch(
            "weblate_web.management.commands.reconstruct_hosted_subscriptions.apply_plan",
            change,
        ):
            self.conflict("customer_mismatch")

    def test_source_has_history(self):
        self.source["invoices"] = self.row["invoices"]
        self.source["references"] = self.row["references"]
        self.conflict("source_has_remaining_history")

    def test_no_billing_merge(self):
        self.row["events"].clear()
        self.row["customer_id"] = self.old
        Payment.objects.update(extra={"billing": 42, "plan": 1})
        self.assertEqual(
            self.execute("--billing=42", blocked=True)["findings"][0]["code"],
            "customer_conflict",
        )

    def test_wrong_payment_owner(self):
        other = Customer.objects.create(origin=HOSTED_ORIGIN, user_id=-1)
        Payment.objects.update(customer=other)
        self.assertEqual(
            self.execute("--apply", blocked=True)["findings"][0]["code"],
            "payment_customer_conflict",
        )


class ReconstructionAdjustmentTest(ReconstructionTestCase):
    def test_consecutive_adjustments(self):
        self.purchase("2023-07-29", "2024-03-28", 2, "y")
        self.purchase("2024-03-29", "2024-09-28", 2, "y")
        self.purchase("2024-09-29", "2024-11-28")
        self.purchase("2024-11-29", "2025-10-28")
        result = self.execute("--apply")
        self.assertEqual(
            [p["period"] for p in result["purchases"]], ["y", "y", "m", "m"]
        )
        self.assertEqual(result["purchases"][0]["end"], "2024-03-28T23:00:00+00:00")
        self.assertEqual(
            HostedPlanPeriod.objects.get().until,
            midnight(date(2024, 9, 29), HOSTED_ZONE),
        )
        self.assertEqual(
            Subscription.objects.get().expires,
            midnight(date(2025, 10, 29), HOSTED_ZONE),
        )
        self.assertEqual(self.execute("--apply")["status"], "synchronized")
        self.execute("--verify")

    def test_adjustment_requires_payment_period(self):
        self.purchase()
        payment = self.purchase("2024-03-01", "2024-06-30")
        for period in (None, "q", "b"):
            with self.subTest(period=period):
                Payment.objects.filter(pk=payment.pk).update(
                    extra={"plan": 1, "period": period}
                )
                self.assertEqual(
                    self.execute("--apply", blocked=True)["findings"][0]["code"],
                    "conflicting_period",
                )
        self.assertFalse(Subscription.objects.exists())

    def test_adjustment_conflicting_receipt(self):
        self.purchase()
        payment = self.purchase("2024-03-01", "2024-06-30")
        self.row["received"] = [str(payment.pk)]
        self.row["events"] = [
            {
                "event": "payment",
                "id": 1,
                "payment_id": str(payment.pk),
                "timestamp": "2024-03-01T10:00:00Z",
                "period": "y",
            }
        ]
        self.assertEqual(
            self.execute("--apply", blocked=True)["findings"][0]["code"],
            "conflicting_period",
        )

    def test_adjustment_bounds(self):
        self.purchase()
        self.purchase("2024-03-01", "2024-06-30")
        for start, end in (
            ("2024-04-01", "2024-06-30"),
            ("2024-03-01", "2024-06-29"),
            ("2024-03-01", "2025-03-31"),
        ):
            with self.subTest(start=start, end=end):
                self.row["invoices"][1].update(start=start, end=end)
                self.assertEqual(
                    self.execute("--apply", blocked=True)["findings"][0]["code"],
                    "conflicting_period",
                )

    def test_duplicate_merge(self):
        self.merge()
        self.row["events"].append({**self.row["events"][-1], "id": 42})
        self.assertEqual(self.execute("--apply")["merged_billings"], [40, 41])
        self.execute("--verify")
        self.row["events"].append(
            {**self.row["events"][-1], "id": 43, "source_billing_id": 40}
        )
        finding = self.execute("--verify", blocked=True)["findings"][0]
        self.assertEqual(finding["reason"], "invalid_merge_chain")

    def rejected_source(self):
        self.merge()
        payment = Payment.objects.create(
            customer=self.customer,
            amount=10,
            state=Payment.REJECTED,
            extra={"billing": 40},
        )
        self.data["billings"][1].update(
            state="terminated",
            references={str(payment.pk): ["event:55"]},
            events=[
                {
                    "id": 55,
                    "event": "payment_rejected",
                    "outcome": "rejected",
                    "timestamp": "2024-03-02T10:00:00Z",
                    "payment_id": str(payment.pk),
                }
            ],
        )
        return payment

    def test_rejected_source(self):
        payment = self.rejected_source()
        result = self.execute("--apply")
        self.assertNotIn(str(payment.pk), result["payments"])
        self.assertEqual(self.execute("--billing=40")["status"], "merged")
        self.execute("--verify")
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.REJECTED)

    def test_rejected_source_unconfirmed(self):
        payment = self.rejected_source()
        for state in (Payment.PENDING, Payment.PROCESSED):
            with self.subTest(state=state):
                Payment.objects.filter(pk=payment.pk).update(state=state)
                self.execute("--apply", blocked=True)
        payment.delete()
        self.assertEqual(
            self.execute("--apply", blocked=True)["findings"][0]["reason"],
            "source_has_remaining_history",
        )
        self.assertFalse(Subscription.objects.exists())

    def test_rejected_source_revalidated(self):
        payment = self.rejected_source()

        def change(*args):
            Payment.objects.filter(pk=payment.pk).update(state=Payment.PROCESSED)
            return apply_plan(*args)

        with patch(
            "weblate_web.management.commands.reconstruct_hosted_subscriptions.apply_plan",
            change,
        ):
            self.execute("--apply", blocked=True)
        self.assertFalse(Subscription.objects.exists())


class PlanApprovalTest(ReconstructionTestCase):
    def approvals(self, invoices, **kwargs):
        path = self.path.with_name("plans.json")
        entry = {
            "billing": 42,
            "customer": self.customer.pk,
            "service": self.service.pk,
            "plan": "40k",
            "invoices": invoices,
            **kwargs,
        }
        path.write_text(json.dumps([entry]))
        return "--plan-approvals", str(path)

    def test_historical_plan_and_last_invoice_change(self):
        Package.objects.create(
            name="hosted:enterprise", price=100, category=ServiceCategory.SHARED
        )
        self.purchase("2023-02-01", "2024-01-31", 9, "y")
        self.purchase()
        args = self.approvals([1], plan="enterprise", historical_plan_id=9)
        self.assertEqual(self.execute(*args)["status"], "would_create")
        self.assertFalse(HostedReconstruction.objects.exists())
        result = self.execute("--apply", *args)
        self.assertEqual(
            [p["plan"] for p in result["purchases"]], ["enterprise", "40k"]
        )
        self.assertEqual(
            self.execute("--verify")["plan_approval"], result["plan_approval"]
        )
        self.assertEqual(self.execute("--apply")["status"], "synchronized")
        self.data["plans"]["9"] = "basic"
        self.assertEqual(
            self.execute(blocked=True)["findings"][0]["code"], "plan_approval_conflict"
        )

    def test_manual_legacy_invoice(self):
        Package.objects.create(
            name="hosted:medium", price=68, category=ServiceCategory.SHARED
        )
        self.row["invoices"].append(
            {
                "id": 1,
                "start": "2023-02-01",
                "end": "2024-01-31",
                "amount": 499,
                "ref": "A",
                "currency": "EUR",
                "payment": None,
            }
        )
        self.purchase()
        result = self.execute("--apply", *self.approvals([1], plan="medium"))
        self.assertEqual(result["purchases"][0]["package"], "hosted:medium")
        self.assertIsNone(result["purchases"][0]["payment"])
        self.execute("--verify")

    def test_gap_and_reactivation(self):
        self.purchase()
        self.purchase("2024-04-01", "2024-04-30")
        Payment.objects.update(extra={})
        self.row["events"] = [
            {"id": 1, "event": "terminated", "timestamp": "2024-02-20T10:00:00Z"}
        ]
        self.assertEqual(
            self.execute(blocked=True)["findings"][0]["code"], "missing_plan"
        )
        self.execute("--apply", *self.approvals([1, 2]))
        self.assertEqual(
            list(
                Subscription.objects.order_by("expires").values_list(
                    "enabled", flat=True
                )
            ),
            [False, True],
        )
        self.execute("--verify")

    def test_merged_billing(self):
        self.merge()
        Payment.objects.update(extra={"billing": 40})
        result = self.execute("--apply", *self.approvals([1]))
        self.assertEqual(result["plan_approval"]["plan"], "40k")
        self.execute("--verify")

    def test_invalid_approvals(self):
        self.purchase()
        for invoices in ([], [1, 1], [True], ["1"]):
            with (
                self.subTest(invoices=invoices),
                self.assertRaisesMessage(CommandError, "Invalid Hosted plan approvals"),
            ):
                self.path.write_text(
                    json.dumps(
                        {**self.data, "generated_at": timezone.now().isoformat()}
                    )
                )
                call_command(
                    COMMAND,
                    "--hosted-inventory",
                    str(self.path),
                    *self.approvals(invoices),
                )

    def test_approval_only_fills_gaps(self):
        self.purchase("2023-02-01", "2024-01-31", 2, "y")
        self.purchase(plan=None)
        result = self.execute("--apply", *self.approvals([1, 2]))
        self.assertEqual([p["plan"] for p in result["purchases"]], ["basic", "40k"])
        self.assertEqual(self.execute("--verify")["status"], "synchronized")

    def test_approval_cannot_replace_unknown_plan(self):
        self.purchase(plan=99)
        result = self.execute("--apply", *self.approvals([1]), blocked=True)
        self.assertEqual(result["findings"][0]["plan_ids"], ["99"])

    def test_conflicting_approvals(self):
        self.purchase()
        for fields in (
            {"service": self.service.pk + 1},
            {"customer": self.customer.pk + 1},
            {"invoices": [2]},
        ):
            with self.subTest(fields=fields):
                args = self.approvals(**{"invoices": [1], **fields})
                self.assertEqual(
                    self.execute("--apply", *args, blocked=True)["findings"][0]["code"],
                    "plan_approval_conflict",
                )
                self.assertFalse(Subscription.objects.exists())


class PlanInferenceTest(ReconstructionTestCase):
    def test_late_renewal_receipt(self):
        self.purchase()
        second = self.purchase("2024-03-01", "2024-03-31")
        Payment.objects.filter(pk=second.pk).update(extra={})
        self.row["state"] = self.snapshot["state"] = "terminated"
        self.service.save(update_fields=["hosted_snapshot"])
        self.row["received"] = [str(second.pk)]
        self.row["events"] = [
            {
                "id": 1,
                "event": "payment_rejected",
                "plan_id": 2,
                "timestamp": "2024-03-01T10:00:00Z",
            },
            {
                "id": 3,
                "event": "automatic_termination",
                "timestamp": "2024-04-02T10:00:00Z",
            },
            {
                "id": 4,
                "event": "payment",
                "payment_id": str(second.pk),
                "timestamp": "2024-04-10T10:00:00Z",
            },
        ]
        self.assertEqual(self.execute("--apply")["inferred_plans"], {"2": "40k"})
        self.assertFalse(Subscription.objects.get().enabled)
        self.execute("--verify")

    def test_noop_plan_change(self):
        first = self.purchase()
        Payment.objects.filter(pk=first.pk).update(extra={})
        self.row["events"] = [
            {
                "id": 1,
                "event": "plan_changed",
                "old_plan_id": 1,
                "new_plan_id": 1,
                "timestamp": "2024-04-11T10:00:00Z",
            }
        ]
        self.assertEqual(self.execute()["inferred_plans"], {"1": "40k"})
        self.row["events"][0]["old_plan_id"] = 2
        self.assertEqual(
            self.execute(blocked=True)["findings"][0]["code"], "missing_plan"
        )

    def test_inference_survives_plan_change(self):
        first = self.purchase()
        Payment.objects.filter(pk=first.pk).update(extra={})
        self.assertEqual(self.execute("--apply")["inferred_plans"], {"1": "40k"})
        self.row["plan"] = self.snapshot["plan"] = "basic"
        self.row["plan_id"] = 2
        self.service.save(update_fields=["hosted_snapshot"])
        self.purchase("2024-03-01", "2025-02-28", 2, "y")
        self.data.pop("generated_at")
        result = self.execute("--apply")
        self.assertEqual([p["plan"] for p in result["purchases"]], ["40k", "basic"])
        self.assertEqual(self.execute("--verify")["status"], "synchronized")
        Payment.objects.filter(pk=first.pk).update(extra={"plan": 2})
        self.assertEqual(
            self.execute("--apply", blocked=True)["findings"][0]["code"],
            "changed_history",
        )

    def test_conflicting_later_evidence(self):
        first = self.purchase("2023-02-01", "2024-01-31", 2, "y")
        Payment.objects.filter(pk=first.pk).update(extra={})
        second = self.purchase()
        Payment.objects.filter(pk=second.pk).update(extra={"plan": 2})
        self.assertEqual(
            self.execute(blocked=True)["findings"][0]["code"], "missing_plan"
        )


class HistoricalEvidenceTest(ReconstructionTestCase):
    def test_description_overrides_carried_plan(self):
        original = self.purchase("2022-02-01", "2023-01-31", 2, "y")
        Package.objects.create(
            name="hosted:40k", price=700, category=ServiceCategory.SHARED
        )
        self.purchase(
            "2023-02-01",
            "2024-01-31",
            None,
            "y",
            repeat=original,
            description="Weblate hosting (40k strings) [1 Feb 2023 - 1 Feb 2024]",
        )
        result = self.execute("--apply")
        self.assertEqual([p["plan"] for p in result["purchases"]], ["basic", "40k"])
        self.assertEqual(result["purchases"][1]["end"], "2024-01-31T23:00:00+00:00")
        self.assertEqual(self.execute("--verify")["status"], "synchronized")

    def test_legacy_description_before_upgrade(self):
        self.purchase(
            "2023-02-01",
            "2024-01-31",
            None,
            "y",
            description="Weblate hosting (Basic) [1 Feb 2023 - 31 Jan 2024]",
        )
        self.purchase()
        result = self.execute("--apply")
        self.assertEqual(result["purchases"][0]["plan"], "basic")
        self.assertNotIn("inferred_plans", result)
        self.execute("--verify")

    def test_nonprofit_description(self):
        Package.objects.create(
            name="hosted:10k-m", price=47, category=ServiceCategory.SHARED
        )
        self.purchase(
            plan=None,
            description="Weblate hosting (10k strings for non-profit) [1 Feb 2024 - 29 Feb 2024]",
        )
        self.purchase("2024-03-01", "2024-03-31")
        result = self.execute(blocked=True)
        self.assertEqual(result["purchases"][0]["plan"], "10k-3c1a385f")
        self.assertEqual(result["findings"][0]["code"], "discount_review")

    def test_conflicting_description(self):
        self.purchase(description="Weblate hosting (Basic) [1 Feb 2024 - 29 Feb 2024]")
        self.assertEqual(
            self.execute(blocked=True)["findings"][0]["code"], "plan_conflict"
        )

    def test_invoice_package_overrides_carried_plan(self):
        self.purchase("2023-02-01", "2024-01-31", 2, "y")
        invoice = Invoice.objects.create(
            customer=self.customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.SHARED,
        )
        invoice.invoiceitem_set.create(package=self.package, unit_price=70)
        self.purchase(plan=None, paid_invoice=invoice)
        result = self.execute("--apply")
        self.assertEqual([p["plan"] for p in result["purchases"]], ["basic", "40k"])
        self.execute("--verify")

    def test_invoice_preserves_nonprofit_tier(self):
        self.row["plan"] = self.snapshot["plan"] = "basic-for-non-profit"
        self.row["plan_id"] = 3
        self.service.save(update_fields=["hosted_snapshot"])
        invoice = Invoice.objects.create(
            customer=self.customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.SHARED,
        )
        invoice.invoiceitem_set.create(
            package=Package.objects.get(name="hosted:basic"), unit_price=130
        )
        self.purchase("2023-02-01", "2024-01-31", None, "y", paid_invoice=invoice)
        result = self.execute(blocked=True)
        self.assertEqual(result["purchases"][0]["plan"], "basic-for-non-profit")
        self.assertEqual(result["findings"][0]["required_percent"], 50)

    def test_conflicting_invoice_package(self):
        invoice = Invoice.objects.create(
            customer=self.customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.SHARED,
        )
        invoice.invoiceitem_set.create(
            package=Package.objects.get(name="hosted:basic"), unit_price=260
        )
        self.purchase(paid_invoice=invoice)
        result = self.execute("--apply", blocked=True)
        self.assertEqual(result["findings"][0]["code"], "invoice_package_conflict")
        invoice.invoiceitem_set.create(package=self.package, unit_price=70)
        self.assertEqual(
            self.execute(blocked=True)["findings"][0]["code"],
            "invoice_package_conflict",
        )
        self.assertFalse(Subscription.objects.exists())

    def test_later_coverage_for_original_payment(self):
        source = self.purchase("2024-03-01", "2024-03-31", recurring="m")
        repeat = self.purchase(repeat=source)
        key = str(source.pk)
        self.row["recurring_payment"] = key
        self.row["references"][key].append("billing.recurring")
        result = self.execute("--apply")
        self.assertEqual(result["recurring"]["source"], key)
        self.assertEqual(result["latest_payment"], str(repeat.pk))
        self.assertEqual(result["purchases"][0]["payment"], str(repeat.pk))
        sub = Subscription.objects.get()
        self.assertEqual(sub.payment, source)
        self.assertEqual(sub.past_payments.get(), repeat)
        self.assertEqual(self.execute("--verify")["status"], "synchronized")

    def test_later_source_still_requires_matching_backend_and_period(self):
        source = self.purchase("2024-03-01", "2024-03-31")
        self.purchase(repeat=source)
        for backend, period in (("other", "m"), ("card", "y")):
            with self.subTest(backend=backend, period=period):
                Payment.objects.filter(pk=source.pk).update(
                    backend=backend, recurring=period
                )
                finding = self.execute("--apply", blocked=True)["findings"][0]
                self.assertEqual(finding["code"], "recurring_conflict")
                self.assertFalse(Subscription.objects.exists())

    def test_reversed_payment_creation(self):
        source = self.purchase()
        repeat = self.purchase("2024-03-01", "2024-03-31", repeat=source)
        Payment.objects.filter(pk=repeat.pk).update(
            created=source.created - timedelta(days=1)
        )
        finding = self.execute("--apply", blocked=True)["findings"][0]
        self.assertEqual(finding["reason"], "source_chronology")

    def test_source_without_invoice(self):
        source = self.purchase()
        self.row["invoices"].clear()
        self.purchase(repeat=source)
        finding = self.execute("--apply", blocked=True)["findings"][0]
        self.assertEqual(
            finding, {"code": "missing_period", "payments": [str(source.pk)]}
        )
        self.assertFalse(Subscription.objects.exists())


class HistoricalCheckoutTest(ReconstructionTestCase):
    def checkout(self, key):
        self.row["references"][key] = ["event:1"]
        self.row["events"] = [
            {
                "id": 1,
                "event": "payment_initiated",
                "outcome": "initiated",
                "timestamp": "2023-01-01T00:00:00Z",
                "payment_id": key,
                "automatic": False,
            }
        ]

    def test_legacy_checkout_access(self):
        self.purchase()
        attempt = Payment.objects.create(
            customer=self.customer, amount=70, extra={"billing": 42}
        )
        key = str(attempt.pk)
        self.checkout(key)
        with self.settings(PAYMENT_LEGACY_PAYMENT_IDS=(key,)):
            self.assertEqual(protected_payment(attempt), "Review legacy exception")
            result = self.execute("--apply")
            self.assertEqual(
                result["ignored_checkouts"],
                [{"payment": key, "reason": "unpaid_legacy_checkout"}],
            )
            Payment.objects.filter(pk=attempt.pk).update(
                state=Payment.PENDING, backend="thepay2-card"
            )
            self.assertEqual(self.execute("--verify")["status"], "synchronized")
            self.assertEqual(self.execute("--apply")["status"], "synchronized")
            self.assertFalse(Subscription.objects.get().past_payments.exists())
            for fields, reason in (
                ({"details": {"transaction": "transfer"}}, "settlement_hold"),
                ({"invoice": "P202100012"}, "protection"),
                ({"state": Payment.ACCEPTED}, "settlement_hold"),
                (
                    {"extra": {"billing": 42, "hosted_reconciliation_required": True}},
                    "blocker",
                ),
            ):
                with self.subTest(fields=fields):
                    Payment.objects.filter(pk=attempt.pk).update(**fields)
                    result = self.execute("--verify", blocked=True)
                    info = result["outstanding_attempts"][0]
                    self.assertTrue(info["legacy_access"])
                    self.assertTrue(info[reason])
                    self.assertEqual(
                        result["findings"][0]["code"], "outstanding_payment"
                    )
                    Payment.objects.filter(pk=attempt.pk).update(
                        state=Payment.PENDING,
                        details={},
                        invoice="",
                        extra={"billing": 42},
                    )
            Payment.objects.filter(pk=attempt.pk).update(state=Payment.PROCESSED)
            self.assertEqual(
                self.execute("--verify", blocked=True)["findings"][0]["code"],
                "missing_period",
            )

    def test_legacy_checkout_requires_manual_initiation(self):
        attempt = Payment.objects.create(
            customer=self.customer, amount=70, extra={"billing": 42}
        )
        key = str(attempt.pk)
        self.checkout(key)
        self.row["events"][0]["automatic"] = True
        with self.settings(PAYMENT_LEGACY_PAYMENT_IDS=(key,)):
            result = self.execute("--apply", blocked=True)
            self.assertFalse(result["outstanding_attempts"][0]["initiation_only"])
            self.assertEqual(result["findings"][0]["code"], "outstanding_payment")

    def test_empty_terminated_bank_transfer(self):
        self.row.update(
            id=100,
            customer_id=None,
            state="terminated",
            paid=False,
            snapshot_at=None,
            acknowledged_at=None,
        )
        payment = Payment.objects.create(
            customer=self.customer,
            amount=70,
            extra={"billing": 100},
            backend="fio-bank",
            state=Payment.PENDING,
            invoice="P202100013",
        )
        Payment.objects.filter(pk=payment.pk).update(
            created=timezone.now() - timedelta(days=900)
        )
        before = list(Payment.objects.values())
        directory = self.path.parent / "proforma"
        with self.settings(PAYMENT_FAKTURACE=self.path.parent):
            unavailable = self.execute("--apply", blocked=True)
            self.assertEqual(
                unavailable["outstanding_attempts"][0]["archive_status"],
                "Historical archive unavailable",
            )
            directory.mkdir()
            document = directory / "P202100013.ini"
            document.write_text("[invoice]\ncontact=other\n")
            conflict = self.execute("--apply", blocked=True)
            self.assertEqual(
                conflict["outstanding_attempts"][0]["archive_status"],
                "Conflicting historical customer",
            )
            document.write_text(f"[invoice]\ncontact=web-{self.customer.pk}\n")
            result = self.execute("--apply")
            self.assertEqual(result["status"], "deferred")
            self.assertEqual(
                result["ignored_checkouts"][0]["reason"], "unpaid_historical_transfer"
            )
            self.execute("--verify")
            self.row["state"] = "trial"
            self.execute("--verify", blocked=True)
            self.row["state"] = "terminated"
            document.with_suffix(".paid").write_text("partial")
            paid = self.execute("--verify", blocked=True)
            self.assertEqual(
                paid["outstanding_attempts"][0]["archive_status"],
                "Historical payment marker found",
            )
        self.assertEqual(before, list(Payment.objects.values()))
        self.assertFalse(HostedReconstruction.objects.exists())

    def test_removed_initiation_only(self):
        self.purchase()
        key = str(uuid4())
        self.checkout(key)
        result = self.execute("--apply")
        self.assertEqual(
            result["ignored_checkouts"], [{"payment": key, "reason": "removed"}]
        )
        self.assertEqual(self.execute("--verify")["status"], "synchronized")
        self.row["references"][key].append("billing.all")
        self.assertEqual(
            self.execute("--verify", blocked=True)["findings"][0]["code"],
            "payment_unavailable",
        )

    def test_missing_recent_or_automatic(self):
        self.purchase()
        self.checkout(str(uuid4()))
        event = self.row["events"][0]
        event["automatic"] = True
        self.execute(blocked=True)
        event.update(automatic=False, timestamp=self.data["generated_at"])
        self.execute(blocked=True)
        event.update(timestamp="2023-01-01T00:00:00Z", review_required=True)
        self.execute(blocked=True)

    def test_unpaid_then_settled(self):
        self.purchase()
        attempt = Payment.objects.create(
            customer=self.customer, amount=70, state=Payment.NEW, extra={"billing": 42}
        )
        self.checkout(str(attempt.pk))
        self.assertEqual(
            self.execute("--apply")["ignored_checkouts"][0]["reason"], "unpaid"
        )
        Payment.objects.filter(pk=attempt.pk).update(state=Payment.PENDING)
        self.assertEqual(self.execute("--verify")["status"], "synchronized")
        for state, details in (
            (Payment.ACCEPTED, {}),
            (Payment.PENDING, {"transaction": "bank"}),
            (Payment.PENDING, {"settlement_review": True}),
        ):
            Payment.objects.filter(pk=attempt.pk).update(state=state, details=details)
            self.assertEqual(
                self.execute("--verify", blocked=True)["findings"][0]["code"],
                "outstanding_payment",
            )
        Payment.objects.filter(pk=attempt.pk).update(
            state=Payment.PROCESSED, details={}
        )
        result = self.execute("--verify", blocked=True)
        self.assertEqual(result["findings"][0]["code"], "missing_period")
        self.assertEqual(
            result["payment_details"][0]["amount"],
            str(Payment.objects.get(pk=attempt.pk).amount),
        )

    def test_unregistered_trial_checkout(self):
        attempt = Payment.objects.create(
            customer=self.customer, amount=10, state=Payment.NEW, extra={"billing": 81}
        )
        self.row.update(state="trial", customer_id=None, id=81)
        self.checkout(str(attempt.pk))
        self.assertEqual(self.execute("--verify")["status"], "deferred")
        self.assertFalse(HostedReconstruction.objects.exists())
        Payment.objects.filter(pk=attempt.pk).update(state=Payment.ACCEPTED)
        self.execute("--verify", blocked=True)

    def test_settlement_during_application(self):
        self.purchase()
        attempt = Payment.objects.create(
            customer=self.customer, amount=10, state=Payment.NEW, extra={"billing": 42}
        )
        self.checkout(str(attempt.pk))

        def settle(*args):
            Payment.objects.filter(pk=attempt.pk).update(state=Payment.PROCESSED)
            return apply_plan(*args)

        with patch(
            "weblate_web.management.commands.reconstruct_hosted_subscriptions.apply_plan",
            settle,
        ):
            self.assertEqual(
                self.execute("--apply", blocked=True)["findings"][0]["code"],
                "stale_inventory",
            )
        self.assertFalse(Subscription.objects.exists())

    def test_manual_invoice_match(self):
        invoice = Invoice.objects.create(
            customer=self.customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.SHARED,
            extra={"billing": 42},
        )
        invoice.invoiceitem_set.create(package=self.package, unit_price=70)
        invoice.refresh_from_db()
        self.row["invoices"] = [
            {
                "id": 1,
                "start": "2024-02-01",
                "end": "2024-02-29",
                "amount": 70,
                "currency": "EUR",
                "ref": "",
                "payment": None,
            }
        ]
        self.row["unresolved_sources"] = ["invoice:1"]
        self.assertEqual(
            self.execute(blocked=True)["findings"][0]["documents"][0]["number"],
            invoice.number,
        )
        self.row["invoices"][0]["ref"] = invoice.number
        self.assertEqual(self.execute("--apply")["manual_invoices"][0]["invoice"], 1)
        self.assertIsNone(Subscription.objects.get().payment)
        self.assertFalse(Payment.objects.exists())
        self.execute("--verify")


class NoncommercialHistoryTest(ReconstructionTestCase):
    def change_plan(self, plan):
        self.data["plans"]["4"] = plan
        self.row.update(plan_id=4, plan=plan, is_libre=True)
        self.snapshot["plan"] = plan
        self.service.save(update_fields=["hosted_snapshot"])
        self.row["events"] = [
            {
                "id": 1,
                "event": "plan_changed",
                "timestamp": "2024-04-01T00:00:00Z",
                "old_plan_id": 1,
                "new_plan_id": 4,
            }
        ]

    def test_libre_with_original_pointer(self):
        original = self.purchase(recurring="m")
        repeat = self.purchase("2024-03-01", "2024-03-31", repeat=original)
        key = str(original.pk)
        self.row["recurring_payment"] = key
        self.row["references"][key].append("billing.recurring")
        self.change_plan("libre")
        result = self.execute("--apply")
        self.assertEqual(
            result["noncommercial"]["changed_at"], self.row["events"][0]["timestamp"]
        )
        self.assertEqual(result["recurring"]["status"], "historical")
        self.assertEqual(result["recurring"]["source"], key)
        self.assertEqual(result["entitlement"]["state"], "expired")
        self.assertEqual(Subscription.objects.get().payment, repeat)
        self.assertEqual(self.execute("--verify")["status"], "synchronized")
        self.assertFalse(HostedEntitlementPublication.objects.exists())
        self.assertFalse(Subscription.objects.payment_lifecycle().exists())

    def test_unlimited_without_transition_date(self):
        self.purchase()
        self.change_plan("weblate-unlimited")
        self.row["events"].clear()
        result = self.execute("--apply")
        self.assertIsNone(result["noncommercial"]["changed_at"])
        self.assertEqual(result["package"], "hosted:40k-m")
        self.assertEqual(self.execute("--verify")["entitlement"]["state"], "expired")

    def test_future_commercial_coverage(self):
        self.purchase("2090-02-01", "2090-02-28")
        self.change_plan("libre")
        self.assertEqual(
            self.execute("--apply", blocked=True)["findings"][0]["code"],
            "commercial_coverage_remaining",
        )
        self.assertFalse(Subscription.objects.exists())


class InvoiceApprovalTest(ReconstructionTestCase):
    def approval(self, **fields):
        invoice = self.row["invoices"][0]
        item = {
            "billing": 42,
            "customer": self.customer.pk,
            "service": self.service.pk,
            "invoice": invoice["id"],
            "payment": invoice["payment"],
            "amount": str(invoice["amount"]),
            "currency": invoice["currency"],
            "start": invoice["start"],
            "end": invoice["end"],
            "plan": "40k",
            "period": "m",
            **fields,
        }
        path = self.path.with_name("approvals.json")
        path.write_text(json.dumps([item]))
        return f"--invoice-approvals={path}"

    def test_monthly_adjustments(self):
        p = self.purchase()
        Payment.objects.filter(pk=p.pk).update(extra={})
        invoice = self.row["invoices"][0]
        for end in (
            "2024-03-31",
            "2024-04-30",
            "2024-05-31",
            "2024-07-31",
            "2024-08-31",
        ):
            invoice.update(end=end, currency="mBTC", amount=119.654)
            result = self.execute(self.approval())
            self.assertEqual(result["purchases"][0]["period"], "m")
        self.assertFalse(Subscription.objects.exists())
        self.execute("--apply", self.approval())
        self.assertEqual(
            self.execute("--verify")["invoice_approvals"][0]["amount"], "119.654"
        )
        self.assertEqual(self.execute("--apply")["status"], "synchronized")
        invoice["amount"] = 119.65
        self.assertEqual(
            self.execute("--apply", blocked=True)["findings"][0]["code"],
            "invoice_approval_conflict",
        )

    def test_extended_year_and_description_correction(self):
        Package.objects.create(
            name="hosted:40k", category=ServiceCategory.SHARED, price=700
        )
        p = self.purchase(
            "2023-02-01",
            "2024-03-31",
            None,
            "y",
            description="Weblate hosting (Advanced) [1 Feb 2023 - 31 Jan 2024]",
        )
        result = self.execute(
            "--apply", self.approval(period="y", replaces_description="advanced")
        )
        self.assertEqual(result["purchases"][0]["plan"], "40k")
        self.assertEqual(
            Subscription.objects.get().expires, midnight(date(2024, 4, 1), HOSTED_ZONE)
        )
        self.execute("--verify")
        Payment.objects.filter(pk=p.pk).update(description="")
        self.execute("--verify", blocked=True)

    def test_bank_metadata_correction(self):
        invoice = Invoice.objects.create(
            customer=self.customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.SHARED,
        )
        invoice.invoiceitem_set.create(package=self.package, unit_price=70)
        p = self.purchase(plan=2, paid_invoice=invoice)
        self.execute(self.approval(), blocked=True)
        result = self.execute("--apply", self.approval(replaces_plan_id=2))
        self.assertEqual(result["package"], "hosted:40k-m")
        self.assertEqual(Payment.objects.get(pk=p.pk).extra["plan"], 2)
        self.execute("--verify")
        Payment.objects.filter(pk=p.pk).update(paid_invoice=None)
        self.execute("--verify", blocked=True)

    def test_stale_approval(self):
        self.purchase()
        for fields in (
            {"service": self.service.pk + 1},
            {"customer": self.customer.pk + 1},
            {"currency": "USD"},
            {"payment": str(uuid4())},
            {"start": "2024-01-01"},
            {"invoice": 2},
            {"period": "y"},
        ):
            with self.subTest(fields=fields):
                self.execute("--apply", self.approval(**fields), blocked=True)
        self.assertFalse(Subscription.objects.exists())

    def test_inherited_metadata(self):
        p = self.purchase(
            plan=2,
            description="Weblate hosting (40k strings) [1 Feb 2024 - 29 Feb 2024]",
        )
        self.execute(blocked=True)
        option = self.approval(inherited_plan_id=2)
        self.row["received"] = [str(p.pk)]
        self.row["events"] = [
            {
                "event": "payment",
                "id": 1,
                "payment_id": str(p.pk),
                "timestamp": "2024-02-01T10:00:00Z",
                "plan_id": 2,
            }
        ]
        self.execute(option, blocked=True)
        self.row["events"] = []
        self.assertEqual(self.execute("--apply", option)["purchases"][0]["plan"], "40k")
        self.execute("--verify")
        Payment.objects.filter(pk=p.pk).update(description="")
        self.execute("--verify", blocked=True)


class PaymentApprovalTest(ReconstructionTestCase):
    def approval(self, original, **fields):
        path = self.path.with_name("payments.json")
        entry = {
            "billing": 42,
            "customer": self.customer.pk,
            "service": self.service.pk,
            "invoice": original.invoice,
            "payment": str(original.pk),
            "amount": str(original.amount),
            "currency": "EUR",
            **fields,
        }
        path.write_text(json.dumps([entry]))
        return f"--payment-approvals={path}"

    def test_duplicate(self):
        original = self.purchase(invoice="1234")
        Payment.objects.filter(pk=original.pk).update(backend="import")
        self.row["invoices"][0]["ref"] = "1234"
        other = Payment.objects.create(
            customer=self.customer,
            invoice="1234",
            backend="import",
            amount=22,
            state=Payment.PROCESSED,
            extra={"billing": 42},
        )
        option = self.approval(
            original,
            reason="duplicate",
            duplicate_payment=str(other.pk),
            duplicate_amount="22",
            hosted_invoice=1,
        )
        self.execute(blocked=True)
        result = self.execute("--apply", option)
        self.assertEqual(result["latest_payment"], str(original.pk))
        self.assertEqual(result["payment_exclusions"]["payments"], [str(other.pk)])
        self.assertEqual(self.execute("--verify")["status"], "synchronized")
        Payment.objects.filter(pk=other.pk).update(amount=21)
        self.execute("--verify", blocked=True)

    def reversal(self):
        self.row["state"] = self.snapshot["state"] = "terminated"
        self.service.save(update_fields=["hosted_snapshot"])
        root = self.purchase()
        original = Payment.objects.create(
            customer=self.customer,
            amount=80,
            state=Payment.PROCESSED,
            invoice="1234",
            repeat=root,
            backend="card",
        )
        self.row["received"] = [str(original.pk)]
        self.row["references"][str(original.pk)] = ["billing.all"]
        self.row["events"] = [
            {
                "event": "payment",
                "id": 1,
                "payment_id": str(original.pk),
                "timestamp": "2024-03-01T10:00:00Z",
            }
        ]
        invoice = Invoice.objects.create(
            customer=self.customer,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.SHARED,
        )
        invoice.refresh_from_db()
        other = Payment.objects.create(
            customer=self.customer,
            amount=-80,
            state=Payment.PROCESSED,
            paid_invoice=invoice,
        )
        return root, original, other

    def test_reversal(self):
        root, original, other = self.reversal()
        before = list(Payment.objects.values())
        for reason in ("chargeback", "refund"):
            option = self.approval(
                original, reason=reason, reversal_invoice=other.paid_invoice.number
            )
            self.assertEqual(self.execute(option)["status"], "would_create")
        self.assertFalse(Subscription.objects.exists())
        result = self.execute("--apply", option)
        self.assertEqual(
            result["payment_exclusions"]["payments"], [str(original.pk), str(other.pk)]
        )
        self.assertEqual(result["latest_payment"], str(root.pk))
        sub = Subscription.objects.get()
        self.assertFalse(sub.enabled)
        self.assertEqual(sub.payment_id, root.pk)
        self.assertFalse(sub.past_payments.exists())
        self.execute("--verify")
        self.assertEqual(self.execute("--apply")["status"], "synchronized")
        self.assertEqual(before, list(Payment.objects.values()))
        self.assertFalse(HostedEntitlementPublication.objects.exists())

    def test_reversal_revalidation(self):
        _, original, other = self.reversal()
        option = self.approval(
            original, reason="refund", reversal_invoice=other.paid_invoice.number
        )

        def change(*args):
            Payment.objects.filter(pk=other.pk).update(amount=-79)
            return apply_plan(*args)

        with patch(
            "weblate_web.management.commands.reconstruct_hosted_subscriptions.apply_plan",
            change,
        ):
            result = self.execute("--apply", option, blocked=True)
        self.assertEqual(result["findings"][0]["code"], "payment_approval_conflict")
        self.assertFalse(Subscription.objects.exists())

    def test_reversal_conflicts(self):
        _, original, other = self.reversal()
        option = self.approval(
            original, reason="chargeback", reversal_invoice=other.paid_invoice.number
        )
        customer = Customer.objects.create(origin=HOSTED_ORIGIN, user_id=-1)
        for fields in (
            {"amount": -79},
            {"currency": Payment.CURRENCY_USD},
            {"customer": customer},
            {"state": Payment.PENDING},
        ):
            with self.subTest(fields=fields):
                Payment.objects.filter(pk=other.pk).update(**fields)
                self.execute("--apply", option, blocked=True)
                Payment.objects.filter(pk=other.pk).update(
                    amount=-80,
                    currency=Payment.CURRENCY_EUR,
                    customer=self.customer,
                    state=Payment.PROCESSED,
                )
        Payment.objects.create(
            customer=self.customer,
            amount=-80,
            state=Payment.PROCESSED,
            invoice=other.paid_invoice.number,
        )
        self.data.pop("generated_at")
        self.execute("--apply", option, blocked=True)
        self.assertFalse(Subscription.objects.exists())

    def test_null_service(self):
        p = self.purchase(invoice="1234")
        self.row["invoices"][0].update(payment=None, ref="1234")
        self.row["references"] = {}
        for value in (False, 0, self.service.pk + 1, None):
            Payment.objects.filter(pk=p.pk).update(extra={**p.extra, "service": value})
            self.execute(blocked=value is not None)

    def test_late_reactivation(self):
        self.purchase()
        late = self.purchase("2024-03-01", "2024-03-31")
        self.row["events"] = [
            {
                "id": 1,
                "event": "automatic_termination",
                "timestamp": "2024-03-07T10:00:00Z",
            }
        ]
        self.execute(blocked=True)
        receipt = {
            "id": 2,
            "event": "payment",
            "timestamp": "2024-03-25T10:00:00Z",
            "payment_id": str(late.pk),
        }
        self.row["received"] = [str(late.pk)]
        self.row["events"].extend([receipt, {**receipt, "id": 3}])
        self.execute(blocked=True)
        self.row["events"].pop()
        result = self.execute("--apply")
        self.assertEqual(
            result["reactivations"][0]["received_at"], "2024-03-25T10:00:00+00:00"
        )
        self.assertFalse(Subscription.objects.earliest("expires").enabled)
        latest = Subscription.objects.latest("expires")
        self.assertTrue(latest.enabled)
        self.assertEqual(
            latest.hosted_starts_at, midnight(date(2024, 3, 1), HOSTED_ZONE)
        )
        self.assertEqual(latest.expires, midnight(date(2024, 4, 1), HOSTED_ZONE))
        self.execute("--verify")
        self.purchase("2024-04-01", "2024-04-30")
        self.data.pop("generated_at")
        self.execute("--apply")
        self.assertEqual(Subscription.objects.count(), 2)
        self.row["state"] = self.snapshot["state"] = "terminated"
        self.service.save(update_fields=["hosted_snapshot"])
        self.row["events"].append(
            {"id": 4, "event": "terminated", "timestamp": "2024-04-15T10:00:00Z"}
        )
        self.execute("--apply")
        self.assertFalse(Subscription.objects.filter(enabled=True).exists())
        self.execute("--verify")


class HistoricalPaymentTest(ReconstructionTestCase):
    def charge(self, invoice="old", **fields):
        p = Payment.objects.create(
            customer=self.customer,
            amount=70,
            invoice=invoice,
            state=Payment.PROCESSED,
            backend="card",
            extra={"billing": 42},
            **fields,
        )
        Payment.objects.filter(pk=p.pk).update(
            created=datetime(2024, 2, 20, 12, tzinfo=UTC)
        )
        return p

    def approval(self, reason="historical_payment", **fields):
        result = self.execute(blocked=True)
        self.assertEqual(result["findings"][0]["code"], "missing_period")
        entry = {
            "billing": 42,
            "customer": self.customer.pk,
            "service": self.service.pk,
            "reason": reason,
            "history": sorted(result["payment_details"], key=itemgetter("invoice")),
            **fields,
        }
        path = self.path.with_name("history.json")
        path.write_text(json.dumps([entry]))
        return f"--payment-approvals={path}"

    def terminate(self):
        self.row.update(state="terminated", paid=False)
        self.snapshot.update(state="terminated", paid=False)
        self.service.save(update_fields=["hosted_snapshot"])

    def test_past_only(self):
        purchase = self.purchase()
        Payment.objects.filter(pk=purchase.pk).update(
            created=datetime(2024, 2, 1, tzinfo=UTC)
        )
        historical = self.charge(recurring="y")
        option = self.approval(hosted_invoice=1)
        before = list(Payment.objects.values())
        result = self.execute(option)
        self.assertFalse(Subscription.objects.exists())
        self.assertEqual(result["latest_payment"], str(purchase.pk))
        self.assertEqual(result["recurring"]["status"], "none")
        self.assertEqual(len(result["purchases"]), 1)
        self.execute("--apply", option)
        sub = Subscription.objects.get()
        self.assertEqual(sub.payment_id, purchase.pk)
        self.assertEqual(sub.past_payments.get().pk, historical.pk)
        self.assertEqual(sub.expires, midnight(date(2024, 3, 1), HOSTED_ZONE))
        self.assertEqual(before, list(Payment.objects.values()))
        self.assertEqual(self.execute("--apply")["status"], "synchronized")
        self.execute("--verify")
        self.charge("new")
        self.assertEqual(
            self.execute("--apply", blocked=True)["findings"][0]["code"],
            "missing_period",
        )
        self.assertEqual(sub.past_payments.count(), 1)

    def test_specific_episode(self):
        self.purchase()
        self.purchase("2024-06-01", "2024-06-30")
        charge = self.charge()
        self.execute("--apply", self.approval(hosted_invoice=2), blocked=True)
        self.execute("--apply", self.approval(hosted_invoice=1))
        self.assertEqual(
            Subscription.objects.earliest("expires").past_payments.get(), charge
        )
        self.assertFalse(Subscription.objects.latest("expires").past_payments.exists())
        Payment.objects.filter(pk=charge.pk).update(amount=99)
        self.assertEqual(
            self.execute("--verify", blocked=True)["findings"][0]["code"],
            "payment_approval_conflict",
        )

    def test_duplicate_group(self):
        root = self.purchase()
        Payment.objects.filter(pk=root.pk).update(
            created=datetime(2024, 2, 1, tzinfo=UTC)
        )
        original = self.charge("101", repeat=root)
        duplicate = self.charge("102", repeat=root)
        Payment.objects.filter(pk=duplicate.pk).update(
            created=datetime(2024, 2, 21, tzinfo=UTC)
        )
        retained = self.purchase("2024-03-01", "2024-03-31", invoice="103", repeat=root)
        self.row["invoices"][-1]["ref"] = "103"
        group = {
            "original": "101",
            "duplicates": ["102", "103"],
            "payment": str(retained.pk),
        }
        option = self.approval(hosted_invoice=2, duplicate_group=group)
        result = self.execute("--apply", option)
        sub = Subscription.objects.get()
        self.assertEqual(result["latest_payment"], str(retained.pk))
        self.assertEqual(sub.payment_id, retained.pk)
        self.assertEqual(set(sub.past_payments.all()), {original, duplicate, root})
        self.assertEqual(len(result["purchases"]), 2)
        self.execute("--verify")
        Payment.objects.filter(pk=retained.pk).update(amount=100)
        self.execute("--verify", blocked=True)

    def test_history_only(self):
        self.terminate()
        payment = self.charge(recurring="m")
        option = self.approval("historical_only")
        self.assertEqual(self.execute(option)["classification"], "historical_only")
        self.assertFalse(HostedReconstruction.objects.exists())
        self.execute("--verify", option, blocked=True)
        result = self.execute("--apply", option)
        self.assertEqual(result["subscriptions"], [])
        self.assertEqual(result["entitlement"], {"state": "missing"})
        self.assertIsNone(result["latest_payment"])
        self.assertEqual(
            HostedReconstruction.objects.get().evidence["payment_exclusions"][
                "payments"
            ],
            [str(payment.pk)],
        )
        self.assertFalse(Subscription.objects.exists())
        self.assertEqual(self.execute("--apply")["status"], "synchronized")
        self.execute("--verify")
        self.charge("new")
        self.execute("--apply", blocked=True)

    def test_dedicated_migration(self):
        self.terminate()
        self.charge()
        dedicated = Subscription.objects.create(
            service=Service.objects.create(customer=self.customer),
            package=Package.objects.create(
                name="dedicated", category=ServiceCategory.DEDICATED, price=100
            ),
            expires=midnight(date(2028, 1, 1), HOSTED_ZONE),
        )
        before = list(Subscription.objects.values())
        option = self.approval("dedicated_migration")
        self.execute("--apply", option)
        result = self.execute("--verify")
        self.assertEqual(result["classification"], "dedicated_migration")
        self.assertEqual(before, list(Subscription.objects.values()))
        self.assertEqual(Subscription.operational.get(), dedicated)
        self.assertFalse(HostedEntitlementPublication.objects.exists())
        self.row["state"] = self.snapshot["state"] = "active"
        self.service.save(update_fields=["hosted_snapshot"])
        self.execute("--apply", blocked=True)

    def test_recurring_source_blocked(self):
        self.purchase()
        charge = self.charge(recurring="m")
        option = self.approval(hosted_invoice=1)
        self.row["recurring_payment"] = str(charge.pk)
        self.row["references"][str(charge.pk)] = ["billing.recurring"]
        self.assertEqual(
            self.execute("--apply", option, blocked=True)["findings"][0]["code"],
            "payment_approval_conflict",
        )
        self.assertFalse(Subscription.objects.exists())


class CommercialTrialTest(ReconstructionTestCase):
    def setUp(self):
        super().setUp()
        self.row.update(state="trial", expiry="2090-01-02T00:00:00Z")
        self.snapshot["state"] = "trial"
        self.service.save(update_fields=["hosted_snapshot"])

    def test_expired_history_then_renewal(self):
        self.purchase()
        result = self.execute("--apply", blocked=True)
        self.assertEqual(result["status"], "created")
        self.assertEqual(result["findings"][0]["code"], "commercial_trial")
        self.assertEqual(result["entitlement"]["state"], "expired")
        end = midnight(date(2024, 3, 1), HOSTED_ZONE)
        self.assertEqual(Subscription.objects.get().expires, end)
        self.assertEqual(
            HostedReconstruction.objects.get().evidence["commercial_trial"],
            {"expires": self.row["expiry"], "purchased_until": end.isoformat()},
        )
        self.assertEqual(
            self.execute("--apply", blocked=True)["status"], "synchronized"
        )
        self.assertEqual(
            self.execute("--verify", blocked=True)["findings"][0]["code"],
            "commercial_trial",
        )
        self.row["state"] = self.snapshot["state"] = "active"
        self.service.save(update_fields=["hosted_snapshot"])
        self.purchase("2024-03-01", "2024-03-31")
        self.data.pop("generated_at")
        self.assertEqual(self.execute("--apply")["status"], "updated")
        self.assertNotIn(
            "commercial_trial", HostedReconstruction.objects.get().evidence
        )
        self.assertEqual(
            Subscription.objects.get().expires, midnight(date(2024, 4, 1), HOSTED_ZONE)
        )
        self.execute("--verify")
        self.assertFalse(HostedEntitlementPublication.objects.exists())

    def test_trial_terminated(self):
        self.purchase()
        self.execute("--apply", blocked=True)
        self.row["state"] = self.snapshot["state"] = "terminated"
        self.service.save(update_fields=["hosted_snapshot"])
        self.execute("--apply")
        self.assertEqual(self.execute("--verify")["entitlement"]["state"], "terminated")
        self.assertFalse(Subscription.objects.get().enabled)

    def test_trial_recurring_pointer(self):
        payment = self.purchase(recurring="m")
        self.row["recurring_payment"] = str(payment.pk)
        self.row["references"][str(payment.pk)].append("billing.recurring")
        self.assertEqual(self.execute("--apply", blocked=True)["status"], "blocked")
        self.assertFalse(Subscription.objects.exists())

    def test_trial_unexpired_coverage(self):
        self.purchase("2089-01-01", "2089-01-31")
        self.assertEqual(self.execute("--apply", blocked=True)["status"], "blocked")
        self.assertFalse(Subscription.objects.exists())
