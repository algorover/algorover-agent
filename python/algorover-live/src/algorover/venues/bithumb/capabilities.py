"""Bithumb capabilities: what its adapter is measured to do in a live run and a history download."""

from __future__ import annotations

from algorover.venues.capabilities import Gap, VenueTrading, bars, SPOT_WALLET_REFUSALS

# Public websocket has trades and the book, not candles. History is 1/3/5/10/15/30-minute, 1-hour and 4-hour.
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
    Gap("BITHUMB", "demo", "demo_environment",
        "api.bithumb.com is the live host; the legacy key has no demo environment", "2026-11-10"),
)

# Limit, and market sell. Market buy spends KRW and is denied on the order, not by dropping MARKET here;
# a source that provably sends one is refused through ``REFUSED_ORDER_COMBINATIONS``.
SUBMIT_ORDER_TYPES = frozenset({"MARKET", "LIMIT"})

SUBMIT_OPERATIONS = frozenset()

# Legacy place/cancel has no time-in-force field. The execution client denies these before the request.
UNSUPPORTED_TIME_IN_FORCES = frozenset({"IOC", "FOK", "GTD", "DAY", "AT_THE_OPEN", "AT_THE_CLOSE"})

REFUSED_ORDER_COMBINATIONS = SPOT_WALLET_REFUSALS
