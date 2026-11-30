"""Bitget capabilities: what its adapter is measured to do in a live run and a history download."""

from __future__ import annotations

from algorover.venues.capabilities import VenueTrading, bars, TRIGGER_ORDER_TYPES, ORDER_LIST_AND_MODIFY

# Intervals are the UTA candlestick steps the data client subscribes to.
# Hedge orders send posSide and omit reduceOnly; one-way orders send reduceOnly (Bitget 40774).
TRADING = VenueTrading(
    bars("1 3 5 15 30", "1 4 6 12", "1"),
    "venue_account",
    "unverified",
)

# place-order is market/limit. Stops and trailing stops are strategy orders.
# Preset take-profit and stop-loss on place-order is the futures bracket.
SUBMIT_ORDER_TYPES = TRIGGER_ORDER_TYPES | {"TRAILING_STOP_MARKET", "TRAILING_STOP_LIMIT"}

SUBMIT_OPERATIONS = ORDER_LIST_AND_MODIFY
