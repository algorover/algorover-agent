"""Deribit listing: the instrument ids in the venue's public instrument list. Pure parsing, no Nautilus."""

from __future__ import annotations

from typing import Any
from algorover.venues import listing as venues_listing


def parse_instrument_ids(payload: Any) -> list[str]:
    """Same filter for testnet and mainnet; the inverse perpetual ``BTC-PERPETUAL`` does not match
    the name template and so is excluded naturally."""
    return venues_listing._parse_deribit_rpc(payload, "DERIBIT", "Deribit")


# The public instrument list request (``venues/listing_fetch.py``): host per mode and path.
# Testnet and mainnet list different USDC perpetuals; each is fetched from its own host.
LISTING_HOSTS = {"demo": "https://test.deribit.com", "live": "https://www.deribit.com"}
LISTING_PATH = "/api/v2/public/get_instruments?currency=USDC&kind=future&expired=false"
