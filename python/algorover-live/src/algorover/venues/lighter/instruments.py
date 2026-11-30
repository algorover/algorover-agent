"""Lighter instruments: the public instrument provider and the venue's listing."""

from __future__ import annotations

from typing import Any
from algorover.venues import live_instruments


# The adapter's instrument provider (confirmed present before the public provider is opened).
PROVIDER_REF = "nautilus_trader.adapters.lighter.providers:LighterInstrumentProvider"


def open_public_provider(instrument_id: str) -> Any:
    """The public preflight uses a standalone credential-free client and reads no trading private
    key in the process."""
    from nautilus_trader.adapters.lighter.providers import LighterInstrumentProvider
    from nautilus_trader.core import nautilus_pyo3 as native

    client = native.LighterHttpClient(environment=native.LighterEnvironment.MAINNET,
                                       proxy_url=live_instruments._proxy_url(), resolve_credentials=False,
                                       integrator_attribution=False)
    return LighterInstrumentProvider(client=client, product_types=("PERP",),
                                       config=live_instruments._load_config(instrument_id))
