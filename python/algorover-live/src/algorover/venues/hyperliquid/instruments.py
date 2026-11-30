"""Hyperliquid instruments: the public instrument provider and the venue's listing."""

from __future__ import annotations

from typing import Any
from algorover.venues import live_instruments


# The adapter's instrument provider (confirmed present before the public provider is opened).
PROVIDER_REF = "nautilus_trader.adapters.hyperliquid.providers:HyperliquidInstrumentProvider"


def open_public_provider(instrument_id: str) -> Any:
    from nautilus_trader.adapters.hyperliquid.enums import HyperliquidProductType
    from nautilus_trader.adapters.hyperliquid.factories import get_cached_hyperliquid_http_client
    from nautilus_trader.adapters.hyperliquid.providers import HyperliquidInstrumentProvider

    return HyperliquidInstrumentProvider(
        client=live_instruments._new_http_client(get_cached_hyperliquid_http_client, proxy_url=live_instruments._proxy_url()),
        product_types=(HyperliquidProductType.PERP,),
        config=live_instruments._load_config(instrument_id),
    )
