"""OKX profile: environments, credential fields and client order id rules."""

from __future__ import annotations

# OKX only accepts alphanumeric ``clOrdId`` values. Nautilus strategy configs
# default to human-readable IDs with hyphens, so the venue constraint must win
# over package defaults before a run record is persisted or a node is built.
CLIENT_ORDER_ID_ALPHANUMERIC = True
