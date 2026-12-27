# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from typing import TYPE_CHECKING
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.db import connection, connections, transaction
from django.test import (
    Client,
    TransactionTestCase,
    override_settings,
    skipUnlessDBFeature,
)
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from weblate_web import hosted_recurring
from weblate_web.categories import ServiceCategory
from weblate_web.hosted_checkout import checkout_invoice, offers
from weblate_web.hosted_entitlements import refresh
from weblate_web.invoices.models import InvoiceKind
from weblate_web.management.commands.recurring_payments import Command as Renew
from weblate_web.models import (
    HostedCheckoutActivation,
    HostedEntitlementPublication,
    HostedRecurringAuthority,
    HostedRenewalAttempt,
    HostedRenewalEvent,
    Package,
    Service,
    Subscription,
    process_payment,
)
from weblate_web.payments.backends import DebugPending
from weblate_web.payments.models import Customer, Payment
from weblate_web.utils import HOSTED_ORIGIN

if TYPE_CHECKING:
    from collections.abc import Callable


@override_settings(LANGUAGE_CODE="en")
@skipUnlessDBFeature("has_select_for_update")
class HostedCheckoutConcurrencyTest(TransactionTestCase):
    def setUp(self) -> None:
        user = User.objects.create_user(username="owner")
        customer = Customer.objects.create(
            user_id=-1,
            origin=HOSTED_ORIGIN,
            name="Owner",
            address="Street",
            city="Boston",
            country="US",
            postcode="02101",
        )
        customer.owners.add(user)
        self.clients = [Client(), Client()]
        for client in self.clients:
            client.force_login(user)
        service = Service.objects.create(customer=customer, hosted_billing=42)
        workspace = uuid4()
        service.hosted_snapshot = {
            "workspace_id": str(workspace),
            "website_checkout_service": service.pk,
            "state": "trial",
            "plan": "40k",
            "payment_mode": "local",
        }
        service.hosted_snapshot_at = timezone.now()
        service.save()
        HostedCheckoutActivation.objects.create(
            service=service,
            billing=42,
            workspace_id=workspace,
            customer_id=customer.pk,
            evidence={"state": "trial", "plan": "40k", "first_purchase": True},
            reason="test",
        )
        pairs = {(service.pk, 42)}
        self.enterContext(
            self.settings(
                PAYMENT_DEBUG=True,
                HOSTED_CHECKOUT_ENABLED=True,
                HOSTED_CHECKOUT_ALLOWLIST=pairs,
                HOSTED_ENTITLEMENTS_ENABLED=True,
                HOSTED_ENTITLEMENTS_ALLOWLIST=pairs,
            )
        )
        Package.objects.create(name="community", price=0)
        Package.objects.create(
            name="hosted:40k-m", price=70, category=ServiceCategory.SHARED
        )
        self.service = service
        self.url = reverse("subscription-hosted", args=[42])

    def prepare(self, kind: InvoiceKind = InvoiceKind.DRAFT) -> None:
        self.invoice = checkout_invoice(self.service, None, offers(None)[0], kind=kind)
        self.payment = self.invoice.create_payment()

    def race(
        self,
        first: Callable[[Client], int | None],
        second: Callable[[Client], int | None],
        *,
        first_holds_lock: bool = False,
    ) -> list[int | None]:
        barrier = Barrier(2, timeout=15)

        def run(action, client):
            # Optionally let the first request acquire its lock before the
            # contender tries, so we exercise a specific ordering without sleeps.
            first_lock = ""

            def synchronize(execute, sql, params, many, context):
                nonlocal first_lock
                if not first_lock and "FOR UPDATE" in sql:
                    first_lock = sql
                    if first_holds_lock and client is self.clients[0]:
                        result = execute(sql, params, many, context)
                        barrier.wait()
                        return result
                    barrier.wait()
                return execute(sql, params, many, context)

            try:
                with connection.execute_wrapper(synchronize):
                    result = action(client)
                # The worker returns None. Browser requests return an HTTP status.
                table = "payments_payment" if result is None else "invoices_invoice"
                self.assertIn(table, first_lock)
                return result
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, (first, second), self.clients))
        self.payment.refresh_from_db()
        return results

    def initiate(self, client: Client) -> int:
        return client.post(
            self.payment.get_absolute_url(), {"method": "pending"}
        ).status_code

    def cancel(self, client: Client) -> int:
        return client.post(self.url, {"cancel_draft": self.payment.pk}).status_code

    def settle(self, _client: Client) -> None:
        process_payment(self.payment)

    def accept(self) -> None:
        self.payment.state = Payment.ACCEPTED
        invoice = self.invoice
        self.payment.paid_invoice = (
            invoice.duplicate(kind=InvoiceKind.INVOICE, prepaid=True)
            if invoice.kind == InvoiceKind.DRAFT
            else invoice
        )
        self.payment.save()

    def setup_renewal(self, *, transfer=True):
        self.prepare()
        self.payment.backend = "thepay2-card"
        self.payment.recurring = "m"
        self.invoice.extra.update(hosted_consent="m", hosted_consent_generation=0)
        self.invoice.save()
        self.payment.extra = self.invoice.extra
        self.enterContext(
            self.settings(
                HOSTED_RECURRING_ENABLED=True,
                HOSTED_RECURRING_ALLOWLIST={(self.service.pk, 42)},
            )
        )
        self.accept()
        process_payment(self.payment)
        self.sub = Subscription.objects.get()
        self.sub.expires = timezone.now() + timedelta(days=2)
        self.sub.save()
        refresh(self.service.pk)
        publication = HostedEntitlementPublication.objects.get()
        publication.status = "acknowledged"
        publication.acknowledged_revision = publication.revision
        publication.save()
        self.service.hosted_snapshot.update(
            state="active",
            payment_mode="external",
            recurring_activity={
                "version": 1,
                "service": self.service.pk,
                "subscription": self.sub.pk,
                "revision": publication.revision,
                "has_projects": True,
                "has_project_admin": True,
                "notice_days": 30,
                "inactive_days": 180,
                "findings": {},
                "pending_disable": False,
            },
        )
        self.service.save()
        if transfer:
            self.transfer()

    def transfer(self):
        HostedRecurringAuthority.objects.create(
            activation=HostedCheckoutActivation.objects.get(),
            subscription=self.sub,
            source=hosted_recurring.pending_consent(self.service),
            reason="sandbox",
            evidence={"source": str(self.payment.pk)},
        )

    def race_renewal(self, action):
        self.setup_renewal()
        version = self.clients[0].get(self.url).context["version"]
        barrier = Barrier(2, timeout=15)

        def run(worker):
            try:
                barrier.wait()
                if worker == "renew":
                    Renew.prepare_renewal(self.sub, timezone.now(), None)
                else:
                    self.clients[1].post(
                        self.url, {"version": version, "plan": "hosted:40k-m"}
                    )
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(run, ("renew", action)))

    def test_parallel_renewals(self):
        self.race_renewal("renew")
        self.assertEqual(HostedRenewalAttempt.objects.count(), 1)

    def cancel_during_commit(self, action, token):
        barrier = Barrier(2, timeout=15)

        def cancel():
            try:
                barrier.wait()
                return (
                    self.clients[1]
                    .post(self.url, {"cancel_renewal": token})
                    .status_code
                )
            finally:
                connections.close_all()

        def pause_commit(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if sql.startswith("INSERT INTO") and (
                "hostedrenewalattempt" in sql or "hostedrecurringauthority" in sql
            ):
                barrier.wait()
            return result

        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(cancel)
            with connection.execute_wrapper(pause_commit):
                action()
            self.assertEqual(result.result(), 302)

    def test_cancel_during_transfer(self):
        self.setup_renewal(transfer=False)
        token = self.clients[0].get(self.url).context["pending_token"]
        self.assertTrue(token)

        @transaction.atomic
        def transfer():
            Service.objects.select_for_update().get(pk=self.service.pk)
            self.transfer()

        self.cancel_during_commit(transfer, token)
        self.assertIsNone(HostedRecurringAuthority.objects.get().source_id)

    def test_concurrent_notice(self):
        self.setup_renewal()
        event = HostedRenewalEvent.objects.create(
            authority=HostedRecurringAuthority.objects.get(),
            key=f"reminder:{self.sub.expires.isoformat()}:-2",
            evidence={"kind": "payment_upcoming"},
        )
        barrier = Barrier(2, timeout=15)

        def deliver(pk):
            try:
                barrier.wait()
                hosted_recurring.deliver_notice(pk)
            finally:
                connections.close_all()

        with (
            patch.object(Subscription, "send_notification") as send,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            list(pool.map(deliver, [event.pk, event.pk]))
        self.assertEqual(send.call_count, 2)
        send.assert_any_call("payment_upcoming", audience="customer")
        event.refresh_from_db()
        self.assertIsNotNone(event.delivered)

    def test_renewal_cancel(self):
        self.setup_renewal()
        self.cancel_during_commit(
            lambda: Renew.prepare_renewal(self.sub, timezone.now(), None), "1"
        )
        self.assertTrue(HostedRenewalAttempt.objects.get().withdrawn)
        self.assertIsNone(HostedRecurringAuthority.objects.get().source_id)

    def test_manual_automatic(self):
        self.race_renewal("manual")
        self.assertEqual(
            Payment.objects.filter(state__in=[Payment.NEW, Payment.PENDING]).count(), 1
        )

    def test_initiate_or_cancel(self):
        self.prepare()
        initiated, cancelled = self.race(self.initiate, self.cancel)
        self.assertEqual(initiated, 302)
        self.assertIn(self.payment.state, {Payment.CANCELLED, Payment.PENDING})
        self.assertEqual(
            cancelled, 302 if self.payment.state == Payment.CANCELLED else 404
        )
        self.assertFalse(Subscription.objects.exists())

    def test_duplicate_initiation(self):
        self.prepare()
        with patch.object(
            DebugPending, "perform", autospec=True, side_effect=DebugPending.perform
        ) as perform:
            self.assertEqual(self.race(self.initiate, self.initiate), [302, 302])
        perform.assert_called_once()
        self.assertEqual(self.payment.state, Payment.PENDING)
        self.assertEqual(Payment.objects.count(), 1)

    def test_duplicate_settlement(self):
        self.prepare()
        self.accept()
        self.race(self.settle, self.settle)
        self.assertEqual(self.payment.state, Payment.PROCESSED)
        self.assertEqual(Subscription.objects.get().payment, self.payment)

    def test_cancel_during_settlement(self):
        self.prepare()
        self.accept()
        cancelled, _ = self.race(self.cancel, self.settle)
        self.assertEqual(cancelled, 404)
        self.assertEqual(Subscription.objects.get().payment, self.payment)

    def test_paid_invoice_cannot_resume_during_settlement(self):
        self.prepare(InvoiceKind.INVOICE)
        self.accept()
        url = reverse("invoice-pay", args=[self.payment.draft_invoice_id])
        result, _ = self.race(lambda client: client.post(url).status_code, self.settle)
        self.assertEqual(result, 404)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(Subscription.objects.get().payment, self.payment)

    def test_resume_during_settlement(self):
        self.prepare(InvoiceKind.INVOICE)
        self.assertEqual(self.initiate(self.clients[0]), 302)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.state, Payment.PENDING)
        self.assertTrue(self.invoice.can_be_paid())

        def resume(client: Client) -> int:
            with CaptureQueriesContext(connection) as queries:
                response = client.post(reverse("invoice-pay", args=[self.invoice.pk]))
            locks = [q["sql"] for q in queries if "FOR UPDATE" in q["sql"]]
            self.assertIn("payments_payment", locks[1])
            self.assertIn("weblate_web_service", locks[2])
            self.assertRedirects(
                response, self.payment.get_absolute_url(), fetch_redirect_response=False
            )
            return response.status_code

        def complete(client: Client) -> int:
            return client.get(
                reverse("payment-complete", args=[self.payment.pk])
            ).status_code

        self.assertEqual(self.race(resume, complete, first_holds_lock=True), [302, 302])
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(self.payment.state, Payment.PROCESSED)
        self.assertEqual(self.payment.paid_invoice, self.invoice)
        self.assertEqual(Subscription.objects.get().payment, self.payment)
