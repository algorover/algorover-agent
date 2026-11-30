"""Upbit instruments: the public instrument provider and the venue's listing."""

from __future__ import annotations

from typing import Any
from algorover.venues import live_instruments


# The adapter's instrument provider (confirmed present before the public provider is opened).
PROVIDER_REF = "nautilus_trader.adapters.upbit.providers:UpbitInstrumentProvider"


def open_public_provider(instrument_id: str) -> Any:
    """Public market list. The provider does not use the account key."""
    from nautilus_trader.adapters.upbit.factories import get_cached_upbit_http_client
    from nautilus_trader.adapters.upbit.providers import UpbitInstrumentProvider

    client = live_instruments._new_http_client(get_cached_upbit_http_client, base_url="https://api.upbit.com", proxy_url=live_instruments._proxy_url())
    return UpbitInstrumentProvider(client=client, config=live_instruments._load_config(instrument_id))
