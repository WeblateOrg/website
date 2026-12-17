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

"""Accessibility checks for public pages."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from playwright.sync_api import expect

from weblate_web.models import Image, Post
from weblate_web.tests_e2e.accessibility import assert_accessibility

if TYPE_CHECKING:
    from playwright.sync_api import Page

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("e2e_setup"),
    pytest.mark.accessibility,
]


@pytest.mark.parametrize(
    "path", ["", "features/", "hosting/", "support/", "donate/", "about/"]
)
def test_public_page(page: Page, live_server, path: str) -> None:
    contributor = {
        "author": {
            "login": "example",
            "html_url": "https://github.com/example",
            "avatar_url": "/static/people/nijel.png?avatar=1",
        }
    }
    with patch(
        "weblate_web.context_processors.get_contributors", return_value=[contributor]
    ):
        response = page.goto(f"{live_server.url}/en/{path}")
    assert response and response.ok
    if path == "about/":
        expect(page.locator(".supporters-avatar")).to_have_attribute("alt", "example")
    if path == "features/":
        expect(page.locator(".format-intro a")).to_have_css(
            "text-decoration-line", "underline"
        )
    assert_accessibility(page, path or "home")
    if not path:
        plan = page.locator(".pricing-tabs button").nth(1)
        plan.press("Enter")
        expect(plan).to_have_attribute("aria-pressed", "true")
        expect(page.locator(".box-tabs .tab-content.current")).to_have_attribute(
            "id", plan.get_attribute("data-tab")
        )
    if path == "hosting/":
        yearly = page.locator('[data-tab="yearly"]')
        yearly.press("Space")
        expect(yearly).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#yearly")).to_be_visible()
        assert_accessibility(page, "Yearly pricing")


def test_blog(page: Page, live_server, authenticated_user) -> None:
    post = Post.objects.create(
        timestamp=datetime(2025, 1, 1, tzinfo=UTC),
        title="Example article",
        slug="example",
        topic="release",
        body="Article content",
        author=authenticated_user,
        image=Image.objects.create(name="Cover", image="images/example.png"),
    )
    page.route(
        "**/images/example.png",
        lambda route: route.fulfill(path="weblate_web/static/people/nijel.png"),
    )
    for path in ("news/", "news/archive/", f"news/archive/{post.slug}/"):
        response = page.goto(f"{live_server.url}/en/{path}")
        assert response and response.ok
        cover = page.locator(".article .img a").first
        expect(cover).to_have_accessible_name(post.title)
        expect(cover).to_have_attribute("lang", "en")
        expect(cover).to_have_attribute("dir", "ltr")
        assert_accessibility(page, path)


def test_mobile_menu(page: Page, live_server) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{live_server.url}/ar/")
    toggle = page.locator(".menu-show")
    toggle.press("Enter")
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(page.locator(".mobile-menu")).to_be_in_viewport()
    page.keyboard.press("Tab")
    expect(page.locator(".mobile-menu a").first).to_be_focused()
    assert_accessibility(page, "Mobile menu")
    languages = page.locator(".mobile-menu .open-langs")
    expect(languages).to_have_css("text-align", "start")
    languages.press("Space")
    expect(page.locator(".mobile-menu .langs-list")).to_be_in_viewport()
    assert_accessibility(page, "Mobile languages")
    page.keyboard.press("Escape")
    expect(languages).to_be_focused()
    expect(languages).to_have_attribute("aria-expanded", "false")
    page.keyboard.press("Escape")
    expect(toggle).to_be_focused()
    expect(toggle).to_have_attribute("aria-expanded", "false")
