"""Deribit profile: what the venue fixes about environments, credentials and adapter options."""

from __future__ import annotations

from typing import Any

from algorover.venues import environment

# The adapter's own names for the demo and production environments (``environment.adapter_environment``).
DEMO_ENVIRONMENT = "TESTNET"
LIVE_ENVIRONMENT = "MAINNET"


def apply_mode_constraints(mode: str, options: dict[str, Any]) -> None:
    """Apply the fields the trading mode owns and reject a preset that overrides them."""
    # The mode decides testnet or mainnet, and credentials are stored per mode; a preset cannot
    # route demo requests to mainnet or carry its own keys.
    expected = environment.adapter_environment("DERIBIT", mode)
    configured = options.get("environment")
    if configured is not None and str(getattr(configured, "name", configured)).upper().split(".")[-1] != expected:
        raise ValueError(f"Deribit {mode} requires environment={expected}")
    host = "test.deribit.com" if expected == "TESTNET" else "www.deribit.com"
    for field, endpoint in (("base_url_http", f"https://{host}/api/v2"),
                            ("base_url_ws", f"wss://{host}/ws/api/v2")):
        address = options.get(field)
        # The mode owns the full endpoint; even with the same host it cannot be downgraded to
        # plaintext or carry authentication redirect parameters.
        if address is not None and str(address).rstrip("/") != endpoint:
            raise ValueError(f"Deribit {mode} {field} must use {endpoint}")
        if address is not None:
            options[field] = endpoint
    if any(field in options for field in ("api_key", "api_secret")):
        raise ValueError("Deribit credentials come from the account, not adapter options")
    # The platform only connects futures-type perpetuals; the native default enumerates options
    # and spot too, so restrict to FUTURE to avoid loading the unrelated whole market.
    products = options.get("product_types")
    if products is not None and (
        not isinstance(products, (list, tuple)) or not products
        or any(str(getattr(item, "name", item)).upper().split(".")[-1] != "FUTURE" for item in products)
    ):
        raise ValueError("Deribit supports FUTURE product types only")
    options["product_types"] = ["FUTURE"]
    options["environment"] = expected
