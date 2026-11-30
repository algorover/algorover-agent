"""Find the strategies installed in the user's strategy directory."""

from __future__ import annotations

from algorover.platform.import_paths import enable_windows_extended_import_paths

enable_windows_extended_import_paths()

from algorover_backtest_core.discovery import StrategyDescriptor
from algorover_backtest_core.discovery import resolve_strategy as _core_resolve_strategy
from algorover_backtest_core.discovery import strategy_names as _core_strategy_names

from algorover.packages import root as package_root


def strategy_names() -> list[str]:
    return _core_strategy_names(package_root.strategies_root())


def resolve_strategy(name_or_path: str, config_path: str | None = None) -> StrategyDescriptor:
    """Resolve a local strategy name or a fully-qualified Nautilus strategy path."""
    return _core_resolve_strategy(
        name_or_path,
        strategies_root=package_root.strategies_root(),
        config_path=config_path,
    )
