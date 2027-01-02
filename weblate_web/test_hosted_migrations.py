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
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.template import Context, Template
from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override

from weblate_web.categories import ServiceCategory
from weblate_web.hosted_obligations import migration_obligations
from weblate_web.hosted_payment_report import payment_report
from weblate_web.hosted_reconciliation import reconciliation
from weblate_web.hosted_services import USAGE_FIELDS, apply_pending_hosted_owners
from weblate_web.invoices.models import Invoice, InvoiceKind
from weblate_web.management.commands.hosted_cutover import Audit
from weblate_web.models import (
    ExternalSyncState,
    HostedIdentity,
    Package,
    Service,
    ServiceKind,
    Subscription,
    add_subscription_past_payments,
)
from weblate_web.payments.invitations import get_invitation_token
from weblate_web.payments.models import Customer, CustomerOwnerInvitation, Payment
from weblate_web.test_hosted_services import post_snapshot
from weblate_web.utils import HOSTED_ORIGIN, PAYMENTS_ORIGIN


class HistoricalMigrationTest(TestCase):
    def setUp(self) -> None:
        self.customer = Customer.objects.create(user_id=-1, origin=HOSTED_ORIGIN)
        self.owner = User.objects.create_user(username="current-owner")
        self.customer.owners.add(self.owner)
        self.admin = User.objects.create_user(username="former-admin")
        HostedIdentity.objects.create(
            provider=settings.HOSTED_IDENTITY_PROVIDER,
            external_id="123",
            user=self.admin,
        )
        self.payment = Payment.objects.create(
            customer=self.customer,
            amount=20,
            state=Payment.PROCESSED,
            extra={"billing": 42},
        )
        Package.objects.create(name="community", price=0)
        self.sub = self.subscribe(ServiceCategory.DEDICATED)
        self.row: dict[str, Any] = {
            "id": 42,
            "state": "terminated",
            "terminated": True,
            "deleted": False,
            "payment_mode": "local",
            "active_libre": False,
            "paid_history": True,
            "references": {str(self.payment.pk): ["billing.all"]},
            "received": [],
            "invalid_sources": [],
            "administrators": ["123"],
            "customer_id": None,
        }
        self.data: dict[str, Any] = {
            "version": 3,
            "generated_at": timezone.now().isoformat(),
            "checkout_paused": True,
            "snapshots_enabled": True,
            "legacy_payment_ids": [],
            "billings": [self.row],
            "outstanding": [],
        }

    def subscribe(self, category: ServiceCategory) -> Subscription:
        return Subscription.objects.create(
            service=Service.objects.create(customer=self.customer),
            package=Package.objects.create(
                category=category, name=category.name.lower(), price=10
            ),
            expires=timezone.now() + timedelta(days=30),
        )

    def register(self) -> Service:
        result = post_snapshot(self.client, state="terminated", paid=False)
        self.assertEqual(result.status_code, 200)
        self.row.update(
            customer_id=self.customer.pk,
            snapshot_at=result.json()["snapshot_at"],
            acknowledged_at=result.json()["snapshot_at"],
        )
        return Service.objects.get(hosted_billing=42)

    def test_transferred_payment(self) -> None:
        add_subscription_past_payments(self.sub, self.payment)
        original = Service.objects.values().get()
        payment = Payment.objects.values().get()
        subscription = Subscription.objects.values().get()
        preview = Audit(verify=False).run(self.data)
        self.assertEqual(preview["summary"], {"historical_migration": 1})
        self.assertIsNone(preview["associations"][0]["service"])
        self.assertFalse(preview["findings"])
        service = self.register()
        self.assertNotEqual(service.pk, self.sub.service_id)
        self.assertEqual(service.customer, self.customer)
        self.assertEqual(
            service.hosted_snapshot["historical_migration"],
            preview["associations"][0]["migration"],
        )
        self.assertEqual(service.hosted_snapshot["state"], "terminated")
        self.assertEqual(service.report_set.count(), 1)
        self.assertFalse(service.hosted_administrators.exists())
        apply_pending_hosted_owners({"123"})
        verified = Audit(verify=True).run(self.data)
        self.assertEqual(verified["summary"], preview["summary"])
        self.assertFalse(verified["findings"])
        self.assertEqual(verified["associations"][0]["service"], service.pk)
        for day in (2, 2, 1, 3):
            result = post_snapshot(
                self.client,
                state="terminated",
                paid=False,
                administrators=[] if day == 3 else ["123", "456"],
                deleted=day == 3,
                registration="existing",
                snapshot_at=f"2026-10-0{day}T01:00:00Z",
            )
            self.assertEqual(result.json()["service_id"], service.pk)
        service.refresh_from_db()
        self.assertIn("historical_migration", service.hosted_snapshot)
        self.assertEqual(service.report_set.count(), 3)
        self.assertFalse(service.hosted_administrators.exists())
        self.assertEqual(list(self.customer.owners.all()), [self.owner])
        self.assertEqual(Customer.objects.count(), 1)
        self.assertEqual(Service.objects.count(), 2)
        self.assertEqual(Service.objects.values().get(pk=self.sub.service_id), original)
        self.assertEqual(Subscription.objects.values().get(), subscription)
        self.assertEqual(Payment.objects.values().get(), payment)
        self.assertEqual(self.sub.past_payments.get(), self.payment)

    def check_reactivation(self, service: Service) -> None:
        marker = service.hosted_snapshot["historical_migration"]
        expected = {"migration_reactivated"}
        if self.customer.origin != HOSTED_ORIGIN:
            expected.add("customer_origin")
        for day, state in enumerate(("trial", "active", "terminated"), 2):
            stamp = f"2026-10-0{day}T00:00:00Z"
            response = post_snapshot(
                self.client,
                state=state,
                paid=state == "active",
                administrators=["123", "456"],
                snapshot_at=stamp,
                plan="hosted-40k",
                usage=dict.fromkeys(USAGE_FIELDS, day * 10),
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["service_id"], service.pk)
            service.refresh_from_db()
            self.assertEqual(service.hosted_snapshot["historical_migration"], marker)
            self.assertEqual(service.hosted_snapshot["state"], state)
            self.assertEqual(service.hosted_snapshot["plan"], "hosted-40k")
            self.assertEqual(service.report_set.count(), day)
            self.assertEqual(service.site_projects, day * 10)
            self.assertFalse(service.hosted_administrators.exists())
            self.assertEqual(list(self.customer.owners.all()), [self.owner])
            self.row.update(
                state=state,
                terminated=state == "terminated",
                snapshot_at=stamp,
                acknowledged_at=stamp,
                administrators=["123", "456"],
            )
            for verify in (False, True):
                report = Audit(verify=verify).run(self.data)
                self.assertEqual(report["summary"], {"historical_migration": 1})
                self.assertEqual(
                    {item["code"] for item in report["findings"] if item["blocking"]},
                    set() if state == "terminated" else expected,
                )

    @override("en")
    def test_website_manages_owners(self) -> None:
        add_subscription_past_payments(self.sub, self.payment)
        self.register()
        self.client.force_login(self.owner)
        url = reverse("customer-owner", args=[self.customer.pk])
        self.assertIn(
            "Invite administrator",
            render_to_string(
                "snippets/customer-owners.html",
                {"customer": self.customer, "user": self.owner},
            ),
        )
        self.client.post(url, {"email": "invitee@example.com"})
        invitation = CustomerOwnerInvitation.objects.get(customer=self.customer)
        self.client.post(url, {"revoke": "1", "invitation": invitation.pk})
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, CustomerOwnerInvitation.Status.REVOKED)

        self.admin.email = "admin@example.com"
        self.admin.save(update_fields=["email"])
        self.client.post(url, {"email": self.admin.email})
        invitation = CustomerOwnerInvitation.objects.get(email=self.admin.email)
        self.client.force_login(self.admin)
        self.client.post(
            reverse(
                "customer-owner-invitation", args=[get_invitation_token(invitation)]
            )
        )
        self.assertIn(self.admin, self.customer.owners.all())
        self.client.force_login(self.owner)
        self.client.post(url, {"remove": "1", "owner": self.admin.pk})
        self.assertNotIn(self.admin, self.customer.owners.all())

    def test_mixed_customer(self) -> None:
        add_subscription_past_payments(self.sub, self.payment)
        service = self.register()
        grant = service.hosted_administrators.create(external_id="456")
        HostedIdentity.objects.create(
            provider=settings.HOSTED_IDENTITY_PROVIDER,
            external_id="456",
            user=User.objects.create_user(username="late"),
        )
        apply_pending_hosted_owners({"456"})
        grant.refresh_from_db()
        self.assertIsNone(grant.user_id)
        self.assertEqual(list(self.customer.owners.all()), [self.owner])
        self.assertEqual(
            Audit(verify=True).run(self.data)["findings"][0]["code"],
            "administrator_set",
        )
        service.hosted_administrators.create(external_id="123", user=self.admin)
        ordinary = Service.objects.create(customer=self.customer, hosted_billing=43)
        self.assertEqual(self.customer.hosted_workspaces, [ordinary])
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("customer-owner", args=[self.customer.pk]),
            {"email": "invitee@example.com"},
        )
        self.assertEqual(response.status_code, 404)
        post_snapshot(self.client, billing=43)
        self.assertIn(self.admin, self.customer.owners.all())
        post_snapshot(
            self.client,
            billing=43,
            administrators=[],
            snapshot_at="2026-10-02T00:00:00Z",
        )
        self.assertEqual(list(self.customer.owners.all()), [self.owner])

    def test_changed_origin(self) -> None:
        self.customer.origin = PAYMENTS_ORIGIN
        self.customer.save(update_fields=["origin"])
        self.sub.delete()
        support = self.subscribe(ServiceCategory.SUPPORT)
        preview = Audit(verify=False).run(self.data)
        self.assertFalse(preview["findings"])
        item = preview["associations"][0]
        self.assertEqual(item["origin"], PAYMENTS_ORIGIN)
        self.assertEqual(
            item["migration"],
            {
                "reason": "customer_origin",
                "services": [{"service": support.service_id, "category": "SUPPORT"}],
            },
        )
        service = self.register()
        self.assertFalse(Audit(verify=True).run(self.data)["findings"])
        self.assertEqual(service.customer.origin, PAYMENTS_ORIGIN)
        self.check_reactivation(service)

    def test_changed_origin_requires_evidence(self) -> None:
        self.customer.origin = PAYMENTS_ORIGIN
        self.customer.save(update_fields=["origin"])
        self.assertFalse(Audit(verify=False).run(self.data)["findings"])
        self.sub.delete()
        self.subscribe(ServiceCategory.DONATE)
        self.assertEqual(
            Audit(verify=False).run(self.data)["findings"][0]["code"], "customer_origin"
        )

    def test_changed_origin_with_separate_shared_service(self) -> None:
        self.customer.origin = PAYMENTS_ORIGIN
        self.customer.save(update_fields=["origin"])
        shared = self.subscribe(ServiceCategory.SHARED)
        add_subscription_past_payments(shared, self.payment)
        service = self.register()
        self.assertEqual(service.pk, shared.service_id)
        self.assertFalse(service.hosted_administrators.exists())
        self.assertEqual(list(self.customer.owners.all()), [self.owner])
        self.assertFalse(Audit(verify=True).run(self.data)["findings"])

    def test_unrelated_subscriptions_and_mismatched_customer(self) -> None:
        support = self.subscribe(ServiceCategory.SUPPORT)
        add_subscription_past_payments(support, self.payment)
        self.assertEqual(
            Audit(verify=False).run(self.data)["summary"], {"historical_migration": 1}
        )
        support.service.customer = Customer.objects.create(
            user_id=-1, origin=HOSTED_ORIGIN
        )
        support.service.save(update_fields=["customer"])
        self.assertEqual(
            post_snapshot(self.client, state="terminated").json()["error"],
            "service_conflict",
        )
        self.assertFalse(Service.objects.filter(hosted_billing=42).exists())

    def test_migration_does_not_override_payment_conflicts(self) -> None:
        add_subscription_past_payments(self.sub, self.payment)
        other = Payment.objects.create(
            customer=Customer.objects.create(user_id=-1, origin=HOSTED_ORIGIN),
            amount=5,
            state=Payment.PROCESSED,
            extra={"billing": 42},
        )
        self.assertEqual(
            post_snapshot(self.client, state="terminated").json()["error"],
            "multiple_payers",
        )
        other.extra = {"billing": 43}
        other.save(update_fields=["extra"])
        response = post_snapshot(
            self.client, state="terminated", payment_ids=[str(other.pk)]
        )
        self.assertEqual(response.json()["error"], "payment_billing_conflict")
        self.assertFalse(Service.objects.filter(hosted_billing=42).exists())

    def test_multiple_transferred_services(self) -> None:
        self.sub.payment = self.payment
        self.sub.save()
        self.assertEqual(
            post_snapshot(self.client, state="active").json()["error"],
            "service_conflict",
        )
        support = self.subscribe(ServiceCategory.SUPPORT)
        add_subscription_past_payments(support, self.payment)
        preview = Audit(verify=False).run(self.data)
        self.assertEqual(preview["summary"], {"historical_migration": 1})
        service = self.register()
        self.assertNotIn(service.pk, {self.sub.service_id, support.service_id})
        self.assertEqual(Service.objects.filter(hosted_billing__isnull=True).count(), 2)
        self.assertFalse(Audit(verify=True).run(self.data)["findings"])
        self.check_reactivation(service)

    def attempt(self, extra: dict[str, Any], invoice: Invoice | None = None) -> Payment:
        payment = Payment.objects.create(
            customer=self.customer, amount=10, extra=extra, draft_invoice=invoice
        )
        self.data["outstanding"].append(
            {
                "payment": str(payment.pk),
                "state": "new",
                "billing": extra.get("billing"),
                "customer": self.customer.pk,
                "legacy_candidate": True,
            }
        )
        return payment

    def test_competing_shared_services(self) -> None:
        shared = self.subscribe(ServiceCategory.SHARED)
        other = Subscription.objects.create(
            service=Service.objects.create(customer=self.customer),
            package=shared.package,
            expires=shared.expires,
        )
        for sub in (shared, other):
            add_subscription_past_payments(sub, self.payment)
        self.assertEqual(
            post_snapshot(self.client, state="terminated").json()["error"],
            "service_conflict",
        )

    def test_donation_obligations(self) -> None:
        add_subscription_past_payments(self.sub, self.payment)
        self.register()
        donation = self.subscribe(ServiceCategory.DONATE)
        donation.service.kind = ServiceKind.DONATION
        donation.service.donation_legacy_id = 1234
        donation.service.save(update_fields=["kind", "donation_legacy_id"])
        invoice = Invoice.objects.create(
            customer=self.customer,
            category=ServiceCategory.DONATE,
            kind=InvoiceKind.PROFORMA,
            extra={"donation_service": donation.service_id},
        )
        self.attempt({}, invoice)
        self.attempt({"donation": 1234})
        self.attempt({"subscription": donation.pk})
        report = Audit(verify=True).run(self.data)
        self.assertFalse(report["findings"])
        self.assertFalse(report["legacy_candidates"])
        self.assertEqual(
            [item["responsibility"] for item in report["migration_obligations"]],
            ["Donation"] * 4,
        )
        self.attempt({"donation_service": donation.service_id, "billing": 42})
        self.attempt({"donation_service": self.sub.service_id})
        self.attempt({"donation_service": True})
        report = Audit(verify=True).run(self.data)
        self.assertEqual(
            [item["code"] for item in report["findings"]], ["ambiguous_obligation"] * 3
        )

    def test_new_subscription_drafts(self) -> None:
        add_subscription_past_payments(self.sub, self.payment)
        self.register()
        support = Package.objects.create(
            name="extended", category=ServiceCategory.SUPPORT, price=100
        )
        dedicated_draft, support_draft = [
            Subscription.new_subscription_invoice(
                kind=InvoiceKind.DRAFT, customer=self.customer, package=package
            )
            for package in (self.sub.package, support)
        ]
        original = list(Invoice.objects.order_by("pk").values())
        report = Audit(verify=True).run(self.data)
        self.assertFalse(report["findings"])
        self.assertEqual(
            {
                item["invoice"]: item["responsibility"]
                for item in report["migration_obligations"]
            },
            {str(dedicated_draft.pk): "Dedicated", str(support_draft.pk): "Support"},
        )
        for item in report["migration_obligations"]:
            self.assertIsNone(item["service"])
            self.assertIsNone(item["billing"])
        self.assertEqual(list(Invoice.objects.order_by("pk").values()), original)

    def test_new_subscription_draft_payment(self) -> None:
        add_subscription_past_payments(self.sub, self.payment)
        self.register()
        draft = Subscription.new_subscription_invoice(
            kind=InvoiceKind.DRAFT, customer=self.customer, package=self.sub.package
        )
        attempt = self.attempt(draft.extra, draft)
        report = Audit(verify=True).run(self.data)
        self.assertFalse(report["findings"])
        self.assertEqual(
            [item["responsibility"] for item in report["migration_obligations"]],
            ["Dedicated", "Dedicated"],
        )
        attempt.extra = {**draft.extra, "billing": 42}
        attempt.save(update_fields=["extra"])
        report = Audit(verify=False).run(self.data)
        self.assertEqual(
            [item["code"] for item in report["findings"]], ["ambiguous_obligation"] * 2
        )

    def test_unverified_purchase_drafts(self) -> None:
        add_subscription_past_payments(self.sub, self.payment)
        self.register()
        extra = {"subscription": self.sub.package.name, "service": None}
        cases = [
            (InvoiceKind.DRAFT, ServiceCategory.SUPPORT, extra),
            (InvoiceKind.DRAFT, ServiceCategory.DEDICATED, {"subscription": "unknown"}),
            (
                InvoiceKind.DRAFT,
                ServiceCategory.DEDICATED,
                {**extra, "service": 999999},
            ),
            (InvoiceKind.DRAFT, ServiceCategory.DEDICATED, {**extra, "billing": 42}),
            (
                InvoiceKind.DRAFT,
                ServiceCategory.DEDICATED,
                {**extra, "hosted_renewal": True},
            ),
            (InvoiceKind.PROFORMA, ServiceCategory.DEDICATED, extra),
        ]
        for kind, category, metadata in cases:
            Invoice.objects.create(
                customer=self.customer, category=category, kind=kind, extra=metadata
            )
        report = Audit(verify=True).run(self.data)
        self.assertEqual(
            [item["code"] for item in report["findings"]],
            ["ambiguous_obligation"] * len(cases),
        )

    def test_obligations(self) -> None:
        add_subscription_past_payments(self.sub, self.payment)
        support = self.subscribe(ServiceCategory.SUPPORT)
        self.register()
        invoice = Invoice.objects.create(
            customer=self.customer,
            category=ServiceCategory.DEDICATED,
            kind=InvoiceKind.PROFORMA,
            extra={"subscription_upgrade": self.sub.pk},
        )
        dedicated = self.attempt({}, invoice)
        self.attempt({"service": support.service_id})
        original = list(Payment.objects.values().order_by("pk"))
        original_invoice = Invoice.objects.values().get()
        report = Audit(verify=True).run(self.data)
        self.assertFalse(report["findings"])
        self.assertEqual(report["legacy_candidates"], [])
        self.assertCountEqual(
            [row["responsibility"] for row in report["migration_obligations"]],
            ["Dedicated", "Dedicated", "Support"],
        )
        self.assertEqual(
            reconciliation(self.data, report)["migration_obligations"],
            report["migration_obligations"],
        )
        private = payment_report(self.data, report)
        self.assertIn("Dedicated", render_to_string("hosted_payments.html", private))
        html = render_to_string(
            "hosted_reconciliation.html", reconciliation(self.data, report)
        )
        self.assertIn(str(invoice.pk), html)
        self.assertIn(
            f'href="https://weblate.org/admin/payments/payment/{dedicated.pk}/change/"',
            html,
        )
        self.assertIn('<div class="scroll">', html.split("<nav", 1)[0])
        rows = private["payments"]
        self.assertFalse(any(row["legacy_candidate"] for row in rows))
        self.assertEqual(
            next(
                row["obligation"]["service"]
                for row in rows
                if row["payment"] == str(dedicated.pk)
            ),
            self.sub.service_id,
        )
        self.assertEqual(list(Payment.objects.values().order_by("pk")), original)
        self.assertEqual(Invoice.objects.values().get(), original_invoice)
        dedicated.extra = {"billing": 42}
        dedicated.save(update_fields=["extra"])
        report = Audit(verify=False).run(self.data)
        self.assertIn(
            "ambiguous_obligation", {item["code"] for item in report["findings"]}
        )

    def test_hosted_and_unresolved_obligations(self) -> None:
        add_subscription_past_payments(self.sub, self.payment)
        service = self.register()
        invoice = Invoice.objects.create(
            customer=self.customer,
            category=ServiceCategory.SHARED,
            kind=InvoiceKind.DRAFT,
        )
        self.attempt({"billing": "42"}, invoice)
        unlinked = self.attempt({})
        report = Audit(verify=True).run(self.data)
        targets = {
            item.get("payment", item.get("invoice")): item
            for item in report["migration_obligations"]
        }
        self.assertEqual(targets[str(invoice.pk)]["service"], service.pk)
        self.assertEqual(targets[str(unlinked.pk)]["responsibility"], "Unresolved")
        self.assertNotIn(str(unlinked.pk), report["legacy_candidates"])
        self.assertEqual(
            {item["code"] for item in report["findings"] if item["blocking"]},
            {"outstanding_payment", "hosted_obligation", "ambiguous_obligation"},
        )

    def test_obligations_require_consistent_evidence(self) -> None:
        add_subscription_past_payments(self.sub, self.payment)
        self.register()
        associations = Audit(verify=True).run(self.data)["associations"]
        other = Customer.objects.create(user_id=-1, origin=HOSTED_ORIGIN)
        associations.append(
            {
                "customer": other.pk,
                "billing": 43,
                "service": None,
                "outcome": "reuse_customer",
            }
        )
        foreign_billing = self.attempt({"billing": 43})
        repeat = Payment.objects.create(
            customer=self.customer, amount=10, repeat=self.payment
        )
        Payment.objects.create(customer=self.customer, amount=10, extra=["invalid"])
        self.attempt({"hosted_renewal": True, "service": self.sub.service_id})
        for customer, category in (
            (other, ServiceCategory.DEDICATED),
            (self.customer, ServiceCategory.SUPPORT),
        ):
            invoice = Invoice.objects.create(
                customer=customer,
                category=category,
                kind=InvoiceKind.DRAFT,
                extra={"service": self.sub.service_id},
            )
            self.attempt({"service": self.sub.service_id}, invoice)
        obligations = migration_obligations(associations)
        self.assertEqual(len(obligations), 7)
        self.assertIn(
            {
                "customer": self.customer.pk,
                "payment": str(foreign_billing.pk),
                "responsibility": "Unresolved",
                "billing": None,
                "service": None,
            },
            obligations,
        )
        for item in obligations:
            self.assertEqual(
                item["responsibility"],
                "Dedicated" if item.get("payment") == str(repeat.pk) else "Unresolved",
            )

    def test_invalid_report_links_are_plain_text(self) -> None:
        template = Template(
            "{% load hosted_reports %}{{ value|billing_link }} {{ value|payment_link }}"
        )
        self.assertEqual(
            template.render(Context({"value": "<invalid>"})),
            "&lt;invalid&gt; &lt;invalid&gt;",
        )

    def merge_target(self, category: ServiceCategory) -> Customer:
        target = Customer.objects.create(user_id=-1, origin=PAYMENTS_ORIGIN)
        target.owners.add(self.owner)
        self.customer.owners.remove(self.owner)
        sub = (
            self.sub
            if category == ServiceCategory.DEDICATED
            else self.subscribe(category)
        )
        sub.service.customer = target
        sub.service.save(update_fields=["customer"])
        return target

    def split_payers(self) -> Customer:
        target = self.merge_target(ServiceCategory.DEDICATED)
        self.customer.owners.add(self.admin)
        other = Payment.objects.create(
            customer=target, amount=10, state=Payment.PROCESSED, extra={"billing": 42}
        )
        self.row["references"][str(other.pk)] = ["billing.all"]
        self.data["snapshots_enabled"] = False
        return target

    def run_merge(self, target: Customer, *args: str) -> str:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "inventory.json"
            path.write_text(json.dumps(self.data))
            output = StringIO()
            call_command(
                "hosted_cutover",
                "merge",
                "--hosted-inventory",
                str(path),
                "--billing",
                "42",
                "--source",
                str(self.customer.pk),
                "--target",
                str(target.pk),
                *args,
                stdout=output,
            )
            return output.getvalue()

    def test_merge_before_registration(self) -> None:
        target = self.split_payers()
        expiry = timezone.now() + timedelta(days=2)
        old = self.customer.owner_invitations.create(
            email="former@example.com", expires_at=expiry
        )
        keep = target.owner_invitations.create(
            email="keep@example.com", expires_at=expiry
        )
        with self.assertRaises(ValidationError):
            target.merge(self.customer, confirm_migration=True)
        preview = json.loads(self.run_merge(target, "--format=json"))
        self.assertFalse(preview["applied"])
        self.assertEqual(preview["excluded_owners"], [self.admin.pk])
        self.assertEqual(preview["retained_owners"], [self.owner.pk])
        self.assertEqual(preview["revoked_invitations"], 1)
        self.assertFalse(Service.objects.filter(hosted_billing=42).exists())
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.customer, self.customer)
        self.assertIn("Merged customer", self.run_merge(target, "--apply"))
        self.assertFalse(Customer.objects.filter(pk=self.customer.pk).exists())
        self.assertEqual(target.payment_set.count(), 2)
        service = Service.objects.get(hosted_billing=42)
        self.assertEqual(service.customer, target)
        self.assertNotEqual(service.pk, self.sub.service_id)
        self.assertIsNone(service.hosted_snapshot_at)
        self.assertEqual(
            service.hosted_snapshot["historical_migration"]["reason"], "customer_merge"
        )
        old.refresh_from_db()
        keep.refresh_from_db()
        self.assertEqual(old.status, CustomerOwnerInvitation.Status.REVOKED)
        self.assertEqual(keep.status, CustomerOwnerInvitation.Status.PENDING)
        with self.assertRaises(CommandError):
            self.run_merge(target, "--apply")
        result = post_snapshot(
            self.client,
            state="terminated",
            paid=False,
            payment_ids=list(self.row["references"]),
        )
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["customer_id"], target.pk)
        service.refresh_from_db()
        self.assertIsNotNone(service.hosted_snapshot_at)
        self.assertFalse(service.hosted_administrators.exists())
        self.assertEqual(list(target.owners.all()), [self.owner])
        stamp = result.json()["snapshot_at"]
        self.row.update(customer_id=target.pk, snapshot_at=stamp, acknowledged_at=stamp)
        self.data["snapshots_enabled"] = True
        self.assertEqual(Audit(verify=True).run(self.data)["findings"], [])

    def test_cutover_merge_inventory_guards(self) -> None:
        target = self.split_payers()
        self.data["checkout_paused"] = False
        self.assertIn("Dry run", self.run_merge(target))
        with self.assertRaisesMessage(CommandError, "Pause Hosted"):
            self.run_merge(target, "--apply")
        self.data["checkout_paused"] = True
        for changes in (
            {"state": "active"},
            {"terminated": False},
            {"deleted": True},
            {"customer_id": target.pk},
            {"invalid_sources": ["billing.all"]},
            {"references": "invalid"},
            {"references": {"bad-id": ["billing.all"]}},
            {"received": ["unmatched"]},
        ):
            with (
                self.subTest(changes=changes),
                patch.dict(self.row, changes),
                self.assertRaises(CommandError),
            ):
                self.run_merge(target, "--apply")
        self.data["billings"].append(dict(self.row, id=43))
        with self.assertRaisesMessage(CommandError, "competing claim"):
            self.run_merge(target, "--apply")
        self.data["billings"].pop()
        self.data["generated_at"] = (timezone.now() - timedelta(minutes=16)).isoformat()
        with self.assertRaisesMessage(CommandError, "fresh Hosted"):
            self.run_merge(target, "--apply")
        self.assertFalse(Service.objects.filter(hosted_billing=42).exists())

    def test_cutover_merge_arguments(self) -> None:
        target = self.split_payers()
        with self.assertRaisesMessage(CommandError, "positive IDs"):
            self.run_merge(target, "--source", "0")
        with self.assertRaisesMessage(CommandError, "exactly one entry"):
            self.run_merge(target, "--billing", "43")
        with self.assertRaisesMessage(CommandError, "Merge options require merge"):
            call_command(
                "hosted_cutover", "audit", "--hosted-inventory", "unused", "--apply"
            )
        with self.assertRaisesMessage(CommandError, "HTML output"):
            self.run_merge(target, "--format=html")
        self.data.pop("version")
        with self.assertRaisesMessage(CommandError, "Invalid Hosted inventory"):
            self.run_merge(target, "--apply")

    def test_cutover_merge_payment_evidence(self) -> None:
        target = self.split_payers()
        self.data["billings"].append(dict(self.row, id=43, references={}))
        self.data["outstanding"].append({"customer": target.pk, "billing": 42})
        with self.assertRaisesMessage(CommandError, "outstanding Hosted"):
            self.run_merge(target, "--apply")
        self.data["outstanding"].clear()
        other = Payment.objects.create(
            customer=target, amount=10, state=Payment.PROCESSED, extra={"billing": 43}
        )
        with self.assertRaisesMessage(CommandError, "linked to billing 43"):
            self.run_merge(target, "--apply")
        self.row["references"][str(other.pk)] = ["billing.all"]
        with self.assertRaisesMessage(CommandError, "payment_billing_conflict"):
            self.run_merge(target, "--apply")

    def test_cutover_merge_validation_error(self) -> None:
        target = self.split_payers()
        with (
            patch.object(
                Customer, "merge", side_effect=ValidationError("Merge refused")
            ),
            self.assertRaisesMessage(CommandError, "Merge refused"),
        ):
            self.run_merge(target, "--apply")

    def test_cutover_merge_live_guards(self) -> None:
        target = self.merge_target(ServiceCategory.DEDICATED)
        with self.assertRaisesMessage(CommandError, "only two processed payers"):
            self.run_merge(target, "--apply")
        Payment.objects.create(
            customer=target, amount=10, state=Payment.PROCESSED, extra={"billing": 42}
        )
        with self.assertRaisesMessage(CommandError, "Only the destination"):
            self.run_merge(
                target,
                "--source",
                str(target.pk),
                "--target",
                str(self.customer.pk),
                "--apply",
            )
        Payment.objects.create(customer=self.customer, amount=10, state=Payment.PENDING)
        with self.assertRaisesMessage(CommandError, "outstanding payments"):
            self.run_merge(target, "--apply")
        ExternalSyncState.objects.create(key="hosted-deleted-42")
        with self.assertRaisesMessage(CommandError, "deletion record"):
            self.run_merge(target, "--apply")
        self.assertFalse(Service.objects.filter(hosted_billing=42).exists())

    def test_cutover_merge_conflicting_subscription(self) -> None:
        target = self.split_payers()
        shared = self.subscribe(ServiceCategory.SHARED)
        add_subscription_past_payments(shared, self.payment)
        with self.assertRaisesMessage(CommandError, "subscription links"):
            self.run_merge(target, "--apply")

    def test_cutover_merge_rollback(self) -> None:
        target = self.split_payers()
        with (
            patch.object(Customer, "delete", side_effect=OSError("write failed")),
            self.assertRaisesMessage(OSError, "write failed"),
        ):
            self.run_merge(target, "--apply")
        self.assertFalse(Service.objects.filter(hosted_billing=42).exists())
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.customer, self.customer)

    def test_confirmed_customer_merge(self) -> None:
        target = self.merge_target(ServiceCategory.DEDICATED)
        service = self.register()
        service.hosted_administrators.create(external_id="456")
        self.assertIn(self.admin, self.customer.owners.all())
        expiry = timezone.now() + timedelta(days=2)
        old = self.customer.owner_invitations.create(
            email="former@example.com", expires_at=expiry
        )
        keep = target.owner_invitations.create(
            email="keep@example.com", expires_at=expiry
        )
        staff = User.objects.create_superuser(username="crm", email="staff@example.com")
        self.client.force_login(staff)
        url = reverse("crm:customer-merge", args=[self.customer.pk])
        response = self.client.get(url, {"merge": target.pk})
        self.assertContains(response, "confirm_migration")
        self.assertContains(response, "Hosted Weblate will stop managing access.")
        self.assertContains(
            response,
            "Account administrators can manage billing, services, and secrets.",
        )
        self.assertContains(response, "I confirm the Hosted Weblate migration")
        self.assertContains(response, old.email)
        self.assertContains(response, self.admin.username)
        self.client.post(url, {"merge": target.pk})
        self.assertTrue(Customer.objects.filter(pk=self.customer.pk).exists())
        self.client.post(url, {"merge": target.pk, "confirm_migration": "1"})
        self.assertFalse(Customer.objects.filter(pk=self.customer.pk).exists())
        service.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.customer, target)
        self.assertEqual(service.customer, target)
        self.assertEqual(
            service.hosted_snapshot["historical_migration"]["reason"], "customer_merge"
        )
        self.assertFalse(service.hosted_administrators.exists())
        self.assertFalse(target.hosted_workspaces)
        old.refresh_from_db()
        keep.refresh_from_db()
        self.assertEqual(old.status, CustomerOwnerInvitation.Status.REVOKED)
        self.assertEqual(keep.status, CustomerOwnerInvitation.Status.PENDING)
        self.assertEqual(old.acted_by, staff)
        self.assertEqual(
            target.interaction_set.get(details__hosted_billings=[42]).details[
                "excluded_owners"
            ],
            [self.admin.pk],
        )
        apply_pending_hosted_owners({"123", "456"})
        response = post_snapshot(
            self.client, state="active", snapshot_at="2026-10-02T00:00:00Z"
        )
        self.assertEqual(response.json()["customer_id"], target.pk)
        self.assertEqual(list(target.owners.all()), [self.owner])
        self.assertFalse(service.hosted_administrators.exists())
        self.row.update(state="active", terminated=False, customer_id=target.pk)
        self.assertIn(
            "migration_reactivated",
            {item["code"] for item in Audit(verify=False).run(self.data)["findings"]},
        )

    def test_merge_eligibility(self) -> None:
        target = self.merge_target(ServiceCategory.SUPPORT)
        self.sub.delete()
        with self.assertRaises(ValidationError):
            target.merge(self.customer, confirm_migration=True)
        service = self.register()
        with self.assertRaises(ValidationError):
            self.customer.merge(target, confirm_migration=True)
        second = Service.objects.create(customer=self.customer, hosted_billing=43)
        for state in (None, "trial", "active"):
            if state:
                second.hosted_snapshot_at = timezone.now()
                second.hosted_snapshot = {"state": state}
                second.save()
            with self.assertRaises(ValidationError):
                target.merge(self.customer, confirm_migration=True)
            service.refresh_from_db()
            self.assertNotIn("historical_migration", service.hosted_snapshot)
            self.assertTrue(service.hosted_administrators.exists())
        second.hosted_snapshot = {"state": "terminated"}
        second.save()
        target.merge(self.customer, confirm_migration=True)
        self.assertEqual(
            target.service_set.filter(
                hosted_snapshot__historical_migration__reason="customer_merge"
            ).count(),
            2,
        )
        self.assertEqual(list(target.owners.all()), [self.owner])

    def test_rollback_migration(self) -> None:
        target = self.merge_target(ServiceCategory.DEDICATED)
        service = self.register()
        with (
            patch.object(Customer, "delete", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            target.merge(self.customer, confirm_migration=True)
        service.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertNotIn("historical_migration", service.hosted_snapshot)
        self.assertEqual(service.customer, self.customer)
        self.assertEqual(self.payment.customer, self.customer)
        self.assertTrue(service.hosted_administrators.exists())
        self.assertEqual(list(target.owners.all()), [self.owner])

    def test_mixed_merge_blocked(self) -> None:
        target = self.merge_target(ServiceCategory.DEDICATED)
        self.register()
        Service.objects.create(customer=target, hosted_billing=43)
        with self.assertRaises(ValidationError):
            target.merge(self.customer, confirm_migration=True)

    def test_failed_attempts(self) -> None:
        self.payment.state = Payment.REJECTED
        self.payment.save()
        self.row["paid_history"] = False
        cancelled = Payment.objects.create(
            customer=self.customer, amount=10, state=Payment.CANCELLED
        )
        self.row["references"][str(cancelled.pk)] = ["invoice:1"]
        report = Audit(verify=True).run(self.data)
        self.assertEqual(report["summary"], {"deferred_unpaid_terminated": 1})
        self.assertEqual(
            {item["state"] for item in report["findings"]}, {"cancelled", "rejected"}
        )
        self.assertFalse(any(item["blocking"] for item in report["findings"]))
        keys = list(self.row["references"])
        result = post_snapshot(
            self.client, payment_ids=keys, registration="existing", state="terminated"
        )
        self.assertEqual(result.json()["error"], "payer_required")
        self.assertFalse(Service.objects.filter(hosted_billing=42).exists())
        for changes in (
            {"paid_history": True},
            {"received": [keys[0]], "paid_history": True},
            {
                "state": "trial",
                "terminated": False,
                "references": {keys[0]: ["billing.recurring"]},
            },
        ):
            row = {**self.row, **changes}
            report = Audit(verify=False).run({**self.data, "billings": [row]})
            self.assertTrue(any(item["blocking"] for item in report["findings"]))
        self.payment.state = Payment.PROCESSED
        self.payment.save()
        cancelled.repeat = self.payment
        cancelled.extra = {"billing": 43}
        cancelled.save()
        response = post_snapshot(self.client, payment_ids=keys)
        self.assertEqual(response.json()["customer_id"], self.customer.pk)

    def test_conflicting_chain_report(self) -> None:
        children = [
            Payment.objects.create(
                customer=self.customer,
                amount=10,
                state=Payment.PROCESSED,
                repeat=self.payment,
                extra={"billing": other},
            )
            for other in (43, 44)
        ]
        report = Audit(verify=False).run(self.data)
        self.assertEqual(
            [item["payment"] for item in report["findings"]],
            sorted(str(item.pk) for item in children),
        )
        html = render_to_string(
            "hosted_reconciliation.html", reconciliation(self.data, report)
        )
        for item in [*children, self.payment]:
            self.assertIn(f"/admin/payments/payment/{item.pk}/change/", html)
        self.assertIn("recurring chain", html)
        self.assertIn("/billing/44/", html)
