"""A self-contained installed strategy package in a temporary account (no strategy repo needed)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

SOURCE = '''
from nautilus_trader.config import StrategyConfig
from nautilus_trader.trading.strategy import Strategy


class {cls}Config(StrategyConfig, frozen=True):
    instrument_id: str = "BTCUSDT-PERP.BINANCE"
    bar_type: str = "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"
    period: int = 10
    leverage: float = 1.0
    max_total_exposure_fraction: float = 1.0


class {cls}(Strategy):
    def __init__(self, config: {cls}Config) -> None:
        super().__init__(config)
'''
PRESET = {
    "strategy": {"instrument_id": "BTCUSDT-PERP.BINANCE", "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                 "period": 14, "leverage": 2.0, "max_total_exposure_fraction": 0.5},
    "backtest": {
        "markets": [{"instrument_id": "BTCUSDT-PERP.BINANCE", "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                     "venue": "BINANCE"}],
        "venues": {"BINANCE": {"starting_balance": 1000, "base_currency": "USDT", "account_type": "USDT_FUTURES",
                               "default_leverage": 2}},
    },
}


def install_package(strategies: Path, name: str, *, slug: str | None = None, version: str = "1.0.0",
                    package_sha256: str | None = "a" * 64, source: str | None = None,
                    preset: dict[str, Any] | None = None, manifest: dict[str, Any] | None = None) -> Path:
    """Write ``<strategies>/<name>`` as the Marketplace installer would; returns the package directory."""
    package = strategies / name
    (package / "configs").mkdir(parents=True, exist_ok=True)
    (strategies / "__init__.py").touch()
    class_name = "".join(part.title() for part in name.split("_"))
    (package / "__init__.py").write_text(source if source is not None else SOURCE.format(cls=class_name))
    (package / "configs" / "default.json").write_text(json.dumps(preset if preset is not None else PRESET))
    marker = {"slug": slug or name.replace("_", "-"), "version": version}
    if package_sha256 is not None:
        marker["package_sha256"] = package_sha256
    (package / ".marketplace.json").write_text(json.dumps(marker))
    (package / "marketplace.json").write_text(json.dumps({"slug": slug or name.replace("_", "-"), **(manifest or {})}))
    return package
