#
# Copyright © Michal Čihař <michal@weblate.org>
#
# This file is part of Weblate <https://weblate.org/>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
from __future__ import annotations

import fcntl
from typing import TYPE_CHECKING

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from weblate_web.invoices.models import PendingInvoiceUpload
from weblate_web.invoices.webdav import (
    InvoiceArchiveError,
    open_invoice_archive,
)

if TYPE_CHECKING:
    from weblate_web.invoices.webdav import InvoiceArchive


class Command(BaseCommand):
    help = "uploads pending invoice files to the WebDAV archive"

    def handle(self, *args, verbosity: int = 1, **options) -> None:
        if not settings.INVOICES_WEBDAV_URL:
            return

        settings.INVOICES_PATH.mkdir(exist_ok=True)
        with (settings.INVOICES_PATH / ".webdav-upload.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return

            try:
                with open_invoice_archive() as archive:
                    self.upload_pending(archive, verbosity=verbosity)
            except InvoiceArchiveError as error:
                raise CommandError(str(error)) from None

    def upload_pending(self, archive: InvoiceArchive, *, verbosity: int) -> None:
        pending = PendingInvoiceUpload.objects.all()
        destinations = list(
            pending.order_by("destination").values_list("destination", flat=True)
        )
        uploaded = failed = 0
        for destination in destinations:
            upload = pending.filter(pk=destination).first()
            if upload is None:
                continue
            try:
                archive.upload(destination, bytes(upload.content))
            except InvoiceArchiveError as error:
                failed += 1
                self.stderr.write(f"{destination}: {error}")
                if error.status_code in {None, 401, 429, 503}:
                    break
            else:
                pending.filter(pk=destination, revision=upload.revision).delete()
                uploaded += 1

        if verbosity > 1 and (uploaded or failed):
            self.stdout.write(f"Uploaded {uploaded} invoice file(s).")
        if failed:
            raise CommandError(f"Failed to upload {failed} invoice file(s).")
