"""Kraken capabilities: what its adapter is measured to do in a live run and a history download."""

from __future__ import annotations

from algorover.venues.capabilities import VenueTrading, bars, TRIGGER_ORDER_TYPES, ORDER_LIST_AND_MODIFY

# No candle stream. A run aggregates every LAST time bar from trades. ``live_bars`` is the
# chart series history can download directly; a missing step is built from a finer chart
# candle (bar_synthesis), not from a dump of historical trades. Weeks start on a Thursday.
TRADING = VenueTrading(
    bars("1 5 15 30", "1 4 12", "1"),
    "venue_account",
    "unverified",
    external_bars_as="internal",
)

SUBMIT_ORDER_TYPES = TRIGGER_ORDER_TYPES

SUBMIT_OPERATIONS = ORDER_LIST_AND_MODIFY

# Kraken Futures does not push candles; its charts include a 1-week series.
HISTORY_EXTRA_BARS = frozenset({"1-WEEK"})
