# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import django.db.models.deletion
from django.db import migrations, models
from django.utils import timezone


def recover(apps, schema_editor):
    alias = schema_editor.connection.alias
    attempts = apps.get_model("weblate_web", "HostedRenewalAttempt").objects.using(
        alias
    )
    events = apps.get_model("weblate_web", "HostedRenewalEvent").objects.using(alias)
    authorities = apps.get_model(
        "weblate_web", "HostedRecurringAuthority"
    ).objects.using(alias)
    now = timezone.now()
    # Existing rejections have no trustworthy rejection time. Wait a full day.
    attempts.filter(payment__state=3, withdrawn=False).update(rejected_at=now)
    for event in (
        events.filter(evidence__kind="hosted_inactive", delivered=None)
        .select_related("authority")
        .iterator()
    ):
        deadline = event.authority.disable_at
        if deadline and event.key == f"hosted_inactive:{deadline.isoformat()}":
            authorities.filter(pk=event.authority_id).update(disable_at=None)
        else:
            events.filter(pk=event.pk).update(superseded=now)


class Migration(migrations.Migration):
    dependencies = [
        ("weblate_web", "0069_hosted_recurring"),
    ]

    operations = [
        migrations.AddField(
            model_name="hostedrenewalevent",
            name="customer_sent",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="hostedrenewalattempt",
            name="rejected_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="hostedrenewalevent",
            name="failures",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="hostedrenewalevent",
            name="last_error",
            field=models.CharField(blank=True, max_length=180),
        ),
        migrations.AddField(
            model_name="hostedrenewalevent",
            name="retry_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="hostedrenewalevent",
            name="superseded",
            field=models.DateTimeField(null=True),
        ),
        migrations.CreateModel(
            name="HostedConsentRevocation",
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
                ("generation", models.PositiveIntegerField()),
                ("payment_id", models.UUIDField()),
                ("actor_id", models.PositiveBigIntegerField()),
                ("created", models.DateTimeField(auto_now_add=True)),
                (
                    "activation",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="weblate_web.hostedcheckoutactivation",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("activation", "generation"),
                        name="hosted_consent_revocation",
                    )
                ],
            },
        ),
        migrations.RunPython(recover, migrations.RunPython.noop),
    ]
