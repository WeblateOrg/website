# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("weblate_web", "0065_hosted_reconstruction"),
    ]

    operations = [
        migrations.CreateModel(
            name="HostedCheckoutActivation",
            fields=[
                (
                    "service",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        primary_key=True,
                        serialize=False,
                        to="weblate_web.service",
                    ),
                ),
                ("billing", models.PositiveIntegerField(unique=True)),
                ("customer_id", models.PositiveBigIntegerField()),
                ("workspace_id", models.UUIDField()),
                ("activated_at", models.DateTimeField(auto_now_add=True)),
                ("reason", models.TextField()),
                ("evidence", models.JSONField()),
            ],
        ),
    ]
