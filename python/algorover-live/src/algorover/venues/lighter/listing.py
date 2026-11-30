"""Lighter listing: the instrument ids in the venue's public instrument list. Pure parsing, no Nautilus."""

from __future__ import annotations

from typing import Any
from algorover.venues import listing as venues_listing


def parse_instrument_ids(payload: Any) -> list[str]:
    """List only active perpetuals; the product type comes from market_type, not inferred from the market number."""
    if not isinstance(payload, dict) or payload.get("code") != 200:
        raise venues_listing.ListingError("Lighter returned an unsuccessful instrument response")
    return [f"{row['symbol']}-PERP.LIGHTER" for row in venues_listing._rows(payload, "order_book_details")
            if row.get("market_type") == "perp" and row.get("status") == "active"
            and isinstance(row.get("symbol"), str) and row["symbol"].isalnum()]


# The public instrument list request (``venues/listing_fetch.py``): host per mode and path.
LISTING_HOSTS = {"demo": "https://testnet.zklighter.elliot.ai", "live": "https://mainnet.zklighter.elliot.ai"}
LISTING_PATH = "/api/v1/orderBookDetails"
