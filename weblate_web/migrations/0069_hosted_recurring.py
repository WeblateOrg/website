# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("payments", "0014_customer_invoice_email_format"),
        ("weblate_web", "0068_hosted_release_outcome"),
    ]

    operations = [
        migrations.CreateModel(
            name="HostedRecurringAuthority",
            fields=[
                (
                    "activation",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        primary_key=True,
                        serialize=False,
                        to="weblate_web.hostedcheckoutactivation",
                    ),
                ),
                ("generation", models.PositiveIntegerField(default=1)),
                ("disable_at", models.DateTimeField(null=True)),
                ("created", models.DateTimeField(auto_now_add=True)),
                ("reason", models.TextField()),
                ("evidence", models.JSONField()),
                (
                    "source",
                    models.OneToOneField(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="payments.payment",
                    ),
                ),
                (
                    "subscription",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="hosted_renewal",
                        to="weblate_web.subscription",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="HostedRenewalAttempt",
            fields=[
                (
                    "payment",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        primary_key=True,
                        serialize=False,
                        to="payments.payment",
                    ),
                ),
                ("generation", models.PositiveIntegerField()),
                ("boundary", models.DateTimeField()),
                ("number", models.PositiveIntegerField()),
                ("submitted", models.DateTimeField(null=True)),
                ("withdrawn", models.BooleanField(default=False)),
                (
                    "authority",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="weblate_web.hostedrecurringauthority",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("authority", "generation", "boundary", "number"),
                        name="hosted_renewal_attempt",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="HostedRenewalEvent",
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
                ("key", models.CharField(max_length=180)),
                ("created", models.DateTimeField(auto_now_add=True)),
                ("evidence", models.JSONField(default=dict)),
                ("delivered", models.DateTimeField(null=True)),
                (
                    "authority",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="weblate_web.hostedrecurringauthority",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("authority", "key"), name="hosted_renewal_event"
                    )
                ],
            },
        ),
    ]
