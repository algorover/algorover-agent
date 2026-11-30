"""Bar staleness monitoring never stops a node: weekly and monthly bars are watched, and a
bar without a time interval is skipped instead of failing the build."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from algorover.trading_engine.node import build as node_build


class BarIntervalTests(TestCase):
    def test_time_bars_use_nautilus_intervals(self) -> None:
        from algorover.trading_engine.node.market_view import bar_interval_seconds

        cases = {
            "BTCUSDT-PERP.BINANCE-10-SECOND-LAST-EXTERNAL": 10,
            "BTCUSDT-PERP.BINANCE-15-MINUTE-LAST-EXTERNAL": 900,
            "BTCUSDT-PERP.BINANCE-4-HOUR-LAST-EXTERNAL": 4 * 3600,
            "BTCUSDT-PERP.BINANCE-1-DAY-LAST-EXTERNAL": 86400,
            "HYPEUSDT-PERP.BINANCE-1-WEEK-LAST-EXTERNAL": 7 * 86400,
            "BTCUSDT-PERP.OKX-1-MONTH-LAST-EXTERNAL": 30 * 86400,
        }
        for bar_type, seconds in cases.items():
            with self.subTest(bar_type=bar_type):
                self.assertEqual(bar_interval_seconds(bar_type), seconds)

    def test_bars_without_time_interval_are_not_watched(self) -> None:
        from algorover.trading_engine.node.market_view import bar_interval_seconds

        for bar_type in ("BTCUSDT-PERP.BINANCE-100-TICK-LAST-INTERNAL", "not a bar type", ""):
            with self.subTest(bar_type=bar_type):
                self.assertIsNone(bar_interval_seconds(bar_type))


class DeclareMonitoringTests(TestCase):
    def setUp(self) -> None:
        from algorover.trading_engine.node.node_host import NodeSession

        self.loop = asyncio.new_event_loop()
        self.addCleanup(self.loop.close)
        self.session = NodeSession.__new__(NodeSession)
        self.session._loop = self.loop
        self.session._starting_capital = {}
        self.session._bar_intervals = {}
        self.session.blueprint = SimpleNamespace(venue="BINANCE", exec_clients={"BINANCE": object()},
                                                 client_order_id_prefix=None)
        self.session.node = SimpleNamespace(kernel=SimpleNamespace(trader=SimpleNamespace(add_strategy=Mock())))
        self.session.engine = SimpleNamespace(prepare_strategy_modules=Mock(),
            instances=SimpleNamespace(instance_failed=Mock()))

    def _instance(self, *bar_types: str) -> dict:
        markets = [{"instrument_id": "HYPEUSDT-PERP.BINANCE", "bar_type": value} for value in bar_types]
        return {
            "instance_id": "instance-1", "actual": "starting", "short_code": "abc123",
            "spec": {"mode": "demo", "instruments": ["HYPEUSDT-PERP.BINANCE"], "resume": "auto",
                     "package_digest": "digest",
                     "record": {"strategy": {"strategy_path": "sample:Strategy", "config_path": "sample:Config",
                                             "parameters": {}},
                                "venues": [{"base_currency": "USDT"}], "markets": markets}},
        }

    def _declare(self, instance: dict):
        from algorover.trading_engine.node import node_host

        with patch.object(node_build.StrategyFactory, "create", return_value=SimpleNamespace(id="Strategy-abc123")), \
             patch("algorover_backtest_core.exposure_gate.exposure_guard_from_parameters", return_value=None):
            return self.session.build._declare(instance)

    def test_weekly_and_monthly_markets_declare_and_are_watched(self) -> None:
        hour, week, month = ("HYPEUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL", "HYPEUSDT-PERP.BINANCE-1-WEEK-LAST-EXTERNAL",
                             "HYPEUSDT-PERP.BINANCE-1-MONTH-LAST-EXTERNAL")
        declared = self._declare(self._instance(hour, week, month))
        self.assertIsNotNone(declared)
        self.session.engine.instances.instance_failed.assert_not_called()
        self.assertEqual(self.session._bar_intervals, {
            hour: ("HYPEUSDT-PERP.BINANCE", 3600.0),
            week: ("HYPEUSDT-PERP.BINANCE", 7 * 86400.0),
            month: ("HYPEUSDT-PERP.BINANCE", 30 * 86400.0),
        })

    def test_bar_without_time_interval_is_skipped_not_fatal(self) -> None:
        hour, ticks = "HYPEUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL", "HYPEUSDT-PERP.BINANCE-100-TICK-LAST-INTERNAL"
        with self.assertLogs("algorover.trading_engine.node", level="WARNING") as logs:
            declared = self._declare(self._instance(hour, ticks))
        self.assertIsNotNone(declared)
        self.assertEqual(set(self.session._bar_intervals), {hour})
        self.assertIn(ticks, logs.output[0])
