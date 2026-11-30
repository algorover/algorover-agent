"""Bybit listing: the instrument ids in the venue's public instrument list. Pure parsing, no Nautilus."""

from __future__ import annotations

from typing import Any
from algorover.venues import listing as venues_listing


def parse_instrument_ids(payload: Any) -> list[str]:
    if not isinstance(payload, dict) or payload.get("retCode") != 0:
        raise venues_listing.ListingError(f"Bybit answered code {payload.get('retCode') if isinstance(payload, dict) else 'none'}")
    result = payload.get("result")
    if isinstance(result, dict) and result.get("nextPageCursor"):
        raise venues_listing.ListingError("Bybit returned more than one page of instruments")
    return [f"{row['symbol']}-LINEAR.BYBIT" for row in venues_listing._rows(result, "list")
            if row.get("contractType") == "LinearPerpetual" and row.get("status") == "Trading"]


# The public instrument list request (``venues/listing_fetch.py``): host per mode and path.
LISTING_HOSTS = {"demo": "https://api-demo.bybit.com", "live": "https://api.bybit.com"}
LISTING_PATH = "/v5/market/instruments-info?category=linear&limit=1000"
