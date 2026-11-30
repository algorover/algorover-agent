"""Bybit node configuration: what the account's node is built with."""

from __future__ import annotations

from typing import Any
from algorover.venues import node_blueprint


def apply_exec_options(exec_options: dict[str, Any], config_path: str, venue_record: dict[str, Any],
                            markets: list[dict[str, Any]]) -> None:
    from nautilus_trader.core.nautilus_pyo3 import BybitPositionMode
    from nautilus_trader.model.identifiers import InstrumentId

    from algorover.venues.environment import config_accepts_field

    leverages: dict[str, int] = {}
    modes: dict[str, Any] = {}
    for market in markets:
        symbol = InstrumentId.from_str(str(market["instrument_id"])).symbol.value
        if not symbol.endswith(("-LINEAR", "-INVERSE")):
            continue
        value = node_blueprint._market_leverage(venue_record, market)
        try:
            leverage = float(value)
        except (TypeError, ValueError):
            leverage = 0.0
        if leverage >= 1 and leverage.is_integer():
            leverages[symbol] = int(leverage)
        # Hedge orders use positionIdx 1/2. One-way orders use positionIdx 0.
        hedge = str(venue_record.get("oms_type") or "").upper() == "HEDGING"
        modes[symbol] = BybitPositionMode.BOTH_SIDES if hedge else BybitPositionMode.MERGED_SINGLE
    if leverages and config_accepts_field(config_path, "futures_leverages"):
        exec_options["futures_leverages"] = leverages
    if modes and config_accepts_field(config_path, "position_mode"):
        exec_options["position_mode"] = modes
