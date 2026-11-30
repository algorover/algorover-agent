"""Bybit instruments: the public instrument provider and the venue's listing."""

from __future__ import annotations

from typing import Any
from algorover.venues import live_instruments


# The adapter's instrument provider (confirmed present before the public provider is opened).
PROVIDER_REF = "nautilus_trader.adapters.bybit.providers:BybitInstrumentProvider"


def open_public_provider(instrument_id: str) -> Any:
    from nautilus_trader.adapters.bybit.factories import get_cached_bybit_http_client
    from nautilus_trader.adapters.bybit.providers import BybitInstrumentProvider
    from nautilus_trader.core.nautilus_pyo3 import BybitProductType

    client = live_instruments._new_http_client(get_cached_bybit_http_client, proxy_url=live_instruments._proxy_url())
    return BybitInstrumentProvider(
        client=client,
        product_types=(BybitProductType.LINEAR,),
        config=live_instruments._load_config(instrument_id),
    )
