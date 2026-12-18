# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("weblate_web", "0066_hosted_checkout_activation"),
    ]

    operations = [
        migrations.CreateModel(
            name="HostedCheckoutRelease",
            fields=[
                ("release_id", models.UUIDField(primary_key=True, serialize=False)),
                ("billing", models.PositiveIntegerField()),
                ("customer_id", models.PositiveBigIntegerField()),
                ("workspace_id", models.UUIDField()),
                ("reserved_at", models.DateTimeField()),
                ("snapshot_at", models.DateTimeField()),
                ("fingerprint", models.CharField(max_length=64)),
                ("created", models.DateTimeField(auto_now_add=True)),
                ("updated", models.DateTimeField(auto_now=True)),
                (
                    "service",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="weblate_web.service",
                    ),
                ),
            ],
        ),
    ]
