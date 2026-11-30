"""Kraken instruments: the public instrument provider and the venue's listing."""

from __future__ import annotations

from typing import Any
from algorover.venues import live_instruments


# The adapter's instrument provider (confirmed present before the public provider is opened).
PROVIDER_REF = "nautilus_trader.adapters.kraken.providers:KrakenInstrumentProvider"


def open_public_provider(instrument_id: str) -> Any:
    from nautilus_trader.adapters.kraken.factories import get_cached_kraken_futures_http_client
    from nautilus_trader.adapters.kraken.providers import KrakenInstrumentProvider
    from nautilus_trader.core.nautilus_pyo3 import KrakenProductType

    return KrakenInstrumentProvider(
        http_client_futures=live_instruments._new_http_client(get_cached_kraken_futures_http_client, proxy_url=live_instruments._proxy_url()),
        product_types=[KrakenProductType.FUTURES],
        config=live_instruments._load_config(instrument_id),
    )
