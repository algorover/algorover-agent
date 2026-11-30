"""Native adapter client configuration for a history download."""

from __future__ import annotations

from typing import Any
from typing import get_type_hints
from nautilus_trader.common.config import resolve_path
from algorover.venues.adapters import AdapterDescriptor
from algorover.venues.adapters import instantiate_config
from algorover.venues.environment import apply_proxy_url


def _client_config(
    adapter: AdapterDescriptor,
    options: dict[str, Any],
    instrument_id: str,
    default_environment: str | None = None,
):
    config_cls = resolve_path(adapter.data_config_path)
    values = dict(options)
    if default_environment is not None:
        values.setdefault("environment", default_environment)
    if "instrument_provider" in get_type_hints(config_cls):
        values.setdefault(
            "instrument_provider",
            {"load_all": False, "load_ids": [instrument_id]},
        )
    # Catalog pulls reach the venue from the same machine as a trading run, so
    # they follow the account proxy rather than requiring their own setting.
    apply_proxy_url(values, adapter.data_config_path)
    return instantiate_config(adapter.data_config_path, values)
