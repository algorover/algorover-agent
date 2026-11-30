from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from packaging.clean_old_versions import (
    Plan, apply, build_cache_removals, delivery_removals, nautilus_wheel_removals, runtime_removals,
)
from packaging.platform_build_home import _output_token


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


class CleanOldVersionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_delivery_keeps_only_channel_versions(self) -> None:
        delivery = self.root / "delivery"
        write_json(delivery / "repository/live/channels/production.json", {
            "bootstrap": {"version": "0.0.7"},
            "targets": [
                {"os": "windows", "arch": "amd64", "release_version": "0.0.7"},
                {"os": "macos", "arch": "arm64", "release_version": "0.0.6"},
            ],
        })
        for relative in (
            "repository/live/releases/0.0.7/windows-amd64/runtime.zip",
            "repository/live/releases/0.0.6/macos-arm64/RUNTIME.json",
            "repository/live/releases/0.0.5/windows-amd64/runtime.zip",
            "repository/live/releases/0.0.4/macos-arm64/RUNTIME.json",
            "repository/live/bootstrap/0.0.7/bootstrap.mjs",
            "repository/live/bootstrap/0.0.5/bootstrap.mjs",
            "plugin-artifacts/algorover-live-0.0.7.zip",
            "plugin-artifacts/algorover-live-0.0.5.zip",
        ):
            path = delivery / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
        write_json(delivery / "build-report.json", {"plugins": [{"archive": str(delivery / "plugin-artifacts/algorover-live-0.0.7.zip")}]})
        plan = Plan()
        delivery_removals(delivery, plan)
        removed = {path.relative_to(delivery).as_posix() for path in plan.remove}
        self.assertEqual(removed, {
            "repository/live/releases/0.0.5",
            "repository/live/releases/0.0.4",
            "repository/live/bootstrap/0.0.5",
            "plugin-artifacts/algorover-live-0.0.5.zip",
        })
        apply(plan.remove, execute=False)
        self.assertTrue((delivery / "repository/live/releases/0.0.5/windows-amd64/runtime.zip").is_file())
        apply(plan.remove, execute=True)
        self.assertTrue((delivery / "repository/live/releases/0.0.7/windows-amd64/runtime.zip").is_file())
        self.assertTrue((delivery / "repository/live/releases/0.0.6/macos-arm64/RUNTIME.json").is_file())
        self.assertFalse((delivery / "repository/live/releases/0.0.5").exists())
        self.assertFalse((delivery / "plugin-artifacts/algorover-live-0.0.5.zip").exists())

    def test_runtime_keeps_current_release_and_current_stage_only(self) -> None:
        home = self.root / "home"
        current = "a" * 64
        previous = "b" * 64
        write_json(home / "runtime/current.json", {"current_runtime_id": f"sha256:{current}", "previous_runtime_id": f"sha256:{previous}"})
        write_json(home / "plugins/current-live.json", {"current_stage_id": f"sha256:{current}", "previous_stage_id": f"sha256:{previous}"})
        for name in (current[:16], previous[:16], ".candidate-old"):
            (home / "runtime/releases" / name / "RUNTIME.json").parent.mkdir(parents=True)
            (home / "runtime/releases" / name / "RUNTIME.json").write_text("{}", encoding="utf-8")
        for name in (current, previous):
            (home / "plugins/stages" / name).mkdir(parents=True)
            (home / "plugins/stages" / name / "STAGED.json").write_text("{}", encoding="utf-8")
        (home / "runtime/prepared/releases/old").mkdir(parents=True)
        (home / "downloads/partial.bin").parent.mkdir(parents=True)
        (home / "downloads/partial.bin").write_bytes(b"x")
        plan = Plan()
        runtime_removals(home, plan)
        removed = {path.name for path in plan.remove}
        self.assertEqual(removed, {previous[:16], ".candidate-old", previous, "old", "partial.bin"})
        apply(plan.remove, execute=True)
        self.assertTrue((home / "runtime/releases" / current[:16]).is_dir())
        self.assertTrue((home / "plugins/stages" / current).is_dir())
        self.assertFalse((home / "plugins/stages" / previous).exists())

    def test_missing_current_release_is_not_deleted_around(self) -> None:
        home = self.root / "home"
        write_json(home / "runtime/current.json", {"current_runtime_id": "sha256:" + "c" * 64})
        (home / "runtime/releases" / ("d" * 16)).mkdir(parents=True)
        plan = Plan()
        runtime_removals(home, plan)
        self.assertEqual(plan.remove, [])
        self.assertTrue(plan.skipped)

    def test_build_cache_removes_empty_and_stale_tokens(self) -> None:
        cache = self.root / "strategy-agent-build" / "live"
        current_output = self.root / "dist/runtime-artifacts/live/windows-amd64-cp312"
        current_output.mkdir(parents=True)
        token = _output_token(current_output)
        (cache / token / ".build" / "keep.txt").parent.mkdir(parents=True)
        (cache / token / ".build" / "keep.txt").write_text("keep", encoding="utf-8")
        (cache / "0123abcd").mkdir(parents=True)
        stale = cache / "89abcdef"
        (stale / ".build" / "old.txt").parent.mkdir(parents=True)
        (stale / ".build" / "old.txt").write_text("old", encoding="utf-8")
        plan = Plan()
        # The drive cache is derived from the workspace drive, so exercise the selector directly.
        from packaging import clean_old_versions
        original = clean_old_versions._drive_build_directory
        clean_old_versions._drive_build_directory = lambda workspace: self.root / "strategy-agent-build"
        try:
            build_cache_removals(self.root, plan)
        finally:
            clean_old_versions._drive_build_directory = original
        self.assertEqual({path.name for path in plan.remove}, {"0123abcd", "89abcdef"})


    def test_old_nautilus_wheels_go_but_pinned_versions_and_tracked_metadata_stay(self) -> None:
        root = self.root / "checkout"
        wheels = root / "vendor/wheels/nautilus_trader"

        def write(relative: str, text: str = "x") -> None:
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

        def git(*arguments: str) -> None:
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *arguments], cwd=root,
                           check=True, capture_output=True)

        write("vendor/nautilus_trader/VERSION", "1.0.1\n")
        write("vendor/wheels/nautilus_trader/1.0.0/manifest.json")  # tracked audit metadata
        root.mkdir(exist_ok=True)
        git("init", "-q", "-b", "old")
        git("add", "-A")
        git("commit", "-q", "-m", "old")
        write("vendor/nautilus_trader/VERSION", "1.0.3\n")
        git("checkout", "-q", "-b", "work")
        git("commit", "-q", "-am", "work")
        write("vendor/nautilus_trader/VERSION", "1.0.4\n")  # uncommitted working tree pin
        for version in ("1.0.0", "1.0.1", "1.0.2", "1.0.3", "1.0.4"):
            write(f"vendor/wheels/nautilus_trader/{version}/nautilus_trader-{version}.whl")

        plan = Plan()
        nautilus_wheel_removals(root, plan)

        self.assertEqual(sorted(plan.remove), sorted([
            wheels / "1.0.0/nautilus_trader-1.0.0.whl",
            wheels / "1.0.2",
        ]))


if __name__ == "__main__":
    unittest.main()
