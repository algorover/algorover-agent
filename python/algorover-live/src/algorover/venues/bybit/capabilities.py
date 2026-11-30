"""Bybit capabilities: what its adapter is measured to do in a live run and a history download."""

from __future__ import annotations

from algorover.venues.capabilities import AdapterCapabilities, VenueTrading, bars, ORDER_LIST_AND_MODIFY

# Bybit query_order covers realtime and history.
ADAPTER = AdapterCapabilities("reliable", True, 10, False)

TRADING = VenueTrading(bars("1 3 5 15 30", "1 2 4 6 12", "1", "1", "1"), "set_unverified", "configured")

SUBMIT_ORDER_TYPES = frozenset({
    "MARKET", "LIMIT", "STOP_MARKET", "MARKET_IF_TOUCHED", "STOP_LIMIT", "LIMIT_IF_TOUCHED",
})

SUBMIT_OPERATIONS = ORDER_LIST_AND_MODIFY
