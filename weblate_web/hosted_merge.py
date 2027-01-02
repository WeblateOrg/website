# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Review and apply the Hosted access changes of a CRM customer merge."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext

from weblate_web.hosted_association import independent_services
from weblate_web.hosted_services import lock_hosted_sync
from weblate_web.models import HostedBillingAdministrator, Service
from weblate_web.payments.models import Customer, CustomerOwnerInvitation
from weblate_web.utils import HOSTED_ORIGIN

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from weblate_web.hosted_association import RelatedService
    from weblate_web.hosted_cutover_merge import CutoverMerge


@dataclass
class MigrationReview:
    services: list[Service]
    related: list[RelatedService]


def awaiting_sync(customer: Customer) -> bool:
    """Require a snapshot before migrating an unregistered Hosted account."""
    return not customer.service_set.filter(hosted_billing__gt=0).exists() and (
        customer.origin == HOSTED_ORIGIN
        or customer.payment_set.filter(extra__billing__isnull=False).exists()
    )


def review_merge(source: Customer, target: Customer) -> MigrationReview | None:
    related = independent_services(target.pk)
    original = independent_services(source.pk)
    if not (related or original):
        return None
    incoming = source.hosted_workspaces
    current = target.hosted_workspaces
    if original and (current or (not related and awaiting_sync(target))):
        raise ValidationError(
            gettext("Merge into the Dedicated or Support customer instead.")
        )
    if not related or (not incoming and not awaiting_sync(source)):
        return None
    if original or current:
        raise ValidationError(
            gettext(
                "Resolve the mixed Hosted and website service associations before merging."
            )
        )
    if not incoming or any(
        not service.hosted_snapshot_at
        or service.hosted_snapshot.get("state") != "terminated"
        for service in incoming
    ):
        raise ValidationError(
            gettext(
                "Synchronize the Hosted services and confirm that all are terminated before merging."
            )
        )
    return MigrationReview(incoming, related)


def prepare_merge(
    source: Customer,
    target: Customer,
    *,
    user: User | None,
    confirmed: bool,
    cutover: CutoverMerge | None = None,
) -> dict[str, Any]:
    """Serialize with snapshot delivery and pending identity resolution."""
    lock_hosted_sync()
    customers = (
        Customer.objects.select_for_update()
        .order_by("pk")
        .filter(pk__in=[source.pk, target.pk])
    )
    locked = {customer.pk: customer for customer in customers}
    if len(locked) != 2:
        raise ValidationError(gettext("Select two distinct existing customers."))
    source, target = locked[source.pk], locked[target.pk]
    if cutover is None:
        review = review_merge(source, target)
    else:
        related = cutover.review(source, target, apply=True)
        # Inventory proves termination, but only a signed snapshot can set
        # hosted_snapshot_at and acknowledge the new association.
        service = Service(
            customer=source,
            hosted_billing=cutover.billing,
            hosted_snapshot={"state": "terminated"},
        )
        review = MigrationReview([service], related)
    if bool(review) != confirmed:
        raise ValidationError(
            gettext(
                "Review the changes to account access on Hosted Weblate and confirm the migration."
            )
        )
    if not review:
        return {}
    marker = {"reason": "customer_merge", "services": review.related}
    for service in review.services:
        service.hosted_snapshot["historical_migration"] = marker
        service.save(update_fields=["hosted_snapshot"] if service.pk else None)
    grants = HostedBillingAdministrator.objects.filter(service__in=review.services)
    grants.delete()
    invitations = source.owner_invitations.select_for_update().filter(
        status=CustomerOwnerInvitation.Status.PENDING
    )
    revoked = [str(pk) for pk in invitations.values_list("pk", flat=True)]
    invitations.update(
        status=CustomerOwnerInvitation.Status.REVOKED,
        acted_at=timezone.now(),
        acted_by=user,
    )
    return {
        "historical_migration": marker,
        **(
            {"hosted_inventory_at": cutover.inventory["generated_at"]}
            if cutover
            else {}
        ),
        "hosted_billings": [service.hosted_billing for service in review.services],
        "excluded_owners": list(
            source.owners.exclude(pk__in=target.owners.all()).values_list(
                "pk", flat=True
            )
        ),
        "revoked_invitations": revoked,
    }
