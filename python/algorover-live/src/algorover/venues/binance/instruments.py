"""Binance instruments: the public instrument provider and the venue's listing."""

from __future__ import annotations

from typing import Any
from algorover.venues import live_instruments


# The adapter's instrument provider (confirmed present before the public provider is opened).
PROVIDER_REF = "nautilus_trader.adapters.binance.futures.providers:BinanceFuturesInstrumentProvider"


def open_public_provider(instrument_id: str) -> Any:
    from nautilus_trader.adapters.binance.common.enums import BinanceAccountType
    from nautilus_trader.adapters.binance.common.enums import BinanceEnvironment
    from nautilus_trader.adapters.binance.factories import get_cached_binance_http_client
    from nautilus_trader.adapters.binance.futures.providers import BinanceFuturesInstrumentProvider
    from nautilus_trader.common.component import LiveClock

    clock = LiveClock()
    client = live_instruments._new_http_client(
        get_cached_binance_http_client,
        clock=clock,
        account_type=BinanceAccountType.USDT_FUTURES,
        environment=BinanceEnvironment.LIVE,
        proxy_url=live_instruments._proxy_url(),
    )
    return BinanceFuturesInstrumentProvider(
        client=client,
        clock=clock,
        account_type=BinanceAccountType.USDT_FUTURES,
        config=live_instruments._load_config(instrument_id),
    )
