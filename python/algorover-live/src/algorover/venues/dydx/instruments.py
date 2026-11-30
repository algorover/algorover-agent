"""dYdX instruments: the public instrument provider and the venue's listing."""

from __future__ import annotations

from typing import Any
from algorover.venues import live_instruments


# The adapter's instrument provider (confirmed present before the public provider is opened).
PROVIDER_REF = "nautilus_trader.adapters.dydx.providers:DydxInstrumentProvider"


def open_public_provider(instrument_id: str) -> Any:
    """Public Indexer contract list; reads no wallet or private key."""
    from nautilus_trader.adapters.dydx.factories import get_cached_dydx_http_client
    from nautilus_trader.adapters.dydx.providers import DydxInstrumentProvider

    client = live_instruments._new_http_client(get_cached_dydx_http_client, proxy_url=live_instruments._proxy_url())
    return DydxInstrumentProvider(client=client, config=live_instruments._load_config(instrument_id))
