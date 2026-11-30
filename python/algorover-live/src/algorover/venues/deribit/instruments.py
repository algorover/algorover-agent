"""Deribit instruments: the public instrument provider and the venue's listing."""

from __future__ import annotations

from typing import Any
from algorover.venues import live_instruments


# The adapter's instrument provider (confirmed present before the public provider is opened).
PROVIDER_REF = "nautilus_trader.adapters.deribit.providers:DeribitInstrumentProvider"


def open_public_provider(instrument_id: str) -> Any:
    """Mainnet public contract list; the credential-free client only reads ``public/get_instruments``."""
    from nautilus_trader.adapters.deribit.factories import get_cached_deribit_http_client
    from nautilus_trader.adapters.deribit.providers import DeribitInstrumentProvider
    from nautilus_trader.core.nautilus_pyo3 import DeribitProductType

    client = live_instruments._new_http_client(get_cached_deribit_http_client, proxy_url=live_instruments._proxy_url())
    return DeribitInstrumentProvider(client=client, product_types=(DeribitProductType.FUTURE,),
                                     config=live_instruments._load_config(instrument_id))
