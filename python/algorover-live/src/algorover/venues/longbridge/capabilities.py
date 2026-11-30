"""Longbridge capabilities: what its adapter is measured to do in a live run and a history download."""

from __future__ import annotations

from algorover.venues.capabilities import VenueTrading, bars

# Confirmed candlesticks from ``longbridge_period_from_bar_type``. One net stock position.
TRADING = VenueTrading(
    bars("1 2 3 5 10 15 20 30 45", "1 2 3 4", "1", "1", "1 3 12"),
    "venue_account",
    "unverified",
    native_oms="NETTING",
)

ADAPTER_ACCOUNT_TYPE = "MARGIN"

SUBMIT_ORDER_TYPES = frozenset({"MARKET", "LIMIT"})

SUBMIT_OPERATIONS = frozenset({"modify"})

# ``_validate_order`` accepts only DAY and GTC. IOC, FOK, GTD and session open/close
# return ``UNSUPPORTED_TIME_IN_FORCE`` before a request is built.
UNSUPPORTED_TIME_IN_FORCES = frozenset({"IOC", "FOK", "GTD", "AT_THE_OPEN", "AT_THE_CLOSE"})
