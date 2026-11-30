from __future__ import annotations

from typing import Any

from algorover.strategies.discovery import StrategyDescriptor
from algorover.packages.root import strategies_root
from algorover_backtest_core import presets as core_presets

# Venue variants are defined once in the backtest core, so backtests and runs reduce a
# preset the same way.
from algorover_backtest_core.preset_schema import preset_backtest_values
from algorover_backtest_core.preset_schema import preset_markets
from algorover_backtest_core.preset_schema import preset_strategy_values
from algorover_backtest_core.preset_schema import preset_venues
from algorover_backtest_core.preset_schema import public_adapter_options
from algorover_backtest_core.presets import benchmark_venue
from algorover_backtest_core.presets import preset_venue_options
from algorover_backtest_core.presets import resolve_strategy_parameters
from algorover_backtest_core.presets import validate_venue_variants

# A venue the preset does not declare is derived from its benchmark markets by the
# shared venue catalog; see algorover.venues.derivation.
from algorover.venues.derivation import resolve_preset
from algorover.venues.derivation import venue_options


def preset_names(strategy: StrategyDescriptor) -> list[str]:
    return core_presets.preset_names(strategies_root(), strategy)


def load_preset(
    strategy: StrategyDescriptor,
    name: str | None,
) -> tuple[str | None, dict[str, Any]]:
    return core_presets.load_preset(strategies_root(), strategy, name)
