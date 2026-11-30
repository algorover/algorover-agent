import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import update_dependency_locks as updater


class DependencyLockSelectionTests(unittest.TestCase):
    def test_invalid_target_or_mismatched_python_fails_before_running_uv(self) -> None:
        for arguments in (
            ["--target-id", "macos-arm64-cp312", "--target-id", "unknown-cp314"],
            ["--target-id", "macos-arm64-cp314", "--python-version", "3.12.13"],
        ):
            with self.subTest(arguments=arguments), patch.object(updater.subprocess, "check_output") as probe:
                with self.assertRaises((ValueError, SystemExit)):
                    updater.main([*arguments, "--exclude-newer", "2026-09-09"])
                probe.assert_not_called()

    def test_new_abi_preserves_unselected_lock_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            packaging = root / "packaging/runtime"
            locks = packaging / "locks"
            locks.mkdir(parents=True)
            source = packaging / "runtime-requirements-live.in"
            source.write_text("example>=1\n", encoding="utf-8")
            previous = {"path": "live/macos-arm64-cp312.txt", "sha256": "sha256:old"}
            authority = {
                "schema": "algorover-runtime-dependency-locks-v1",
                "python_version": "3.12.13", "uv_version": "0.11.18",
                "products": {"live": {"input_sha256": updater._digest(source), "targets": {"macos-arm64-cp312": previous}}},
            }
            (locks / "LOCKS.json").write_text(json.dumps(authority), encoding="utf-8")

            def compile_lock(command: list[str], **_kwargs: object) -> None:
                self.assertEqual(command[command.index("--python-version") + 1], "3.14.7")
                Path(command[command.index("--output-file") + 1]).write_text("example==1\n", encoding="utf-8")

            with patch.object(updater, "ROOT", root), patch.object(updater, "INPUTS", {"live": source}), \
                    patch.object(updater.subprocess, "check_output", return_value="uv 0.12.0\n"), \
                    patch.object(updater.subprocess, "run", side_effect=compile_lock):
                updater.main(["--product", "live", "--target-id", "macos-arm64-cp314",
                              "--python-version", "3.14.7", "--exclude-newer", "2026-09-09"])
            actual = json.loads((locks / "LOCKS.json").read_text(encoding="utf-8"))
            self.assertEqual(actual["products"]["live"]["targets"]["macos-arm64-cp312"], previous)
            self.assertEqual(actual["python_version"], "3.12.13")
            new_target = actual["products"]["live"]["targets"]["macos-arm64-cp314"]
            self.assertEqual(new_target["python_version"], "3.14.7")
            self.assertEqual(new_target["uv_version"], "0.12.0")
