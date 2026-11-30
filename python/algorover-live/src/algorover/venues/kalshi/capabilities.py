"""Kalshi capabilities: what its adapter is measured to do in a live run and a history download."""

from __future__ import annotations

from algorover.venues.capabilities import VenueTrading, bars

# No candle stream either. History downloads 1-minute and 1-hour candles only: the venue's daily
# candle closes at New York midnight, so a UTC day is built from 24 hourly bars instead.
# One net position per market; leverage follows the account's margin, not a setting.
TRADING = VenueTrading(
    bars("1", "1"),
    "venue_account",
    "unverified",
    external_bars_as="internal",
    native_oms="NETTING",
)

# Every Kalshi order is a limit order; market orders are an IOC limit at the slippage cap.
# Exit triggers belong to a position, not to this submit path.
SUBMIT_ORDER_TYPES = frozenset({"MARKET", "LIMIT"})

SUBMIT_OPERATIONS = frozenset({"modify"})

REFUSED_ORDER_COMBINATIONS = {"LIMIT:GTC:REDUCE_ONLY": ("rejects GTC reduce-only limit orders before sending the order",
    {"order_type": "LIMIT", "time_in_force": "GTC", "reduce_only": True})}
