"""Bitget listing: the instrument ids in the venue's public instrument list. Pure parsing, no Nautilus."""

from __future__ import annotations

from typing import Any
from algorover.venues import listing as venues_listing


def parse_instrument_ids(payload: Any) -> list[str]:
    """Bitget's unified account lists crypto, stock, metal and commodity perpetuals in one category."""
    if not isinstance(payload, dict) or str(payload.get("code")) != "00000":
        raise venues_listing.ListingError(f"Bitget answered code {payload.get('code') if isinstance(payload, dict) else 'none'}")
    return [f"{row['symbol']}-USDT-FUTURES.BITGET" for row in venues_listing._rows(payload, "data")
            if row.get("type") == "perpetual" and row.get("status") == "online"]


# The public instrument list request (``venues/listing_fetch.py``): host per mode and path.
LISTING_HOSTS = {"demo": "https://api.bitget.com", "live": "https://api.bitget.com"}
LISTING_PATH = "/api/v3/market/instruments?category=USDT-FUTURES"
LISTING_HEADERS = {"demo": {"paptrading": "1"}}  # the demo account lists its own, smaller universe
