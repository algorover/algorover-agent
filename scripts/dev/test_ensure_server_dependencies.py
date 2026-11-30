"""Marketplace Server dependencies are installed by the local launcher, not by hand."""
from __future__ import annotations

from pathlib import Path
import json
import os
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch

from ensure_server_dependencies import dependencies_match_lock, ensure


def lock(packages: dict) -> str:
    return json.dumps({"packages": packages})


class DependencyLockTests(unittest.TestCase):
    def write_locks(self, root: Path, locked: dict, installed: dict | None) -> None:
        (root / "package-lock.json").write_text(lock(locked), encoding="utf-8")
        if installed is None:
            return
        modules = root / "node_modules"
        modules.mkdir(exist_ok=True)
        (modules / ".package-lock.json").write_text(lock(installed), encoding="utf-8")

    def test_missing_install_does_not_match(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write_locks(root, {"": {}, "node_modules/tsx": {"version": "4.20.6"}}, None)
            self.assertFalse(dependencies_match_lock(root))

    def test_optional_package_for_another_platform_may_be_absent(self) -> None:
        packages = {
            "": {},
            "node_modules/tsx": {"version": "4.20.6"},
            "node_modules/win32-only": {"version": "1.0.0", "optional": True},
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write_locks(root, packages, {"": {}, "node_modules/tsx": {"version": "4.20.6"}})
            self.assertTrue(dependencies_match_lock(root))

    def test_version_drift_or_extra_package_does_not_match(self) -> None:
        locked = {"": {}, "node_modules/tsx": {"version": "4.20.6"}}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write_locks(root, locked, {"": {}, "node_modules/tsx": {"version": "4.0.0"}})
            self.assertFalse(dependencies_match_lock(root))
            self.write_locks(root, locked, {"": {}, "node_modules/tsx": {"version": "4.20.6"}, "node_modules/extra": {"version": "1.0.0"}})
            self.assertFalse(dependencies_match_lock(root))


class EnsureTests(unittest.TestCase):
    def test_matching_install_does_not_run_npm(self) -> None:
        packages = {"": {}, "node_modules/tsx": {"version": "4.20.6"}}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "package-lock.json").write_text(lock(packages), encoding="utf-8")
            modules = root / "node_modules"
            modules.mkdir()
            (modules / ".package-lock.json").write_text(lock(packages), encoding="utf-8")
            with patch("ensure_server_dependencies.subprocess.run") as run:
                ensure(root)
            run.assert_not_called()

    def test_runs_npm_ci_when_dependencies_are_missing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "package-lock.json").write_text(lock({"": {}}), encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True), \
                 patch("ensure_server_dependencies.npm_executable", return_value="/usr/bin/npm"), \
                 patch("ensure_server_dependencies.subprocess.run", return_value=CompletedProcess(["npm", "ci"], 0)) as run:
                ensure(root)
            command, kwargs = run.call_args
            self.assertEqual(command[0], ["/usr/bin/npm", "ci"])
            self.assertEqual(kwargs["cwd"], root.resolve())
            self.assertEqual(kwargs["env"]["npm_config_replace_registry_host"], "always")

    def test_launchers_install_before_importing_tsx(self) -> None:
        dev = Path(__file__).parent
        shell = (dev / "local_debug.sh").read_text(encoding="utf-8")
        windows = (dev / "local_debug_windows.py").read_text(encoding="utf-8")
        for source in (shell, windows):
            install = source.index("ensure_server_dependencies.py")
            launch = source.index("--import")
            self.assertLess(install, launch)
            self.assertLess(launch, source.index("prepare-local-db.ts"))


if __name__ == "__main__":
    unittest.main()
