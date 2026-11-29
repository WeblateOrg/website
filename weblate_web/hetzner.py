from __future__ import annotations

import secrets
import stat
import string
import time
from contextlib import contextmanager, suppress
from itertools import chain
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict, cast
from uuid import uuid4

import requests
import sentry_sdk
from django.conf import settings
from paramiko.client import SSHClient
from paramiko.message import Message
from paramiko.sftp import CMD_EXTENDED, CMD_INIT, CMD_VERSION, SFTPError
from paramiko.sftp_client import SFTPClient

if TYPE_CHECKING:
    from collections.abc import Generator

    from paramiko.sftp_attr import SFTPAttributes

    from .models import Report, Service

STORAGE_BOX_API = "https://api.hetzner.com/v1/storage_boxes/{}"


class ErrorDict(TypedDict):
    code: str
    message: str


class ResourceDict(TypedDict):
    id: int
    type: str


class ActionDict(TypedDict):
    id: int
    command: str
    status: Literal["running", "success", "error"]
    started: str
    finished: str | None
    progress: int
    resources: list[ResourceDict]
    error: ErrorDict | None


class AccessSettingsDict(TypedDict):
    samba_enabled: bool
    ssh_enabled: bool
    webdav_enabled: bool
    readonly: bool
    reachable_externally: bool


class SubaccountInfoDict(TypedDict):
    home_directory: str
    labels: dict[str, str]
    description: str
    access_settings: AccessSettingsDict
    password: NotRequired[str]


class SubaccountDict(SubaccountInfoDict):
    id: int
    username: str
    server: str
    created: str
    storage_box: int


class StorageSFTPClient(SFTPClient):
    extensions: dict[bytes, bytes]

    def _send_version(self) -> int:
        # Paramiko discards the advertised extensions during negotiation.
        request = Message()
        request.add_int(3)
        self._send_packet(CMD_INIT, request)  # type: ignore[attr-defined]
        packet_type, payload = self._read_packet()  # type: ignore[attr-defined]
        if packet_type != CMD_VERSION or len(payload) < 4:
            raise SFTPError("Incompatible SFTP protocol")
        response = Message(payload)
        version = response.get_int()
        self.extensions = {}
        while response.get_remainder():
            name = response.get_string()
            self.extensions[name] = response.get_string()
        return version

    def hardlink(self, source: str, destination: str) -> None:
        self._request(  # type: ignore[attr-defined]
            CMD_EXTENDED, "hardlink@openssh.com", source, destination
        )


@contextmanager
def _storage_ssh_client() -> Generator[SSHClient]:
    with SSHClient() as client:
        client.load_system_host_keys()
        client.connect(
            hostname=settings.STORAGE_SSH_HOSTNAME,
            port=settings.STORAGE_SSH_PORT,
            username=settings.STORAGE_SSH_USER,
        )
        yield client


@contextmanager
def sftp_client() -> Generator[SFTPClient]:
    with _storage_ssh_client() as client, client.open_sftp() as ftp:
        yield ftp


@contextmanager
def readme_sftp_client() -> Generator[StorageSFTPClient]:
    with _storage_ssh_client() as client:
        transport = client.get_transport()
        if (
            transport is None
            or (ftp := StorageSFTPClient.from_transport(transport)) is None
        ):
            raise OSError("Could not open the Storage Box SFTP channel")
        with ftp:
            yield ftp


def _is_storage_directory_name(name: str) -> bool:
    return (
        bool(name) and name not in {".", ".."} and "/" not in name and "\0" not in name
    )


def check_readme_staging(ftp: StorageSFTPClient, staging: str) -> None:
    if not _is_storage_directory_name(staging):
        raise ValueError(
            "README staging must be a directory directly under the SFTP root"
        )
    for extension in (b"hardlink@openssh.com", b"posix-rename@openssh.com"):
        if ftp.extensions.get(extension) != b"1":
            raise ValueError(f"Storage Box does not advertise {extension.decode()}")
    mode = ftp.lstat(staging).st_mode or 0
    if not stat.S_ISDIR(mode) or stat.S_IMODE(mode) != 0o700:
        raise ValueError("README staging must be a private directory with mode 0700")


@contextmanager
def _staged_readme_entry(ftp: SFTPClient, filename: str) -> Generator[None]:
    try:
        yield
    finally:
        with suppress(FileNotFoundError):
            ftp.remove(filename)


def _readme_matches(
    ftp: StorageSFTPClient, filename: str, staging: str, readme: bytes
) -> bool:
    try:
        mode = ftp.lstat(filename).st_mode or 0
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(mode):
        return False
    if not stat.S_ISREG(mode):
        raise ValueError("README entry is neither a regular file nor a symlink")

    snapshot = f"{staging}/{uuid4()}"
    try:
        ftp.hardlink(filename, snapshot)
    except FileNotFoundError:
        return False
    with _staged_readme_entry(ftp, snapshot):
        # Check the pinned entry because the source can change before linking.
        entry = ftp.lstat(snapshot)
        if stat.S_ISLNK(entry.st_mode or 0):
            return False
        if not stat.S_ISREG(entry.st_mode or 0):
            raise ValueError("Staged README entry is not a regular file")
        if entry.st_size is None:
            raise ValueError("The staged README size is unavailable")
        if entry.st_size != len(readme):
            return False
        with ftp.open(snapshot, "rb") as handle:
            return handle.read(len(readme) + 1) == readme


def refresh_backup_readme(
    ftp: StorageSFTPClient, dirname: str, staging: str, readme: bytes
) -> bool:
    if dirname == staging or not _is_storage_directory_name(dirname):
        raise ValueError("Invalid backup directory for README refresh")
    if not stat.S_ISDIR(ftp.lstat(dirname).st_mode or 0):
        raise ValueError("Backup directory is not a directory")
    filename = f"{dirname}/README.txt"
    if _readme_matches(ftp, filename, staging, readme):
        return False
    replacement = f"{staging}/{uuid4()}"
    handle = ftp.open(replacement, "wbx")
    with _staged_readme_entry(ftp, replacement):
        with handle:
            handle.write(readme)
            handle.chmod(0o644)
        ftp.posix_rename(replacement, filename)
    return True


def get_directory_summary(
    ftp: SFTPClient, dirname: str, dirstat: SFTPAttributes | None = None
) -> tuple[int, int]:
    if dirstat is None:
        dirstat = ftp.stat(dirname)
    size = 0
    mtime = dirstat.st_mtime or 0
    for attr in ftp.listdir_attr(dirname):
        if attr.st_mode is None or attr.st_size is None or attr.st_mtime is None:
            raise ValueError(f"Incomplete attributes {attr}")
        if stat.S_ISDIR(attr.st_mode):
            ftp.chdir(dirname)
            dir_size, dir_mtime = get_directory_summary(
                ftp, attr.filename, dirstat=attr
            )
            ftp.chdir("..")
            size += dir_size
            mtime = max(mtime, dir_mtime)
        else:
            size += attr.st_size
            mtime = max(mtime, attr.st_mtime)
    return size, mtime


def remove_directory(ftp: SFTPClient, dirname: str) -> None:
    """Recursively remove sftp directory."""
    for attr in ftp.listdir_attr(dirname):
        if attr.st_mode is None or attr.st_size is None or attr.st_mtime is None:
            raise ValueError(f"Incomplete attributes {attr}")
        name = f"{dirname}/{attr.filename}"
        if stat.S_ISDIR(attr.st_mode):
            remove_directory(ftp, name)
        else:
            ftp.remove(name)
    ftp.rmdir(dirname)


def get_service_backup_readme(service: Service) -> str:
    site = " ".join(service.site_domain.splitlines())
    customer = " ".join(service.customer.name.splitlines())
    return f"""Weblate Cloud Backup
====================

Service: {service.pk}
Site: {site}
Customer: {customer}
"""


def create_storage_folder(dirname: str, service: Service, last_report: Report) -> None:
    # Create folder and SSH key
    with sftp_client() as ftp:
        ftp.mkdir(dirname)
        ftp.chdir(dirname)
        with ftp.open("README.txt", "w") as handle:
            handle.write(get_service_backup_readme(service))

        ftp.mkdir(".ssh")
        ftp.chdir(".ssh")
        with ftp.open("authorized_keys", "w") as handle:
            handle.write(last_report.ssh_key)


def generate_subaccount_data(
    dirname: str, service: Service, *, access: bool = True
) -> SubaccountInfoDict:
    return {
        "home_directory": f"weblate/{dirname}",
        "access_settings": {
            "samba_enabled": False,
            "ssh_enabled": access,
            "webdav_enabled": False,
            "readonly": False,
            "reachable_externally": True,
        },
        "labels": {
            "environment": service.site_domain,
        },
        "description": f"{service.site_domain} ({service.pk})"[:50],
    }


def get_hetzner_headers() -> dict[str, str]:
    """Hetzner API authorization headers."""
    return {"Authorization": f"Bearer {settings.HETZNER_API}"}


def hetzner_box_url(*parts: str) -> str:
    """URL for Hetzner Storage Box API."""
    base_url = STORAGE_BOX_API.format(settings.STORAGE_BOX)
    return "/".join((base_url, *parts))


def handle_error_response(response: requests.Response) -> None:
    """Store additional info for error handling in Sentry."""
    if 400 <= response.status_code < 600:
        try:
            payload = response.json()
        except requests.JSONDecodeError:
            sentry_sdk.add_breadcrumb(
                category="hetzner.api",
                level="info",
                data={"status_code": response.status_code, "text": response.text},
            )
        else:
            sentry_sdk.add_breadcrumb(
                category="hetzner.api",
                level="info",
                data={"status_code": response.status_code, "response": payload},
            )
            messages = [payload["error"]["message"]]
            details = payload["error"].get("details")
            fields = details.get("fields") if isinstance(details, dict) else None
            if isinstance(fields, list):
                messages.extend(
                    message
                    for field in fields
                    if isinstance(field, dict)
                    for message in field.get("messages", [])
                    if isinstance(message, str)
                )
            raise requests.HTTPError(", ".join(messages), response=response)

    response.raise_for_status()


def wait_for_action(action: ActionDict) -> ActionDict:
    """Wait for action to complete."""
    action_url = hetzner_box_url("actions", str(action["id"]))

    # Wait until action is completed
    while action["error"] is None and action["status"] == "running":
        time.sleep(4)
        response = requests.get(
            action_url,
            headers=get_hetzner_headers(),
            timeout=60,
        )
        handle_error_response(response)
        action = response.json()["action"]

    # Error handling
    if action["error"] is not None:
        raise ValueError(f"Creating subaccount failed: {action['error']['message']}")

    return action


def generate_random_password(length: int = 124) -> str:
    """
    Generate random password to comply with Hetzner requirements.

    * The password must be between 12 and 128 bytes long when UTF-8 encoded
    * Hetzner allows these characters: a-z A-Z Ä Ö Ü ä ö ü ß 0-9 ^ ° ! § $ % / ( ) = ? + # - . , ; : ~ * @ { } _ &
    * This generator intentionally uses an ASCII-only subset so that the length
      in characters equals the length in bytes, and the UTF-8 encoded password
      stays within the 128-byte limit
    * The password must contain at least one upper case letter, one lower case
      letter, one number, and a special character

    Note: A password of length 128 bytes is not actually accepted by Hetzner.
    """
    if length % 4 != 0:
        raise ValueError("Password length must be modulo 4!")

    part = length // 4
    # Restrict to ASCII so the UTF-8 encoded password stays within Hetzner's
    # 128-byte limit.
    specialchars = "^!$%/()=?+#-.,;:~*@{}_&"
    blocks: tuple[str, ...] = (
        string.ascii_lowercase,
        string.ascii_uppercase,
        string.digits,
        specialchars,
    )
    parts = (secrets.choice(block) for i in range(part) for block in blocks)
    return "".join(chain(parts))


def create_storage_subaccount(dirname: str, service: Service) -> SubaccountDict:
    """Create account on the service."""
    url = hetzner_box_url("subaccounts")
    data = generate_subaccount_data(dirname, service)
    data["password"] = generate_random_password()
    # Create subaccount
    response = requests.post(
        url,
        json=data,
        headers=get_hetzner_headers(),
        timeout=60,
    )

    handle_error_response(response)
    action = wait_for_action(response.json()["action"])

    # Parse subaccount ID
    subaccount_id = -1
    for resource in action["resources"]:
        if resource["type"] == "storage_box_subaccount":
            subaccount_id = resource["id"]
    if subaccount_id == -1:
        raise ValueError("Could not find created subaccount ID!")

    # Fetch subaccount data (needed for SSH URL)
    subaccount_url = hetzner_box_url("subaccounts", str(subaccount_id))
    response = requests.get(subaccount_url, headers=get_hetzner_headers(), timeout=60)
    handle_error_response(response)
    return response.json()["subaccount"]


def modify_storage_subaccount(subaccount_id: int, data: SubaccountInfoDict) -> None:
    """Update account on the service."""
    # Update metadata
    subaccount_url = hetzner_box_url("subaccounts", str(subaccount_id))
    response = requests.put(
        subaccount_url,
        json={"labels": data["labels"], "description": data["description"]},
        headers=get_hetzner_headers(),
        timeout=60,
    )
    handle_error_response(response)

    # Update access
    access_url = hetzner_box_url(
        "subaccounts", str(subaccount_id), "actions", "update_access_settings"
    )
    access_data: dict[str, str | bool] = {"home_directory": data["home_directory"]}
    access_data.update(cast("dict[str, bool]", data["access_settings"]))
    response = requests.post(
        access_url, json=access_data, headers=get_hetzner_headers(), timeout=60
    )
    handle_error_response(response)
    wait_for_action(response.json()["action"])


def delete_storage_subaccount(subaccount_id: int) -> None:
    """Update account on the service."""
    subaccount_url = hetzner_box_url("subaccounts", str(subaccount_id))
    response = requests.delete(
        subaccount_url,
        headers=get_hetzner_headers(),
        timeout=60,
    )
    handle_error_response(response)
    wait_for_action(response.json()["action"])


def generate_ssh_url(data: SubaccountDict) -> str:
    """Generate SSH URL from subaccount service data."""
    return f"ssh://{data['username']}@{data['server']}:23/./backups"


def get_storage_subaccounts() -> list[SubaccountDict]:
    """List current subaccounts."""
    url = hetzner_box_url("subaccounts")
    response = requests.get(
        url,
        headers=get_hetzner_headers(),
        timeout=60,
    )
    handle_error_response(response)
    return response.json()["subaccounts"]
