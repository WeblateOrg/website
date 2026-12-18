# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("weblate_web", "0067_hosted_checkout_release"),
    ]

    operations = [
        migrations.AddField(
            model_name="hostedcheckoutrelease",
            name="outcome",
            field=models.CharField(
                db_default="released", default="released", editable=False, max_length=9
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedcheckoutrelease",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("outcome__in", ["released", "rejected", "activated", "published"])
                ),
                name="hosted_release_outcome",
            ),
        ),
    ]
