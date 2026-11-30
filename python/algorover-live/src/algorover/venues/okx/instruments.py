"""OKX instruments: the public instrument provider and the venue's listing."""

from __future__ import annotations

from typing import Any
from algorover.venues import live_instruments


# The adapter's instrument provider (confirmed present before the public provider is opened).
PROVIDER_REF = "nautilus_trader.adapters.okx.providers:OKXInstrumentProvider"


def open_public_provider(instrument_id: str) -> Any:
    from nautilus_trader.adapters.okx.factories import get_cached_okx_http_client
    from nautilus_trader.adapters.okx.providers import OKXInstrumentProvider
    from nautilus_trader.core.nautilus_pyo3 import OKXContractType
    from nautilus_trader.core.nautilus_pyo3 import OKXInstrumentType

    # Public instrument calls do not authenticate. Passing the placeholder stops the
    # client from reading ``OKX_API_KEY``, which this product never sets.
    client = live_instruments._new_http_client(
        get_cached_okx_http_client,
        api_key=live_instruments._PUBLIC_DATA_CREDENTIAL,
        api_secret=live_instruments._PUBLIC_DATA_CREDENTIAL,
        api_passphrase=live_instruments._PUBLIC_DATA_CREDENTIAL,
        proxy_url=live_instruments._proxy_url(),
    )
    return OKXInstrumentProvider(
        client=client,
        instrument_types=(OKXInstrumentType.SWAP,),
        contract_types=(OKXContractType.LINEAR,),
        config=live_instruments._load_config(instrument_id),
    )
