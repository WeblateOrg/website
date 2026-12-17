# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import django.db.models.deletion
import django.db.models.manager
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("weblate_web", "0064_hosted_subscription_start"),
    ]

    operations = [
        migrations.CreateModel(
            name="HostedReconstruction",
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
                ("evidence", models.JSONField()),
            ],
        ),
        migrations.AlterModelOptions(
            name="subscription",
            options={
                "base_manager_name": "objects",
                "verbose_name": "Customer’s subscription",
                "verbose_name_plural": "Customer’s subscriptions",
            },
        ),
        migrations.AlterModelManagers(
            name="subscription",
            managers=[
                ("operational", django.db.models.manager.Manager()),
                ("objects", django.db.models.manager.Manager()),
            ],
        ),
        migrations.AddField(
            model_name="subscription",
            name="reconstruction",
            field=models.ForeignKey(
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="weblate_web.hostedreconstruction",
            ),
        ),
    ]
