# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("weblate_web", "0063_hosted_entitlements"),
    ]

    operations = [
        migrations.AddField(
            model_name="subscription",
            name="hosted_starts_at",
            field=models.DateTimeField(editable=False, null=True),
        ),
    ]
