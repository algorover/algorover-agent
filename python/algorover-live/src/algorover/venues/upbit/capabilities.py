"""Upbit capabilities: what its adapter is measured to do in a live run and a history download."""

from __future__ import annotations

from algorover.venues.capabilities import Gap, VenueTrading, bars, SPOT_WALLET_REFUSALS

# Public websocket has trades and the book, not candles. History is the same minute units as the quotation API.
TRADING = VenueTrading(
    bars("1 3 5 10 15 30", "1 4"),
    "venue_account",
    "unverified",
    external_bars_as="internal",
    native_oms="NETTING",
)

# Venues whose execution clients report every fill with ``NO_LIQUIDITY_SIDE`` (each adapter's
# ``execution.py`` fill reports; Upbit's ``GET /v1/order`` trades[] has no maker/taker field).
# A missing liquidity side or a zero fee there says nothing about whether a fill is real.
NO_LIQUIDITY_SIDE = True

# Spot venues whose execution clients never report a position (``generate_position_status_reports``
# returns an empty list: a spot wallet holds balances, not positions). Nautilus' periodic position check
# reads that as "the venue holds 0" and closes a strategy's open spot position with an inferred fill that
# sold nothing, so the strategy buys again (EP-557: Upbit live 2026-11-18, 4 USDT left outside the
# strategy). A run on these venues does not schedule that check.
NO_POSITION_REPORTS = True

# Measured gaps that close a mode of this venue (PRD 4.11); each is closed again by a passing retest.
GAPS = (
    Gap("UPBIT", "demo", "demo_environment",
        "api.upbit.com is the live host; there is no demo environment", "2026-11-10"),
)

# Limit (GTC, IOC, FOK, post-only) and market sell. Market buy spends the quote currency and is denied on
# the order; a source that provably sends one is refused through ``REFUSED_ORDER_COMBINATIONS``.
SUBMIT_ORDER_TYPES = frozenset({"MARKET", "LIMIT"})

# Order lists are not supported. Modify is cancel then place a new order, which becomes two
# orders when a reply is lost, so the adapter rejects it outright.
SUBMIT_OPERATIONS = frozenset()

# Limit orders accept IOC, FOK and post-only. These four have no field on the order request.
UNSUPPORTED_TIME_IN_FORCES = frozenset({"GTD", "DAY", "AT_THE_OPEN", "AT_THE_CLOSE"})

REFUSED_ORDER_COMBINATIONS = {"MARKET:BUY": SPOT_WALLET_REFUSALS["MARKET:BUY"]}
