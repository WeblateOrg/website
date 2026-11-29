# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import stat
from contextlib import ExitStack, nullcontext
from io import StringIO
from unittest.mock import MagicMock, Mock, call, patch

from django.test import TestCase, override_settings
from paramiko.message import Message
from paramiko.sftp import CMD_EXTENDED, CMD_INIT, CMD_VERSION, SFTPError
from paramiko.sftp_attr import SFTPAttributes

from weblate_web.hetzner import (
    StorageSFTPClient,
    check_readme_staging,
    get_service_backup_readme,
    readme_sftp_client,
    refresh_backup_readme,
    sftp_client,
)
from weblate_web.management.commands.backups_sync import Command
from weblate_web.models import Service
from weblate_web.payments.models import Customer

STAGING = ".readme-staging"
DESTINATION = "tenant/README.txt"
SNAPSHOT = f"{STAGING}/snapshot"
REPLACEMENT = f"{STAGING}/replacement"
README = "Customer: Ångström\n".encode()


class BackupReadmeTest(TestCase):
    def setUp(self) -> None:
        self.ftp = MagicMock()
        self.ftp.extensions = {
            b"hardlink@openssh.com": b"1",
            b"posix-rename@openssh.com": b"1",
        }
        self.entries = {
            STAGING: stat.S_IFDIR | 0o700,
            "tenant": stat.S_IFDIR,
            DESTINATION: stat.S_IFREG,
            SNAPSHOT: stat.S_IFREG,
        }
        self.ftp.lstat.side_effect = self.lstat
        self.reader = MagicMock()
        self.reader.read.return_value = README
        self.writer = MagicMock()
        self.ftp.open.side_effect = self.open_staged

    def lstat(self, path: str) -> SFTPAttributes:
        attrs = SFTPAttributes()
        try:
            attrs.st_mode = self.entries[path]
        except KeyError as error:
            raise FileNotFoundError(path) from error
        attrs.st_size = len(README)
        return attrs

    def open_staged(self, path: str, mode: str):
        if (path, mode) == (SNAPSHOT, "rb"):
            return nullcontext(self.reader)
        self.assertEqual((path, mode), (REPLACEMENT, "wbx"))
        return self.writer

    def refresh(self, *names: str) -> bool:
        with patch("weblate_web.hetzner.uuid4", side_effect=names):
            return refresh_backup_readme(self.ftp, "tenant", STAGING, README)

    def assert_published(self) -> None:
        self.writer.write.assert_called_once_with(README)
        self.writer.chmod.assert_called_once_with(0o644)
        self.ftp.posix_rename.assert_called_once_with(REPLACEMENT, DESTINATION)

    def test_matching_readme_is_only_read_in_staging(self) -> None:
        self.assertFalse(self.refresh("snapshot"))
        self.ftp.hardlink.assert_called_once_with(DESTINATION, SNAPSHOT)
        self.ftp.open.assert_called_once_with(SNAPSHOT, "rb")
        self.reader.read.assert_called_once_with(len(README) + 1)
        self.ftp.posix_rename.assert_not_called()
        self.ftp.remove.assert_called_once_with(SNAPSHOT)

    def test_same_size_edit_is_replaced(self) -> None:
        self.reader.read.return_value = b"x" * len(README)
        self.assertTrue(self.refresh("snapshot", "replacement"))
        self.assert_published()

    def test_missing_readme_is_created(self) -> None:
        del self.entries[DESTINATION]
        self.assertTrue(self.refresh("replacement"))
        self.ftp.open.assert_called_once_with(REPLACEMENT, "wbx")
        self.assert_published()

    def test_readme_disappearing_before_hardlink_is_recreated(self) -> None:
        self.ftp.hardlink.side_effect = FileNotFoundError
        self.assertTrue(self.refresh("snapshot", "replacement"))
        self.ftp.open.assert_called_once_with(REPLACEMENT, "wbx")
        self.ftp.remove.assert_called_once_with(REPLACEMENT)
        self.assert_published()

    def test_different_length_is_replaced_without_reading(self) -> None:
        entry = self.lstat(SNAPSHOT)
        entry.st_size = len(README) + 1
        self.ftp.lstat.side_effect = lambda path: (
            entry if path == SNAPSHOT else self.lstat(path)
        )
        self.assertTrue(self.refresh("snapshot", "replacement"))
        self.ftp.open.assert_called_once_with(REPLACEMENT, "wbx")
        self.assert_published()

    def test_staged_entry_with_invalid_metadata_is_skipped(self) -> None:
        for mode, size in ((stat.S_IFIFO, len(README)), (stat.S_IFREG, None)):
            with self.subTest(mode=mode, size=size):
                entry = self.lstat(SNAPSHOT)
                entry.st_mode = mode
                entry.st_size = size
                self.ftp.lstat.side_effect = [
                    self.lstat("tenant"),
                    self.lstat(DESTINATION),
                    entry,
                ]
                with self.assertRaises(ValueError):
                    self.refresh("snapshot")
        self.ftp.open.assert_not_called()
        self.ftp.posix_rename.assert_not_called()
        self.assertEqual(
            self.ftp.remove.call_args_list, [call(SNAPSHOT), call(SNAPSHOT)]
        )

    def test_symlink_entry_is_replaced_without_reading_it(self) -> None:
        self.entries[DESTINATION] = stat.S_IFLNK
        self.assertTrue(self.refresh("replacement"))
        self.ftp.open.assert_called_once_with(REPLACEMENT, "wbx")
        self.assert_published()

    def test_symlink_in_staging_is_never_opened(self) -> None:
        self.entries[SNAPSHOT] = stat.S_IFLNK
        self.assertTrue(self.refresh("snapshot", "replacement"))
        self.ftp.open.assert_called_once_with(REPLACEMENT, "wbx")
        self.assert_published()

    def test_special_entries_are_skipped(self) -> None:
        for mode in (stat.S_IFDIR, stat.S_IFIFO, stat.S_IFSOCK):
            with self.subTest(mode=mode):
                self.entries[DESTINATION] = mode
                with self.assertRaises(ValueError):
                    self.refresh()
        self.ftp.open.assert_not_called()
        self.ftp.posix_rename.assert_not_called()

    def test_rename_failure_cleans_up_staging(self) -> None:
        self.reader.read.return_value = b"x" * len(README)
        self.ftp.posix_rename.side_effect = PermissionError
        with self.assertRaises(PermissionError):
            self.refresh("snapshot", "replacement")
        self.assertEqual(
            self.ftp.remove.call_args_list, [call(SNAPSHOT), call(REPLACEMENT)]
        )

    def test_staging_must_be_private_and_support_both_extensions(self) -> None:
        with self.assertRaisesMessage(ValueError, "directly under the SFTP root"):
            check_readme_staging(self.ftp, "../staging")
        check_readme_staging(self.ftp, STAGING)
        self.entries[STAGING] = stat.S_IFLNK | 0o700
        with self.assertRaisesMessage(ValueError, "private directory"):
            check_readme_staging(self.ftp, STAGING)
        del self.ftp.extensions[b"hardlink@openssh.com"]
        with self.assertRaisesMessage(ValueError, "does not advertise"):
            check_readme_staging(self.ftp, STAGING)

    def test_client_retains_advertised_extensions_and_sends_hardlink_request(
        self,
    ) -> None:
        packet = Message()
        packet.add_int(3)
        for name, version in self.ftp.extensions.items():
            packet.add_string(name)
            packet.add_string(version)
        with (
            patch.object(StorageSFTPClient, "_send_packet"),
            patch.object(
                StorageSFTPClient,
                "_read_packet",
                return_value=(CMD_VERSION, packet.asbytes()),
            ),
        ):
            client = StorageSFTPClient(Mock())
        self.assertEqual(client.extensions, self.ftp.extensions)
        with patch.object(client, "_request") as request:
            client.hardlink(DESTINATION, SNAPSHOT)
        request.assert_called_once_with(
            CMD_EXTENDED, "hardlink@openssh.com", DESTINATION, SNAPSHOT
        )

    def test_client_rejects_invalid_version_packet(self) -> None:
        for packet in ((CMD_INIT, b"\x00\x00\x00\x03"), (CMD_VERSION, b"")):
            with (
                self.subTest(packet=packet),
                patch.object(StorageSFTPClient, "_send_packet"),
                patch.object(StorageSFTPClient, "_read_packet", return_value=packet),
                self.assertRaisesMessage(SFTPError, "Incompatible SFTP protocol"),
            ):
                StorageSFTPClient(Mock())

    @override_settings(
        STORAGE_SSH_HOSTNAME="storage.example.org",
        STORAGE_SSH_PORT=23,
        STORAGE_SSH_USER="example",
    )
    def test_regular_and_readme_clients_use_the_configured_ssh_connection(self) -> None:
        readme_ftp = MagicMock()
        readme_ftp.__enter__.return_value = readme_ftp
        with (
            patch("weblate_web.hetzner.SSHClient") as ssh_client,
            patch.object(
                StorageSFTPClient, "from_transport", return_value=readme_ftp
            ) as from_transport,
        ):
            ssh = ssh_client.return_value.__enter__.return_value
            ssh.open_sftp.return_value = nullcontext(self.ftp)
            with sftp_client() as ftp:
                self.assertIs(ftp, self.ftp)
            with readme_sftp_client() as ftp:
                self.assertIs(ftp, readme_ftp)
        ssh.open_sftp.assert_called_once_with()
        from_transport.assert_called_once_with(ssh.get_transport.return_value)
        readme_ftp.__exit__.assert_called_once_with(None, None, None)
        self.assertEqual(ssh.load_system_host_keys.call_count, 2)
        self.assertEqual(
            ssh.connect.call_args_list,
            [call(hostname="storage.example.org", port=23, username="example")] * 2,
        )
        self.assertEqual(ssh_client.return_value.__exit__.call_count, 2)

    def test_readme_client_requires_an_open_sftp_channel(self) -> None:
        with (
            patch("weblate_web.hetzner.SSHClient") as ssh_client,
            patch.object(
                StorageSFTPClient, "from_transport", return_value=None
            ) as from_transport,
        ):
            ssh = ssh_client.return_value.__enter__.return_value
            for transport in (None, Mock()):
                with self.subTest(transport=transport):
                    ssh.get_transport.return_value = transport
                    with (
                        self.assertRaisesMessage(
                            OSError, "Could not open the Storage Box SFTP channel"
                        ),
                        ExitStack() as connection,
                    ):
                        connection.enter_context(readme_sftp_client())
        from_transport.assert_called_once_with(ssh.get_transport.return_value)

    def test_directory_must_be_a_direct_child_of_the_sftp_root(self) -> None:
        for name in ("", ".", "..", "../tenant", "other/tenant", "/tenant", STAGING):
            with self.subTest(name=name), self.assertRaises(ValueError):
                refresh_backup_readme(self.ftp, name, STAGING, README)
        self.ftp.lstat.assert_not_called()

    def test_backup_root_must_be_a_directory(self) -> None:
        self.entries["tenant"] = stat.S_IFLNK
        with self.assertRaisesMessage(
            ValueError, "Backup directory is not a directory"
        ):
            self.refresh()
        self.ftp.lstat.assert_called_once_with("tenant")
        self.ftp.hardlink.assert_not_called()
        self.ftp.open.assert_not_called()

    def test_renderer_keeps_metadata_single_line(self) -> None:
        service = Service(
            pk=1,
            customer=Customer(name="Example\r\nCompany\u2028Ltd"),
            site_url="https://example.org\nName",
        )
        self.assertIn(
            "Site: example.org Name\nCustomer: Example Company Ltd\n",
            get_service_backup_readme(service),
        )

    @override_settings(STORAGE_README_STAGING_DIRECTORY=STAGING)
    def test_command_continues_after_a_tenant_failure(self) -> None:
        customer = Customer(name="Example")
        first = Service(pk=1, customer=customer, backup_directory="first")
        second = Service(pk=2, customer=customer, backup_directory="second")
        third = Service(pk=3, customer=customer, backup_directory="third")
        stderr = StringIO()
        stdout = StringIO()
        with (
            patch(
                "weblate_web.management.commands.backups_sync.readme_sftp_client",
                return_value=nullcontext(self.ftp),
            ),
            patch(
                "weblate_web.management.commands.backups_sync.refresh_backup_readme",
                side_effect=[OSError("refresh failed"), False, True],
            ) as refresh,
        ):
            Command(stdout=stdout, stderr=stderr).update_readme(
                {"one": first, "two": second, "three": third}
            )
        self.assertEqual(refresh.call_count, 3)
        self.assertIn("service 1", stderr.getvalue())
        self.assertEqual(stdout.getvalue(), "Updated backup README for service 3\n")

    @override_settings(STORAGE_README_STAGING_DIRECTORY="")
    def test_command_requires_explicit_enablement(self) -> None:
        with patch(
            "weblate_web.management.commands.backups_sync.readme_sftp_client"
        ) as sftp:
            Command().update_readme({"one": Mock()})
        sftp.assert_not_called()

    @override_settings(STORAGE_README_STAGING_DIRECTORY=STAGING)
    def test_command_skips_refresh_when_staging_validation_fails(self) -> None:
        stderr = StringIO()
        self.entries[STAGING] = stat.S_IFDIR | 0o755
        with patch(
            "weblate_web.management.commands.backups_sync.readme_sftp_client",
            return_value=nullcontext(self.ftp),
        ):
            Command(stderr=stderr).update_readme({"one": Mock()})
        self.ftp.lstat.assert_called_once_with(STAGING)
        self.ftp.open.assert_not_called()
        self.ftp.posix_rename.assert_not_called()
        self.assertIn("Skipping backup README refresh", stderr.getvalue())

    @override_settings(STORAGE_README_STAGING_DIRECTORY=STAGING)
    def test_command_refreshes_only_matched_repositories(self) -> None:
        matched = Service(backup_repository="matched", backup_directory="tenant")
        stale = Service(backup_repository="stale", backup_directory="previous")
        command = Command(stdout=StringIO(), stderr=StringIO())
        with (
            patch.object(Service.objects, "exclude", return_value=[matched, stale]),
            patch.object(command, "sync_data", return_value={"matched"}),
            patch.object(command, "update_readme") as refresh,
            patch.object(command, "remove_disabled") as remove_disabled,
            patch.object(command, "check_unpaid"),
        ):
            command.handle(delete=False, skip_scan=True)
        refresh.assert_called_once_with({"matched": matched})
        remove_disabled.assert_called_once_with({"matched": matched, "stale": stale})

    @override_settings(STORAGE_README_STAGING_DIRECTORY=STAGING)
    def test_unmatched_staging_collision_blocks_all_readme_updates(self) -> None:
        customer = Customer.objects.create(name="Example", user_id=-1)
        matched = Service.objects.create(
            customer=customer, backup_repository="matched", backup_directory="tenant"
        )
        stale = Service.objects.create(
            customer=customer, backup_repository="stale", backup_directory=STAGING
        )
        stderr = StringIO()
        command = Command(stdout=StringIO(), stderr=stderr)
        with (
            patch.object(command, "sync_data", return_value={"matched"}),
            patch.object(command, "remove_disabled") as remove_disabled,
            patch.object(command, "check_unpaid"),
            patch(
                "weblate_web.management.commands.backups_sync.readme_sftp_client",
                return_value=nullcontext(self.ftp),
            ) as sftp,
            patch(
                "weblate_web.management.commands.backups_sync.refresh_backup_readme"
            ) as refresh,
        ):
            command.handle(delete=False, skip_scan=True)
        sftp.assert_not_called()
        refresh.assert_not_called()
        remove_disabled.assert_called_once_with({"matched": matched, "stale": stale})
        self.assertIn("staging is a tenant directory", stderr.getvalue())
