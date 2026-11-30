"""Coinbase International node client options."""

from __future__ import annotations
from typing import Any
from algorover_core.trading.protocol import ProtocolError
from algorover_core.trading.accounts import LIVE

# Only the venue's own EXTERNAL bars are booked on the data client; INTERNAL bars belong to Nautilus's
# trade aggregator.
BOOKS_REQUIRED_BAR_TYPES = True
# The account's credentials replace whatever the preset carries under the same names.
CREDENTIALS_OVERRIDE_PRESET = True
# The recovery scope covers the strategy's markets and instruments still open in the ledger; a preset cannot widen history queries to the whole account.
REPORTS_ONLY_LOADED_INSTRUMENTS = True


def check_available(mode: str) -> None:
    from algorover.venues.capabilities import registered_gaps

    gaps = registered_gaps("COINBASE_INTL", mode)
    if gaps:
        raise ProtocolError("venue_capability_insufficient", gaps[0].message, gaps[0].parameters)


def prepare_data_options(data_options: dict[str, Any], venue_record: dict[str, Any], mode: str) -> None:
    if mode != LIVE or str(venue_record.get("oms_type") or "NETTING").upper() != "NETTING":
        raise ProtocolError("venue_capability_insufficient", "Coinbase requires live NETTING")
    # The account selects the proxy and keys; a strategy preset cannot replace the live account or gateway.
    for field in ("proxy_url", "environment", "api_key", "api_secret", "instrument_provider", "report_instrument_ids"):
        data_options.pop(field, None)
