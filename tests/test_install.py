"""Check package installation, XAPK staging, expansion files and cleanup."""

from pathlib import Path
import shlex
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile, ZipInfo

from adbx import AdbClient, AdbError, install


class InstallTests(unittest.TestCase):
    """Exercise real ZIP bundles without modifying a connected device."""

    def setUp(self) -> None:
        """Create a package workspace and a transport that inspects staged bytes."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.client = Mock(spec=AdbClient)
        self.apks: list[bytes] = []
        self.obbs: list[tuple[bytes, str]] = []
        self.staged: list[Path] = []
        self.client.install_apks.side_effect = self._install_apks
        self.client.push_file.side_effect = self._push_file

    def _install_apks(self, paths, *, replace=False):
        self.staged.extend(Path(path) for path in paths)
        self.apks.extend(Path(path).read_bytes() for path in paths)
        return "Success"

    def _push_file(self, local, remote):
        self.staged.append(Path(local))
        self.obbs.append((Path(local).read_bytes(), remote))
        return ""

    def _bundle(self, members):
        source = self.root / "遊戲 空 格.xapk"
        with ZipFile(source, "w") as archive:
            for name, data in members:
                archive.writestr(name, data)
        return source

    def test_apk_and_relative_option_like_filename(self) -> None:
        """Pass an absolute APK path to ADB and preserve the original package."""
        source = self.root / "-應用程式.APK"
        source.write_bytes(b"apk bytes")
        self.assertEqual(install(self.client, source, replace=True), "Success")
        self.client.install_apks.assert_called_once_with([str(source.resolve())], replace=True)
        self.assertEqual(self.apks, [b"apk bytes"])
        self.client.push_file.assert_not_called()
        self.assertEqual(source.read_bytes(), b"apk bytes")

    def test_split_apks_and_obb(self) -> None:
        """Install all splits together, copy OBB bytes and remove temporary data."""
        source = self._bundle([
            ("Android/", b""), ("manifest.json", b"{}"), ("icon.png", b"icon"),
            ("base.apk", b"base"), ("splits/config.apk", b"split"),
            ("Android/obb/com.example.game/main.1.com.example.game.obb", b"obb\0\xff"),
        ])
        stages = []
        self.assertEqual(install(self.client, source, replace=True, stage=stages.append), "Success")
        self.assertEqual(self.apks, [b"base", b"split"])
        self.assertEqual(self.obbs, [(b"obb\0\xff", "/sdcard/Android/obb/com.example.game/main.1.com.example.game.obb")])
        self.client.make_directory.assert_called_once_with("/sdcard/Android/obb/com.example.game")
        self.assertTrue(self.client.install_apks.call_args.kwargs["replace"])
        self.assertTrue(stages)
        self.assertTrue(source.is_file())
        self.assertTrue(all(not path.parent.exists() for path in self.staged))

    def test_single_apk_xapk(self) -> None:
        """Accept a bundle containing just one APK without requiring metadata."""
        source = self._bundle([("app.apk", b"base")])
        self.assertEqual(install(self.client, source), "Success")
        self.assertEqual(self.apks, [b"base"])
        self.client.make_directory.assert_not_called()
        self.client.push_file.assert_not_called()

    def test_invalid_packages(self) -> None:
        """Reject missing files, unsupported types, malformed ZIPs and empty bundles."""
        for name, data in (("unknown.zip", b"zip"), ("broken.xapk", b"not zip")):
            source = self.root / name
            source.write_bytes(data)
            with self.subTest(name=name), self.assertRaises(AdbError):
                install(self.client, source)
        with self.assertRaises(FileNotFoundError):
            install(self.client, self.root / "missing.apk")
        with self.assertRaises(FileNotFoundError):
            install(self.client, self.root)
        with self.assertRaisesRegex(AdbError, "找不到 APK"):
            install(self.client, self._bundle([("manifest.json", b"{}")]))
        self.client.install_apks.assert_not_called()

    def test_unsafe_or_ambiguous_archive_entries(self) -> None:
        """Reject traversal, absolute paths, symlinks and duplicate target names."""
        link = ZipInfo("link.apk")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        cases = [
            [("../escape.apk", b"bad")], [("/absolute.apk", b"bad")],
            [("Android/obb/../../escape.obb", b"bad")],
            [("Android\\obb\\..\\escape.obb", b"bad")], [(link, b"target")],
            [("App.apk", b"first"), ("app.apk", b"second")],
        ]
        for members in cases:
            with self.subTest(members=members), self.assertRaises(AdbError):
                install(self.client, self._bundle([("base.apk", b"base"), *members]))
        self.client.install_apks.assert_not_called()

    def test_corrupt_expansion_does_not_install_apks(self) -> None:
        """Verify expansion CRCs before starting any device installation."""
        payload = b"unique expansion bytes"
        source = self._bundle([
            ("base.apk", b"base"), ("Android/obb/com.example/main.obb", payload),
        ])
        data = source.read_bytes()
        source.write_bytes(data.replace(payload, b"X" * len(payload), 1))
        with self.assertRaisesRegex(AdbError, "CRC"):
            install(self.client, source)
        self.client.install_apks.assert_not_called()

    def test_failure_and_cancellation_cleanup(self) -> None:
        """Remove staged files if ADB fails or installation is interrupted."""
        source = self._bundle([("base.apk", b"base")])
        for failure in (AdbError("INSTALL_FAILED"), KeyboardInterrupt()):
            def fail(paths, **kwargs):
                self._install_apks(paths, **kwargs)
                raise failure

            with self.subTest(failure=failure):
                self.client.install_apks.side_effect = fail
                with self.assertRaises(type(failure)):
                    install(self.client, source)
                self.assertTrue(all(not path.parent.exists() for path in self.staged))
                self.client.push_file.assert_not_called()

    def test_expansion_failure_reports_partial_install(self) -> None:
        """Explain that APK installation succeeded when an OBB copy fails."""
        source = self._bundle([
            ("base.apk", b"base"), ("Android/obb/com.example/main.obb", b"obb"),
        ])
        self.client.push_file.side_effect = AdbError("permission denied")
        with self.assertRaisesRegex(AdbError, "APK 已安裝.*permission denied"):
            install(self.client, source)
        self.assertTrue(all(not path.parent.exists() for path in self.staged))


class InstallTransportTests(unittest.TestCase):
    """Check ADB argument boundaries and propagate Package Manager errors."""

    def test_install_commands(self) -> None:
        """Select install/install-multiple, forward replacement and preserve serial."""
        client = AdbClient("custom-adb", "device")
        for paths, replace, arguments in (
            (["/tmp/空 格.apk"], False, ["install", "/tmp/空 格.apk"]),
            (["base.apk", "split.apk"], True, ["install-multiple", "-r", "base.apk", "split.apk"]),
        ):
            with self.subTest(paths=paths):
                result = subprocess.CompletedProcess([], 0, b"Success\n", b"")
                with patch("adbx.adb.subprocess.run", return_value=result) as run:
                    self.assertEqual(client.install_apks(paths, replace=replace), "Success")
                run.assert_called_once_with(["custom-adb", "-s", "device", *arguments],
                                            capture_output=True, timeout=None)
        with self.assertRaises(ValueError):
            client.install_apks([])

    def test_package_manager_failure(self) -> None:
        """Expose the original install failure details from ADB."""
        result = subprocess.CompletedProcess([], 1, b"", b"INSTALL_FAILED_VERSION_DOWNGRADE")
        with patch("adbx.adb.subprocess.run", return_value=result):
            with self.assertRaisesRegex(AdbError, "INSTALL_FAILED_VERSION_DOWNGRADE"):
                AdbClient().install_apks(["app.apk"])

    def test_expansion_path_quoting(self) -> None:
        """Keep special expansion filenames inside one remote shell argument."""
        client = AdbClient("custom-adb", "device")
        remote = "/sdcard/Android/obb/空 格'; $(touch nope) `id`/main.obb"
        with patch.object(client, "_run", return_value=b"") as run:
            client.make_directory(remote)
            command = run.call_args.args[0]
            self.assertEqual(command[:4], ["custom-adb", "-s", "device", "shell"])
            self.assertEqual(shlex.split(command[4]), ["mkdir", "-p", remote])
            client.push_file("local file.obb", remote)
            self.assertEqual(run.call_args.args[0], ["custom-adb", "-s", "device", "push", "local file.obb", remote])
