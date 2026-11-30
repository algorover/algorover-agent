from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from platform_build_home import (
    WINDOWS_MAX_PATH_CHARS,
    WINDOWS_STAGING_FROM_OUTPUT_CHARS,
    _directory_writable,
    _drive_build_directory,
    _output_token,
    deepest_windows_pyd_chars,
    platform_build_root,
)


class PlatformBuildHomeTests(unittest.TestCase):
    output = Path(r"C:\code\development\repositories\strategy-agent\dist\runtime-artifacts\live\windows-amd64-cp312")
    workspace = Path(r"C:\code\development\repositories\strategy-agent")

    def test_posix_keeps_output_adjacent_root_and_ignores_override(self) -> None:
        with patch("platform_build_home.os.name", "posix"), patch.dict(
            "platform_build_home.os.environ", {"ALGOROVER_LIVE_BUILD_HOME": "/tmp/elsewhere"}
        ), patch("platform_build_home._directory_writable", side_effect=AssertionError("drive root must not be consulted")):
            self.assertEqual(platform_build_root("live", self.output, self.workspace), self.output / ".build")

    def test_windows_uses_workspace_drive_root_when_writable(self) -> None:
        with patch("platform_build_home.os.name", "nt"), patch.dict(
            "platform_build_home.os.environ", {}, clear=True
        ), patch("platform_build_home._directory_writable", return_value=True) as writable:
            live = platform_build_root("live", self.output, self.workspace)
            drive = _drive_build_directory(self.workspace)
            self.assertIsNotNone(drive)
            self.assertEqual(live, drive / "live" / _output_token(self.output) / ".build")
            self.assertEqual(writable.call_args.args[0], drive)
            self.assertLessEqual(deepest_windows_pyd_chars(live), WINDOWS_MAX_PATH_CHARS)
            self.assertGreater(
                len(str(self.output)) + WINDOWS_STAGING_FROM_OUTPUT_CHARS,
                WINDOWS_MAX_PATH_CHARS,
            )

    def test_windows_falls_back_to_the_output_build_when_the_drive_root_is_unwritable(self) -> None:
        with patch("platform_build_home.os.name", "nt"), patch.dict(
            "platform_build_home.os.environ", {}, clear=True
        ), patch("platform_build_home._directory_writable", return_value=False):
            self.assertEqual(platform_build_root("live", self.output, self.workspace), self.output / ".build")

    def test_windows_path_without_a_drive_falls_back_without_a_write_probe(self) -> None:
        output = Path(r"\\server\share\strategy-agent\dist")
        with patch("platform_build_home.os.name", "nt"), patch.dict(
            "platform_build_home.os.environ", {}, clear=True
        ), patch("platform_build_home._directory_writable", side_effect=AssertionError("drive root must not be consulted")):
            self.assertIsNone(_drive_build_directory(output))
            self.assertEqual(platform_build_root("live", output, output), output / ".build")

    def test_windows_override_wins_before_the_drive_root(self) -> None:
        override = Path(__file__).resolve().parent
        with patch("platform_build_home.os.name", "nt"), patch.dict(
            "platform_build_home.os.environ", {"ALGOROVER_LIVE_BUILD_HOME": str(override)}
        ), patch("platform_build_home._directory_writable", side_effect=AssertionError("drive root must not be consulted")):
            self.assertEqual(platform_build_root("live", self.output, self.workspace), override / ".build")
        with patch("platform_build_home.os.name", "nt"), patch.dict(
            "platform_build_home.os.environ", {"ALGOROVER_OTHER_BUILD_HOME": str(override)}, clear=True
        ), patch("platform_build_home._directory_writable", return_value=True):
            live = platform_build_root("live", self.output, self.workspace)
            self.assertEqual(live.parts[-3], "live")
            self.assertEqual(live.parts[-4], "strategy-agent-build")

    def test_directory_writable_rejects_an_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.assertTrue(_directory_writable(directory))
            blocked = directory / "not-a-directory"
            blocked.write_text("x", encoding="utf-8")
            self.assertFalse(_directory_writable(blocked))

    def test_unknown_product_rejected(self) -> None:
        for product in ("other", "research"):
            with self.assertRaises(ValueError):
                platform_build_root(product, self.output, self.workspace)


if __name__ == "__main__":
    unittest.main()
