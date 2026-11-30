from __future__ import annotations

from copy import deepcopy
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from packaging.build_delivery import selected_plugin_archives
from packaging.marketplace_sync import managed_path, merge_records


ROOT = Path(__file__).resolve().parents[1]


class IndependentPublicationTests(unittest.TestCase):
    def test_record_update_preserves_the_unselected_record(self) -> None:
        previous = [
            {"product": "live", "version": "0.0.1"},
            {"product": "other", "version": "0.0.1"},
        ]
        original = deepcopy(previous)
        updated = {"product": "live", "version": "0.0.2"}
        merged = merge_records(previous, [updated], "product")
        self.assertEqual(merged, [updated, original[1]])
        self.assertEqual(previous, original)
        self.assertEqual(merge_records(merged, [updated], "product"), merged)

    def test_records_can_be_added_in_either_order(self) -> None:
        live = {"name": "algorover", "source": "./plugins/claude/algorover"}
        community = {"name": "community-plugin", "source": "./plugins/claude/community-plugin"}
        self.assertEqual(merge_records([community], [live], "name"), [live, community])
        self.assertEqual(merge_records([live], [community], "name"), [live, community])
        self.assertEqual(merge_records([], [community], "name"), [community])

    def test_unmanaged_catalog_entries_are_preserved(self) -> None:
        # Use the actual directory names to verify the merge replaces only the selected entries.
        entries = [{"name": path.name} for path in sorted((ROOT / "plugins").iterdir()) if path.is_dir()]
        update = {"name": "algorover-live", "source": "./plugins/codex/algorover"}
        merged = merge_records(entries, [update], "name")
        self.assertEqual({entry["name"] for entry in merged}, {entry["name"] for entry in entries})
        self.assertIn(update, merged)

    def test_duplicate_or_invalid_records_are_rejected(self) -> None:
        for group in ([{"name": "algorover"}, {"name": "algorover"}], [{}], [None], {"name": "algorover"}):
            with self.subTest(group=group), self.assertRaisesRegex(ValueError, "marketplace"):
                merge_records([], group, "name")

    def test_selection_rejects_empty_or_excess_inputs_before_reading_files(self) -> None:
        for paths in ([], [ROOT / "README.md"] * 2):
            with self.subTest(paths=paths), self.assertRaisesRegex(ValueError, "one reviewed product ZIP"):
                selected_plugin_archives(paths)

    def test_managed_paths_reject_escape_and_symbolic_link_parents(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.assertRaisesRegex(ValueError, "inside"):
                managed_path(root, "../README.md")
            with self.assertRaisesRegex(ValueError, "inside"):
                managed_path(root, str(ROOT / "README.md"))
            (root / "plugins").symlink_to(ROOT / "plugins", target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "symlink"):
                managed_path(root, "plugins/codex/algorover")

    def test_git_failure_displays_the_original_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result = subprocess.run(
                [sys.executable, "-S", "-c", "import sys; from packaging.marketplace_sync import git; git('clone', '--quiet', sys.argv[1], sys.argv[2])", str(root / "missing.git"), str(root / "repository")],
                cwd=ROOT, env={**os.environ, "GIT_ALLOW_PROTOCOL": "file", "LC_ALL": "C"},
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("fatal: repository", result.stderr)
            self.assertIn("does not exist", result.stderr)


if __name__ == "__main__":
    unittest.main()
