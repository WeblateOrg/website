# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
from datetime import timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from weblate_web.categories import ServiceCategory
from weblate_web.hosted_reconciliation import compare, reconciliation
from weblate_web.invoices.models import Invoice, InvoiceKind
from weblate_web.management.commands.hosted_cutover import Audit
from weblate_web.models import (
    Package,
    Service,
    Subscription,
    add_subscription_past_payments,
)
from weblate_web.payments.models import Customer, Payment, ThePayNotification
from weblate_web.utils import HOSTED_ORIGIN, PAYMENTS_ORIGIN


class ReconciliationTest(TestCase):
    def setUp(self) -> None:
        self.left, self.right = [
            Customer.objects.create(
                user_id=-1, name=name, origin=HOSTED_ORIGIN, country="US", tax="ABC"
            )
            for name in ("<Alice>", "Alice")
        ]
        self.first = Payment.objects.create(
            customer=self.left,
            amount=10,
            state=Payment.PROCESSED,
            invoice="INV-42",
            extra={"billing": 42},
        )
        self.second = Payment.objects.create(
            customer=self.right, amount=12, state=Payment.PROCESSED, repeat=self.first
        )
        self.row: dict[str, Any] = {
            "id": 42,
            "active_libre": False,
            "state": "active",
            "payment_mode": "local",
            "references": {str(self.first.pk): ["billing.all"]},
            "received": [],
            "invalid_sources": [],
            "paid_history": True,
            "customer_id": None,
        }
        self.data: dict[str, Any] = {
            "version": 3,
            "generated_at": timezone.now().isoformat(),
            "legacy_payment_ids": [],
            "checkout_paused": True,
            "snapshots_enabled": False,
            "billings": [self.row],
            "outstanding": [],
        }

    def report(self, fmt: str = "json", mode: str = "reconcile") -> str:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "inventory.json"
            path.write_text(json.dumps(self.data))
            output = StringIO()
            call_command(
                "hosted_cutover",
                mode,
                "--hosted-inventory",
                str(path),
                "--format",
                fmt,
                stdout=output,
            )
            return output.getvalue()

    def test_reference_finding_actions(self) -> None:
        payment = Payment.objects.create(
            customer=Customer.objects.create(user_id=-1, origin=PAYMENTS_ORIGIN),
            amount=10,
            state=Payment.PROCESSED,
        )
        self.row.update(
            id=43,
            state="terminated",
            terminated=True,
            references={},
            invalid_sources=["invoice:123"],
        )
        self.data["billings"].append(
            {**self.row, "id": 44, "received": [str(payment.pk)], "invalid_sources": []}
        )
        findings = json.loads(self.report())["reference_findings"]
        self.assertEqual(
            {item["code"] for item in findings},
            {"unknown_payer", "payer_conflict", "payer_required", "invalid_reference"},
        )
        html = self.report("html")
        for item in findings:
            self.assertIn(item["code"], html)
            self.assertIn(item["action"], html)
        self.assertIn("invoice:123", html)
        self.assertIn(f"/admin/payments/payment/{payment.pk}/change/", html)

    def test_payment_review(self) -> None:
        self.second.delete()
        initial = Payment.objects.create(customer=self.left, amount=10)
        pending = Payment.objects.create(
            customer=self.right,
            amount=12,
            state=Payment.PENDING,
            backend="thepay2-card",
            extra={"billing": 42},
            details={"response": {"state": "waiting_for_payment"}},
        )
        pending.extra["subscription_upgrade"] = 987654
        pending.save(update_fields=["extra"])
        pending.customer.followups.create(
            follow_up_at=timezone.now(),
            details={"settlement_review_payment": str(pending.pk)},
        )
        ThePayNotification.enqueue(pending.pk)
        for payment in (initial, pending):
            self.data["outstanding"].append(
                {
                    "payment": str(payment.pk),
                    "state": "new" if payment == initial else "pending",
                    "customer": payment.customer_id,
                    "billing": payment.extra.get("billing"),
                    "legacy_candidate": False,
                }
            )
        self.data["outstanding"][1]["billing"] = "42"
        report = json.loads(self.report(mode="payments"))
        by_id = {row["payment"]: row for row in report["payments"]}
        purchase = by_id[str(initial.pk)]
        self.assertEqual(purchase["kind"], "Initial purchase")
        self.assertIsNone(purchase["billing"])
        attempt = by_id[str(pending.pk)]
        self.assertEqual(
            attempt["renewal"], "Payment / Subscription upgrade / Missing subscription"
        )
        self.assertTrue(attempt["notification_queued"])
        self.assertTrue(attempt["crm_followup"])
        self.assertEqual(attempt["expected_customer"], self.left.pk)
        self.assertEqual(attempt["action"], "Await notification processing")
        self.assertIn("waiting_for_payment", self.report("text", "payments"))
        html = self.report("html", "payments")
        self.assertIn("&lt;Alice&gt;", html)
        self.assertIn(self.left.get_absolute_url(), html)
        self.assertIn(attempt["renewal"], html)
        self.assertIn("Notification queued", html)
        self.assertIn("CRM follow-up recorded", html)
        pending.refresh_from_db()
        self.assertEqual(pending.state, Payment.PENDING)
        pending.state = Payment.ACCEPTED
        pending.save(update_fields=["state"])
        with self.assertRaisesMessage(CommandError, "Payment changed"):
            self.report(mode="payments")

    def test_overdue_days_only_for_overdue_invoices(self) -> None:
        self.second.delete()
        due = timezone.now().date() - timedelta(days=30)
        for paid in (True, False):
            invoice = Invoice.objects.create(
                kind=InvoiceKind.INVOICE,
                customer=self.left,
                category=ServiceCategory.SHARED,
                due_date=due,
            )
            payment = Payment.objects.create(
                customer=self.left,
                amount=10,
                paid_invoice=invoice if paid else None,
                draft_invoice=None if paid else invoice,
            )
            self.data["outstanding"].append(
                {
                    "payment": str(payment.pk),
                    "state": "new",
                    "customer": self.left.pk,
                    "billing": None,
                    "legacy_candidate": False,
                }
            )
        rows = json.loads(self.report(mode="payments"))["payments"]
        self.assertEqual(
            {row["invoice_status"]: row["overdue_days"] for row in rows},
            {"Paid or prepaid": None, "Overdue": 30},
        )
        html = self.report("html", "payments")
        self.assertEqual(html.count(f"Due {due}"), 2)
        self.assertEqual(html.count("30 days overdue"), 1)

    def test_review_superseded_checkouts(self) -> None:
        self.second.delete()
        checkout = Payment.objects.create(
            customer=self.left, amount=40, extra={"billing": "42", "plan": 1}
        )
        renewal = Payment.objects.create(
            customer=self.left, amount=40, extra={"billing": 42}, repeat=self.first
        )
        for attempt in (checkout, renewal):
            self.data["outstanding"].append(
                {
                    "payment": str(attempt.pk),
                    "state": "new",
                    "customer": self.left.pk,
                    "billing": 42,
                    "legacy_candidate": False,
                }
            )
        later = Payment.objects.create(
            customer=self.left,
            amount=80,
            extra={"billing": 42, "plan": 2},
            state=Payment.PROCESSED,
        )
        report = json.loads(self.report(mode="payments"))
        rows = {item["payment"]: item for item in report["payments"]}
        self.assertEqual(rows[str(checkout.pk)]["action"], "Cancel superseded checkout")
        self.assertEqual(rows[str(renewal.pk)]["action"], "Reconcile recurring attempt")
        for item in rows.values():
            self.assertEqual(item["later_payment"], str(later.pk))
            self.assertEqual(item["later_plan"], 2)
        self.assertIn(str(later.pk), self.report("text", "payments"))
        html = self.report("html", "payments")
        for payment in (checkout, renewal, later):
            self.assertIn(
                f'href="https://weblate.org/admin/payments/payment/{payment.pk}/change/"',
                html,
            )
        self.assertIn('href="https://hosted.weblate.org/billing/42/"', html)
        self.assertNotIn("/billing/None/", html)
        checkout.refresh_from_db()
        self.assertEqual(checkout.state, Payment.NEW)
        renewal.created = timezone.now() - timedelta(days=100)
        renewal.backend = "thepay2-card"
        renewal.save(update_fields=["created", "backend"])
        checkout.invoice = "OLD"
        checkout.save(update_fields=["invoice"])
        rows = {
            item["payment"]: item
            for item in json.loads(self.report(mode="payments"))["payments"]
        }
        self.assertTrue(rows[str(renewal.pk)]["recurring_eligible"])
        self.assertEqual(
            rows[str(checkout.pk)]["invoice_status"],
            "Historical reference without invoice",
        )
        self.assertFalse(rows[str(checkout.pk)]["recurring_eligible"])
        checkout.draft_invoice = Invoice.objects.create(
            customer=self.left, kind=InvoiceKind.DRAFT, category=ServiceCategory.SHARED
        )
        checkout.save(update_fields=["draft_invoice"])
        renewal.details = {"cleanup_review": "not_found"}
        renewal.save(update_fields=["details"])
        for fmt in ("json", "text", "html"):
            output = self.report(fmt, "payments")
            self.assertIn("Check stale recurring attempt", output)
            self.assertIn("not_found", output)
            self.assertIn("Draft", output)

    def test_manual_reconciliation(self) -> None:
        payment = Payment.objects.create(
            customer=self.left,
            amount=40,
            state=Payment.ACCEPTED,
            extra={"billing": 42, "hosted_reconciliation_required": True},
        )
        item = {
            "payment": str(payment.pk),
            "state": "accepted",
            "customer": self.left.pk,
            "billing": 42,
            "legacy_candidate": False,
            "reconciliation_required": True,
        }
        self.data["outstanding"] = [item]
        audit = Audit(verify=True)
        audit.run(self.data)
        codes = {entry["code"] for entry in audit.findings if entry["blocking"]}
        self.assertIn("reconciliation_required", codes)
        self.assertNotIn("outstanding_changed", codes)
        action = "Reconcile Hosted payment manually"
        for fmt in ("json", "text", "html"):
            self.assertIn(action, self.report(fmt, "payments"))
        report = json.loads(self.report(mode="payments"))
        self.assertEqual(report["summary"], {action: 1})
        self.assertTrue(report["payments"][0]["reconciliation_required"])
        self.assertFalse(report["payments"][0]["manual_candidate"])
        item["reconciliation_required"] = False
        audit = Audit(verify=True)
        audit.verify_inventory(self.data)
        self.assertIn("outstanding_changed", {row["code"] for row in audit.findings})
        with self.assertRaisesMessage(CommandError, "Payment changed"):
            self.report(mode="payments")
        item["reconciliation_required"] = 1
        with self.assertRaisesMessage(CommandError, "Invalid reconciliation_required"):
            self.report(mode="payments")
        del item["reconciliation_required"]
        self.assertIn(action, self.report(mode="payments"))
        for verify in (True, False):
            findings = Audit(verify=verify).run(self.data)["findings"]
            self.assertIn("reconciliation_required", {row["code"] for row in findings})
            self.assertNotIn("outstanding_changed", {row["code"] for row in findings})

    def test_payment_review_billing_ids(self) -> None:
        self.second.delete()
        payment = Payment.objects.create(
            customer=self.left, amount=10, extra={"billing": "42"}
        )
        self.data["outstanding"] = [
            {
                "payment": str(payment.pk),
                "state": "new",
                "customer": self.left.pk,
                "billing": 42,
                "legacy_candidate": False,
            }
        ]
        report = json.loads(self.report(mode="payments"))
        self.assertEqual(report["payments"][0]["expected_customer"], self.left.pk)
        for billing in (43, None):
            with self.subTest(billing=billing):
                self.data["outstanding"][0]["billing"] = billing
                with self.assertRaisesMessage(CommandError, "Payment changed"):
                    self.report(mode="payments")
        self.data["outstanding"][0]["billing"] = True
        with self.assertRaisesMessage(CommandError, "Invalid billing ID"):
            self.report(mode="payments")

    def test_identity(self) -> None:
        first = Customer(
            country="DE",
            vat="DE 123-456",
            name="ACME  inc",
            email="test@EXAMPLE.org",
            address=" Main St ",
        )
        other = Customer(
            country="DE",
            vat="de123456",
            name="Acme Inc",
            email="test@example.org",
            address="main st",
        )
        self.assertEqual(compare(first, other)["classification"], "Strong duplicate")
        other.vat = ""
        result = compare(first, other)
        self.assertEqual(result["classification"], "Possible duplicate")
        self.assertEqual(result["matches"], ["country", "name", "address", "email"])
        other.end_client = "A"
        first.end_client = "B"
        self.assertEqual(
            compare(first, other)["classification"], "Conflicting identity"
        )
        self.assertEqual(
            compare(Customer(), Customer())["classification"], "Insufficient evidence"
        )

    def test_formats_and_read_only(self) -> None:
        with CaptureQueriesContext(connection) as queries:
            result = self.report()
        self.assertFalse(
            any(
                q["sql"].lstrip().startswith(("INSERT", "UPDATE", "DELETE"))
                for q in queries
            )
        )
        self.assertEqual(result, self.report())
        group = json.loads(result)["groups"][0]
        self.assertEqual(group["pairs"][0]["decision"], "Ready for manual review")
        self.assertEqual(group["pairs"][0]["survivor"], self.right.pk)
        self.assertEqual(group["payments"][0]["invoice"], "INV-42")
        self.assertIn("Repeat crosses payers", group["payments"][1]["flags"])
        html = self.report("html")
        self.assertEqual(html.count("<main>"), 1)
        self.assertEqual(
            html.count(
                f'href="https://weblate.org/admin/payments/payment/{self.first.pk}/change/"'
            ),
            2,
        )
        self.assertIn('href="https://hosted.weblate.org/billing/42/"', html)
        self.assertIn("&lt;Alice&gt;", html)
        self.assertNotIn("<Alice>", html)
        self.assertIn(self.left.get_absolute_url(), html)
        self.assertIn("Billing 42", self.report("text"))
        with self.assertRaisesMessage(CommandError, "Blocking cutover findings"):
            self.report(mode="audit")

    def test_pairwise_comparison(self) -> None:
        third = Customer.objects.create(
            user_id=-1, name="Alice", country="US", tax="DEF", origin=HOSTED_ORIGIN
        )
        Payment.objects.create(
            customer=third, state=Payment.PROCESSED, amount=10, extra={"billing": "42"}
        )
        pairs = json.loads(self.report())["groups"][0]["pairs"]
        self.assertEqual(
            [pair["classification"] for pair in pairs],
            ["Strong duplicate", "Conflicting identity", "Conflicting identity"],
        )
        self.assertIsNone(pairs[-1]["survivor"])

    def test_account_risks(self) -> None:
        self.left.owners.add(User.objects.create(username="owner"))
        self.row["references"][str(self.first.pk)].append("billing.recurring")
        Payment.objects.create(customer=self.left, amount=12, state=Payment.PENDING)
        pair = json.loads(self.report())["groups"][0]["pairs"][0]
        self.assertEqual(pair["survivor"], self.left.pk)
        self.assertCountEqual(
            pair["concerns"],
            ["Outstanding payments", "Different owners", "Recurring payment"],
        )
        self.assertEqual(pair["decision"], "Requires reconciliation")
        self.right.origin = "https://example.org/"
        self.right.save()
        pair = json.loads(self.report())["groups"][0]["pairs"][0]
        self.assertIsNone(pair["survivor"])
        self.assertEqual(pair["decision"], "Incompatible")

    def test_services_and_invoice(self) -> None:
        service = Service.objects.create(customer=self.left, hosted_billing=100)
        Package.objects.create(name="community", price=0)
        sub = Subscription.objects.create(
            service=service,
            package=Package.objects.create(
                name="hosted:10k", price=100, category=ServiceCategory.SHARED
            ),
            expires=timezone.now(),
            payment=self.first,
        )
        invoice = Invoice.objects.create(
            customer=self.left,
            kind=InvoiceKind.INVOICE,
            category=ServiceCategory.SHARED,
            extra={"subscription": sub.pk},
        )
        group = json.loads(self.report())["groups"][0]
        self.assertEqual(group["customers"][0]["unpaid"][0]["id"], str(invoice.pk))
        self.assertEqual(group["customers"][0]["subscriptions"], [sub.pk])
        self.assertIsNone(group["pairs"][0]["survivor"])
        self.assertIn("Other billing claims", group["pairs"][0]["concerns"])
        self.first.paid_invoice = invoice
        self.first.save(update_fields=["paid_invoice"])
        self.assertIn(invoice.get_absolute_url(), self.report("html"))

    def test_shared_claim_and_open_checkout(self) -> None:
        other = Customer.objects.create(
            user_id=-1, origin=HOSTED_ORIGIN, name="<Outside>"
        )
        self.data["outstanding"] = [
            {
                "billing": "42",
                "customer": other.pk,
                "state": "pending",
                "legacy_candidate": False,
                "payment": "pending",
            }
        ]
        group = json.loads(self.report())["groups"][0]
        self.assertEqual(group["other_open_payers"], [other.pk])
        html = self.report("html")
        self.assertIn(other.get_absolute_url(), html)
        self.assertIn("&lt;Outside&gt;", html)
        self.assertIn(
            f"Outstanding payments: True, other open payers: [{other.pk}]",
            self.report("text"),
        )
        self.assertIsNone(group["pairs"][0]["survivor"])
        self.assertEqual(group["pairs"][0]["decision"], "Requires reconciliation")
        other = Customer.objects.create(
            user_id=-1, origin=HOSTED_ORIGIN, name="<Outside>"
        )
        self.data["outstanding"] = []
        self.data["billings"].append({**self.row, "id": 43})
        group = json.loads(self.report())["groups"][0]
        self.assertIn("Billing conflict", group["payments"][0]["flags"])
        self.assertIn("Other billing claims", group["pairs"][0]["concerns"])
        self.assertIsNone(group["pairs"][0]["survivor"])

    def test_linked_and_legacy_payers(self) -> None:
        self.row["customer_id"] = self.left.pk
        self.left.user_id = 123
        self.left.save()
        pair = json.loads(self.report())["groups"][0]["pairs"][0]
        self.assertIn("Different legacy purchasers", pair["concerns"])
        self.assertIn("Existing association", pair["concerns"])
        self.assertEqual(pair["survivor"], self.left.pk)

    def test_clean_inventory(self) -> None:
        self.second.customer = self.left
        self.second.save(update_fields=["customer"])
        self.assertEqual(json.loads(self.report())["groups"], [])

    def test_address_and_end_clients(self) -> None:
        left = Customer(city="Brno", postcode="60200")
        right = Customer(city="Brno", postcode="60200")
        self.assertEqual(
            compare(left, right)["classification"], "Insufficient evidence"
        )
        left.address_2 = "Main St 1"
        right.address_2 = "MAIN ST 1"
        self.assertEqual(compare(left, right)["classification"], "Possible duplicate")
        self.assertNotIn("end client", compare(self.left, self.right)["matches"])
        self.left.end_client = "Company"
        self.assertEqual(
            compare(self.left, self.right)["classification"], "Possible duplicate"
        )

    def test_unrelated_service(self) -> None:
        Service.objects.create(customer=self.left)
        pair = json.loads(self.report())["groups"][0]["pairs"][0]
        self.assertIsNone(pair["survivor"])

    def test_outside_services(self) -> None:
        other = Customer.objects.create(
            user_id=-1, origin=HOSTED_ORIGIN, name="Third party"
        )
        service = Service.objects.create(customer=other)
        Package.objects.create(name="community", price=0)
        package = Package.objects.create(
            name="hosted:10k", price=100, category=ServiceCategory.SHARED
        )
        current = Subscription.objects.create(
            service=service, package=package, expires=timezone.now(), payment=self.first
        )
        past = Subscription.objects.create(
            service=service,
            package=package,
            expires=timezone.now(),
            payment=Payment.objects.create(customer=other, amount=10),
        )
        add_subscription_past_payments(past, self.second)
        group = json.loads(self.report())["groups"][0]
        self.assertEqual(
            [item["subscription"] for item in group["outside_services"]],
            sorted([current.pk, past.pk]),
        )
        self.assertEqual(group["pairs"][0]["decision"], "Requires reconciliation")
        self.assertIsNone(group["pairs"][0]["survivor"])
        self.assertIn(other.get_absolute_url(), self.report("html"))
        self.assertIn(f"Owns service {service.pk}", self.report("html"))

        # A third payer in the group is still outside the first pair.
        Payment.objects.create(
            customer=other, amount=10, state=Payment.PROCESSED, extra={"billing": "42"}
        )
        group = json.loads(self.report())["groups"][0]
        self.assertEqual(group["outside_services"], [])
        self.assertEqual(group["pairs"][0]["decision"], "Requires reconciliation")
        self.assertIsNone(group["pairs"][0]["survivor"])

    def test_cancelled_thepay_renewal(self) -> None:
        renewal = Payment.objects.create(
            customer=self.left,
            amount=20,
            repeat=self.first,
            state=Payment.CANCELLED,
            backend="thepay2-card",
            details={"recurring_attempt": 1},
        )
        group = json.loads(self.report())["groups"][0]
        self.assertTrue(group["outstanding"])
        self.assertEqual(group["customers"][0]["open"][0]["id"], str(renewal.pk))
        self.assertIn("Outstanding payments", group["pairs"][0]["concerns"])
        for state in ("expired", "preauth_cancelled"):
            renewal.details["response"] = {"state": state}
            renewal.save(update_fields=["details"])
            self.assertFalse(json.loads(self.report())["groups"][0]["outstanding"])

    def test_batched_enrichment(self) -> None:
        Payment.objects.bulk_create(
            [
                Payment(
                    customer=self.left,
                    amount=10,
                    state=Payment.PROCESSED,
                    extra={"billing": 42},
                )
                for _ in range(50)
            ]
        )
        audit = Audit(verify=False).run(self.data)
        with self.assertNumQueries(9):
            report = reconciliation(self.data, audit)
        self.assertEqual(len(report["groups"][0]["payments"]), 52)
