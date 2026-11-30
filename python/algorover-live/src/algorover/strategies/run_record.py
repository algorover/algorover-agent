"""Run records shared by backtests and trading deployments.

A preset plus the Strategy Workspace overrides selected for a run become the same
markets, venues and parameters whether the run is a backtest (CLI) or a trading instance
(``trading_engine.prepare``); both use these functions so the two can never diverge.
"""

from __future__ import annotations

import argparse
import json
from typing import Any

from algorover.venues.adapters import resolve_adapter
from algorover.strategies.presets import preset_markets, preset_venues
from algorover.strategies.workspace_settings import LOCKED_SIZING_FIELDS


def run_markets(preset: dict) -> tuple[Any, ...]:
    from algorover.venues.run_requests import MarketRequest

    return tuple(
        MarketRequest(
            instrument_id=str(item["instrument_id"]),
            bar_type=str(item["bar_type"]),
            venue=str(item["venue"]).upper(),
            data_type=str(item.get("data_type", "bars")),
        )
        for item in preset_markets(preset)
    )


def run_venues(preset: dict) -> tuple[Any, ...]:
    from algorover.venues.run_requests import VenueRequest

    venues = []
    reserved = {
        "starting_balance",
        "base_currency",
        "account_type",
        "oms_type",
        "maker_fee_bps",
        "taker_fee_bps",
        "default_leverage",
        "leverages",
        "allow_cash_borrowing",
        "liquidation_enabled",
        "liquidation_trigger_ratio",
        "liquidation_cancel_open_orders",
        "adapter_options",
    }
    for name, settings in preset_venues(preset).items():
        from algorover_core.venue_catalog import CATALOG

        if getattr(CATALOG.get(name), "fixed_backtest_fees", False):
            # Shared by every entry point: when an old preset has missing or empty fees, use the
            # fixed defaults without modifying the original configuration.
            settings = dict(settings)
            for field in ("maker_fee_bps", "taker_fee_bps"):
                if settings.get(field) is None:
                    settings[field] = getattr(CATALOG[name], field)
        nested_adapter_options = settings.get("adapter_options", {})
        if not isinstance(nested_adapter_options, dict):
            raise TypeError(f"Venue adapter_options for {name} must be an object")
        venues.append(
            VenueRequest(
                adapter=resolve_adapter(name),
                adapter_options={
                    **{key: value for key, value in settings.items() if key not in reserved},
                    **nested_adapter_options,
                },
                starting_balance=float(settings.get("starting_balance", 100_000.0)),
                base_currency=str(settings.get("base_currency", "USDT")),
                account_type=str(settings.get("account_type", "MARGIN")),
                oms_type=str(settings.get("oms_type", "NETTING")),
                maker_fee_bps=settings.get("maker_fee_bps"),
                taker_fee_bps=settings.get("taker_fee_bps"),
                default_leverage=float(settings.get("default_leverage", 1.0)),
                leverages=settings.get("leverages"),
                allow_cash_borrowing=bool(settings.get("allow_cash_borrowing", False)),
                liquidation_enabled=bool(settings.get("liquidation_enabled", True)),
                liquidation_trigger_ratio=float(settings.get("liquidation_trigger_ratio", 1.0)),
                liquidation_cancel_open_orders=bool(settings.get("liquidation_cancel_open_orders", True)),
            ),
        )
    return tuple(venues)


def workspace_preset(preset: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    configuration = getattr(args, "workspace_configuration", None)
    if not configuration:
        return preset
    values = json.loads(json.dumps(preset))
    backtest = values.get("backtest")
    if not isinstance(backtest, dict) or not isinstance(backtest.get("venues"), dict):
        raise ValueError("workspace configuration requires preset venue settings")
    venues = backtest["venues"]
    if len(venues) != 1:
        raise ValueError("MULTI_VENUE_NOT_SUPPORTED: Live Strategy Workspace v1 supports one venue")
    settings = next(iter(venues.values()))
    if not isinstance(settings, dict):
        raise ValueError("workspace venue settings are invalid")
    strategy = values.get("strategy")
    managed = isinstance(strategy, dict) and {
        "initial_capital", "leverage", "order_fraction", "max_total_exposure_fraction",
    }.issubset(strategy)
    order_leverage = getattr(args, "leverage", None)
    overrides = {
        "starting_balance": getattr(args, "starting_balance", None),
        "default_leverage": None if managed else order_leverage,
        "maker_fee_bps": getattr(args, "maker_fee_bps", None),
        "taker_fee_bps": getattr(args, "taker_fee_bps", None),
    }
    for key, value in overrides.items():
        if value is not None:
            settings[key] = value
    if managed:
        ui_capital = getattr(args, "starting_balance", None)
        if ui_capital is not None:
            strategy["initial_capital"] = ui_capital
        if order_leverage is not None:
            strategy["leverage"] = order_leverage
        max_equivalent_leverage = getattr(args, "max_equivalent_leverage", None)
        for field in LOCKED_SIZING_FIELDS:
            value = getattr(args, field, None)
            if value is not None and value != strategy[field]:
                raise ValueError(f"{field} is locked to the strategy version")
        if max_equivalent_leverage is not None:
            strategy["max_equivalent_leverage"] = max_equivalent_leverage
    return values


def workspace_snapshot(args: argparse.Namespace) -> dict[str, Any] | None:
    name = getattr(args, "workspace_configuration", None)
    if not name:
        return None
    revision = getattr(args, "workspace_revision", None)
    digest = getattr(args, "workspace_digest", None)
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise ValueError("workspace revision must be a non-negative integer")
    if not isinstance(digest, str) or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ValueError("workspace digest is invalid")
    return {"name": str(name), "revision": revision, "sha256": digest}


def require_pinned_market_arguments(markets: Any, args: argparse.Namespace) -> None:
    from algorover.venues.preflight import RuntimePreflightError, require_pinned_market

    try:
        require_pinned_market(
            list(markets),
            instrument_id=getattr(args, "instrument_id", None),
            bar_type=getattr(args, "bar_type", None),
        )
    except RuntimePreflightError as error:
        raise ValueError(str(error)) from error
