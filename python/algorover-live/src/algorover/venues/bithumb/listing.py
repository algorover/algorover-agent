"""Bithumb listing: the instrument ids in the venue's public instrument list. Pure parsing, no Nautilus."""

from __future__ import annotations

from typing import Any
from algorover.venues import listing as venues_listing


def parse_instrument_ids(payload: Any) -> list[str]:
    """KRW spot markets from ``/v1/market/all``. The venue writes quote-base; the catalog writes base-quote."""
    ids = []
    for row in venues_listing._rows(payload):
        market = str(row.get("market") or "")
        quote, dash, base = market.partition("-")
        if quote == "KRW" and dash and base.isalnum():
            ids.append(f"{base}-KRW.BITHUMB")
    return ids


# The public instrument list request (``venues/listing_fetch.py``): host per mode and path.
LISTING_HOSTS = {"live": "https://api.bithumb.com"}
LISTING_PATH = "/v1/market/all?isDetails=false"
# Modes without a listing source: asking for one is refused with this message.
LISTING_UNAVAILABLE = {"demo": "Bithumb has no demo environment"}
