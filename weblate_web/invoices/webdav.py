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

from contextlib import contextmanager
from typing import TYPE_CHECKING
from urllib.parse import quote

import httpx2
from django.conf import settings

if TYPE_CHECKING:
    from collections.abc import Generator


class InvoiceArchiveError(Exception):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class InvoiceArchive:
    def __init__(self, client: httpx2.Client) -> None:
        self.client = client
        self.collections: set[str] = set()

    def upload(self, destination: str, content: bytes) -> None:
        year, month, filename = destination.split("/")
        for collection in (f"{year}/", f"{year}/{month}/"):
            if collection not in self.collections:
                # An existing resource also returns 405. PUT will fail if it
                # is not a collection.
                self._request("MKCOL", collection, (201, 405))
                self.collections.add(collection)

        content_type = (
            "application/pdf" if filename.endswith(".pdf") else "application/xml"
        )
        self._request(
            "PUT",
            f"{year}/{month}/{quote(filename, safe='')}",
            (200, 201, 204),
            content=content,
            content_type=content_type,
        )

    def _request(
        self,
        method: str,
        path: str,
        success: tuple[int, ...],
        *,
        content: bytes | None = None,
        content_type: str = "",
    ) -> None:
        try:
            response = self.client.request(
                method,
                path,
                content=content,
                headers={"Content-Type": content_type} if content_type else None,
            )
        except httpx2.RequestError as error:
            message = f"{method} failed for {path} ({type(error).__name__})"
            raise InvoiceArchiveError(message) from error
        if response.status_code not in success:
            message = f"{method} failed for {path} (HTTP {response.status_code})"
            raise InvoiceArchiveError(message, status_code=response.status_code)


@contextmanager
def open_invoice_archive() -> Generator[InvoiceArchive, None, None]:
    if not all(
        (
            settings.INVOICES_WEBDAV_URL,
            settings.INVOICES_WEBDAV_USERNAME,
            settings.INVOICES_WEBDAV_PASSWORD,
        )
    ):
        raise InvoiceArchiveError(
            "Invoice WebDAV URL and credentials must be configured"
        )
    try:
        url = httpx2.URL(settings.INVOICES_WEBDAV_URL)
    except (httpx2.InvalidURL, ValueError):
        raise InvoiceArchiveError("Invalid invoice WebDAV URL") from None
    if (
        url.scheme != "https"
        or not url.host
        or url.userinfo
        or url.query
        or url.fragment
    ):
        raise InvoiceArchiveError("Invoice WebDAV URL must be an HTTPS collection URL")

    with httpx2.Client(
        base_url=url,
        auth=(settings.INVOICES_WEBDAV_USERNAME, settings.INVOICES_WEBDAV_PASSWORD),
        timeout=httpx2.Timeout(30.0, connect=10.0),
        follow_redirects=False,
    ) as client:
        yield InvoiceArchive(client)
