"""Kraken listing: the instrument ids in the venue's public instrument list. Pure parsing, no Nautilus."""

from __future__ import annotations

from typing import Any
from algorover.venues import listing as venues_listing


def parse_instrument_ids(payload: Any) -> list[str]:
    """USD-margined (flexible futures) perpetuals that are tradeable; the inverse ``PI_`` contracts are not mapped."""
    if not isinstance(payload, dict) or payload.get("result") != "success":
        raise venues_listing.ListingError(f"Kraken answered {payload.get('result') if isinstance(payload, dict) else 'none'}")
    return [f"{row['symbol']}.KRAKEN" for row in venues_listing._rows(payload, "instruments")
            if str(row.get("symbol", "")).startswith("PF_") and row.get("type") == "flexible_futures"
            and row.get("tradeable")]


# The public instrument list request (``venues/listing_fetch.py``): host per mode and path.
# demo-futures.kraken.com answers every request with a 301 to a marketing page (2026-10-25, through the
# account proxy), so the live host's public list stands in for demo: a symbol the demo lacks fails at connect.
LISTING_HOSTS = {"demo": "https://futures.kraken.com", "live": "https://futures.kraken.com"}
LISTING_PATH = "/derivatives/api/v3/instruments"
