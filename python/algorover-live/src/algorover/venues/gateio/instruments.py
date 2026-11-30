"""Gate.io instruments: the public instrument provider and the venue's listing."""

from __future__ import annotations

from typing import Any
from algorover.venues import live_instruments


# The adapter's instrument provider (confirmed present before the public provider is opened).
PROVIDER_REF = "nautilus_trader.adapters.gateio.providers:GateioInstrumentProvider"


def open_public_provider(instrument_id: str) -> Any:
    from nautilus_trader.adapters.gateio.enums import GateioProductType
    from nautilus_trader.adapters.gateio.factories import get_cached_gateio_http_client
    from nautilus_trader.adapters.gateio.providers import GateioInstrumentProvider

    return GateioInstrumentProvider(
        client=live_instruments._new_http_client(get_cached_gateio_http_client),
        product_types=(GateioProductType.PERP,),
        config=live_instruments._load_config(instrument_id),
    )
