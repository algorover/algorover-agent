from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts.dev import check_python_compatibility as target


class PythonCompatibilityProbeTests(unittest.TestCase):
    @staticmethod
    def make_project(root: Path, relative: str = "project") -> Path:
        project = root / relative
        (project / "src").mkdir(parents=True)
        (project / "pyproject.toml").write_text(
            '[project]\nname = "fixture"\nrequires-python = ">=3.12"\n',
            encoding="utf-8",
        )
        return project

    def test_project_roots_adds_default_sibling(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            product = self.make_project(root, "product")
            sibling = self.make_project(root, "algorover-backtest-core")
            with (
                patch.object(target, "ROOT", root),
                patch.object(target, "PRODUCT_PROJECTS", ("product",)),
                patch.object(target, "backtest_core_root", return_value=sibling),
            ):
                self.assertEqual(target.project_roots(), (product, sibling))

    def test_project_roots_honors_resolver_override(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            product = self.make_project(root, "product")
            override = self.make_project(root, "custom-core")
            with (
                patch.object(target, "ROOT", root),
                patch.object(target, "PRODUCT_PROJECTS", ("product",)),
                patch.object(target, "backtest_core_root", return_value=override) as resolver,
            ):
                self.assertEqual(target.project_roots(), (product, override))
            resolver.assert_called_once_with()

    def test_project_roots_propagates_invalid_sibling_error(self) -> None:
        with patch.object(target, "backtest_core_root", side_effect=SystemExit("invalid sibling")):
            with self.assertRaisesRegex(SystemExit, "invalid sibling"):
                target.project_roots()

    def test_project_roots_deduplicates_core_already_in_product_roots(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            core = self.make_project(root, "core")
            with (
                patch.object(target, "ROOT", root),
                patch.object(target, "PRODUCT_PROJECTS", ("core",)),
                patch.object(target, "backtest_core_root", return_value=core),
            ):
                self.assertEqual(target.project_roots(), (core,))

    def test_newer_python_reaches_tests_and_propagates_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            (project / "src").mkdir(parents=True)
            (project / "pyproject.toml").write_text(
                '[project]\nrequires-python = ">=3.12"\n', encoding="utf-8",
            )
            (project / "src/module.py").write_text("value = 1\n", encoding="utf-8")
            generated = project / "src/ui_assets"
            generated.mkdir()
            (generated / "ignored.py").write_text("not python syntax!", encoding="utf-8")
            with (
                patch.object(target, "ROOT", root),
                patch.object(target, "PRODUCT_PROJECTS", ("project",)),
                patch.object(target, "backtest_core_root", return_value=project),
                patch.object(target.sys, "version_info", (3, 99)),
                patch.dict(os.environ, {"ALGOROVER_TOKEN": "fixture", "PYTHONHOME": "invalid"}),
                patch.object(target.subprocess, "run", return_value=subprocess.CompletedProcess([], 7)) as run,
            ):
                self.assertEqual(target.main(), 7)
            command = run.call_args.args[0]
            self.assertEqual(command[1:5], ["-S", "-B", "-m", "unittest"])
            environment = run.call_args.kwargs["env"]
            self.assertNotIn("ALGOROVER_TOKEN", environment)
            self.assertNotIn("PYTHONHOME", environment)
            self.assertFalse(Path(environment["ALGOROVER_HOME"]).parent.exists())
            self.assertFalse((project / "src/__pycache__").exists())

    def test_syntax_failure_stops_before_behavior_tests(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "src").mkdir()
            (root / "pyproject.toml").write_text(
                '[project]\nrequires-python = ">=3.12"\n', encoding="utf-8",
            )
            (root / "src/module.py").write_text("invalid python!", encoding="utf-8")
            with (
                patch.object(target, "ROOT", root),
                patch.object(target, "PRODUCT_PROJECTS", (".",)),
                patch.object(target, "backtest_core_root", return_value=root),
                patch.object(target.subprocess, "run") as run,
            ):
                with self.assertRaises(SyntaxError):
                    target.main()
            run.assert_not_called()

    def test_python_below_minimum_stops_before_tests(self) -> None:
        with (
            patch.object(target.sys, "version_info", (3, 11)),
            patch.object(target.subprocess, "run") as run,
        ):
            with self.assertRaisesRegex(SystemExit, ">=3.12"):
                target.main()
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
