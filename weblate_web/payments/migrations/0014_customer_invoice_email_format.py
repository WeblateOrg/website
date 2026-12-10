# Copyright © Michal Čihař <michal@weblate.org>
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("payments", "0013_revoke_legacy_owner_invitations"),
    ]

    operations = [
        migrations.AddField(
            model_name="customer",
            name="invoice_email_format",
            field=models.CharField(
                choices=[
                    ("both", "PDF + XML"),
                    ("pdf", "PDF only"),
                    ("xml", "XML only"),
                ],
                db_default="both",
                default="both",
                help_text=(
                    "Choose the invoice files included in billing emails. With XML only, "
                    "download payment receipts from your account."
                ),
                max_length=4,
                verbose_name="Invoice email format",
            ),
        ),
    ]
