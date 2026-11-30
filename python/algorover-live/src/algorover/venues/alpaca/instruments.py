"""Alpaca instruments: the public instrument provider and the venue's listing."""

from __future__ import annotations

from typing import Any
from algorover.venues.preflight import RuntimePreflightError
from algorover.venues import live_instruments


# The adapter's instrument provider (confirmed present before the public provider is opened).
PROVIDER_REF = "nautilus_trader.adapters.alpaca.providers:AlpacaInstrumentProvider"


def open_public_provider(instrument_id: str) -> Any:
    from nautilus_trader.adapters.alpaca.constants import ALPACA_LIVE_BASE_URL
    from nautilus_trader.adapters.alpaca.enums import resolve_alpaca_api_credentials
    from nautilus_trader.adapters.alpaca.http import AlpacaHttpClient
    from nautilus_trader.adapters.alpaca.providers import AlpacaInstrumentProvider

    # Asset lookup authenticates. The account file supplies ALPACA_LIVE_*, and a
    # paper key must not be used for a live confirmation.
    api_key, api_secret = resolve_alpaca_api_credentials(None, None, demo=False)
    missing = [
        name
        for name, value in (("ALPACA_LIVE_API_KEY", api_key), ("ALPACA_LIVE_API_SECRET", api_secret))
        if not value
    ]
    if missing:
        detail = "; ".join(f"environment variable '{name}' must be set" for name in missing)
        raise RuntimePreflightError("live_instrument_unavailable", detail)
    # Construct directly so this client does not occupy the cache the trading node reuses.
    return AlpacaInstrumentProvider(
        client=AlpacaHttpClient(
            api_key=api_key,
            api_secret=api_secret,
            demo=False,
            base_url=ALPACA_LIVE_BASE_URL,
        ),
        config=live_instruments._load_config(instrument_id),
    )
