"""Coinbase International instruments: the public instrument provider and the venue's listing."""

from __future__ import annotations

from typing import Any
from algorover.venues import live_instruments


# The adapter's instrument provider (confirmed present before the public provider is opened).
PROVIDER_REF = "nautilus_trader.adapters.coinbase_intl.providers:CoinbaseIntlInstrumentProvider"


def open_public_provider(instrument_id: str) -> Any:
    from nautilus_trader.adapters.coinbase_intl.providers import CoinbaseIntlInstrumentProvider
    from nautilus_trader.adapters.coinbase_intl.sdk import CoinbaseRest

    return CoinbaseIntlInstrumentProvider(CoinbaseRest(live_instruments._proxy_url()), config=live_instruments._load_config(instrument_id))


def close_public_provider(provider: Any) -> None:
    """The SDK session of the public provider is closed once the instrument is confirmed."""
    provider.client.session.close()
