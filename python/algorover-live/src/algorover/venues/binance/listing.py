"""Binance listing: the instrument ids in the venue's public instrument list. Pure parsing, no Nautilus."""

from __future__ import annotations

from typing import Any
from algorover.venues import listing as venues_listing


def parse_instrument_ids(payload: Any) -> list[str]:
    """Perpetuals in trading; stock perpetuals are ``TRADIFI_PERPETUAL`` and must not be dropped."""
    return [f"{row['symbol']}-PERP.BINANCE" for row in venues_listing._rows(payload, "symbols")
            if row.get("contractType") in {"PERPETUAL", "TRADIFI_PERPETUAL"} and row.get("status") == "TRADING"]


# The public instrument list request (``venues/listing_fetch.py``): host per mode and path.
LISTING_HOSTS = {"demo": "https://demo-fapi.binance.com", "live": "https://fapi.binance.com"}
LISTING_PATH = "/fapi/v1/exchangeInfo"
