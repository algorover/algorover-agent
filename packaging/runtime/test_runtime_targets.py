import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ci_stage_runtime as stage
from runtime_targets import target_recipe, target_platform
from slim_prefix import _site_packages


class RuntimeTargetTests(unittest.TestCase):
    def test_newer_minor_keeps_native_platform_and_selects_actual_abi(self):
        for minor in (12, 14, 15, 20):
            selected = target_recipe(f"macos-arm64-cp3{minor}")
            self.assertEqual(selected["python"]["version"], f"3.{minor}")
            self.assertEqual(selected["python"]["abi"], f"cp3{minor}")
            self.assertEqual(target_platform(selected["id"]), "macos-arm64")
        for target in ("macos-arm64-cp311", "macos-arm64-cp314t", "unknown-cp314", "../cp314"):
            with self.assertRaises(ValueError):
                target_recipe(target)

    def test_minor_selection_accepts_patch_but_exact_replay_does_not(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            python = root / "python"
            python.touch()
            identity = json.dumps({"version": "3.14.7", "prefix": str(root)})
            with patch.object(stage, "run", return_value=identity):
                self.assertEqual(stage.supplied_managed_python(python, "3.14"), (python, root))
                for version in ("3.12", "3.14.6"):
                    with self.assertRaises(SystemExit):
                        stage.supplied_managed_python(python, version)

    def test_missing_lock_does_not_fall_back_to_cp312(self):
        with self.assertRaisesRegex(SystemExit, "macos-arm64-cp320"):
            stage.reviewed_dependency_lock("live", "macos-arm64-cp320")
        self.assertTrue(stage.reviewed_dependency_lock("live", "macos-arm64-cp312").is_file())
        with self.assertRaisesRegex(SystemExit, "research/macos-arm64-cp312"):
            stage.reviewed_dependency_lock("research", "macos-arm64-cp312")

    def test_slimming_finds_newer_prefix_and_rejects_ambiguous_layout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            selected = root / "lib/python3.14/site-packages"
            selected.mkdir(parents=True)
            self.assertEqual(_site_packages(root), selected)
            (root / "lib/python3.12/site-packages").mkdir(parents=True)
            with self.assertRaises(SystemExit):
                _site_packages(root)
