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

"""Accessibility assertions for rendered website pages."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from playwright.sync_api import Page

AXE = Path(__file__).resolve().parents[2] / "node_modules/axe-core/axe.min.js"


def assert_accessibility(page: Page, state: str) -> None:
    """Check WCAG 2.2 A and AA and the site's landmark requirements."""
    page.evaluate("document.fonts.ready")
    # Floated sections used to collapse the body and silently skip contrast checks.
    assert page.evaluate("document.body.offsetHeight > 0"), f"{state}: empty layout"
    if not page.evaluate("!!window.axe"):
        if not AXE.is_file():
            raise AssertionError("Install axe-core with npm ci --ignore-scripts")
        page.evaluate(AXE.read_text(encoding="utf-8"))
    result = page.evaluate("""
        async () => {
            const tags = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"];
            const rules = axe.getRules(tags).map(rule => rule.ruleId);
            rules.push("region", "landmark-one-main", "landmark-no-duplicate-main");
            const {violations, incomplete} = await axe.run(document, {
                runOnly: {type: "rule", values: rules},
                resultTypes: ["violations"],
            });
            return {violations, review: incomplete.map(rule => rule.id)};
        }
    """)
    if result["review"]:
        logging.getLogger(__name__).info(
            "%s: axe checks requiring manual review: %s", state, result["review"]
        )
    failures = [
        f"{rule['id']} at {node['target']}: {node['html']}\n"
        f"{node['failureSummary']}\n{rule['helpUrl']}"
        for rule in result["violations"]
        for node in rule["nodes"]
    ]
    assert not failures, f"{state}:\n" + "\n".join(failures)
