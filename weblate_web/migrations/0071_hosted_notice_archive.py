# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import django.db.models.deletion
from django.db import migrations, models
from django.utils import timezone


def retire_legacy_warnings(apps, schema_editor):
    events = apps.get_model("weblate_web", "HostedRenewalEvent").objects.using(
        schema_editor.connection.alias
    )
    # Legacy warnings used their scheduled deadline as the deduplication key.
    warnings = events.filter(
        evidence__kind="hosted_inactive",
        delivered__isnull=False,
        superseded=None,
        customer_sent=None,
    ).select_related("authority")
    now = timezone.now()
    for event in warnings.iterator():
        deadline = event.authority.disable_at
        if not deadline or event.key != f"hosted_inactive:{deadline.isoformat()}":
            events.filter(pk=event.pk).update(superseded=now)


class Migration(migrations.Migration):
    dependencies = [
        ("CRM", "0004_alter_interaction_origin"),
        ("payments", "0014_customer_invoice_email_format"),
        ("weblate_web", "0070_hosted_renewal_recovery"),
    ]

    operations = [
        migrations.CreateModel(
            name="HostedNoticeArchive",
            fields=[
                (
                    "event",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        primary_key=True,
                        serialize=False,
                        to="weblate_web.hostedrenewalevent",
                    ),
                ),
                ("content", models.TextField()),
                ("details", models.JSONField()),
                ("message", models.BinaryField()),
                ("completed", models.DateTimeField(null=True)),
                ("failures", models.PositiveIntegerField(default=0)),
                ("retry_at", models.DateTimeField(null=True)),
                ("last_error", models.CharField(blank=True, max_length=180)),
            ],
        ),
        migrations.AddIndex(
            model_name="hostedrenewalevent",
            index=models.Index(
                fields=["delivered", "superseded", "retry_at"], name="hosted_notice_due"
            ),
        ),
        migrations.AddField(
            model_name="hostednoticearchive",
            name="customer",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="payments.customer"
            ),
        ),
        migrations.AddField(
            model_name="hostednoticearchive",
            name="interaction",
            field=models.OneToOneField(
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                to="CRM.interaction",
            ),
        ),
        migrations.AddIndex(
            model_name="hostednoticearchive",
            index=models.Index(
                fields=["completed", "retry_at"], name="hosted_archive_due"
            ),
        ),
        migrations.RunPython(retire_legacy_warnings, migrations.RunPython.noop),
    ]
