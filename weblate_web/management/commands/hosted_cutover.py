# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone

from weblate_web.hosted_association import (
    FAILED_ATTEMPTS,
    PAYMENT_STATES,
    Association,
    BillingConflict,
    HostedAssociationConflict,
    historical_payments,
    historical_service,
    independent_services,
    reference_states,
    registration_evidence,
    validate_linked_payments,
)
from weblate_web.hosted_cutover_merge import CutoverMerge
from weblate_web.hosted_obligations import WEBSITE_CATEGORIES, migration_obligations
from weblate_web.hosted_payment_report import payment_report
from weblate_web.hosted_reconciliation import reconciliation, unpaid_invoices
from weblate_web.hosted_users import get_default_hosted_provider, iter_chunks
from weblate_web.management.commands.recurring_payments import (
    unresolved_thepay_renewals,
)
from weblate_web.models import HostedIdentity, Service
from weblate_web.payments.models import Customer, CustomerOwnerInvitation, Payment
from weblate_web.utils import HOSTED_ORIGIN

if TYPE_CHECKING:
    from argparse import ArgumentParser


def payment_sources(row: dict[str, Any], key: str) -> list[str]:
    sources = list(row["references"].get(key, []))
    if key in row["received"]:
        sources.append("payment event")
    return sources


def payment_state(states: dict[str, int], key: str) -> str:
    return PAYMENT_STATES.get(states[key], "unknown") if key in states else "missing"


class Audit:
    def __init__(self, *, verify: bool) -> None:
        self.verify = verify
        self.findings: list[dict[str, Any]] = []
        self.associations: list[dict[str, Any]] = []
        self.repairs: list[dict[str, Any]] = []
        self.services: dict[int, set[int]] = defaultdict(set)

    def finding(
        self, code: str, action: str, *, blocking: bool = True, **evidence: Any
    ) -> None:
        self.findings.append(
            {"code": code, "action": action, "blocking": blocking, **evidence}
        )

    def owners(self, row: dict[str, Any], service: Service) -> None:
        if "historical_migration" in service.hosted_snapshot:
            if service.hosted_administrators.exists():
                self.finding(
                    "administrator_set",
                    "Review unexpected grants on a historical service.",
                    billing=row["id"],
                )
            return
        expected = set(row["administrators"])
        grants = dict(
            service.hosted_administrators.values_list("external_id", "user_id")
        )
        if expected != grants.keys():
            self.finding(
                "administrator_set",
                "Synchronize the current administrator set.",
                billing=row["id"],
                missing=sorted(expected - grants.keys()),
                obsolete=sorted(grants.keys() - expected),
            )
        identities = dict(
            HostedIdentity.objects.filter(
                provider=get_default_hosted_provider(),
                external_id__in=expected,
                user__is_active=True,
            ).values_list("external_id", "user_id")
        )
        owners = set(service.customer.owners.values_list("pk", flat=True))
        for external_id in sorted(expected):
            user = identities.get(external_id)
            if not user and not grants.get(external_id):
                self.finding(
                    "pending_identity",
                    "Sign in to the website to resolve the Hosted identity.",
                    blocking=False,
                    billing=row["id"],
                    administrator=external_id,
                )
            elif user != grants.get(external_id) or user not in owners:
                self.finding(
                    "owner_missing",
                    "Check user synchronization and the website customer owners.",
                    billing=row["id"],
                    administrator=external_id,
                )

    @staticmethod
    def acknowledged_timestamp(row: dict[str, Any]) -> datetime | None:
        if row["acknowledged_at"] and row["snapshot_at"]:
            acknowledged = datetime.fromisoformat(row["acknowledged_at"])
            if acknowledged == datetime.fromisoformat(row["snapshot_at"]):
                return acknowledged
        return None

    def references(
        self,
        row: dict[str, Any],
        refs: list[UUID],
    ) -> None:
        billing = row["id"]
        discovered = historical_payments(billing, refs)
        if row["paid_history"] and not discovered and not row["received"]:
            self.finding(
                "unknown_payer",
                "Inspect invoices and payment history.",
                billing=billing,
            )
        missing = sorted(set(row["received"]) - {str(pk) for pk in discovered})
        if not missing:
            return
        combined = [*refs, *(UUID(key) for key in missing)]
        historical_service(billing, combined, terminated=row["state"] == "terminated")
        for key in missing:
            payment = Payment.objects.get(pk=key)
            if payment.customer.origin != HOSTED_ORIGIN or str(
                payment.extra.get("billing", billing)
            ) != str(billing):
                self.finding(
                    "payer_conflict",
                    "Check the billing tag and origin before recovering this payment.",
                    billing=billing,
                    payment=key,
                )
            else:
                self.repairs.append(
                    {
                        "billing": billing,
                        "payment": key,
                        "customer": payment.customer_id,
                    }
                )
                self.finding(
                    "missing_reference",
                    "Review this successful payment event before running recovery.",
                    billing=billing,
                    payment=key,
                )

    def association(
        self, row: dict[str, Any], service: Service | None, refs: list[UUID]
    ) -> Association:
        if service:
            customer = service.customer_id
            event_only = sorted(set(row["received"]) - row["references"].keys())
            validate_linked_payments(
                customer, [*refs, *(UUID(key) for key in event_only)]
            )
            states = reference_states(set(row["references"]) | set(event_only))
            for key in sorted(refs):
                if states.get(str(key)) == Payment.PROCESSED:
                    continue
                sources = row["references"][str(key)]
                recurring = "billing.recurring" in sources and not row["terminated"]
                self.finding(
                    "payment_unavailable",
                    "Check the recurring pointer and the original payment in the shared database, then export a fresh inventory."
                    if recurring
                    else "Review the missing or unprocessed historical reference.",
                    billing=row["id"],
                    payment=str(key),
                    sources=sources,
                    state=payment_state(states, str(key)),
                    blocking=recurring,
                )
            for key in event_only:
                self.finding(
                    "missing_reference",
                    "Review the successful payment event missing from Hosted history.",
                    billing=row["id"],
                    payment=key,
                    sources=["payment event"],
                    state=payment_state(states, key),
                    blocking=False,
                )
            return Association(
                service, customer, service.hosted_snapshot.get("historical_migration")
            )
        predicted = historical_service(
            row["id"], refs, terminated=row["state"] == "terminated"
        )
        self.references(row, refs)
        return predicted

    def report_conflict(
        self, row: dict[str, Any], exc: HostedAssociationConflict
    ) -> None:
        evidence: dict[str, Any] = exc.details
        if isinstance(exc, BillingConflict):
            children: dict[UUID, list[str]] = defaultdict(list)
            for child in exc.payments.values():
                if child.repeat_id:
                    children[child.repeat_id].append(str(child.pk))
            for payment in exc.conflicts:
                self.finding(
                    "payment_billing_conflict",
                    "Review the billing tag and the processed recurring chain.",
                    billing=row["id"],
                    payment=str(payment.pk),
                    state="processed",
                    sources=payment_sources(row, str(payment.pk))
                    or ["recurring chain"],
                    evidence={
                        "error": "payment_billing_conflict",
                        "payment_id": str(payment.pk),
                        "payment_billing": payment.extra["billing"],
                        "parent": str(payment.repeat_id) if payment.repeat_id else None,
                        "children": sorted(children[payment.pk]),
                    },
                )
            return
        if evidence["error"] == "payment_unavailable":
            states = reference_states(set(evidence["payment_ids"]))
            for key in evidence["payment_ids"]:
                self.finding(
                    "payment_unavailable",
                    "Check the missing or unsettled payment before registration.",
                    billing=row["id"],
                    payment=key,
                    state=payment_state(states, key),
                    sources=payment_sources(row, key),
                    evidence={"error": "payment_unavailable", "payment_ids": [key]},
                )
            return
        self.finding(
            str(evidence["error"]),
            "Review the historical association and rerun the audit.",
            billing=row["id"],
            evidence=evidence,
        )

    def billing(self, row: dict[str, Any], evidence: str | None = None) -> None:
        billing = row["id"]
        service = Service.objects.filter(hosted_billing=billing).first()
        linked = service is not None
        if service:
            self.services[service.pk].add(billing)
        refs = [UUID(key) for key in row["references"]]
        for source in row["invalid_sources"]:
            self.finding(
                "invalid_reference",
                "Inspect the recorded payment reference.",
                billing=billing,
                source=source,
            )
        if evidence is None:
            evidence = registration_evidence([billing])[str(billing)]
        category = "libre" if row["active_libre"] else row["state"]
        may_defer = row.get("deleted") or (
            row["payment_mode"] == "local"
            and category in {"trial", "terminated", "libre"}
        )
        has_history = any(
            (refs, row["paid_history"], row["received"], row["invalid_sources"])
        )
        defer_evidence = evidence == "none" or (
            evidence == "outstanding" and not row.get("deleted")
        )
        if (
            service is None
            and not row.get("customer_id")
            and defer_evidence
            and may_defer
            and not has_history
        ):
            if (
                row.get("deleted")
                and self.verify
                and self.acknowledged_timestamp(row) is None
            ):
                self.finding(
                    "unacknowledged", "Retry the deletion snapshot.", billing=billing
                )
            outcome = "deleted" if row.get("deleted") else f"deferred_unpaid_{category}"
            self.associations.append(
                {
                    "billing": billing,
                    "service": None,
                    "customer": None,
                    "outcome": outcome,
                }
            )
            return
        if self.verify and (
            service is None
            or service.customer_id != row["customer_id"]
            or service.hosted_snapshot_at is None
            or self.acknowledged_timestamp(row) != service.hosted_snapshot_at
        ):
            self.finding(
                "unacknowledged",
                "Retry synchronization and export a fresh inventory.",
                billing=billing,
            )
        try:
            service, customer, migration = self.association(row, service, refs)
        except HostedAssociationConflict as exc:
            self.report_conflict(row, exc)
            return
        if customer is None and (
            evidence == "outstanding" or row.get("customer_id") or may_defer
        ):
            self.finding(
                "payer_required",
                "Resolve the previous payer before registering a customer.",
                billing=billing,
            )
            return
        origin = (
            Customer.objects.values_list("origin", flat=True).get(pk=customer)
            if customer
            else None
        )
        association: dict[str, Any] = {
            "billing": billing,
            "service": service.pk if service else None,
            "customer": customer,
            "outcome": "linked"
            if linked
            else "reuse_customer"
            if customer
            else "new_customer",
        }
        if migration is not None:
            if row["state"] != "terminated":
                self.finding(
                    "migration_reactivated",
                    "Review the reactivated billing and website ownership before enabling Hosted access.",
                    billing=billing,
                    customer=customer,
                    state=row["state"],
                )
            association.update(
                outcome="historical_migration", origin=origin, migration=migration
            )
        self.associations.append(association)
        if (
            customer
            and origin != HOSTED_ORIGIN
            and (migration is None or row["state"] != "terminated")
        ):
            self.finding(
                "customer_origin",
                "Resolve the customer's origin before checkout.",
                state=row["state"],
                services=independent_services(customer),
                origin=origin,
                billing=billing,
                customer=customer,
            )
        if service:
            self.services[service.pk].add(billing)
            if self.verify and linked:
                self.owners(row, service)
                if row["terminated"] != (
                    (service.hosted_snapshot or {}).get("state") == "terminated"
                ) or (
                    row["deleted"]
                    and (service.hosted_snapshot or {}).get("paid") is not False
                ):
                    self.finding(
                        "service_state",
                        "Retry the last operational or deletion snapshot.",
                        billing=billing,
                    )

    def renewals(self) -> None:
        for service in Service.objects.filter(pk__in=self.services):
            if len(self.services[service.pk]) > 1:
                self.finding(
                    "service_conflict",
                    "Resolve competing claims before registration.",
                    service=service.pk,
                    billings=sorted(self.services[service.pk]),
                )
            subscriptions = list(service.subscription_set.all())
            ids = [sub.pk for sub in subscriptions]
            match = (
                Q(extra__service=service.pk)
                | Q(extra__subscription__in=ids)
                | Q(extra__subscription_upgrade__in=ids)
            )
            unpaid = unpaid_invoices(match)
            invoice_ids = set(unpaid.values_list("pk", flat=True))
            for sub in subscriptions:
                invoice_ids.update(
                    invoice.pk for invoice in sub.get_outstanding_renewal_invoices()
                )
            for invoice in sorted(invoice_ids):
                self.finding(
                    "outstanding_invoice",
                    "Review the issued invoice before reopening checkout.",
                    service=service.pk,
                    invoice=invoice,
                )
            related = Q(draft_invoice_id__in=invoice_ids) | match
            for sub in subscriptions:
                related |= Q(pk__in=sub.list_payments().values("pk"))
            payments = Payment.objects.filter(related).filter(
                Q(state__in=[Payment.NEW, Payment.PENDING, Payment.ACCEPTED])
                | Q(pk__in=unresolved_thepay_renewals().values("pk"))
            )
            for payment in payments.order_by("pk"):
                self.finding(
                    "website_renewal",
                    "Reconcile the existing renewal with its payment processor.",
                    service=service.pk,
                    payment=str(payment.pk),
                    state=payment.get_state_display(),
                )

    def verify_inventory(self, data: dict[str, Any]) -> set[str]:
        if settings.PAYMENT_HOSTED_PRE_CUTOVER_COMPATIBILITY:
            self.finding(
                "website_compatibility_enabled",
                "Disable PAYMENT_HOSTED_PRE_CUTOVER_COMPATIBILITY on all website instances before reopening checkout.",
            )
        age = timezone.now() - datetime.fromisoformat(data["generated_at"])
        if not timedelta(0) <= age <= timedelta(minutes=15):
            self.finding(
                "stale_inventory",
                "Export a fresh inventory with synchronized clocks.",
            )
        if not data["checkout_paused"] or not data["snapshots_enabled"]:
            self.finding(
                "cutover_settings",
                "Verify with checkout paused and snapshot synchronization enabled.",
            )
        local = {
            str(pk): (
                state,
                customer,
                extra.get("hosted_reconciliation_required") is True,
            )
            for pk, state, customer, extra in Payment.objects.filter(
                customer__origin=HOSTED_ORIGIN,
                state__in=[Payment.NEW, Payment.PENDING, Payment.ACCEPTED],
            ).values_list("pk", "state", "customer_id", "extra")
        }
        states = {
            "new": Payment.NEW,
            "pending": Payment.PENDING,
            "accepted": Payment.ACCEPTED,
        }
        changed = local.keys() - {item["payment"] for item in data["outstanding"]}
        for item in data["outstanding"]:
            key = item["payment"]
            current = local.get(key)
            if current is None or current != (
                states[item["state"]],
                item["customer"],
                item.get("reconciliation_required", current[2]),
            ):
                changed.add(key)
        if changed:
            self.finding(
                "outstanding_changed",
                "Check the shared payments database and export a fresh inventory.",
                changed=sorted(changed),
            )

        return {key for key, (_, _, required) in local.items() if required}

    def review_flags(self, data: dict[str, Any]) -> set[str]:
        if self.verify:
            return self.verify_inventory(data)
        # Earlier v3 exports omitted the flag. Check the shared payments
        # database so operators never wait for a payment held for review.
        if any("reconciliation_required" not in item for item in data["outstanding"]):
            return {
                str(pk)
                for pk in Payment.objects.filter(
                    customer__origin=HOSTED_ORIGIN,
                    state=Payment.ACCEPTED,
                    extra__hosted_reconciliation_required=True,
                ).values_list("pk", flat=True)
            }
        return set()

    def effective_history(
        self, row: dict[str, Any], states: dict[str, int]
    ) -> dict[str, Any]:
        failed = {
            key
            for key in {*row["references"], *row["received"]}
            if states.get(key) in FAILED_ATTEMPTS
        }
        if not failed:
            return row
        for key in sorted(failed):
            sources = payment_sources(row, key)
            blocking = key in row["received"] or (
                "billing.recurring" in sources and not row["terminated"]
            )
            self.finding(
                "payment_unavailable" if blocking else "ignored_attempt",
                "Resolve the failed payment event or recurring pointer."
                if blocking
                else "Ignored failed attempt.",
                billing=row["id"],
                payment=key,
                state=payment_state(states, key),
                sources=sources,
                blocking=blocking,
            )
        return {
            **row,
            "references": {
                key: value
                for key, value in row["references"].items()
                if key not in failed
            },
            "received": [key for key in row["received"] if key not in failed],
        }

    def check_billings(self, rows: list[dict[str, Any]]) -> None:
        ids = set()
        claims: dict[str, set[int]] = defaultdict(set)
        evidence = {}
        for batch in iter_chunks((row["id"] for row in rows), 200):
            evidence.update(registration_evidence(batch))
        states = reference_states(
            {key for item in rows for key in (*item["references"], *item["received"])}
        )
        for original in rows:
            row = self.effective_history(original, states)
            if row["id"] in ids:
                raise CommandError("Duplicate billing ID in inventory.")
            ids.add(row["id"])
            for key in {*row["references"], *row["received"]}:
                claims[key].add(row["id"])
            self.billing(row, evidence[str(row["id"])])
        for key, billings in sorted(claims.items()):
            if len(billings) > 1:
                self.finding(
                    "payment_billing_conflict",
                    "Review the same payment claimed by multiple billings.",
                    payment=key,
                    billings=sorted(billings),
                )
        for service in Service.objects.filter(hosted_billing__gt=0).exclude(
            hosted_billing__in=ids
        ):
            if service.hosted_billing is not None:
                self.services[service.pk].add(service.hosted_billing)
            metadata = service.hosted_snapshot or {}
            revoked = (
                service.hosted_snapshot_at is not None
                and metadata.get("state") == "terminated"
                and metadata.get("paid") is False
                and not service.hosted_administrators.exists()
            )
            self.finding(
                "website_only",
                "Confirm deletion against Hosted before replaying a final snapshot."
                if not revoked
                else "Final snapshot recorded; retain the deletion evidence.",
                blocking=not revoked,
                billing=service.hosted_billing,
            )

    def check_obligations(
        self, obligations: list[dict[str, Any]], outstanding: list[dict[str, Any]]
    ) -> set[str]:
        exported = {item["payment"]: item for item in outstanding}
        excluded = set()
        for item in obligations:
            payment = item.get("payment")
            attempt = exported.get(payment)
            if item["responsibility"] == "Unresolved":
                if attempt:
                    excluded.add(attempt["payment"])
                self.finding(
                    "ambiguous_obligation",
                    "Check service, subscription and billing links.",
                    **item,
                )
            elif item["responsibility"] == "Hosted":
                if not attempt:
                    self.finding(
                        "hosted_obligation",
                        "Reconcile the outstanding Hosted obligation.",
                        **item,
                    )
            elif (
                item["responsibility"] in WEBSITE_CATEGORIES
                and attempt
                and attempt["customer"] == item["customer"]
                and attempt["billing"] is None
            ):
                excluded.add(attempt["payment"])
        return excluded

    def run(self, data: dict[str, Any]) -> dict[str, Any]:
        configured = set(map(str, settings.PAYMENT_LEGACY_PAYMENT_IDS))
        hosted = set(data["legacy_payment_ids"])
        if hosted != configured:
            self.finding(
                "legacy_settings",
                "Configure the same reviewed UUIDs on both deployments.",
                hosted_only=sorted(hosted - configured),
                website_only=sorted(configured - hosted),
            )
        flagged = self.review_flags(data)
        self.check_billings(data["billings"])
        predicted_payers = {
            str(item["billing"]): item["customer"] for item in self.associations
        }
        obligations = migration_obligations(self.associations)
        excluded = self.check_obligations(obligations, data["outstanding"])
        candidates = []
        for payment in data["outstanding"]:
            key = payment["payment"]
            required = key in flagged or payment.get("reconciliation_required", False)
            if key in excluded and not required:
                continue
            candidate = (
                not required
                and payment["legacy_candidate"]
                and payment["state"] in {"new", "pending"}
            )
            payer = predicted_payers.get(str(payment["billing"]))
            if payer and payer != payment["customer"]:
                self.finding(
                    "outstanding_payer_mismatch",
                    "Verify the historical payer before approving legacy access.",
                    payment=key,
                    billing=payment["billing"],
                    expected_customer=payer,
                    payment_customer=payment["customer"],
                    blocking=not (candidate and key in hosted & configured),
                )
            if candidate:
                candidates.append(key)
            self.finding(
                "reconciliation_required" if required else "outstanding_payment",
                "Reconcile the payment with the provider and website subscription manually."
                if required
                else {
                    "new": "Finish checkout or review eligibility for a legacy exception.",
                    "pending": "Reconcile the provider attempt before retrying payment.",
                    "accepted": "Wait for Hosted settlement.",
                }[payment["state"]],
                blocking=not (candidate and key in hosted & configured),
                payment=key,
                billing=payment["billing"],
                customer=payment["customer"],
                state=payment["state"],
                legacy_candidate=payment["legacy_candidate"],
                reconciliation_required=required,
            )
        for key in sorted(configured - set(candidates)):
            self.finding(
                "stale_exception",
                "Review and remove obsolete or ineligible legacy access.",
                payment=key,
            )
        self.renewals()
        return {
            "version": 1,
            "summary": dict(Counter(item["outcome"] for item in self.associations)),
            "associations": self.associations,
            "migration_obligations": obligations,
            "findings": self.findings,
            "review_references": self.repairs,
            "legacy_candidates": sorted(candidates),
        }


class Command(BaseCommand):
    help = "Audit Hosted cutover, reconcile historical payers or verify checkout readiness."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument(
            "mode", choices=("audit", "verify", "reconcile", "payments", "merge")
        )
        parser.add_argument("--hosted-inventory", type=Path, required=True)
        parser.add_argument(
            "--format", choices=("text", "json", "html"), default="text"
        )

        parser.add_argument(
            "--billing", type=int, help="Terminated Hosted billing to merge"
        )
        parser.add_argument(
            "--source", type=int, help="Former Hosted customer to remove"
        )
        parser.add_argument(
            "--target", type=int, help="Dedicated or Support customer to keep"
        )
        parser.add_argument(
            "--apply", action="store_true", help="Apply the reviewed customer merge"
        )

    def merge(self, data: dict[str, Any], options: dict[str, Any]) -> None:
        billing, source_id, target_id = (
            options[key] for key in ("billing", "source", "target")
        )
        if not all(
            isinstance(pk, int) and not isinstance(pk, bool) and pk > 0
            for pk in (billing, source_id, target_id)
        ):
            raise CommandError(
                "Specify positive IDs for --billing, --source and --target."
            )
        customers = Customer.objects.in_bulk([source_id, target_id])
        if len(customers) != 2:
            raise CommandError("Select two distinct existing customers.")
        source, target = customers[source_id], customers[target_id]
        cutover = CutoverMerge(billing, data)
        report = {
            "billing": billing,
            "source": source_id,
            "target": target_id,
            "applied": options["apply"],
        }
        if options["apply"]:
            try:
                target.merge(source, confirm_migration=True, cutover=cutover)
            except ValidationError as exc:
                raise CommandError(exc.messages[0]) from exc
            report["service"] = Service.objects.get(hosted_billing=billing).pk
        else:
            report["services"] = cutover.review(source, target, apply=False)
            report["excluded_owners"] = list(
                source.owners.exclude(pk__in=target.owners.all()).values_list(
                    "pk", flat=True
                )
            )
            report["retained_owners"] = list(target.owners.values_list("pk", flat=True))
            report["revoked_invitations"] = source.owner_invitations.filter(
                status=CustomerOwnerInvitation.Status.PENDING
            ).count()
        if options["format"] == "json":
            self.stdout.write(json.dumps(report, sort_keys=True))
        elif options["apply"]:
            self.stdout.write(
                f"Merged customer {source_id} into {target_id}. Synchronize billing {billing} and verify the acknowledgement."
            )
        else:
            self.stdout.write(
                f"Dry run: merge customer {source_id} into {target_id} for terminated billing {billing}. Only destination owners and invitations will survive."
            )
            self.stdout.write(json.dumps(report, sort_keys=True))

    @staticmethod
    def load_inventory(path: Path) -> dict[str, Any]:
        data = json.loads(path.read_text())
        version = data["version"]
        if isinstance(version, bool) or not isinstance(version, int) or version != 3:
            raise CommandError("Export a fresh version 3 Hosted cutover inventory.")
        if not all(
            isinstance(data[field], list)
            for field in ("billings", "outstanding", "legacy_payment_ids")
        ) or not all(
            isinstance(data[field], bool)
            for field in ("snapshots_enabled", "checkout_paused")
        ):
            raise CommandError("Invalid Hosted cutover inventory fields.")
        if any(
            not isinstance(row.get("active_libre"), bool) for row in data["billings"]
        ):
            raise CommandError(
                "Missing or invalid active_libre classification in Hosted inventory."
            )
        if any(
            not isinstance(item.get("reconciliation_required", False), bool)
            for item in data["outstanding"]
        ):
            raise CommandError(
                "Invalid reconciliation_required flag in Hosted inventory."
            )
        return data

    def handle(
        self, *args: str, mode: str, hosted_inventory: Path, **options: object
    ) -> None:
        if options["format"] == "html" and mode not in {"reconcile", "payments"}:
            raise CommandError("HTML output requires reconcile or payments mode.")
        if mode != "merge" and (
            options["apply"]
            or any(options[key] is not None for key in ("billing", "source", "target"))
        ):
            raise CommandError("Merge options require merge mode.")
        try:
            data = self.load_inventory(hosted_inventory)
            report = None if mode == "merge" else self.build_report(mode, data)
        except (OSError, KeyError, TypeError, AttributeError, ValueError) as exc:
            raise CommandError(f"Invalid Hosted inventory: {exc}") from exc
        if report is None:
            self.merge(data, options)
            return
        self.write_report(mode, report, options["format"])
        if mode in {"audit", "verify"} and any(
            finding["blocking"] for finding in report["findings"]
        ):
            raise CommandError("Blocking cutover findings. See the report.")

    @staticmethod
    def build_report(mode: str, data: dict[str, Any]) -> dict[str, Any]:
        report = Audit(verify=mode == "verify").run(data)
        if mode == "reconcile":
            return reconciliation(data, report)
        if mode == "payments":
            return payment_report(data, report)
        return report

    def write_report(
        self, mode: str, report: dict[str, Any], output_format: object
    ) -> None:
        if output_format == "html":
            template = (
                "hosted_payments.html"
                if mode == "payments"
                else "hosted_reconciliation.html"
            )
            self.stdout.write(render_to_string(template, report))
        elif output_format == "json":
            self.stdout.write(json.dumps(report, sort_keys=True))
        elif mode == "payments":
            self.stdout.write(
                f"Payment counts: {json.dumps(report['summary'], sort_keys=True)}"
            )
            for entry in report["payments"]:
                self.stdout.write(json.dumps(entry, sort_keys=True))
        elif mode == "reconcile":
            self.stdout.write(
                f"Customer pairs: {json.dumps(report['summary'], sort_keys=True)}"
            )
            for item in report["migration_obligations"]:
                self.stdout.write(json.dumps(item, sort_keys=True))
            for group in report["groups"]:
                self.stdout.write(f"Billing {group['billing']}")
                self.stdout.write(
                    f"Outstanding payments: {group['outstanding']}, other open payers: {group['other_open_payers']}"
                )
                for section in (
                    "outside_customers",
                    "outside_services",
                    "pairs",
                    "customers",
                    "payments",
                ):
                    for entry in group[section]:
                        self.stdout.write(json.dumps(entry, sort_keys=True))
        else:
            for section, entries in report.items():
                if section == "summary":
                    self.stdout.write(
                        f"Association counts: {json.dumps(entries, sort_keys=True)}"
                    )
                elif section != "version":
                    self.stdout.write(section.replace("_", " ").capitalize())
                    for entry in entries:
                        self.stdout.write(json.dumps(entry, sort_keys=True))
