"""Hyperliquid capabilities: what its adapter is measured to do in a live run and a history download."""

from __future__ import annotations

from algorover.venues.capabilities import VenueTrading, bars, TRIGGER_ORDER_TYPES, ORDER_LIST_AND_MODIFY

# Steps ``bar_type_to_interval`` accepts (NautilusTrader 1.231.0). Hour step 6 is rejected
# on both the WebSocket subscribe and the HTTP history request. A 6-hour LAST EXTERNAL bar
# is aggregated from the 2-hour candle.
TRADING = VenueTrading(
    bars("1 3 5 15 30", "1 2 4 8 12", "1 3", "1", "1"),
    "venue_account",
    "unverified",
)

SUBMIT_ORDER_TYPES = TRIGGER_ORDER_TYPES

SUBMIT_OPERATIONS = ORDER_LIST_AND_MODIFY

UNSUPPORTED_TIME_IN_FORCES = frozenset({"GTD"})
