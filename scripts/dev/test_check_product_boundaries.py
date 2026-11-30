from __future__ import annotations

from pathlib import Path
import tempfile
import textwrap
import unittest

from scripts.dev.check_product_boundaries import check, host_imports


def _write(root: Path, relative: str, source: str) -> None:
    path = root / "src" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source), encoding="utf-8")


class ProductBoundaryCheckTests(unittest.TestCase):
    def run_check(self, files: dict[str, str]):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for relative, source in files.items():
                _write(root, relative, source)
            return check(root, source_roots=("src",))

    def test_clean_closure_passes(self) -> None:
        report = self.run_check({
            "algorover/__init__.py": "",
            "algorover/runtime_operations.py": "from algorover.services import helper\n",
            "algorover/services/__init__.py": "",
            "algorover/services/helper.py": "import os\nVALUE = os.environ.get('X')\n",
        })
        self.assertEqual(report.violations, [])
        self.assertIn("algorover.services.helper", report.closure)

    def test_global_writes_are_reported_even_inside_functions(self) -> None:
        report = self.run_check({
            "algorover/__init__.py": "",
            "algorover/runtime_operations.py": "def f():\n    from algorover import writer\n",
            "algorover/writer.py": """
                import os, sys
                from os import environ as env
                def f():
                    os.environ["A"] = "1"
                    env.update(B="2")
                    del os.environ["C"]
                    os.chdir("/")
                    sys.path.insert(0, "x")
                    sys.path[:] = []
                    os.putenv("D", "4")
            """,
        })
        messages = [item.split(": ", 1)[1] for item in report.violations]
        self.assertEqual(messages.count("writes os.environ"), 3)
        self.assertEqual(messages.count("modifies sys.path"), 2)
        self.assertIn("changes the working directory", messages)
        self.assertIn("writes the process environment", messages)

    def test_subprocess_only_modules_are_reported_through_lazy_and_relative_imports(self) -> None:
        report = self.run_check({
            "algorover/__init__.py": "",
            "algorover/runtime_operations.py": "from . import middle\n",
            "algorover/middle.py": "def f():\n    from algorover.strategies.discovery import resolve_strategy\n",
            "algorover/strategies/__init__.py": "",
            "algorover/strategies/discovery.py": "import nautilus_trader\n",
        })
        self.assertEqual(len(report.violations), 1)
        self.assertIn("algorover.strategies.discovery", report.violations[0])

    def test_backtest_core_subprocess_modules_are_reported(self) -> None:
        report = self.run_check({
            "algorover/__init__.py": "",
            "algorover/runtime_operations.py": "def run():\n    from algorover_backtest_core.discovery import find\n",
            "algorover_backtest_core/__init__.py": "",
            "algorover_backtest_core/discovery.py": "import nautilus_trader\n",
        })
        self.assertEqual(report.violations,
                         ["src/algorover/runtime_operations.py:2: imports subprocess-only module algorover_backtest_core.discovery"])

    def test_type_checking_imports_are_ignored(self) -> None:
        report = self.run_check({
            "algorover/__init__.py": "",
            "algorover/runtime_operations.py": """
                from typing import TYPE_CHECKING
                if TYPE_CHECKING:
                    from nautilus_trader.model import Bar
            """,
        })
        self.assertEqual(report.violations, [])

    def test_host_import_below_the_host_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            live = root / "python/algorover-live/src/algorover"
            core = root / "python/algorover-core/src/algorover_core"
            live.mkdir(parents=True)
            core.mkdir(parents=True)
            (live / "clean.py").write_text("import algorover_core\n", encoding="utf-8")
            (live / "lazy.py").write_text("def f():\n    from algorover_runtime_host.composition import x\n", encoding="utf-8")
            (core / "top.py").write_text("import algorover_runtime_host\n", encoding="utf-8")
            found = host_imports(root)
        self.assertEqual(len(found), 2)
        self.assertTrue(any("lazy.py:2" in item for item in found))
        self.assertTrue(any("top.py:1" in item for item in found))


if __name__ == "__main__":
    unittest.main()
