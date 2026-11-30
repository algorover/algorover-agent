from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from nautilus_trader.config import StrategyConfig
from nautilus_trader.trading.strategy import Strategy

from algorover_backtest_core.discovery import StrategyDescriptor
from algorover.backtesting.strategy_warmup import warmup_start

START = datetime(2026, 8, 1, tzinfo=timezone.utc)


class _Warmup(StrategyConfig, frozen=True):
    warmup_days: int = 7


class _NoWarmup(StrategyConfig, frozen=True):
    period: int = 20


def _strategy(config_cls: type[StrategyConfig]) -> StrategyDescriptor:
    return StrategyDescriptor("sample", "sample:Strategy", "sample:Config", Strategy, config_cls)


class WarmupStartTests(unittest.TestCase):
    def test_preset_warmup_days_reaches_back_from_the_start(self) -> None:
        self.assertEqual(warmup_start(_strategy(_Warmup), {"warmup_days": 20}, START), START - timedelta(days=20))

    def test_config_default_applies_when_the_preset_omits_it(self) -> None:
        self.assertEqual(warmup_start(_strategy(_Warmup), {}, START), START - timedelta(days=7))

    def test_no_or_zero_warmup_keeps_the_start(self) -> None:
        self.assertEqual(warmup_start(_strategy(_NoWarmup), {}, START), START)
        self.assertEqual(warmup_start(_strategy(_Warmup), {"warmup_days": 0}, START), START)


if __name__ == "__main__":
    unittest.main()
