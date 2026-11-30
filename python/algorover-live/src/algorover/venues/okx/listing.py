"""OKX listing: the instrument ids in the venue's public instrument list. Pure parsing, no Nautilus."""

from __future__ import annotations

from typing import Any
from algorover.venues import listing as venues_listing


def parse_instrument_ids(payload: Any) -> list[str]:
    if not isinstance(payload, dict) or str(payload.get("code")) != "0":
        raise venues_listing.ListingError(f"OKX answered code {payload.get('code') if isinstance(payload, dict) else 'none'}")
    return [f"{row['instId']}.OKX" for row in venues_listing._rows(payload, "data")
            if row.get("state") == "live" and row.get("ctType") == "linear"]


# The public instrument list request (``venues/listing_fetch.py``): host per mode and path.
LISTING_HOSTS = {"demo": "https://www.okx.com", "live": "https://www.okx.com"}
LISTING_PATH = "/api/v5/public/instruments?instType=SWAP"
LISTING_HEADERS = {"demo": {"x-simulated-trading": "1"}}
