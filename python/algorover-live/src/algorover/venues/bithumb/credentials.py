"""Bithumb credential check steps."""

from __future__ import annotations

# The currency the account settles in: without it a strategy has no capital there.
SETTLEMENT_CURRENCY = "KRW"

# A config that does not build names a mode or product the venue does not have.
CONFIG_VALUE_ERROR_CODE = "venue_unsupported"
