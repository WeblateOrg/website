# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("weblate_web", "0062_discoveryverification_next_attempt"),
    ]

    operations = [
        migrations.CreateModel(
            name="HostedEntitlementPublication",
            fields=[
                (
                    "billing",
                    models.PositiveIntegerField(primary_key=True, serialize=False),
                ),
                ("service_id", models.PositiveBigIntegerField(db_index=True)),
                ("desired", models.JSONField()),
                ("revision", models.PositiveBigIntegerField(default=1)),
                ("acknowledged_revision", models.PositiveBigIntegerField(null=True)),
                ("acknowledged_at", models.DateTimeField(null=True)),
                ("status", models.CharField(default="pending", max_length=32)),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("next_attempt", models.DateTimeField(db_index=True, null=True)),
                ("lease_until", models.DateTimeField(null=True)),
                ("diagnostic", models.CharField(blank=True, max_length=200)),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("revision__gt", 0)),
                        name="positive_hosted_revision",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="HostedPlanPeriod",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("until", models.DateTimeField()),
                (
                    "package",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="weblate_web.package",
                    ),
                ),
                (
                    "subscription",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        to="weblate_web.subscription",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("subscription", "until"), name="unique_hosted_period"
                    )
                ],
            },
        ),
    ]
