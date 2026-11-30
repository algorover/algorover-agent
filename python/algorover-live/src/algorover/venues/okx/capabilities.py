"""OKX capabilities: what its adapter is measured to do in a live run and a history download."""

from __future__ import annotations

from algorover.venues.capabilities import (
    AdapterCapabilities, VenueTrading, bars, TRIGGER_ORDER_TYPES, ORDER_LIST_AND_MODIFY,
)

# OKX order history by clOrdId covers seven days.
ADAPTER = AdapterCapabilities("reliable", True, 10, False)

TRADING = VenueTrading(bars("1 3 5 15 30", "1 2 4 6 12", "1 2 3 5", "1", "1 3 6 12"), "venue_account", "unverified")

SUBMIT_ORDER_TYPES = TRIGGER_ORDER_TYPES | {"TRAILING_STOP_MARKET", "MARKET_TO_LIMIT"}

SUBMIT_OPERATIONS = ORDER_LIST_AND_MODIFY
