from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import shutil
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from algorover_backtest_core import runner
from algorover_backtest_core.discovery import StrategyDescriptor
from algorover_backtest_core.models import BacktestRequest, MarketRequest, VenueRequest
from algorover_backtest_core.metrics import annualized_return_pct
from algorover_backtest_core.presets import public_adapter_options
from algorover_backtest_core.runner import _prepare_fee_override_catalog
from algorover_backtest_core.runner import _temporary_catalog_path
from algorover_backtest_core.runner import validate_request


class SharedCoreTests(unittest.TestCase):
    def test_windows_fee_catalog_uses_a_short_temporary_root(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            run_dir = root / "accounts" / ("a" * 64) / "strategies" / "pelican" / "runs" / "run"

            (root / "short").mkdir()
            real_mkdtemp = runner.tempfile.mkdtemp
            with (
                patch.object(runner, "os", SimpleNamespace(name="nt")),
                patch.object(
                    runner.tempfile,
                    "mkdtemp",
                    side_effect=lambda *, prefix: real_mkdtemp(prefix=prefix, dir=root / "short"),
                ),
            ):
                catalog = _temporary_catalog_path(run_dir)
                self.assertEqual(catalog.parent, root / "short")
                self.assertTrue(catalog.name.startswith("epc-"))
                self.assertNotIn(run_dir, catalog.parents)
                (catalog / "marker").write_text("temporary", encoding="utf-8")
                created = catalog
            runner.shutil.rmtree(created)
            self.assertFalse(created.exists())

    def test_posix_fee_catalog_remains_run_local(self) -> None:
        with TemporaryDirectory() as temp:
            run_dir = Path(temp) / "runs" / "run"
            with patch.object(runner, "os", SimpleNamespace(name="posix")):
                catalog = _temporary_catalog_path(run_dir)
                self.assertEqual(catalog, run_dir / ".catalog")

    def test_windows_fee_catalog_is_cleaned_when_preparation_fails(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            short = root / "short"
            short.mkdir()
            request = BacktestRequest(
                strategy=StrategyDescriptor(
                    "sample", "sample:Strategy", "sample:Config", None, None,  # type: ignore[arg-type]
                ),
                markets=(MarketRequest("ETH-USDT-SWAP.OKX", "unused", "OKX"),),
                venues=(VenueRequest("OKX", maker_fee_bps=1.0),),
                start=datetime(2025, 1, 1, tzinfo=timezone.utc),
                end=datetime(2025, 1, 2, tzinfo=timezone.utc),
                parameters={},
                catalog_path=root / "catalog",
                runs_path=root / "runs",
            )
            real_mkdtemp = runner.tempfile.mkdtemp
            created: list[Path] = []

            def make_temporary(*, prefix: str) -> str:
                path = Path(real_mkdtemp(prefix=prefix, dir=short))
                created.append(path)
                return str(path)

            with (
                patch.object(runner, "os", SimpleNamespace(name="nt")),
                patch.object(runner.tempfile, "mkdtemp", side_effect=make_temporary),
                patch.object(runner, "_prepare_fee_override_catalog", side_effect=RuntimeError("copy failed")),
            ):
                with self.assertRaisesRegex(RuntimeError, "copy failed"):
                    runner.execute_local_backtest(request, run_id="run")

            self.assertEqual(len(created), 1)
            self.assertFalse(created[0].exists())

    def test_fee_override_catalog_reuses_an_existing_empty_target(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "catalog"
            instrument_file = (
                source / "data" / "crypto_perpetual" / "BTCUSDT-PERP.BINANCE" / "instrument.parquet"
            )
            instrument_file.parent.mkdir(parents=True)
            instrument_file.write_text("instrument", encoding="utf-8")
            target = root / "runs" / "demo" / ".catalog"
            target.mkdir(parents=True)

            with patch.object(runner.shutil, "rmtree", wraps=shutil.rmtree) as remove_tree:
                _prepare_fee_override_catalog(source, target, {"BTCUSDT-PERP.BINANCE"})

            copied = target / "data" / "crypto_perpetual" / "BTCUSDT-PERP.BINANCE" / "instrument.parquet"
            self.assertEqual(copied.read_text(encoding="utf-8"), "instrument")
            remove_tree.assert_not_called()

    def test_annualized_return_uses_compound_growth(self) -> None:
        start = datetime(2024, 1, 1, tzinfo=timezone.utc)
        end = datetime(2024, 1, 1, tzinfo=timezone.utc) + timedelta(days=365.2425 / 2)
        self.assertAlmostEqual(annualized_return_pct(10, start, end), 21, places=10)

    def test_root_and_local_mcp_import_without_native_runtime(self) -> None:
        source_root = Path(__file__).parents[1] / "src"
        code = """
import importlib.abc
import sys

class BlockNautilus(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "nautilus_trader" or fullname.startswith("nautilus_trader."):
            raise ModuleNotFoundError(fullname)
        return None

sys.meta_path.insert(0, BlockNautilus())
import algorover_core
"""
        subprocess.run(
            [sys.executable, "-c", code],
            check=True,
            env={"PYTHONPATH": str(source_root)},
        )

    def test_public_options_remove_credentials(self) -> None:
        self.assertEqual(
            public_adapter_options({"account_type": "MARGIN", "api_secret": "x", "token": "y"}),
            {"account_type": "MARGIN"},
        )

    def test_local_request_rejects_non_bar_data_without_touching_catalog(self) -> None:
        with TemporaryDirectory() as temp:
            request = BacktestRequest(
                strategy=None,  # type: ignore[arg-type]
                markets=(MarketRequest("ETHUSDT-PERP.BINANCE", "unused", "BINANCE", "trades"),),
                venues=(VenueRequest("BINANCE"),),
                start=datetime(2025, 1, 1, tzinfo=timezone.utc),
                end=datetime(2025, 1, 2, tzinfo=timezone.utc),
                parameters={}, catalog_path=Path(temp) / "catalog", runs_path=Path(temp) / "runs",
            )
            with self.assertRaisesRegex(ValueError, "requires bar markets"):
                validate_request(request)

    @unittest.skipIf(os.name == "nt", "POSIX symlink behavior")
    def test_fee_override_catalog_copies_instruments_and_symlinks_bars(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "catalog"
            bar_file = source / "data" / "bar" / "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL" / "a.parquet"
            instrument_file = (
                source / "data" / "crypto_perpetual" / "BTCUSDT-PERP.BINANCE" / "instrument.parquet"
            )
            bar_file.parent.mkdir(parents=True)
            instrument_file.parent.mkdir(parents=True)
            bar_file.write_text("bars", encoding="utf-8")
            instrument_file.write_text("instrument", encoding="utf-8")
            # Extra instrument must not be copied when unused.
            other = source / "data" / "crypto_perpetual" / "ETHUSDT-PERP.BINANCE" / "instrument.parquet"
            other.parent.mkdir(parents=True)
            other.write_text("other", encoding="utf-8")

            target = root / "runs" / "demo" / ".catalog"
            _prepare_fee_override_catalog(source, target, {"BTCUSDT-PERP.BINANCE"})

            bar_link = target / "data" / "bar"
            copied = (
                target / "data" / "crypto_perpetual" / "BTCUSDT-PERP.BINANCE" / "instrument.parquet"
            )
            self.assertTrue(bar_link.is_symlink())
            self.assertEqual(bar_link.resolve(), (source / "data" / "bar").resolve())
            self.assertTrue(copied.is_file())
            self.assertFalse(copied.is_symlink())
            self.assertEqual(copied.read_text(encoding="utf-8"), "instrument")
            self.assertFalse(
                (target / "data" / "crypto_perpetual" / "ETHUSDT-PERP.BINANCE").exists()
            )
            # Mutating the copy must not touch the shared catalog instrument.
            copied.write_text("mutated", encoding="utf-8")
            self.assertEqual(instrument_file.read_text(encoding="utf-8"), "instrument")

    @unittest.skipUnless(os.name == "nt", "Windows junction behavior")
    def test_fee_override_catalog_joins_bars_on_windows_without_symlink_privileges(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "catalog"
            bar_file = source / "data" / "bar" / "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL" / "a.parquet"
            instrument_file = source / "data" / "crypto_perpetual" / "BTCUSDT-PERP.BINANCE" / "instrument.parquet"
            bar_file.parent.mkdir(parents=True); instrument_file.parent.mkdir(parents=True)
            bar_file.write_text("bars", encoding="utf-8"); instrument_file.write_text("instrument", encoding="utf-8")
            target = root / "runs" / "demo" / ".catalog"
            _prepare_fee_override_catalog(source, target, {"BTCUSDT-PERP.BINANCE"})
            bar_junction = target / "data" / "bar"
            joined_bar = bar_junction / "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL" / "a.parquet"
            self.assertTrue(os.path.isjunction(bar_junction))
            self.assertTrue(joined_bar.is_file())
            self.assertEqual(joined_bar.read_text(encoding="utf-8"), "bars")

            shutil.rmtree(target)
            self.assertFalse(target.exists())
            self.assertTrue(bar_file.is_file())
            self.assertEqual(bar_file.read_text(encoding="utf-8"), "bars")

    def test_fee_override_catalog_copies_unknown_instrument_layout(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "catalog"
            bar_file = source / "data" / "bar" / "chunk.parquet"
            instrument_file = source / "data" / "crypto_perpetual" / "all.parquet"
            bar_file.parent.mkdir(parents=True)
            instrument_file.parent.mkdir(parents=True)
            bar_file.write_text("bars", encoding="utf-8")
            instrument_file.write_text("original", encoding="utf-8")

            target = root / "runs" / "demo" / ".catalog"
            _prepare_fee_override_catalog(source, target, {"BTCUSDT-PERP.BINANCE"})

            overlay = target / "data" / "crypto_perpetual"
            copied = overlay / "all.parquet"
            self.assertFalse(overlay.is_symlink())
            self.assertTrue(copied.is_file())
            copied.write_text("mutated", encoding="utf-8")
            self.assertEqual(instrument_file.read_text(encoding="utf-8"), "original")

    def test_fee_override_catalog_rmtree_does_not_delete_shared_bars(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "catalog"
            bar_file = source / "data" / "bar" / "chunk.parquet"
            instrument_dir = source / "data" / "crypto_perpetual" / "BTCUSDT-PERP.BINANCE"
            bar_file.parent.mkdir(parents=True)
            instrument_dir.mkdir(parents=True)
            bar_file.write_text("bars", encoding="utf-8")
            (instrument_dir / "instrument.parquet").write_text("instrument", encoding="utf-8")

            target = root / "runs" / "demo" / ".catalog"
            _prepare_fee_override_catalog(source, target, {"BTCUSDT-PERP.BINANCE"})
            shutil.rmtree(target)

            self.assertFalse(target.exists())
            self.assertTrue(bar_file.exists())
            self.assertEqual(bar_file.read_text(encoding="utf-8"), "bars")
            self.assertTrue((instrument_dir / "instrument.parquet").exists())


if __name__ == "__main__":
    unittest.main()
