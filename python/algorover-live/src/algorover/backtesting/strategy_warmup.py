"""Derive the warmup window of a Live strategy, used by Live backtests to download historical data."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any


def warmup_start(strategy: Any, parameters: dict[str, Any], start: datetime) -> datetime:
    """Return start - warmup_days; when no warmup is declared return start, without widening the
    formal evaluation window."""
    from algorover_backtest_core.presets import resolve_strategy_parameters

    days = resolve_strategy_parameters(strategy, parameters).get("warmup_days")
    if isinstance(days, bool) or not isinstance(days, (int, float)) or days <= 0:
        return start
    return start - timedelta(days=days)
