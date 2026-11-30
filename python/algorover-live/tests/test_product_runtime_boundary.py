"""Nautilus-free product paths: the CLI parser, identity modules and the local-state
operations the browser uses (docs/architecture/design/02 section 5)."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import ModuleType
import unittest

from algorover.identity import client, credential_store, dashboard_login, installation_outbox, session
from algorover.services.backtests import prepare_backtest

PRODUCT_ROOT = Path(__file__).resolve().parents[1]
ACCOUNT = "d" * 64
NATIVE = ("algorover.strategies.discovery", "algorover.strategies.presets", "algorover.venues.environment",
          "algorover.backtesting", "algorover.trading_engine", "nautilus_trader")


def module_path(module: ModuleType) -> Path:
    path = module.__file__
    if not isinstance(path, str):
        raise AssertionError(f"module has no source path: {module.__name__}")
    return Path(path)


def _environment(**extra: str) -> dict[str, str]:
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join(filter(None, (
        str(PRODUCT_ROOT / "src"), str(PRODUCT_ROOT.parent / "algorover-core" / "src"), os.environ.get("PYTHONPATH"))))
    environment.update(extra)
    return environment


class ProductRuntimeBoundaryTests(unittest.TestCase):
    def test_identity_modules_do_not_import_native_code_or_the_facade(self) -> None:
        for module in (client, credential_store, dashboard_login, installation_outbox, session):
            with self.subTest(module=module.__name__):
                tree = ast.parse(module_path(module).read_text(encoding="utf-8"))
                imports = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
                imports |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
                self.assertNotIn("algorover.identity.facade", imports)
                self.assertFalse({name for name in imports if name == "nautilus_trader" or name.startswith("nautilus_trader.")})

    def test_cli_parser_loads_without_native_packages(self) -> None:
        completed = subprocess.run(
            [sys.executable, "-c", "import sys; from algorover.cli import build_parser; "
             "assert 'nautilus_trader' not in sys.modules; print(build_parser().prog)"],
            capture_output=True, text=True, env=_environment(), check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "algorover")

    def test_python_m_cli_executes_the_public_entry_point(self) -> None:
        completed = subprocess.run([sys.executable, "-m", "algorover.cli", "--help"],
                                   capture_output=True, text=True, env=_environment(), check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("usage: algorover", completed.stdout)
        self.assertIn("Open the local AlgoRover dashboard", completed.stdout)

    def test_browser_local_state_operations_load_without_native_packages(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            strategies = state / "accounts" / ACCOUNT / "strategies"
            strategy = strategies / "sample_strategy"
            run = strategy / "runs" / "run-0001"
            (strategy / "configs").mkdir(parents=True)
            run.mkdir(parents=True)
            (strategy / "configs" / "default.json").write_text("{}", encoding="utf-8")
            (strategy / "marketplace.json").write_text(json.dumps({
                "name": "Sample Strategy", "summary": "Summary", "risk_profile": "balanced", "markets": {"assets": ["BTC"]},
            }), encoding="utf-8")
            (strategy / ".marketplace.json").write_text(json.dumps({"slug": "sample-strategy", "version": "1.0.0"}), encoding="utf-8")
            (run / "run.json").write_text(json.dumps({"mode": "backtest", "strategy": {"name": "sample_strategy"}}), encoding="utf-8")
            (run / "market_timeseries.json").write_text(json.dumps({
                "markets": [{"instrument_id": "BTC-USDT.OKX", "series": []}]}), encoding="utf-8")
            (strategies / "delete_me").mkdir()
            script = (
                "import json, sys\n"
                "from pathlib import Path\n"
                "from algorover.runtime_operations import LiveRuntimeOperations\n"
                "class Inspection:\n"
                "    timeout_seconds = 1.0\n"
                "    def adapters(self, *, wait=None): return []\n"
                "    def prewarm_adapters(self): pass\n"
                f"operations = LiveRuntimeOperations(Path({str(state)!r}), runtime_id='sha256:' + '9' * 64,\n"
                f"                                   inspection=Inspection(), account_owner=lambda: {ACCOUNT!r})\n"
                "run = lambda op, args: operations.execute(op, args).output\n"
                "result = {'strategies': run('strategy.installed.view', {'locale': 'en'})['strategies'],\n"
                "          'runs': run('backtest.result.browse', {'limit': 10})['runs'],\n"
                "          'detail': run('backtest.result.view', {'run_ref': 'run-0001'})['run'],\n"
                "          'removed': run('strategy.uninstall', {'strategy': 'delete_me'})}\n"
                f"loaded = sorted(name for name in sys.modules if any(name == item or name.startswith(item + '.') for item in {NATIVE!r}))\n"
                "assert not loaded, loaded\n"
                "print(json.dumps(result))\n"
            )
            completed = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                                       env=_environment(ALGOROVER_HOME=str(state)), check=False)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            result = json.loads(completed.stdout)
            self.assertEqual(sorted(item["name"] for item in result["strategies"]), ["delete_me", "sample_strategy"])
            sample = next(item for item in result["strategies"] if item["name"] == "sample_strategy")
            self.assertEqual(sample["presets"], ["default"])
            self.assertEqual(result["runs"][0]["run_id"], "run-0001")
            self.assertEqual(result["runs"][0]["status"], "COMPLETE")
            self.assertEqual(result["detail"]["market_timeseries"]["markets"][0]["instrument_id"], "BTC-USDT.OKX")
            self.assertEqual(result["removed"], {"strategy": "delete_me", "removed": True})
            self.assertFalse((strategies / "delete_me").exists())

    def test_backtest_preparation_keeps_shorter_period_and_caps_longer_period(self) -> None:
        for days, expected in ((30, 30), (365, 90)):
            with self.subTest(days=days), tempfile.TemporaryDirectory() as directory:
                configs = Path(directory) / "sample" / "configs"
                configs.mkdir(parents=True)
                (configs / "default.json").write_text(json.dumps({"backtest": {"days": days}}), encoding="utf-8")
                result = prepare_backtest(Path(directory), {"strategy": "sample", "preset": "default"})
            self.assertEqual(datetime.fromisoformat(result["end"]) - datetime.fromisoformat(result["start"]),
                             timedelta(days=expected))

    def test_invalid_run_does_not_hide_valid_runs(self) -> None:
        from algorover.services.backtests import run_records

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "sample" / "runs"
            valid, invalid = root / "valid", root / "invalid"
            valid.mkdir(parents=True)
            invalid.mkdir()
            (valid / "run.json").write_text(json.dumps({"mode": "backtest"}), encoding="utf-8")
            (invalid / "run.json").write_text("[]", encoding="utf-8")
            records = run_records([valid, invalid])
        self.assertEqual([record["run_id"] for record in records], ["valid"])


if __name__ == "__main__":
    unittest.main()
