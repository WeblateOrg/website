# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from weblate_web.hosted_association import (
    HostedAssociationConflict,
    historical_service,
    registration_evidence,
    validate_linked_payments,
)
from weblate_web.hosted_entitlements import queue_service
from weblate_web.hosted_users import get_default_hosted_provider, iter_chunks
from weblate_web.models import (
    ExternalSyncState,
    HostedBillingAdministrator,
    HostedCheckoutActivation,
    HostedIdentity,
    Report,
    Service,
)
from weblate_web.payments.models import Customer
from weblate_web.utils import HOSTED_ORIGIN

if TYPE_CHECKING:
    from datetime import datetime

    from weblate_web.hosted_association import HistoricalMigration


SYNC_LOCK = "hosted-service-sync"
HOSTED_URL = "https://hosted.weblate.org"
MAX_COUNT = 2**31 - 1
USAGE_FIELDS = (
    "projects",
    "components",
    "languages",
    "source_strings",
    "hosted_strings",
    "hosted_words",
)


@dataclass(frozen=True)
class HostedSnapshot:
    billing: int
    timestamp: datetime
    payment_ids: list[UUID]
    administrators: list[str]
    metadata: dict[str, str | bool | int]
    usage: dict[str, int]
    version: str
    registration: str
    deleted: bool


def read_string(value: object, max_length: int, *, empty: bool = False) -> str:
    if (
        not isinstance(value, str)
        or len(value) > max_length
        or (not empty and not value.strip())
        or "\0" in value
    ):
        raise ValueError("Invalid snapshot string")
    value.encode()
    return value


def read_counter(value: object, *, minimum: int = 0) -> int:
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not minimum <= value <= MAX_COUNT
    ):
        raise ValueError("Invalid snapshot counter")
    return value


def validate_lookup_billings(ids: object) -> list[int]:
    if not isinstance(ids, list) or not 1 <= len(ids) <= 200:
        raise ValueError("Invalid Hosted lookup batch")
    return [read_counter(value, minimum=1) for value in ids]


def snapshot_timestamp(value: object) -> datetime:
    timestamp = read_string(value, 32)
    if not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?(Z|\+00:00)",
        timestamp,
    ):
        raise ValueError("Expected a UTC snapshot timestamp")
    parsed = parse_datetime(timestamp)
    if parsed is None:
        raise ValueError("Invalid snapshot timestamp")

    if parsed > timezone.now() + timedelta(minutes=5):
        raise ValueError("Snapshot timestamp is too far in the future")

    return parsed


def validate_hosted_snapshot(payload: object) -> HostedSnapshot:
    if not isinstance(payload, dict):
        raise TypeError("Expected a snapshot object")
    parsed = snapshot_timestamp(payload["snapshot_at"])
    payment_ids = payload["payment_ids"]
    if not isinstance(payment_ids, list):
        raise TypeError("Expected payment IDs as a list")

    administrators = payload["administrators"]
    if (
        not isinstance(administrators, list)
        or any(
            not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,254}", value)
            for value in administrators
        )
        or len(set(administrators)) != len(administrators)
    ):
        raise ValueError("Invalid snapshot administrators")

    state = read_string(payload["state"], 10)
    mode = read_string(payload["payment_mode"], 8)
    paid = payload["paid"]
    plan = read_string(payload["plan"], 100)
    if (
        state not in {"active", "trial", "terminated"}
        or mode not in {"local", "external"}
        or not isinstance(paid, bool)
        or not re.fullmatch(r"[-a-zA-Z0-9_]+", plan)
    ):
        raise ValueError("Invalid Hosted operational state")

    registration = payload.get("registration", "create")
    deleted = payload.get("deleted", False)
    if registration not in {"create", "existing", "if_present"} or not isinstance(
        deleted, bool
    ):
        raise ValueError("Invalid registration policy")
    if deleted and registration == "create":
        raise ValueError("Deletion cannot register a new payer")
    if registration == "if_present" and not deleted:
        raise ValueError("Expected a deletion snapshot")
    if deleted and (state != "terminated" or paid or administrators):
        raise ValueError("Invalid deletion snapshot")
    usage = payload["usage"]
    if not isinstance(usage, dict):
        raise TypeError("Invalid snapshot usage")
    return HostedSnapshot(
        billing=read_counter(payload["billing"], minimum=1),
        timestamp=parsed,
        payment_ids=list(
            dict.fromkeys(UUID(read_string(value, 36)) for value in payment_ids)
        ),
        administrators=administrators,
        metadata={
            "workspace_id": str(UUID(read_string(payload["workspace_id"], 36))),
            "workspace_name": read_string(payload["workspace_name"], 100),
            "customer_name": read_string(payload["customer_name"], 200, empty=True),
            "plan": plan,
            "state": state,
            "payment_mode": mode,
            **(
                {
                    "website_checkout_service": read_counter(
                        payload["website_checkout_service"], minimum=1
                    )
                }
                if "website_checkout_service" in payload
                else {}
            ),
            **(
                {"recurring_activity": payload["recurring_activity"]}
                if "recurring_activity" in payload
                else {}
            ),
            "paid": paid,
        },
        usage={field: read_counter(usage[field]) for field in USAGE_FIELDS},
        registration=registration,
        deleted=deleted,
        version=read_string(payload["version"], 32),
    )


def lock_hosted_sync() -> None:
    # Take the lock as the first database operation, including on SQLite.
    if not ExternalSyncState.objects.filter(key=SYNC_LOCK).update(cursor=""):
        ExternalSyncState.objects.select_for_update().get_or_create(key=SYNC_LOCK)


def apply_pending_hosted_owners(external_ids: set[str]) -> None:
    for batch in iter_chunks(external_ids):
        apply_pending_hosted_owner_batch(batch)


@transaction.atomic
def apply_pending_hosted_owner_batch(external_ids: list[str]) -> None:
    lock_hosted_sync()
    pending = (
        HostedBillingAdministrator.objects.filter(
            external_id__in=external_ids,
            user__isnull=True,
            service__hosted_billing__gt=0,
        )
        .exclude(service__hosted_snapshot__has_key="historical_migration")
        .select_related("service__customer")
    )
    identities = dict(
        HostedIdentity.objects.filter(
            provider=get_default_hosted_provider(),
            external_id__in=pending.values("external_id"),
            user__is_active=True,
        ).values_list("external_id", "user_id")
    )
    if not identities:
        return
    resolved = list(pending.filter(external_id__in=identities))
    owners_by_customer: dict[Customer, set[int]] = defaultdict(set)
    for entry in resolved:
        user_id = identities[entry.external_id]
        entry.user_id = user_id
        owners_by_customer[entry.service.customer].add(user_id)
    for customer, user_ids in owners_by_customer.items():
        customer.owners.add(*user_ids)
    HostedBillingAdministrator.objects.bulk_update(resolved, ["user"])


def synchronize_hosted_owners(service: Service, external_ids: list[str]) -> None:
    administrators = service.hosted_administrators
    existing = set(administrators.values_list("external_id", flat=True))
    removed = administrators.exclude(external_id__in=external_ids)
    removed_ids = set(removed.exclude(user=None).values_list("user_id", flat=True))
    removed_ids.update(
        HostedIdentity.objects.filter(
            provider=get_default_hosted_provider(),
            external_id__in=removed.filter(user=None).values("external_id"),
        ).values_list("user_id", flat=True)
    )
    removed.delete()
    if removed_ids:
        retained = HostedBillingAdministrator.objects.filter(
            service__customer_id=service.customer_id, service__hosted_billing__gt=0
        ).exclude(service__hosted_snapshot__has_key="historical_migration")
        retained_ids = set(retained.values_list("user_id", flat=True))
        retained_ids.update(
            HostedIdentity.objects.filter(
                provider=get_default_hosted_provider(),
                external_id__in=retained.values("external_id"),
            ).values_list("user_id", flat=True)
        )
        service.customer.owners.remove(*(removed_ids - retained_ids))

    administrators.bulk_create(
        [
            HostedBillingAdministrator(service=service, external_id=external_id)
            for external_id in set(external_ids) - existing
        ]
    )
    pending = administrators.filter(user=None)
    identities = dict(
        HostedIdentity.objects.filter(
            provider=get_default_hosted_provider(),
            external_id__in=pending.values("external_id"),
            user__is_active=True,
        ).values_list("external_id", "user_id")
    )
    if identities:
        resolved = list(pending.filter(external_id__in=identities))
        for entry in resolved:
            entry.user_id = identities[entry.external_id]
        administrators.bulk_update(resolved, ["user"])
        service.customer.owners.add(*identities.values())


def update_workspace_access(
    service: Service, snapshot: HostedSnapshot, migration: HistoricalMigration | None
) -> None:
    service.hosted_snapshot = dict(snapshot.metadata)
    if migration is not None:
        # Reactivation changes operational state only. The customer also owns
        # independent services whose administrators are managed on the website.
        service.hosted_snapshot["historical_migration"] = migration
    else:
        synchronize_hosted_owners(service, snapshot.administrators)


@transaction.atomic
def synchronize_hosted_service(
    snapshot: HostedSnapshot,
) -> tuple[int, int, datetime] | None:
    lock_hosted_sync()
    service = Service.objects.filter(hosted_billing=snapshot.billing).first()
    if (
        service is not None
        and service.hosted_snapshot_at
        and service.hosted_snapshot_at >= snapshot.timestamp
    ):
        return service.pk, service.customer_id, service.hosted_snapshot_at
    terminated = snapshot.metadata["state"] == "terminated"
    tombstone = f"hosted-deleted-{snapshot.billing}"
    if (
        not snapshot.deleted
        and ExternalSyncState.objects.filter(key=tombstone).exists()
    ):
        raise HostedAssociationConflict("billing_deleted")
    if service is None:
        service, customer_id, migration = historical_service(
            snapshot.billing, snapshot.payment_ids, terminated=terminated
        )
        if customer_id is not None:
            Customer.objects.select_for_update().get(pk=customer_id)
        if service is None:
            if customer_id is None:
                evidence = registration_evidence([snapshot.billing])[
                    str(snapshot.billing)
                ]
                if evidence == "outstanding":
                    raise HostedAssociationConflict("outstanding_payment")
                if evidence != "none":
                    # Settlement can commit between historical resolution and this check.
                    raise HostedAssociationConflict("payment_unavailable")
                if snapshot.deleted and snapshot.registration == "if_present":
                    # Serialize with registration so a delayed checkout cannot recreate access.
                    ExternalSyncState.objects.get_or_create(key=tombstone)
                    return None
                if snapshot.registration == "existing":
                    raise HostedAssociationConflict("payer_required")
                customer_id = Customer.objects.create(
                    user_id=-1,
                    name=snapshot.metadata["customer_name"],
                    origin=HOSTED_ORIGIN,
                ).pk
            service = Service.objects.create(
                customer_id=customer_id, hosted_billing=snapshot.billing
            )
        else:
            linked = Service.objects.filter(
                pk=service.pk,
                customer_id=service.customer_id,
                hosted_billing__isnull=True,
            ).update(hosted_billing=snapshot.billing)
            if not linked:
                raise HostedAssociationConflict(
                    "service_conflict", service_ids=[service.pk]
                )
            service.hosted_billing = snapshot.billing
            queue_service(service.pk)
    else:
        validate_linked_payments(service.customer_id, snapshot.payment_ids)
        if (
            "website_checkout_service" in service.hosted_snapshot
            and "website_checkout_service" not in snapshot.metadata
            and not snapshot.deleted
            and (
                snapshot.metadata["payment_mode"] != "external"
                or not HostedCheckoutActivation.objects.filter(
                    service=service,
                    billing=snapshot.billing,
                    customer_id=service.customer_id,
                    workspace_id=str(snapshot.metadata["workspace_id"]),
                ).exists()
            )
        ):
            raise HostedAssociationConflict("checkout_release_required")
        migration = service.hosted_snapshot.get("historical_migration")

    return apply_snapshot(service, snapshot, migration)


def apply_snapshot(
    service: Service,
    snapshot: HostedSnapshot,
    migration: HistoricalMigration | None,
    *,
    release: bool = False,
) -> tuple[int, int, datetime]:
    """Apply a newer snapshot after validating its association under the sync lock."""
    if snapshot.deleted:
        ExternalSyncState.objects.get_or_create(
            key=f"hosted-deleted-{snapshot.billing}"
        )
        queue_service(service.pk)
    previous = service.hosted_snapshot
    update_workspace_access(service, snapshot, migration)
    if release or "website_checkout_service" in snapshot.metadata:
        # Preflight carries only the timestamp. Keep the same proof across
        # release retries, but never inherit it on a new reservation.
        references = set(map(str, snapshot.payment_ids))
        if release:
            references.update(previous.get("reservation_payments", []))
        service.hosted_snapshot["reservation_payments"] = sorted(references)
    service.hosted_snapshot_at = snapshot.timestamp
    service.hosted_synced_at = timezone.now()
    service.site_title = str(snapshot.metadata["workspace_name"])
    service.site_version = snapshot.version
    service.site_projects = snapshot.usage["projects"]
    fields = [
        "hosted_snapshot",
        "hosted_snapshot_at",
        "hosted_synced_at",
        "site_title",
        "site_version",
        "site_projects",
    ]
    if not service.site_url_lock:
        service.site_url = HOSTED_URL
        fields.append("site_url")
    service.save(update_fields=fields)
    # Hosted usage must not trigger support URL, discovery, or dedicated follow-ups.
    Report.objects.bulk_create(
        [
            Report(
                service=service,
                timestamp=snapshot.timestamp,
                site_url=service.site_url,
                site_title=service.site_title,
                version=snapshot.version,
                **snapshot.usage,
            )
        ]
    )
    return service.pk, service.customer_id, snapshot.timestamp
