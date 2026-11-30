"""Kalshi listing: the instrument ids in the venue's public instrument list. Pure parsing, no Nautilus."""

from __future__ import annotations

from typing import Any
import re
from algorover.venues import listing as venues_listing


def parse_instrument_ids(payload: Any) -> list[str]:
    """Crypto perpetuals still listed (a closed market reopens after maintenance); demo tickers end in a series digit."""
    ids = []
    for row in venues_listing._rows(payload, "markets"):
        match = re.fullmatch(r"KX([A-Z0-9]+?)PERP\d*", str(row.get("ticker", "")))
        if match and row.get("asset_class") == "Crypto" and row.get("status") != "inactive":
            ids.append(f"{match[1]}-USD-PERP.KALSHI")
    return ids


# The public instrument list request (``venues/listing_fetch.py``): host per mode and path.
LISTING_HOSTS = {"demo": "https://external-api.demo.kalshi.co", "live": "https://external-api.kalshi.com"}
LISTING_PATH = "/trade-api/v2/margin/markets?limit=1000"
# Kalshi returns every asset class, so it gets a longer native request timeout.
LISTING_TIMEOUT_SECONDS = 45
