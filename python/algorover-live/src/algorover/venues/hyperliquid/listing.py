"""Hyperliquid listing: the instrument ids in the venue's public instrument list. Pure parsing, no Nautilus."""

from __future__ import annotations

from typing import Any
from algorover.venues import listing as venues_listing


def parse_instrument_ids(payload: Any) -> list[str]:
    return [f"{row['name']}-USD-PERP.HYPERLIQUID" for row in venues_listing._rows(payload, "universe") if not row.get("isDelisted")]


# The public instrument list request (``venues/listing_fetch.py``): host per mode and path.
LISTING_HOSTS = {"demo": "https://api.hyperliquid-testnet.xyz", "live": "https://api.hyperliquid.xyz"}
LISTING_PATH = "/info"
# The list is the answer to a POST with this JSON body.
LISTING_BODY = {"type": "meta"}
