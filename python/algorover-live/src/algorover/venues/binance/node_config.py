"""Binance node configuration: what the account's node is built with."""

from __future__ import annotations

import math
from typing import Any
from algorover_core.trading.protocol import ProtocolError
from algorover.venues import node_blueprint


def binance_futures_leverages(venue_record: dict[str, Any], markets: list[dict[str, Any]]) -> dict[str, int]:
    """Map saved AlgoRover leverage values to Binance's raw target symbols."""
    from nautilus_trader.adapters.binance.common.symbol import BinanceSymbol
    from nautilus_trader.model.identifiers import InstrumentId

    result: dict[str, int] = {}
    for market in markets:
        instrument_id = str(market["instrument_id"])
        value = node_blueprint._market_leverage(venue_record, market)
        try:
            leverage = float(value)
        except (TypeError, ValueError) as exc:
            raise ProtocolError("configuration_invalid",
                                f"Binance futures leverage must be an integer from 1 to 125 for {instrument_id}") from exc
        if isinstance(value, bool) or not math.isfinite(leverage) or not leverage.is_integer() or not 1 <= leverage <= 125:
            raise ProtocolError("configuration_invalid",
                                f"Binance futures leverage must be an integer from 1 to 125 for {instrument_id}")
        result[str(BinanceSymbol(InstrumentId.from_str(instrument_id).symbol.value))] = int(leverage)
    return result


def apply_exec_options(exec_options: dict[str, Any], config_path: str, venue_record: dict[str, Any],
                       markets: list[dict[str, Any]]) -> None:
    """Futures accounts get their leverage from the record."""
    from algorover.venues.environment import config_accepts_field

    if str(venue_record["account_type"]).upper() in {"USDT_FUTURES", "COIN_FUTURES"} \
            and config_accepts_field(config_path, "futures_leverages"):
        exec_options["futures_leverages"] = binance_futures_leverages(venue_record, markets)


def apply_oms(exec_options: dict[str, Any], config_path: str, oms: str) -> None:
    """Binance hedge mode rejects reduceOnly at connect. Closes go out as positionSide LONG/SHORT."""
    from algorover.venues.environment import config_accepts_field

    if oms == "HEDGING" and config_accepts_field(config_path, "use_reduce_only"):
        exec_options["use_reduce_only"] = False
