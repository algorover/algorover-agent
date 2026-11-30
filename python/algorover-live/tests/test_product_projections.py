"""Display projections of installed strategies and saved runs (browser operations)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from algorover.services.backtests import run_detail
from algorover.services.install import strategy_content, strategy_records


class ProductProjectionTests(unittest.TestCase):
    def test_strategy_records_keep_projection_shape(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "strategies" / "alpha"
            (root / "configs").mkdir(parents=True)
            (root / ".marketplace.json").write_text(json.dumps({"slug": "alpha"}), encoding="utf-8")
            (root / "marketplace.json").write_text(json.dumps({
                "name": "Alpha",
                "risk_profile": "balanced",
                "benchmark": {"evidence": {
                    "benchmark_start": "2025-01-01T00:00:00Z",
                    "benchmark_end": "2026-01-01T00:00:00Z",
                    "annualized_return_pct": -2.5,
                    "max_drawdown_pct": 0,
                    "sharpe": -1,
                }},
            }), encoding="utf-8")
            (root / "configs" / "default.json").write_text(json.dumps({"backtest": {"venues": {"BINANCE": {}}}}), encoding="utf-8")
            records = strategy_records(root.parent, "en")
        self.assertEqual(records[0]["name"], "alpha")
        self.assertEqual(records[0]["risk_profile"], "balanced")
        self.assertIn("presets", records[0])
        self.assertIn("venue_model", records[0])
        self.assertEqual(records[0]["publisher_backtest"], {
            "period": {"start": "2025-01-01T00:00:00Z", "end": "2026-01-01T00:00:00Z"},
            "metrics": {"annualized_return_pct": -2.5, "max_drawdown_pct": 0, "sharpe": -1},
        })
        self.assertFalse((root / "runs").exists())

    def test_strategy_records_reject_invalid_or_incomplete_publisher_backtests(self) -> None:
        invalid_evidence = [
            {},
            {
                "benchmark_start": "not-a-date",
                "benchmark_end": "2026-01-01T00:00:00Z",
                "annualized_return_pct": 1,
                "max_drawdown_pct": 2,
                "sharpe": 3,
            },
            {
                "benchmark_start": "2025-01-01T00:00:00Z",
                "benchmark_end": "2026-01-01T00:00:00Z",
                "annualized_return_pct": float("nan"),
                "max_drawdown_pct": 2,
                "sharpe": 3,
            },
            {
                "benchmark_start": "2025-01-01T00:00:00Z",
                "benchmark_end": "2026-01-01T00:00:00Z",
                "annualized_return_pct": True,
                "max_drawdown_pct": 2,
                "sharpe": 3,
            },
        ]
        for index, evidence in enumerate(invalid_evidence):
            with self.subTest(index=index), tempfile.TemporaryDirectory() as temporary:
                package = Path(temporary) / "strategies" / "alpha"
                (package / "configs").mkdir(parents=True)
                (package / "marketplace.json").write_text(
                    json.dumps({"name": "Alpha", "benchmark": {"evidence": evidence}}),
                    encoding="utf-8",
                )
                records = strategy_records(package.parent, "en")
                self.assertIsNone(records[0]["publisher_backtest"])
                self.assertFalse((package / "runs").exists())

    def test_run_detail_projection_contains_files_and_status_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "run-00001"
            directory.mkdir()
            assumptions = [{"venue": "DYDX", "from_currency": "USD", "to_currency": "USDC", "rate": 1.0}]
            (directory / "run.json").write_text(json.dumps({"mode": "backtest", "settlement_exchange_rate_assumptions": assumptions}), encoding="utf-8")
            (directory / "timeseries.json").write_text("[]", encoding="utf-8")
            (directory / "market_timeseries.json").write_text(json.dumps({"markets": []}), encoding="utf-8")
            record = run_detail(directory, "run-00001")
        self.assertEqual(record["run_id"], "run-00001")
        self.assertEqual(record["status"], "COMPLETE")
        self.assertEqual(record["positions"], [])
        self.assertEqual(record["settlement_exchange_rate_assumptions"], assumptions)
        self.assertNotIn("fills", record)  # paged by backtest.result.fills
        self.assertEqual(record["artifacts"]["png"], False)

    def test_installed_strategy_content_uses_field_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory)
            (package / "marketplace.json").write_text(json.dumps({
                "name": "English name",
                "summary": "English summary",
                "description": "English description",
                "risk_profile": "balanced",
                "capacity": {"usd": 125000},
                "markets": {"assets": ["HYPE"]},
                "translations": {"zh-CN": {"name": "中文名称"}},
            }), encoding="utf-8")
            # The assets are what the default preset trades, not what the manifest says.
            (package / "configs").mkdir()
            (package / "configs" / "default.json").write_text(json.dumps({"backtest": {"venues": {}, "markets": [
                {"instrument_id": f"{base}USDT-PERP.BINANCE", "bar_type": f"{base}USDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                 "venue": "BINANCE", "data_type": "bars"} for base in ("BTC", "ETH")]}}), encoding="utf-8")
            content = strategy_content(package, "stable_name", "zh-CN")
            self.assertEqual(content["display_name"], "中文名称")
            self.assertEqual(content["summary"], "English summary")
            self.assertEqual(content["content_locale"], "zh-CN")
            self.assertEqual(content["risk_profile"], "balanced")
            self.assertEqual(content["capacity_usd"], 125000)
            self.assertEqual(content["assets"], ["BTC", "ETH"])
            self.assertEqual(strategy_content(package, "stable_name", "ko")["content_locale"], "en")

    def test_installed_strategy_content_rejects_oversized_translations(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory)
            (package / "marketplace.json").write_text(json.dumps({
                "name": "English name",
                "summary": "English summary",
                "translations": {"ko": {"name": "가" * (64 * 1024)}},
            }), encoding="utf-8")
            content = strategy_content(package, "stable_name", "ko")
            self.assertEqual(content["display_name"], "English name")
            self.assertEqual(content["content_locale"], "en")


if __name__ == "__main__":
    unittest.main()
