import errno
import hashlib
import os
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import setup


class InstallerRegressionTests(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        fixtures = resources.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(fixtures)
        self.files = {
            "LIB": self.root / "lib",
            "CONFIG": self.root / "config",
            "UNIT": self.root / "units/omafans.service",
            "MODPROBE": self.root / "modprobe/omafans.conf",
        }
        resources.enter_context(patch.multiple(setup, **self.files))
        account = SimpleNamespace(pw_uid=1000, pw_gid=1000)
        resources.enter_context(patch.object(setup.pwd, "getpwnam", return_value=account))
        resources.enter_context(patch.object(setup, "safe_directory", side_effect=self.fixture_directory))
        resources.enter_context(patch.object(setup, "safe_destination"))
        resources.enter_context(patch("builtins.print"))
        self.systemctl = resources.enter_context(patch.object(setup, "systemctl", side_effect=self.mock_systemctl))

    def fixture_directory(self, path, *, created=None, require_existing=False):
        if not path.exists():
            if require_existing:
                raise ValueError("Missing fixture directory")
            path.mkdir()
            if created is not None:
                created.append(path)

    @property
    def boot_link(self):
        return setup.UNIT.parent / "multi-user.target.wants" / setup.UNIT.name

    def mock_systemctl(self, *args, **kwargs):
        if args == ("enable", "omafans.service"):
            self.boot_link.parent.mkdir(exist_ok=True)
            if not self.boot_link.is_symlink():
                self.boot_link.symlink_to(setup.UNIT)
        return SimpleNamespace(returncode=3 if args[0] == "is-active" else 0)

    def snapshot(self):
        return {
            path.relative_to(self.root): (
                hashlib.sha256(path.read_bytes()).hexdigest(),
                path.stat().st_mode,
                path.stat().st_nlink,
            )
            for path in self.root.rglob("*") if path.is_file()
        }

    def install(self):
        setup.install("fixture", True, False)

    def test_privileged_cli_rejects_an_unprotected_source_before_install(self):
        interpreter = SimpleNamespace(flags=SimpleNamespace(isolated=True, no_site=True), stderr=setup.sys.stderr)
        with patch.object(setup.os, "geteuid", return_value=0), \
             patch.object(setup, "sys", interpreter), \
             patch.object(setup, "safe_directory", side_effect=ValueError("Unprotected fixture")), \
             patch.object(setup, "install") as install:
            self.assertEqual(setup.main(["install", "--user", "fixture"]), 1)
        install.assert_not_called()

    def test_staging_failure_leaves_no_installation(self):
        before = self.snapshot()
        mkstemp = setup.tempfile.mkstemp
        calls = 0

        def running_service(*args, **kwargs):
            if args == ("is-active", "--quiet", "omafans.service"):
                return SimpleNamespace(returncode=0)
            return self.mock_systemctl(*args, **kwargs)

        self.systemctl.side_effect = running_service

        def fail_second_stage(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError(errno.ENOSPC, "fixture disk full")
            return mkstemp(*args, **kwargs)

        with patch.object(setup.tempfile, "mkstemp", side_effect=fail_second_stage), self.assertRaises(OSError):
            self.install()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertFalse(any(call.args[0] == "stop" for call in self.systemctl.call_args_list))

    def test_mid_publish_failure_restores_previous_files(self):
        self.install()
        (setup.LIB / "omafans.py").write_bytes(b"previous daemon")
        before = self.snapshot()
        replace = os.replace
        failed = False

        def fail_publish(source, destination):
            nonlocal failed
            if destination == setup.UNIT and not failed:
                failed = True
                raise OSError(errno.EIO, "fixture rename failed")
            replace(source, destination)

        with patch.object(setup.os, "replace", side_effect=fail_publish), self.assertRaises(OSError):
            self.install()
        self.assertEqual(self.snapshot(), before)

    def test_failed_reload_restores_old_files_and_reloads_restored_state(self):
        setup.UNIT.parent.mkdir()
        setup.UNIT.write_bytes(b"previous unit")
        before = self.snapshot()
        snapshots = []

        def fail_first_reload(*args, **kwargs):
            if args == ("daemon-reload",):
                snapshots.append(self.snapshot())
                if len(snapshots) == 1:
                    raise subprocess.CalledProcessError(1, args)
            return self.mock_systemctl(*args, **kwargs)

        self.systemctl.side_effect = fail_first_reload
        with self.assertRaises(subprocess.CalledProcessError):
            self.install()
        self.assertEqual(self.snapshot(), before)
        restored = snapshots[1]
        self.assertEqual(restored, before)

    def test_install_enables_at_boot_without_starting_the_service(self):
        self.install()
        calls = [call.args for call in self.systemctl.call_args_list]
        self.assertEqual(calls[-2:], [("daemon-reload",), ("enable", "omafans.service")])
        self.assertFalse(any(args[0] in {"start", "restart", "disable"} or "--now" in args for args in calls))
        self.assertIn("\n[Install]\nWantedBy=multi-user.target\n", setup.UNIT.read_text())
        self.assertEqual(self.boot_link.readlink(), setup.UNIT)

    def test_boot_enabled_service_upgrades_without_migration(self):
        self.boot_link.parent.mkdir(parents=True)
        setup.UNIT.write_text("previous unit")
        self.boot_link.symlink_to(setup.UNIT)
        self.install()
        self.assertEqual(setup.UNIT.read_bytes(), (setup.SOURCE / "system/omafans.service").read_bytes())
        self.assertEqual(self.boot_link.readlink(), setup.UNIT)
        operations = [call.args[0] for call in self.systemctl.call_args_list]
        self.assertNotIn("disable", operations)

    def test_failed_enable_restores_files_and_previous_boot_link(self):
        for previously_enabled in (False, True):
            with self.subTest(previously_enabled=previously_enabled):
                if previously_enabled:
                    self.systemctl.side_effect = self.mock_systemctl
                    self.install()
                    (setup.LIB / "omafans.py").write_bytes(b"previous daemon")
                    previous_link = self.boot_link.lstat()
                before = self.snapshot()

                def fail_after_enabling(*args, **kwargs):
                    result = self.mock_systemctl(*args, **kwargs)
                    if args == ("enable", "omafans.service"):
                        raise subprocess.CalledProcessError(1, args)
                    return result

                self.systemctl.side_effect = fail_after_enabling
                with self.assertRaises(subprocess.CalledProcessError):
                    self.install()
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(self.boot_link.is_symlink(), previously_enabled)
                if previously_enabled:
                    self.assertEqual(self.boot_link.lstat().st_ino, previous_link.st_ino)
                    self.assertEqual(self.boot_link.readlink(), setup.UNIT)
                else:
                    self.assertEqual(list(self.root.iterdir()), [])
                self.assertEqual(self.systemctl.call_args.args, ("daemon-reload",))

    def test_rollback_reports_a_second_reload_failure(self):
        def fail_reload(*args, **kwargs):
            if args == ("daemon-reload",):
                raise subprocess.CalledProcessError(1, args)
            return self.mock_systemctl(*args, **kwargs)

        self.systemctl.side_effect = fail_reload
        with self.assertRaisesRegex(ValueError, "Rollback incomplete: reloading systemd after rollback"):
            self.install()
        self.assertEqual(list(self.root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
