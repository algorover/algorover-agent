"""Deribit capabilities: what its adapter is measured to do in a live run and a history download."""

from __future__ import annotations

from algorover.venues.capabilities import AdapterCapabilities, VenueTrading, bars

# Recently cancelled unfilled orders can be queried, while the archive covers only filled
# orders; "not found" stays unknown and cannot prove the order does not exist.
ADAPTER = AdapterCapabilities("recent_only", True, 30, False)

# Deribit USDC linear perpetuals push bars (``chart.trades``). Only native intervals aligned to
# UTC are registered: 180/360/720 minutes and 1D align to UTC 08:00 (measured 2026-11-15) and
# there is no 4-hour interval, so these are synthesized from 1 or 2 hours. The exchange has
# only net positions, and leverage follows the account margin.
TRADING = VenueTrading(bars("1 3 5 10 15 30", "1 2"), "venue_account", "configured", native_oms="NETTING")

# Native WebSocket order submission turns the order type into lowercase text; Deribit calls
# its if-touched orders take_market / take_limit, so MARKET_IF_TOUCHED and LIMIT_IF_TOUCHED
# would be rejected by the exchange and are not registered.
SUBMIT_ORDER_TYPES = frozenset({"MARKET", "LIMIT", "STOP_MARKET", "STOP_LIMIT"})

# Modify goes through private/edit. An order list is only sent one order at a time, with no
# exchange-side OCO/OTO linkage, so it is not registered as an order list.
SUBMIT_OPERATIONS = frozenset({"modify"})

# The native conversion accepts only GTC, IOC, FOK and GTD; Deribit's good_til_day always
# expires at UTC 08:00, which does not match GTD's expiry time.
UNSUPPORTED_TIME_IN_FORCES = frozenset({"GTD", "DAY", "AT_THE_OPEN", "AT_THE_CLOSE"})
