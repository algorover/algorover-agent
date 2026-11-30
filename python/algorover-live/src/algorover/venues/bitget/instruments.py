"""Bitget instruments: the public instrument provider and the venue's listing."""

from __future__ import annotations

from typing import Any
from algorover.venues import live_instruments


# The adapter's instrument provider (confirmed present before the public provider is opened).
PROVIDER_REF = "nautilus_trader.adapters.bitget.providers:BitgetInstrumentProvider"


def open_public_provider(instrument_id: str) -> Any:
    from nautilus_trader.adapters.bitget.enums import BitgetProductType
    from nautilus_trader.adapters.bitget.factories import get_cached_bitget_http_client
    from nautilus_trader.adapters.bitget.providers import BitgetInstrumentProvider

    # Bitget's HTTP client has no proxy argument; the account proxy is ``HTTPS_PROXY``.
    return BitgetInstrumentProvider(
        client=live_instruments._new_http_client(get_cached_bitget_http_client),
        product_types=(BitgetProductType.USDT_FUTURES,),
        config=live_instruments._load_config(instrument_id),
    )
