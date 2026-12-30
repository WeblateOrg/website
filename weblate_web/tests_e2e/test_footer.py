#
# Copyright (C) Weblate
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

"""End-to-end tests for footer navigation layout."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from playwright.sync_api import Page

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("e2e_setup"),
]


@pytest.mark.parametrize("locale", ["en", "ar"])
@pytest.mark.parametrize("width", [390, 700])
def test_mobile_footer_navigation_is_centered(
    page: Page, live_server, locale: str, width: int
) -> None:
    page.set_viewport_size({"width": width, "height": 900})
    response = page.goto(f"{live_server.url}/{locale}/")
    assert response is not None and response.ok
    page.evaluate("document.fonts.ready")

    layout = page.locator("footer .main-menu").evaluate(
        """nav => {
            const row = nav.closest('.row').getBoundingClientRect();
            const navBox = nav.getBoundingClientRect();
            const links = Array.from(nav.querySelectorAll('a')).filter(
                anchor => anchor.getClientRects().length > 0
            ).map(anchor => {
                const range = document.createRange();
                range.selectNodeContents(anchor);
                const box = range.getBoundingClientRect();
                return {text: anchor.textContent.trim(), center: box.x + box.width / 2};
            });
            return {
                rowCenter: row.x + row.width / 2,
                navCenter: navBox.x + navBox.width / 2,
                links,
            };
        }"""
    )

    assert layout["links"]
    assert layout["navCenter"] == pytest.approx(layout["rowCenter"], abs=1)
    for link in layout["links"]:
        assert link["center"] == pytest.approx(layout["rowCenter"], abs=1), link["text"]
