"""Coinbase International listing: the instrument ids in the venue's public instrument list. Pure parsing, no Nautilus."""

from __future__ import annotations

from typing import Any
from algorover.venues import listing as venues_listing


def parse_instrument_ids(payload: Any) -> list[str]:
    """Host-safe parsing: filters by the same market boundary as the adapter, without importing Nautilus."""
    return venues_listing._parse_deribit_rpc(payload, "COINBASE_INTL", "Coinbase")


# The public instrument list request (``venues/listing_fetch.py``): host per mode and path.
LISTING_HOSTS = {"live": "https://drb.coinbase.com"}
LISTING_PATH = "/api/v2/public/get_instruments?currency=USDC&kind=future&expired=false"
# Modes without a listing source: asking for one is refused with this message.
LISTING_UNAVAILABLE = {"demo": "Coinbase international demo listing is not implemented"}


async def request_listing(proxy_url: str | None) -> Any | None:
    """The list through the Coinbase SDK when it is installed; None sends the plain public request
    (a backtest-only environment has no SDK)."""
    from importlib.util import find_spec

    if find_spec("coinbase") is None:
        return None
    import asyncio

    from nautilus_trader.adapters.coinbase_intl.sdk import CoinbaseRest

    async with CoinbaseRest(proxy_url) as rest:
        response = await asyncio.to_thread(rest.client.public_get_instruments, currency="USDC", kind="future", expired=False)
        return response.to_dict()
