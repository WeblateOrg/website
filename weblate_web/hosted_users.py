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

import re
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.utils import timezone

from weblate_web.models import ExternalSyncState, HostedIdentity

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

PROFILE_FIELDS = {"username", "email", "last_name"}
ACTIVE_FIELDS = ("is_active", "active")
USERNAME_ALLOWED_RE = re.compile(r"[^\w.@+-]+")
PRELOAD_CHUNK_SIZE = 1000
USERNAME_INTEGRITY_MARKERS = (
    "username",
    "auth_user.username",
    "user_username",
)
CREATE_USER_RETRIES = 5
# Preserve the lock namespace used by existing account synchronization workers.
EMAIL_ALLOCATION_LOCK_KEY = "saml-email-allocation"


def get_default_hosted_provider() -> str:
    return settings.HOSTED_IDENTITY_PROVIDER


def normalize_external_id(external_id: object) -> str:
    if external_id is None:
        return ""
    return str(external_id).strip()


def get_username_max_length() -> int:
    max_length = User._meta.get_field("username").max_length  # pylint: disable=protected-access
    return int(max_length or 150)


def iter_chunks(
    values: Iterable[Any], chunk_size: int = PRELOAD_CHUNK_SIZE
) -> Iterator[list[Any]]:
    chunk = []
    for value in values:
        chunk.append(value)
        if len(chunk) == chunk_size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def normalize_username(username: object) -> str:
    result = USERNAME_ALLOWED_RE.sub("-", str(username).strip())
    result = result or "hosted-user"
    return result[: get_username_max_length()]


def parse_active(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() not in {"0", "false", "no", "off"}
    return bool(value)


def extract_profile(payload: dict[str, Any]) -> dict[str, Any]:
    profile: dict[str, Any] = {}
    for container in ("profile", "create", "changes"):
        values = payload.get(container, {})
        if isinstance(values, dict):
            profile.update(values)
    for field in PROFILE_FIELDS | set(ACTIVE_FIELDS):
        if field in payload:
            profile[field] = payload[field]
    return profile


class HostedSyncContext:
    """Batch lookup cache for hosted user synchronization."""

    def __init__(self) -> None:
        self.identities: dict[tuple[str, str], HostedIdentity] = {}
        self.username_owner: dict[str, int] = {}
        self.email_owners: dict[str, set[int]] = defaultdict(set)

    @classmethod
    def preload(cls, payloads: Iterable[object]) -> HostedSyncContext:
        context = cls()
        providers_external_ids: dict[str, set[str]] = defaultdict(set)

        for payload in payloads:
            if not isinstance(payload, dict):
                continue
            provider = payload.get("provider", get_default_hosted_provider())
            provider = str(provider)
            if external_id := normalize_external_id(payload.get("external_id")):
                providers_external_ids[provider].add(external_id)

        context.preload_username_owners()
        context.preload_identities(providers_external_ids)
        return context

    def preload_username_owners(self) -> None:
        for user_id, username, email in User.objects.values_list(
            "id", "username", "email"
        ).iterator():
            self.username_owner[username.casefold()] = user_id
            if email:
                self.email_owners[email.casefold()].add(user_id)

    def preload_identities(self, providers_external_ids: dict[str, set[str]]) -> None:
        for provider, external_ids in providers_external_ids.items():
            for chunk in iter_chunks(external_ids):
                for identity in (
                    HostedIdentity.objects.select_related("user")
                    .filter(provider=provider, external_id__in=chunk)
                    .iterator()
                ):
                    self.add_identity(identity)

    def add_identity(self, identity: HostedIdentity) -> None:
        self.identities[identity.provider, identity.external_id] = identity

    def get_identity(self, provider: str, external_id: str) -> HostedIdentity | None:
        return self.identities.get((provider, external_id))

    def username_exists(self, username: str, user: User | None = None) -> bool:
        user_id = self.username_owner.get(username.casefold())
        return user_id is not None and (user is None or user_id != user.pk)

    def set_username_owner(self, user: User, old_username: str | None = None) -> None:
        if old_username:
            old_key = old_username.casefold()
            if self.username_owner.get(old_key) == user.pk:
                del self.username_owner[old_key]
        self.username_owner[user.username.casefold()] = user.pk

    def email_exists(self, email: str, user: User | None = None) -> bool:
        owners = self.email_owners.get(email.casefold(), set())
        return any(user is None or owner != user.pk for owner in owners)

    def set_email_owner(self, user: User, old_email: str | None = None) -> None:
        if old_email:
            owners = self.email_owners.get(old_email.casefold(), set())
            owners.discard(user.pk)
        if user.email:
            self.email_owners[user.email.casefold()].add(user.pk)


def username_exists(
    username: str, user: User | None = None, context: HostedSyncContext | None = None
) -> bool:
    if context is not None:
        return context.username_exists(username, user)
    users = User.objects.filter(username__iexact=username)
    if user is not None and user.pk:
        users = users.exclude(pk=user.pk)
    return users.exists()


def validate_email_available(
    email: object,
    user: User | None = None,
    context: HostedSyncContext | None = None,
) -> str:
    normalized = str(email or "").strip()
    if not normalized:
        return ""
    users = User.objects.filter(email__iexact=normalized)
    if user is not None and user.pk:
        users = users.exclude(pk=user.pk)
    exists = users.exists()
    if context is not None:
        exists = exists or context.email_exists(normalized, user)
    if exists:
        raise ValueError("E-mail address is already used by another local user.")
    return normalized


def make_unique_username(
    username: str,
    user: User | None = None,
    context: HostedSyncContext | None = None,
    excluded_usernames: set[str] | None = None,
) -> str:
    username = normalize_username(username)
    if username.casefold() not in (excluded_usernames or set()) and not username_exists(
        username, user, context
    ):
        return username
    max_length = get_username_max_length()
    counter = 1
    while True:
        suffix = f"-{counter}"
        candidate = f"{username[: max_length - len(suffix)]}{suffix}"
        if candidate.casefold() not in (
            excluded_usernames or set()
        ) and not username_exists(candidate, user, context):
            return candidate
        counter += 1


def is_username_integrity_error(error: IntegrityError) -> bool:
    message = " ".join(str(arg) for arg in error.args).lower()
    return any(marker in message for marker in USERNAME_INTEGRITY_MARKERS)


def apply_profile(
    user: User,
    profile: dict[str, Any],
    *,
    cycle_unusable_password: bool = False,
    context: HostedSyncContext | None = None,
) -> None:
    changed_fields: set[str] = set()
    old_username = user.username
    old_email = user.email
    for field in PROFILE_FIELDS:
        if field not in profile:
            continue
        value = profile[field]
        if field == "username":
            if value is None:
                continue
            value = make_unique_username(str(value), user, context)
        elif field == "email":
            value = str(value or "").strip()
            if value.casefold() != user.email.strip().casefold():
                value = validate_email_available(value, user, context)
        elif value is None:
            value = ""
        if getattr(user, field) != value:
            setattr(user, field, value)
            changed_fields.add(field)
    for field in ACTIVE_FIELDS:
        if field in profile:
            is_active = parse_active(profile[field])
            if user.is_active != is_active:
                user.is_active = is_active
                changed_fields.add("is_active")
            break
    if cycle_unusable_password and not user.has_usable_password():
        user.set_unusable_password()
        changed_fields.add("password")
    if changed_fields:
        user.save(update_fields=sorted(changed_fields))
        if context is not None and "username" in changed_fields:
            context.set_username_owner(user, old_username=old_username)
        if context is not None and "email" in changed_fields:
            context.set_email_owner(user, old_email=old_email)


def create_user(
    profile: dict[str, Any], external_id: str, context: HostedSyncContext | None = None
) -> User:
    username = profile.get("username") or f"hosted-{external_id}"
    base_username = str(username)
    excluded_usernames: set[str] = set()
    for _attempt in range(CREATE_USER_RETRIES):
        user = User(
            username=make_unique_username(
                base_username, context=context, excluded_usernames=excluded_usernames
            ),
            email=validate_email_available(profile.get("email"), context=context),
            last_name=profile.get("last_name") or "",
        )
        for field in ACTIVE_FIELDS:
            if field in profile:
                user.is_active = parse_active(profile[field])
                break
        user.set_unusable_password()
        try:
            with transaction.atomic():
                user.save()
        except IntegrityError as error:
            if not is_username_integrity_error(error):
                raise
            excluded_usernames.add(user.username.casefold())
            if context is not None:
                context.username_owner[user.username.casefold()] = -1
            continue
        if context is not None:
            context.set_username_owner(user)
            context.set_email_owner(user)
        return user

    msg = f"Could not allocate a unique username for hosted user {external_id}"
    raise IntegrityError(msg)


@transaction.atomic
def sync_hosted_identity(  # ruff:ignore[too-many-parameters]
    *,
    provider: str,
    external_id: str,
    profile: dict[str, Any],
    raw_attrs: dict[str, Any] | None = None,
    create_unknown_user: bool = True,
    cycle_unusable_password: bool = False,
    context: HostedSyncContext | None = None,
    defer_pending_owners: bool = False,
) -> tuple[User | None, bool]:
    external_id = normalize_external_id(external_id)
    if not external_id:
        return None, False

    if "email" in profile:
        ExternalSyncState.objects.select_for_update().get_or_create(
            key=EMAIL_ALLOCATION_LOCK_KEY
        )

    if context is None:
        identity = (
            HostedIdentity.objects.select_related("user")
            .filter(provider=provider, external_id=external_id)
            .first()
        )
    else:
        identity = context.get_identity(provider, external_id)
    created_user = False
    created_unlinked_user: User | None = None
    identity_created = False

    if identity:
        user = identity.user
    else:
        if create_unknown_user:
            user = create_user(profile, external_id, context)
            created_user = True
            created_unlinked_user = user
        else:
            return None, False
        now = timezone.now()
        defaults: dict[str, Any] = {"user": user, "last_seen": now}
        if raw_attrs is not None:
            defaults["raw_attrs"] = raw_attrs
        identity, identity_created = HostedIdentity.objects.get_or_create(
            provider=provider,
            external_id=external_id,
            defaults=defaults,
        )
        if not identity_created:
            if (
                created_unlinked_user is not None
                and created_unlinked_user.pk != identity.user_id
            ):
                created_unlinked_user.delete()
            user = identity.user
            created_user = False
        elif context is not None:
            context.add_identity(identity)

    if not created_user:
        apply_profile(
            user,
            profile,
            cycle_unusable_password=cycle_unusable_password,
            context=context,
        )
    if not identity_created:
        identity.last_seen = timezone.now()
        if raw_attrs is not None:
            identity.raw_attrs = raw_attrs
        identity.save(update_fields=("last_seen", "raw_attrs"))
    if (
        not defer_pending_owners
        and provider == get_default_hosted_provider()
        and user.is_active
    ):
        from weblate_web.hosted_services import apply_pending_hosted_owners  # ruff: ignore[import-outside-top-level]

        transaction.on_commit(lambda: apply_pending_hosted_owners({external_id}))
    return user, created_user


def sync_hosted_payload(
    payload: dict[str, Any],
    context: HostedSyncContext | None = None,
    *,
    defer_pending_owners: bool = False,
) -> tuple[User | None, bool]:
    external_id = payload.get("external_id")
    if external_id is None:
        return None, False
    return sync_hosted_identity(
        provider=str(payload.get("provider", get_default_hosted_provider())),
        external_id=normalize_external_id(external_id),
        profile=extract_profile(payload),
        raw_attrs=payload,
        cycle_unusable_password=bool(payload.get("changes")),
        context=context,
        defer_pending_owners=defer_pending_owners,
    )
