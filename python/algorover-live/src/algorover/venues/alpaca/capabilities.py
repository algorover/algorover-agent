"""Alpaca capabilities: what its adapter is measured to do in a live run and a history download."""

from __future__ import annotations

from algorover.venues.capabilities import ORDER_LIST_AND_MODIFY

ADAPTER_ACCOUNT_TYPE = "MARGIN"

# Equity: market, limit, stop, stop_limit, trailing_stop. Crypto submit still
# refuses stop and trailing_stop; that check is on the order, not this table.
SUBMIT_ORDER_TYPES = frozenset({
    "MARKET", "LIMIT", "STOP_MARKET", "STOP_LIMIT", "TRAILING_STOP_MARKET",
})

SUBMIT_OPERATIONS = ORDER_LIST_AND_MODIFY
