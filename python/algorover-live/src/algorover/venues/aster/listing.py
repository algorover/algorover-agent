"""Aster listing: the instrument ids in the venue's public instrument list. Pure parsing, no Nautilus."""

from __future__ import annotations

from typing import Any
from algorover.venues import listing as venues_listing


def parse_instrument_ids(payload: Any) -> list[str]:
    """Host-safe parsing: the same contract boundary as the backtest downloader (USDT perpetuals
    whose symbol is the base coin plus USDT), without importing Nautilus."""
    return [f"{row['symbol']}-PERP.ASTER" for row in venues_listing._rows(payload, "symbols")
            if row.get("contractType") == "PERPETUAL" and row.get("status") == "TRADING"
            and row.get("quoteAsset") == "USDT" and row.get("marginAsset") == "USDT"
            and isinstance(row.get("symbol"), str) and isinstance(row.get("baseAsset"), str)
            and row["symbol"] == row["baseAsset"] + "USDT" and row["baseAsset"].isalnum()]


# The public instrument list request (``venues/listing_fetch.py``): host per mode and path.
# Backtest only in this phase, with no demo listing source; demo is rejected explicitly.
LISTING_HOSTS = {"live": "https://fapi.asterdex.com"}
LISTING_PATH = "/fapi/v3/exchangeInfo"
# Modes without a listing source: asking for one is refused with this message.
LISTING_UNAVAILABLE = {"demo": "Aster demo listing is not implemented"}
