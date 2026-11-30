"""Gate.io capabilities: what its adapter is measured to do in a live run and a history download."""

from __future__ import annotations

from algorover.venues.capabilities import VenueTrading, bars, TRIGGER_ORDER_TYPES, ORDER_LIST_AND_MODIFY

# Intervals are the futures candlestick steps the data client subscribes to.
TRADING = VenueTrading(
    bars("1 5 15 30", "1 2 4 6 8 12", "1 7 30", "1") | {"10-SECOND", "30-SECOND"},
    "venue_account",
    "unverified",
)

# Gate price orders: market execution is price 0, limit execution is a positive price.
SUBMIT_ORDER_TYPES = TRIGGER_ORDER_TYPES

SUBMIT_OPERATIONS = ORDER_LIST_AND_MODIFY
