# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth.models import User
from django.core.signing import dumps
from django.db import connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from weblate_web.categories import ServiceCategory
from weblate_web.hosted_checkout import authority
from weblate_web.hosted_entitlements import Outcome, reconciliation_target, refresh
from weblate_web.hosted_services import lock_hosted_sync
from weblate_web.invoices.models import Invoice, InvoiceKind
from weblate_web.models import (
    ExternalSyncState,
    HostedCheckoutActivation,
    HostedCheckoutRelease,
    HostedEntitlementPublication,
    HostedIdentity,
    HostedReconstruction,
    Package,
    Report,
    Service,
    Subscription,
)
from weblate_web.payments.models import Payment
from weblate_web.test_hosted_reconstruction import ReconstructionTestCase
from weblate_web.test_hosted_services import post_snapshot, snapshot_payload


def signed(client, payload):
    return client.post(
        "/api/hosted/",
        {"payload": dumps(payload, key=settings.PAYMENT_SECRET, salt="weblate.hosted")},
    )


def reserve(client):
    service_id = post_snapshot(client).json()["service_id"]
    stamp = timezone.now() - timedelta(seconds=5)
    body = post_snapshot(
        client, snapshot_at=stamp.isoformat(), website_checkout_service=service_id
    ).json()
    snapshot = snapshot_payload(
        snapshot_at=(stamp + timedelta(seconds=1)).isoformat(),
        deleted=False,
        registration="existing",
    )
    request = {
        "billing": 42,
        "service_id": service_id,
        "workspace_id": snapshot["workspace_id"],
        "reserved_at": body["snapshot_at"],
        "customer_id": body["customer_id"],
    }
    return (
        Service.objects.get(pk=service_id),
        request,
        {
            **request,
            "release_id": str(uuid4()),
            "snapshot": snapshot,
        },
    )


class ReleaseTest(TestCase):
    def setUp(self):
        self.service, self.check, self.release = reserve(self.client)
        self.snapshot = self.release["snapshot"]

    def preflight(self, **changes):
        return signed(
            self.client, {"check_checkout_release": {**self.check, **changes}}
        )

    def send(self, **changes):
        return signed(self.client, {"release_checkout": {**self.release, **changes}})

    def blocked(self):
        self.assertEqual(self.preflight().status_code, 409)
        self.assertEqual(self.send().status_code, 409)
        self.assertFalse(HostedCheckoutRelease.objects.exists())

    def test_preflight_and_lost_acknowledgement(self):
        response = self.preflight().json()
        self.assertEqual(response, {"can_release": True, "release_recovery": 1})
        self.assertIs(type(response["release_recovery"]), int)
        self.assertFalse(HostedCheckoutRelease.objects.exists())
        self.assertEqual(Report.objects.count(), 2)
        expected = {
            "released": True,
            "release_id": self.release["release_id"],
            "billing": 42,
            "customer_id": self.service.customer_id,
            "service_id": self.service.pk,
            "snapshot_at": self.snapshot["snapshot_at"],
        }
        self.assertEqual(self.send().json(), expected)
        self.assertEqual(self.send().json(), expected)
        self.assertEqual(HostedCheckoutRelease.objects.count(), 1)
        self.assertEqual(Report.objects.count(), 3)
        self.service.refresh_from_db()
        self.assertEqual(authority(self.service).state, "local")
        self.assertNotIn("website_checkout_service", self.service.hosted_snapshot)
        self.assertEqual(self.send(release_id=str(uuid4())).status_code, 409)
        self.assertEqual(
            self.send(snapshot={**self.snapshot, "administrators": []}).status_code, 409
        )
        self.assertEqual(
            self.send(reserved_at=self.snapshot["snapshot_at"]).status_code, 409
        )

    def test_retry_replaces_administrators_and_rejects_stale_snapshot(self):
        user = User.objects.create_user(username="admin")
        HostedIdentity.objects.create(
            provider=settings.HOSTED_IDENTITY_PROVIDER, external_id="123", user=user
        )
        self.assertEqual(self.send().status_code, 200)
        self.assertTrue(self.service.customer.owners.filter(pk=user.pk).exists())
        stamp = timezone.now().isoformat()
        updated = {**self.snapshot, "snapshot_at": stamp, "administrators": []}
        self.assertEqual(self.send(snapshot=updated).json()["snapshot_at"], stamp)
        self.assertEqual(self.send(snapshot=updated).status_code, 200)
        self.assertEqual(self.send().status_code, 409)
        self.assertFalse(self.service.customer.owners.filter(pk=user.pk).exists())
        self.assertFalse(self.service.hosted_administrators.exists())
        self.assertEqual(Report.objects.count(), 4)
        self.assertEqual(
            HostedCheckoutRelease.objects.get().snapshot_at.isoformat(), stamp
        )

    def test_old_release_cannot_clear_new_reservation(self):
        self.assertEqual(self.send().status_code, 200)
        stamp = timezone.now().isoformat()
        self.assertEqual(
            post_snapshot(
                self.client, website_checkout_service=self.service.pk, snapshot_at=stamp
            ).status_code,
            200,
        )
        newer = {**self.snapshot, "snapshot_at": timezone.now().isoformat()}
        self.assertEqual(self.send().status_code, 409)
        self.assertEqual(self.send(snapshot=newer).status_code, 409)
        self.assertEqual(self.send(reserved_at=stamp, snapshot=newer).status_code, 409)
        self.service.refresh_from_db()
        self.assertEqual(
            self.service.hosted_snapshot["website_checkout_service"], self.service.pk
        )
        self.assertEqual(
            self.send(
                reserved_at=stamp, snapshot=newer, release_id=str(uuid4())
            ).status_code,
            200,
        )
        self.assertEqual(HostedCheckoutRelease.objects.count(), 2)

    def test_envelopes(self):
        self.assertEqual(
            self.client.post("/api/hosted/", {"payload": "unsigned"}).status_code, 400
        )
        with patch("django.core.signing.time") as clock:
            clock.time.return_value = 100
            old = dumps(
                {"release_checkout": self.release},
                key=settings.PAYMENT_SECRET,
                salt="weblate.hosted",
            )
        self.assertEqual(
            self.client.post("/api/hosted/", {"payload": old}).status_code, 400
        )
        for payload in [
            {"check_checkout_release": self.check, "release_checkout": self.release},
            {"lookup_billings": [42], "release_checkout": self.release},
            {"lookup_billings": [42], **self.snapshot},
            {"release_checkout": self.check},
            {"check_checkout_release": self.release},
        ]:
            self.assertEqual(signed(self.client, payload).status_code, 400)
        invalid_fields: list[dict[str, object]] = [
            {"service_id": True},
            {"customer_id": "1"},
            {"billing": 0},
            {"workspace_id": "bad"},
            {"reserved_at": "2026-01-01"},
            {"release_id": None},
            {"snapshot": {}},
            {"snapshot": {**self.snapshot, "service_id": self.service.pk + 1}},
            {"snapshot": {**self.snapshot, "lookup_billings": [42]}},
        ]
        for invalid in invalid_fields:
            self.assertEqual(self.send(**invalid).status_code, 400)

    def test_identity(self):
        for changes in [
            {"service_id": self.service.pk + 1},
            {"billing": 43},
            {"workspace_id": str(uuid4())},
            {"customer_id": self.service.customer_id + 1},
            {"reserved_at": self.snapshot["snapshot_at"]},
        ]:
            self.assertEqual(self.preflight(**changes).status_code, 409)
            self.assertEqual(self.send(**changes).status_code, 409)
        mismatches: list[dict[str, object]] = [
            {"billing": 43},
            {"workspace_id": str(uuid4())},
            {"snapshot_at": self.check["reserved_at"]},
            {"website_checkout_service": self.service.pk},
            {"payment_mode": "external"},
            {
                "deleted": True,
                "registration": "existing",
                "paid": False,
                "state": "terminated",
                "administrators": [],
            },
        ]
        for changes in mismatches:
            self.assertEqual(
                self.send(snapshot={**self.snapshot, **changes}).status_code, 409
            )
        self.assertEqual(signed(self.client, self.snapshot).status_code, 409)
        self.assertEqual(self.preflight().status_code, 200)

    def test_only_activated_workspace_can_drop_lock_in_external_mode(self):
        external = {**self.snapshot, "payment_mode": "external"}
        self.assertEqual(signed(self.client, external).status_code, 409)
        HostedCheckoutActivation.objects.create(
            service=self.service,
            billing=42,
            customer_id=self.service.customer_id,
            workspace_id=self.check["workspace_id"],
            reason="test",
            evidence={},
        )
        self.assertEqual(signed(self.client, external).status_code, 200)
        self.blocked()

    def test_unresolved_provider_attempt(self):
        original = Payment.objects.create(
            customer=self.service.customer,
            amount=70,
            state=Payment.PROCESSED,
            extra={"billing": 42},
        )
        Payment.objects.create(
            customer=self.service.customer,
            amount=70,
            state=Payment.CANCELLED,
            repeat=original,
            backend="thepay2-card",
            details={"recurring_attempt": True},
        )
        self.blocked()

    def test_allowlists_and_deletion(self):
        for setting in ["HOSTED_CHECKOUT_ALLOWLIST", "HOSTED_ENTITLEMENTS_ALLOWLIST"]:
            with self.settings(**{setting: {(self.service.pk, 42)}}):
                self.blocked()
        ExternalSyncState.objects.create(key="hosted-deleted-42")
        self.blocked()

    def test_activation_or_publication_after_preflight(self):
        self.assertEqual(self.preflight().status_code, 200)
        publication = HostedEntitlementPublication.objects.create(
            billing=42, service_id=self.service.pk, desired={}, status="failed"
        )
        self.blocked()
        publication.delete()
        HostedCheckoutActivation.objects.create(
            service=self.service,
            billing=42,
            customer_id=self.service.customer_id,
            workspace_id=self.check["workspace_id"],
            reason="test",
            evidence={},
        )
        self.blocked()

    def test_payment_attempts(self):
        for state, extra, details in [
            (Payment.PROCESSED, {"billing": 42, "service": self.service.pk + 1}, {}),
            (Payment.NEW, {}, {}),
            (Payment.ACCEPTED, {"billing": "42"}, {}),
            (Payment.PENDING, {"service": self.service.pk}, {}),
            (Payment.CANCELLED, {"hosted_checkout": True, "hosted_billing": 42}, {}),
            (Payment.REJECTED, {"billing": 42}, {"settlement_review": True}),
            (Payment.CANCELLED, {"billing": 42}, {"response": {"state": "paid"}}),
        ]:
            payment = Payment.objects.create(
                customer=self.service.customer,
                amount=70,
                state=state,
                extra=extra,
                details=details,
            )
            self.blocked()
            payment.delete()

    def test_other_linked_billing_alias(self):
        Service.objects.create(customer=self.service.customer, hosted_billing=43)
        Payment.objects.create(
            customer=self.service.customer,
            amount=70,
            state=Payment.PENDING,
            extra={"billing": "043"},
        )
        self.assertEqual(self.preflight().status_code, 200)
        self.assertEqual(self.send().status_code, 200)

    def test_legacy_billing_alias(self):
        payment = Payment.objects.create(
            customer=self.service.customer,
            amount=70,
            state=Payment.PROCESSED,
            extra={"billing": "042"},
        )
        self.blocked()
        payment.refresh_from_db()
        self.assertEqual(payment.extra, {"billing": "042"})

    def test_open_documents(self):
        for kind in InvoiceKind:
            invoice = Invoice.objects.create(
                kind=kind,
                customer=self.service.customer,
                category=ServiceCategory.SHARED,
                extra={"service": self.service.pk},
            )
            self.blocked()
            invoice.delete()

    def test_foreign_payment_reference(self):
        other = post_snapshot(self.client, billing=43).json()["customer_id"]
        payment = Payment.objects.create(
            customer_id=other, state=Payment.PROCESSED, amount=70
        )
        self.snapshot["payment_ids"] = [str(payment.pk)]
        self.assertEqual(self.send().status_code, 409)
        self.assertFalse(HostedCheckoutRelease.objects.exists())

    def test_unrelated_obligation_and_paid_history(self):
        customer = self.service.customer
        other = Service.objects.create(customer=customer)
        Package.objects.create(name="community", price=0)
        package = Package.objects.create(
            name="basic", price=600, category=ServiceCategory.SUPPORT
        )
        sub = Subscription.objects.create(
            service=other, package=package, expires=timezone.now()
        )
        Payment.objects.create(
            customer=customer,
            state=Payment.PENDING,
            amount=600,
            extra={"subscription": sub.pk},
        )
        historical = Payment.objects.create(
            customer=customer, state=Payment.PROCESSED, amount=70, extra={"billing": 42}
        )
        self.snapshot["payment_ids"] = [str(historical.pk)]
        self.assertEqual(self.send().status_code, 200)

    def test_website_payment_links_do_not_prove_history(self):
        for extra in ({"service": self.service.pk}, {}):
            invoice = Invoice.objects.create(
                kind=InvoiceKind.INVOICE,
                customer=self.service.customer,
                category=ServiceCategory.SHARED,
                extra={"service": self.service.pk} if not extra else {},
            )
            payment = Payment.objects.create(
                customer=self.service.customer,
                amount=70,
                state=Payment.PROCESSED,
                extra=extra,
                paid_invoice=invoice,
            )
            self.blocked()
            payment.delete()
            invoice.delete()

    def test_old_reservation_requires_refresh_before_preflight(self):
        self.service.hosted_snapshot.pop("reservation_payments")
        self.service.save(update_fields=["hosted_snapshot"])
        self.assertEqual(self.preflight().status_code, 409)
        # A release that was already pending before the update can still finish.
        self.assertEqual(self.send().status_code, 200)

    def test_untagged_repeat_of_tagged_history(self):
        original = Payment.objects.create(
            customer=self.service.customer,
            amount=70,
            state=Payment.PROCESSED,
            extra={"billing": "42"},
        )
        Payment.objects.create(
            customer=self.service.customer,
            amount=70,
            state=Payment.PROCESSED,
            repeat=original,
            extra={"service": self.service.pk},
        )
        self.assertEqual(self.preflight().status_code, 200)
        self.assertEqual(self.send().status_code, 200)

    def test_signed_untagged_history(self):
        payment = Payment.objects.create(
            customer=self.service.customer,
            amount=70,
            state=Payment.PROCESSED,
            extra={"service": self.service.pk},
        )
        self.blocked()
        stamp = timezone.now() - timedelta(seconds=2)
        self.snapshot["payment_ids"] = [str(payment.pk)]
        response = post_snapshot(
            self.client,
            snapshot_at=stamp.isoformat(),
            website_checkout_service=self.service.pk,
            payment_ids=self.snapshot["payment_ids"],
        )
        self.check["reserved_at"] = self.release["reserved_at"] = response.json()[
            "snapshot_at"
        ]
        self.snapshot["snapshot_at"] = timezone.now().isoformat()
        self.assertEqual(self.preflight().status_code, 200)
        self.snapshot["payment_ids"] = []
        self.assertEqual(self.send().status_code, 200)
        self.assertEqual(self.send().status_code, 200)

    def test_previous_release_does_not_block_reassignment(self):
        self.assertEqual(self.send().status_code, 200)
        self.service.refresh_from_db()
        self.assertEqual(
            reconciliation_target(self.service, None),
            Outcome("conflict", "checkout_reservation"),
        )
        Service.objects.filter(pk=self.service.pk).update(hosted_billing=43)
        self.service.refresh_from_db()
        self.assertEqual(reconciliation_target(self.service, None), Outcome("missing"))

    def test_rollback(self):
        with (
            patch.object(HostedCheckoutRelease, "save", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            self.send()
        self.assertEqual(Report.objects.count(), 2)
        self.assertEqual(self.preflight().status_code, 200)
        self.assertEqual(self.send().status_code, 200)


def recovery(release):
    return {
        "resolve_checkout_release": {
            **release,
            "snapshot": {
                **release["snapshot"],
                "website_checkout_service": release["service_id"],
            },
        }
    }


class ReleaseRecoveryTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="admin")
        HostedIdentity.objects.create(
            provider=settings.HOSTED_IDENTITY_PROVIDER,
            external_id="123",
            user=self.user,
        )
        self.service, self.check, self.release = reserve(self.client)
        self.snapshot = self.release["snapshot"]
        self.assertTrue(self.service.customer.owners.filter(pk=self.user.pk).exists())

    def resolve(self, **changes):
        return signed(self.client, recovery({**self.release, **changes}))

    def assert_decision(self, outcome):
        response = self.resolve()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            response.json(),
            {
                **self.check,
                "release_id": self.release["release_id"],
                "snapshot_at": self.snapshot["snapshot_at"],
                "outcome": outcome,
                "invalidated": outcome != "released",
            },
        )
        self.assertIs(response.json()["invalidated"], outcome != "released")
        self.assertEqual(HostedCheckoutRelease.objects.get().outcome, outcome)
        self.service.refresh_from_db()
        self.assertEqual(
            self.service.hosted_snapshot.get("website_checkout_service"),
            None if outcome == "released" else self.service.pk,
        )

    def hold(self):
        return Payment.objects.create(
            customer=self.service.customer,
            amount=70,
            state=Payment.PENDING,
            extra={"billing": 42},
        )

    def test_lost_acknowledgement(self):
        self.assertEqual(
            signed(self.client, {"release_checkout": self.release}).status_code, 200
        )
        payment = self.hold()
        self.assert_decision("released")
        self.assertEqual(Report.objects.count(), 3)
        self.snapshot.update(
            snapshot_at=timezone.now().isoformat(),
            administrators=[],
            workspace_name="Updated",
        )
        self.assert_decision("released")
        self.assertFalse(self.service.customer.owners.filter(pk=self.user.pk).exists())
        self.assertEqual(self.service.site_title, "Updated")
        payment.delete()
        self.assert_decision("released")
        self.assertEqual(Report.objects.count(), 4)

    def test_rejection_revokes_and_fences_delayed_release(self):
        payment = self.hold()
        self.assertEqual(
            signed(self.client, {"release_checkout": self.release}).status_code, 409
        )
        self.snapshot.update(administrators=[])
        self.assert_decision("rejected")
        self.assertFalse(self.service.customer.owners.filter(pk=self.user.pk).exists())
        payment.delete()
        self.assert_decision("rejected")
        self.assertEqual(Report.objects.count(), 3)
        self.snapshot.update(snapshot_at=timezone.now().isoformat())
        self.assertEqual(
            signed(self.client, {"release_checkout": self.release}).status_code, 409
        )
        self.assert_decision("rejected")
        self.assertEqual(Report.objects.count(), 4)

    def test_new_reservation(self):
        self.assert_decision("rejected")
        stamp = timezone.now().isoformat()
        self.assertEqual(
            post_snapshot(
                self.client, website_checkout_service=self.service.pk, snapshot_at=stamp
            ).status_code,
            200,
        )
        self.snapshot.update(snapshot_at=timezone.now().isoformat())
        self.assertEqual(self.resolve().status_code, 409)
        self.assertEqual(self.resolve(reserved_at=stamp).status_code, 409)
        self.assertEqual(
            signed(self.client, {"release_checkout": self.release}).status_code, 409
        )
        identity = {**self.check, "reserved_at": stamp}
        self.assertEqual(
            signed(self.client, {"check_checkout_release": identity}).status_code, 200
        )
        fresh = {**self.release, **identity, "release_id": str(uuid4())}
        self.assertEqual(
            signed(self.client, {"release_checkout": fresh}).status_code, 200
        )
        self.assertEqual(HostedCheckoutRelease.objects.count(), 2)

    def test_immutable_outcome(self):
        with self.settings(HOSTED_CHECKOUT_ALLOWLIST={(self.service.pk, 42)}):
            self.assert_decision("rejected")
        HostedEntitlementPublication.objects.create(
            service_id=self.service.pk, billing=42, desired={}
        )
        self.snapshot.update(snapshot_at=timezone.now().isoformat())
        self.assert_decision("rejected")

    def test_authority_identity_and_precedence(self):
        activation = HostedCheckoutActivation.objects.create(
            service=self.service,
            billing=42,
            customer_id=self.service.customer_id,
            workspace_id=uuid4(),
            reason="test",
            evidence={},
        )
        self.assertEqual(self.resolve().status_code, 409)
        activation.workspace_id = self.check["workspace_id"]
        activation.save(update_fields=["workspace_id"])
        publication = HostedEntitlementPublication.objects.create(
            service_id=self.service.pk + 1, billing=42, desired={}
        )
        self.assertEqual(self.resolve().status_code, 409)
        self.assertFalse(HostedCheckoutRelease.objects.exists())
        publication.service_id = self.service.pk
        publication.save(update_fields=["service_id"])
        self.assert_decision("published")

    def test_conflicts(self):
        for changes in (
            {"customer_id": self.service.customer_id + 1},
            {"billing": 43},
            {"workspace_id": str(uuid4())},
            {"reserved_at": self.snapshot["snapshot_at"]},
        ):
            self.assertEqual(self.resolve(**changes).status_code, 409)
        self.assertEqual(
            signed(self.client, {"resolve_checkout_release": self.release}).status_code,
            409,
        )
        self.assertEqual(
            self.resolve(
                snapshot={**self.snapshot, "release_checkout": {}}
            ).status_code,
            400,
        )
        self.assertFalse(HostedCheckoutRelease.objects.exists())
        self.assert_decision("rejected")
        self.assertEqual(
            self.resolve(snapshot={**self.snapshot, "administrators": []}).status_code,
            409,
        )
        self.assertEqual(
            self.resolve(
                snapshot={**self.snapshot, "snapshot_at": self.check["reserved_at"]}
            ).status_code,
            409,
        )
        self.assertEqual(Report.objects.count(), 3)

    def test_deleted_during_recovery(self):
        self.assertEqual(
            signed(self.client, {"release_checkout": self.release}).status_code, 200
        )
        self.snapshot.update(
            snapshot_at=timezone.now().isoformat(),
            deleted=True,
            state="terminated",
            registration="existing",
            administrators=[],
            paid=False,
        )
        self.assert_decision("released")
        self.assert_decision("released")
        self.assertTrue(
            ExternalSyncState.objects.filter(key="hosted-deleted-42").exists()
        )
        self.assertFalse(self.service.customer.owners.filter(pk=self.user.pk).exists())
        newer = snapshot_payload(snapshot_at=timezone.now().isoformat())
        self.assertEqual(self.resolve(snapshot=newer).status_code, 409)
        self.assertEqual(signed(self.client, newer).status_code, 409)
        self.assertEqual(Report.objects.count(), 4)

    def test_rollback(self):
        self.snapshot.update(administrators=[])
        with (
            patch.object(HostedCheckoutRelease, "save", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            self.resolve()
        self.assertTrue(self.service.customer.owners.filter(pk=self.user.pk).exists())
        self.assertFalse(HostedCheckoutRelease.objects.exists())
        self.assertEqual(Report.objects.count(), 2)


class ReleaseMigrationTest(TransactionTestCase):
    def test_existing_receipt(self):
        _, _, request = reserve(self.client)
        self.assertEqual(
            signed(self.client, {"release_checkout": request}).status_code, 200
        )
        # Reproduce the original receipt schema without an outcome column.
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        try:
            executor.migrate([("weblate_web", "0067_hosted_checkout_release")])
        finally:
            MigrationExecutor(connection).migrate(latest)
        self.assertEqual(HostedCheckoutRelease.objects.get().outcome, "released")
        self.assertEqual(
            signed(self.client, recovery(request)).json()["outcome"], "released"
        )
        self.assertEqual(Report.objects.count(), 3)


class MergedReleaseTest(ReconstructionTestCase):
    def prepare(self, *, reconstruct=True):
        if reconstruct:
            self.execute("--apply")
        stamp = timezone.now()
        snapshot = snapshot_payload(
            **self.snapshot,
            deleted=False,
            registration="existing",
            payment_ids=list(self.row["references"]),
            snapshot_at=stamp.isoformat(),
        )
        response = post_snapshot(
            self.client, **snapshot, website_checkout_service=self.service.pk
        )
        self.check = {
            "billing": 42,
            "service_id": self.service.pk,
            "customer_id": self.customer.pk,
            "workspace_id": self.snapshot["workspace_id"],
            "reserved_at": response.json()["snapshot_at"],
        }
        self.release = {
            **self.check,
            "release_id": str(uuid4()),
            "snapshot": {
                **snapshot,
                "snapshot_at": (stamp + timedelta(seconds=1)).isoformat(),
            },
        }

    def assert_release(self, status):
        for key, body in (
            ("check_checkout_release", self.check),
            ("release_checkout", self.release),
        ):
            response = signed(self.client, {key: body})
            self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(HostedCheckoutRelease.objects.count(), int(status == 200))

    def test_single_merge(self):
        self.merge()
        self.row["events"] = [self.row["events"][0]]
        self.row["events"][0]["target_billing_id"] = 42
        Payment.objects.update(extra={"billing": "40", "plan": 1, "period": "m"})
        self.prepare()
        self.assert_release(200)
        self.assertEqual(Payment.objects.get().extra["billing"], "40")

    def test_chained_merge(self):
        self.merge()
        self.prepare()
        self.assert_release(200)
        self.assertEqual(
            signed(self.client, {"release_checkout": self.release}).status_code, 200
        )

    def test_unproven_alias(self):
        self.merge()
        self.prepare(reconstruct=False)
        self.assert_release(409)

    def test_recovered_untagged_history(self):
        self.purchase()
        self.execute("--apply")
        self.row["references"] = {}
        self.prepare(reconstruct=False)
        self.assert_release(200)

    def test_stale_evidence(self):
        self.merge()
        self.prepare()
        record = HostedReconstruction.objects.get()
        changes: list[dict[str, object]] = [
            {"customer": self.customer.pk + 1},
            {"workspace_id": str(uuid4())},
            {"merged_billings": [41]},
            {"merged_billings": [40, True]},
            {"subscriptions": []},
        ]
        for change in changes:
            HostedReconstruction.objects.update(evidence={**record.evidence, **change})
            self.assert_release(409)

    def test_merged_alias_blocks_release_and_allows_recovery(self):
        self.merge()
        self.prepare()
        self.assertEqual(
            signed(self.client, {"check_checkout_release": self.check}).status_code, 200
        )
        other = post_snapshot(self.client, billing=44).json()["customer_id"]
        alias = Payment.objects.create(
            customer_id=other,
            amount=70,
            state=Payment.PROCESSED,
            extra={"billing": "０41"},
        )
        Payment.objects.create(
            customer_id=other,
            amount=70,
            state=Payment.PENDING,
            repeat=alias,
            extra={"billing": 43},
        )
        self.assert_release(409)
        self.release["snapshot"]["administrators"] = []
        response = signed(self.client, recovery(self.release))
        self.assertEqual(response.json()["outcome"], "rejected")
        self.assertFalse(self.service.hosted_administrators.exists())
        alias.refresh_from_db()
        self.assertEqual(alias.extra, {"billing": "０41"})

    def test_source_obligation_recovery(self):
        self.merge()
        self.prepare()
        self.assertEqual(
            signed(self.client, {"check_checkout_release": self.check}).status_code, 200
        )
        payment = Payment.objects.create(
            customer=self.customer,
            amount=70,
            state=Payment.PENDING,
            extra={"billing": 41},
        )
        self.assert_release(409)
        response = signed(self.client, recovery(self.release))
        self.assertEqual(response.json()["outcome"], "rejected")
        payment.state = Payment.REJECTED
        payment.save(update_fields=["state"])
        self.check["reserved_at"] = response.json()["snapshot_at"]
        self.release.update(**self.check, release_id=str(uuid4()))
        self.release["snapshot"]["snapshot_at"] = (
            timezone.now() + timedelta(seconds=2)
        ).isoformat()
        self.assertEqual(
            signed(self.client, {"check_checkout_release": self.check}).status_code, 200
        )
        for _ in range(2):
            self.assertEqual(
                signed(self.client, {"release_checkout": self.release}).status_code, 200
            )
        self.assertEqual(
            HostedCheckoutRelease.objects.filter(outcome="released").count(), 1
        )
        self.assertEqual(
            Payment.objects.get(state=Payment.PROCESSED).extra["billing"], 40
        )

    def test_source_finances(self):
        self.merge()
        self.prepare()
        source = Service.objects.create(customer=self.customer, hosted_billing=41)
        for extra in ({"billing": 40}, {"billing": "41"}, {"service": source.pk}):
            for kind in (InvoiceKind.QUOTE, InvoiceKind.INVOICE):
                invoice = Invoice.objects.create(
                    customer=self.customer,
                    kind=kind,
                    category=ServiceCategory.SHARED,
                    extra=extra,
                )
                self.assert_release(409)
                invoice.delete()
            payment = Payment.objects.create(
                customer=self.customer, amount=70, state=Payment.PENDING, extra=extra
            )
            self.assert_release(409)
            payment.delete()
        self.assert_release(200)

    def test_processed_source_payment_after_export(self):
        self.merge()
        self.prepare()
        Payment.objects.create(
            customer=self.customer,
            amount=70,
            state=Payment.PROCESSED,
            extra={"billing": 41},
        )
        self.assert_release(409)

    def test_source_repeat_awaiting_settlement(self):
        self.merge()
        self.prepare()
        Payment.objects.create(
            customer=self.customer,
            amount=70,
            state=Payment.PENDING,
            repeat=Payment.objects.get(),
        )
        self.assert_release(409)

    def test_source_customer_conflict(self):
        self.merge()
        self.prepare()
        Service.objects.create(
            customer_id=post_snapshot(self.client, billing=44).json()["customer_id"],
            hosted_billing=40,
        )
        self.assert_release(409)

    def test_subscription_payment_outside_history(self):
        self.merge()
        self.prepare()
        Payment.objects.create(
            customer=self.customer,
            amount=70,
            state=Payment.PROCESSED,
            extra={"subscription": Subscription.objects.get().pk},
        )
        self.assert_release(409)

    def test_family_conflict_after_preflight(self):
        self.merge()
        self.prepare()
        self.assertEqual(
            signed(self.client, {"check_checkout_release": self.check}).status_code, 200
        )
        Payment.objects.create(
            customer=self.customer,
            amount=70,
            state=Payment.PROCESSED,
            repeat=Payment.objects.get(),
            extra={"billing": 39},
        )
        self.assert_release(409)


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentReleaseTest(TransactionTestCase):
    def setUp(self):
        self.service, self.check, self.release = reserve(self.client)

    def send(self, *, resolve=False):
        try:
            return signed(
                Client(),
                recovery(self.release)
                if resolve
                else {"release_checkout": self.release},
            )
        finally:
            connections.close_all()

    def test_duplicate_release(self):
        barrier = Barrier(2, timeout=10)

        def release():
            barrier.wait()
            return self.send()

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(release) for _ in range(2)]
            first, second = [job.result(timeout=20) for job in jobs]
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.json(), first.json())
        self.assertEqual(HostedCheckoutRelease.objects.count(), 1)
        self.assertEqual(Report.objects.count(), 3)

    def test_concurrent_recovery(self):
        barrier = Barrier(2, timeout=10)

        def resolve():
            barrier.wait()
            return self.send(resolve=True)

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(resolve) for _ in range(2)]
            first, second = [job.result(timeout=20) for job in jobs]
        self.assertEqual(first.json()["outcome"], "rejected")
        self.assertEqual(first.json(), second.json())
        self.assertEqual(HostedCheckoutRelease.objects.count(), 1)
        self.assertEqual(Report.objects.count(), 3)

    def test_release_races_recovery(self):
        barrier = Barrier(2, timeout=10)

        def run(resolve):
            barrier.wait()
            return self.send(resolve=resolve)

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(run, resolve) for resolve in (True, False)]
            resolution, final = [job.result(timeout=20) for job in jobs]
        self.assertEqual(resolution.status_code, 200)
        outcome = resolution.json()["outcome"]
        self.assertIn(outcome, {"released", "rejected"})
        self.assertEqual(final.status_code, 200 if outcome == "released" else 409)
        self.assertEqual(HostedCheckoutRelease.objects.get().outcome, outcome)
        self.assertEqual(Report.objects.count(), 3)

    def compete(self, change, *, sync=False, outcome=None):
        waiting = Event()

        def signal(execute, sql, params, many, context):
            operation, table = (
                ("UPDATE", "externalsyncstate")
                if sync
                else ("FOR UPDATE", "weblate_web_service")
            )
            if operation in sql and table in sql:
                waiting.set()
            return execute(sql, params, many, context)

        def release():
            with connection.execute_wrapper(signal):
                return self.send(resolve=outcome is not None)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                if sync:
                    lock_hosted_sync()
                Service.objects.select_for_update().get(pk=self.service.pk)
                job = pool.submit(release)
                self.assertTrue(waiting.wait(timeout=10))
                change()
            response = job.result(timeout=20)
        if outcome:
            self.assertEqual(response.json()["outcome"], outcome)
            self.assertIs(response.json()["invalidated"], True)
            self.assertEqual(HostedCheckoutRelease.objects.get().outcome, outcome)
        else:
            self.assertEqual(response.status_code, 409)
            self.assertFalse(HostedCheckoutRelease.objects.exists())

    def test_payment_creation(self):
        self.compete(
            lambda: Payment.objects.create(
                customer=self.service.customer,
                amount=70,
                extra={
                    "service": self.service.pk,
                    "hosted_billing": 42,
                    "hosted_checkout": True,
                },
            )
        )

    def test_activation(self):
        self.compete(
            lambda: HostedCheckoutActivation.objects.create(
                service=self.service,
                billing=42,
                customer_id=self.service.customer_id,
                workspace_id=self.check["workspace_id"],
                reason="test",
                evidence={},
            ),
            sync=True,
        )

    def test_publication(self):
        self.compete(
            lambda: HostedEntitlementPublication.objects.create(
                billing=42, service_id=self.service.pk, desired={}, status="pending"
            )
        )

    def test_activation_during_recovery(self):
        self.compete(
            lambda: HostedCheckoutActivation.objects.create(
                service=self.service,
                billing=42,
                customer_id=self.service.customer_id,
                workspace_id=self.check["workspace_id"],
                reason="test",
                evidence={},
            ),
            sync=True,
            outcome="activated",
        )

    def test_publication_during_recovery(self):
        self.compete(
            lambda: HostedEntitlementPublication.objects.create(
                billing=42, service_id=self.service.pk, desired={}
            ),
            outcome="published",
        )

    def test_new_reservation(self):
        def replace():
            response = post_snapshot(
                self.client,
                website_checkout_service=self.service.pk,
                snapshot_at=timezone.now().isoformat(),
            )
            self.assertEqual(response.status_code, 200)

        self.compete(replace, sync=True)

    def test_stale_worker_after_release(self):
        with transaction.atomic():
            self.assertEqual(
                signed(self.client, {"release_checkout": self.release}).status_code, 200
            )
        with self.settings(
            HOSTED_ENTITLEMENTS_ENABLED=True,
            HOSTED_ENTITLEMENTS_ALLOWLIST={(self.service.pk, 42)},
        ):
            self.assertEqual(refresh(self.service.pk).status, "conflict")
        self.assertFalse(HostedEntitlementPublication.objects.exists())
