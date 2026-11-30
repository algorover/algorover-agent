"""Lighter capabilities: what its adapter is measured to do in a live run and a history download."""

from __future__ import annotations

from algorover.venues.capabilities import AdapterCapabilities, VenueTrading, bars, TRIGGER_ORDER_TYPES

# Verified on testnet: placing and cancelling, three-state order queries and fill recovery in
# a new process; the history visibility delay is kept, and this is not a mainnet acceptance claim.
ADAPTER = AdapterCapabilities("reliable", True, 30, False)

# Register only the native closed-bar periods; other evenly divisible periods are handled by the generic aggregator.
TRADING = VenueTrading(bars("1 5 15 30", "1 4 12", "1"), "venue_account", "configured",
    native_oms="NETTING")

SUBMIT_ORDER_TYPES = TRIGGER_ORDER_TYPES

# In the first phase an order list sent one order after another is not treated as a native bracket order, and order modification is not offered.
SUBMIT_OPERATIONS = frozenset()

# ``lighter_order_denial_reason`` denies these before submit: Lighter has no fill-or-kill
# and no session open/close orders. GTC, IOC, GTD and DAY pass that gate.
UNSUPPORTED_TIME_IN_FORCES = frozenset({"FOK", "AT_THE_OPEN", "AT_THE_CLOSE"})
