"""Binance position mode: how the account's one-way or hedge setting is read."""

from __future__ import annotations

from typing import Any
from algorover.venues import position_mode as venues_position_mode


def fixed_mode_for(venue_record: dict[str, Any]) -> str | None:
    """Only the futures accounts have a hedge switch; every other account type is one net position."""
    account_type = str(venue_record.get("account_type") or "").upper()
    return None if account_type in {"USDT_FUTURES", "COIN_FUTURES"} else venues_position_mode.ONE_WAY


async def read_mode(config: Any) -> str:
    from nautilus_trader.adapters.binance.futures.http.account import BinanceFuturesAccountHttpAPI
    from nautilus_trader.common.component import LiveClock

    from algorover.venues.binance.account import _binance_read_client

    client = _binance_read_client(config, 10)
    api = BinanceFuturesAccountHttpAPI(client, LiveClock(), config.account_type)
    try:
        result = await api.query_futures_hedge_mode(recv_window=str(config.recv_window_ms))
    except Exception as error:  # noqa: BLE001 - the signed GET failed or the payload was refused
        raise venues_position_mode.PositionModeUnread(type(error).__name__) from error
    return venues_position_mode.HEDGE if bool(result.dualSidePosition) else venues_position_mode.ONE_WAY
