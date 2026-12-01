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

from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy, gettext_noop

from weblate_web.utils import FOSDEM_ORIGIN, FOST_ORIGIN

if TYPE_CHECKING:
    from django.utils.functional import Promise


@dataclass(frozen=True)
class ConferenceDonation:
    slug: str
    origin: str
    country: str
    description: str
    confirmation: Promise
    stand_prompt: Promise
    thank_you: str
    first_day: date
    last_day: date
    timezone_name: str
    offers: tuple[tuple[int, Promise], ...]
    return_view: str | None = None

    @property
    def url_name(self) -> str:
        return f"{self.slug}-donate"

    @property
    def checkout_path(self) -> str:
        return f"donate/events/{self.slug}/"

    @property
    def default_amount(self) -> int:
        return self.offers[0][0]

    @property
    def title(self) -> str:
        return gettext(self.description)

    def is_active(self) -> bool:
        today = timezone.localdate(timezone=ZoneInfo(self.timezone_name))
        return self.first_day <= today <= self.last_day


TSHIRT_OFFER = gettext_lazy("Donate to get a t-shirt")
CONFERENCE_DONATIONS = (
    ConferenceDonation(
        slug="fosdem",
        origin=FOSDEM_ORIGIN,
        country="BE",
        description=gettext_noop("FOSDEM donation"),
        confirmation=gettext_lazy("Confirm your FOSDEM donation"),
        stand_prompt=gettext_lazy(
            "Want to get a t-shirt or hoodie at our FOSDEM stand?"
        ),
        thank_you=gettext_noop("Thank you for your donation and enjoy FOSDEM."),
        first_day=date(2027, 1, 28),
        last_day=date(2027, 2, 1),
        timezone_name="Europe/Brussels",
        offers=((30, TSHIRT_OFFER), (50, gettext_lazy("Donate to get a hoodie"))),
    ),
    ConferenceDonation(
        slug="fost",
        origin=FOST_ORIGIN,
        country="FR",
        description=gettext_noop("FOST donation"),
        confirmation=gettext_lazy("Confirm your FOST donation"),
        stand_prompt=gettext_lazy("Want to get a t-shirt at our FOST stand?"),
        thank_you=gettext_noop("Thank you for your donation and enjoy FOST."),
        first_day=date(2026, 12, 1),
        last_day=date(2026, 12, 3),
        timezone_name="Europe/Paris",
        offers=((33, TSHIRT_OFFER),),
        return_view="donate",
    ),
)
CONFERENCE_DONATIONS_BY_ORIGIN = {
    conference.origin: conference for conference in CONFERENCE_DONATIONS
}
