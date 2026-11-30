"""Kalshi instruments: the public instrument provider and the venue's listing."""

from __future__ import annotations

from typing import Any
from algorover.venues import live_instruments


# The adapter's instrument provider (confirmed present before the public provider is opened).
PROVIDER_REF = "nautilus_trader.adapters.kalshi.providers:KalshiInstrumentProvider"


def open_public_provider(instrument_id: str) -> Any:
    from nautilus_trader.adapters.kalshi.constants import KALSHI_LIVE_HTTP_BASE_URL
    from nautilus_trader.adapters.kalshi.http import KalshiHttpClient
    from nautilus_trader.adapters.kalshi.providers import KalshiInstrumentProvider

    return KalshiInstrumentProvider(client=KalshiHttpClient(KALSHI_LIVE_HTTP_BASE_URL), config=live_instruments._load_config(instrument_id))
