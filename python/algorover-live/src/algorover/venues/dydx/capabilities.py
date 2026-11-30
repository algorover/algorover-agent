"""dYdX capabilities: what its adapter is measured to do in a live run and a history download."""

from __future__ import annotations

from algorover.venues.capabilities import GapHit, VenueTrading, bars
from algorover_core.trading.accounts import MODES

# dYdX uses net positions and the exchange's margin rules; only the native bar intervals the
# adapter supports are registered.
TRADING = VenueTrading(bars("1 5 15 30", "1 4", "1"), "venue_account", "configured")

# The submit path verified on demo builds only short-term market orders; other types are
# rejected inside the adapter (execution.py::_submit_order).
SUBMIT_ORDER_TYPES = frozenset({"MARKET"})

# Order lists are sent one order at a time, and the adapter rejects every modify.
SUBMIT_OPERATIONS = frozenset()


def configuration_gaps(mode: str, account_type: str, instruments: list[str]) -> list[GapHit]:
    """Both explicit dYdX modes are admitted; an unknown mode must still be rejected in the selector and
    where the node is built."""
    if mode in MODES:
        return []
    return [GapHit("trading_validation", "dYdX requires demo or live mode",
                   {"venue": "DYDX", "capability": "trading_validation"})]
