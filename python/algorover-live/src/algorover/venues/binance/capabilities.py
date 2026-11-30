"""Binance capabilities: what its adapter is measured to do in a live run and a history download."""

from __future__ import annotations

from algorover.venues.capabilities import (
    AdapterCapabilities, GapHit, ORDER_LIST_AND_MODIFY, TRIGGER_ORDER_TYPES, VenueTrading, bars,
)

# Binance query_order by origClientOrderId covers closed orders for at least three days.
ADAPTER = AdapterCapabilities("reliable", True, 10, False)

TRADING = VenueTrading(bars("1 3 5 15 30", "1 2 4 6 8 12", "1 3", "1", "1"), "set_and_verify", "readable")

SUBMIT_ORDER_TYPES = TRIGGER_ORDER_TYPES | {"TRAILING_STOP_MARKET"}

SUBMIT_OPERATIONS = ORDER_LIST_AND_MODIFY


def configuration_gaps(mode: str, account_type: str, instruments: list[str]) -> list[GapHit]:
    if account_type == "MARGIN" and any(item.endswith("-PERP.BINANCE") for item in instruments):
        return [GapHit("account_type", "Binance MARGIN accounts cannot trade perpetuals",
                       {"venue": "BINANCE", "capability": "account_type", "account_type": account_type})]
    return []


def leverage_control(account_type: str) -> str:
    # Only the futures accounts set leverage per instrument; any other account type has the venue's account setting.
    return TRADING.leverage_control if account_type in {"USDT_FUTURES", "COIN_FUTURES"} else "venue_account"
