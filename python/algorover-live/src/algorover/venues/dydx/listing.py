"""dYdX listing: the instrument ids in the venue's public instrument list. Pure parsing, no Nautilus."""

from __future__ import annotations

import re
from typing import Any
from algorover.venues import listing as venues_listing


def parse_instrument_ids(payload: Any) -> list[str]:
    """Read the perpetual markets returned by the Indexer; only ACTIVE means normal trading is allowed."""
    markets = payload.get("markets") if isinstance(payload, dict) else None
    if not isinstance(markets, dict) or not all(isinstance(row, dict) for row in markets.values()):
        raise venues_listing.ListingError("the dYdX instrument list is not in the expected shape")
    result = []
    for ticker, row in markets.items():
        if row.get("status") != "ACTIVE":
            continue
        if not isinstance(ticker, str) or row.get("ticker") != ticker or not re.fullmatch(r"[A-Z0-9]+-USD", ticker):
            raise venues_listing.ListingError("the dYdX instrument ticker is invalid")
        result.append(f"{ticker}-PERP.DYDX")
    return result


# The public instrument list request (``venues/listing_fetch.py``): host per mode and path.
# The Indexer's testnet and mainnet listings are independent of each other.
LISTING_HOSTS = {"demo": "https://indexer.v4testnet.dydx.exchange", "live": "https://indexer.dydx.trade"}
LISTING_PATH = "/v4/perpetualMarkets"
