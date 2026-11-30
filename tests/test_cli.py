"""Check CLI summaries, transfer options and error exit codes."""

from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import unittest
from unittest.mock import patch

from adbx.adb import AdbError
from adbx.cli import main
from adbx.transfer import DirectoryPullResult, PullResult


class CliTests(unittest.TestCase):
    """Exercise command parsing and output for both transfer result types."""

    def test_file_and_directory_summaries(self) -> None:
        """Show a folder count or a file digest and forward transfer settings."""
        for result, expected in (
            (DirectoryPullResult(Path("backup"), 123, 2), "檔案數：2"),
            (PullResult(Path("backup.bin"), 123, "ab", "crc32"), "CRC-32：ab"),
        ):
            with self.subTest(result=result):
                output = io.StringIO()
                with patch("adbx.cli.AdbClient") as client:
                    with patch("adbx.cli.pull", return_value=result) as transfer:
                        with redirect_stdout(output), redirect_stderr(io.StringIO()):
                            code = main(["-s", "serial", "pull", "/private/source", "backup",
                                         "--overwrite", "--jobs", "2", "--compression", "gzip"])
                self.assertEqual(code, 0)
                self.assertIn(expected, output.getvalue())
                client.assert_called_once_with("adb", "serial", jobs=2, compression="gzip")
                self.assertEqual(transfer.call_args.args, (client.return_value, "/private/source", "backup"))
                self.assertTrue(transfer.call_args.kwargs["overwrite"])

    def test_failure_and_cancellation(self) -> None:
        """Translate transfer failures and interruption into documented exit codes."""
        for failure, expected in ((AdbError("test failure"), 1), (KeyboardInterrupt(), 130)):
            with self.subTest(failure=failure):
                with patch("adbx.cli.pull", side_effect=failure):
                    with redirect_stderr(io.StringIO()):
                        self.assertEqual(main(["pull", "/private/source"]), expected)

    def test_install_options_and_output(self) -> None:
        """Forward the package, replacement and global device settings."""
        output = io.StringIO()
        with patch("adbx.cli.AdbClient") as client:
            with patch("adbx.cli.install", return_value="Success") as installer:
                with redirect_stdout(output), redirect_stderr(io.StringIO()):
                    code = main(["--adb", "custom-adb", "-s", "device", "install", "遊戲.xapk", "-r"])
        self.assertEqual(code, 0)
        self.assertEqual(output.getvalue(), "Success\n")
        client.assert_called_once_with("custom-adb", "device", jobs=4, compression="auto")
        self.assertEqual(installer.call_args.args, (client.return_value, "遊戲.xapk"))
        self.assertTrue(installer.call_args.kwargs["replace"])

    def test_install_failure_and_cancellation(self) -> None:
        """Return failure/cancel codes and avoid reporting success on OBB errors."""
        for failure, expected in ((AdbError("install failed"), 1), (OSError("missing"), 1),
                                  (KeyboardInterrupt(), 130)):
            output, errors = io.StringIO(), io.StringIO()
            with self.subTest(failure=failure), patch("adbx.cli.install", side_effect=failure):
                with redirect_stdout(output), redirect_stderr(errors):
                    self.assertEqual(main(["install", "app.apk"]), expected)
                self.assertEqual(output.getvalue(), "")
                self.assertTrue(errors.getvalue())
