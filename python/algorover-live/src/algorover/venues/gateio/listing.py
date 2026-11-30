"""Gate.io listing: the instrument ids in the venue's public instrument list. Pure parsing, no Nautilus."""

from __future__ import annotations

from typing import Any
from algorover.venues import listing as venues_listing


def parse_instrument_ids(payload: Any) -> list[str]:
    return [f"{row['name']}-PERP.GATEIO" for row in venues_listing._rows(payload)
            if not row.get("in_delisting") and row.get("status", "trading") == "trading"]


# The public instrument list request (``venues/listing_fetch.py``): host per mode and path.
LISTING_HOSTS = {"demo": "https://api-testnet.gateapi.io", "live": "https://api.gateio.ws"}
LISTING_PATH = "/api/v4/futures/usdt/contracts"
