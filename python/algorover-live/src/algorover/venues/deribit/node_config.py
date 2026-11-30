"""Deribit node client options."""

from __future__ import annotations

# An empty node before the first admission must also read existing positions. Load only FUTURE
# definitions; this adds no trading or history-recovery instruments.
LOADS_ALL_INSTRUMENTS_WHEN_NONE_NAMED = True
# The recovery scope covers the strategy's markets and instruments still open in the ledger; a preset cannot widen history queries to the whole account.
REPORTS_ONLY_LOADED_INSTRUMENTS = True
