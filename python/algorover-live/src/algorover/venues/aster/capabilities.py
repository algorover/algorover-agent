"""Aster capabilities: what its adapter is measured to do in a live run and a history download."""

from __future__ import annotations

from algorover.venues.capabilities import Gap, VenueTrading, bars

TRADING = VenueTrading(bars("1 3 5 15 30", "1 2 4 6 8 12", "1"),
    "venue_account", "readable", native_oms="NETTING")

# Measured gaps that close a mode of this venue (PRD 4.11); each is closed again by a passing retest.
GAPS = (
    Gap("ASTER", "demo", "demo_environment",
        "Aster first-stage adapter explicitly supports mainnet only", "2026-11-14"),
)

SUBMIT_ORDER_TYPES = frozenset({"MARKET", "LIMIT"})

SUBMIT_OPERATIONS = frozenset()

UNSUPPORTED_TIME_IN_FORCES = frozenset({"GTD", "DAY", "AT_THE_OPEN", "AT_THE_CLOSE"})

# The public bar intervals all align to UTC; no live capability is registered, and 3d, 1w and
# 1M are excluded because they do not align with Nautilus's clock.
HISTORY_ONLY_BARS = frozenset({
    "1-MINUTE", "3-MINUTE", "5-MINUTE", "15-MINUTE", "30-MINUTE",
    "1-HOUR", "2-HOUR", "4-HOUR", "6-HOUR", "8-HOUR", "12-HOUR", "1-DAY",
})
