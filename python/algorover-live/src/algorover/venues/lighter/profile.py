"""Lighter profile: what the venue fixes about environments, credentials and adapter options."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from algorover.venues import environment
import re

# The adapter's own names for the demo and production environments (``environment.adapter_environment``).
DEMO_ENVIRONMENT = "TESTNET"
LIVE_ENVIRONMENT = "MAINNET"


def apply_mode_constraints(mode: str, options: dict[str, Any]) -> None:
    """Apply the fields the trading mode owns and reject a preset that overrides them."""
    # The environment chosen by the account owns the signing domain; strategy options cannot
    # switch demo to mainnet.
    expected = environment.adapter_environment("LIGHTER", mode)
    configured = options.get("environment")
    if configured is not None and str(getattr(configured, "name", configured)).upper().split(".")[-1] != expected:
        raise ValueError(f"Lighter {mode} requires environment={expected}")
    # A custom gateway may stay, but an explicit address cannot bypass the official
    # mainnet/testnet separation.
    other = "mainnet" if expected == "TESTNET" else "testnet"
    for field in ("base_url_http", "base_url_ws"):
        address = options.get(field)
        if address and urlsplit(str(address)).hostname == f"{other}.zklighter.elliot.ai":
            raise ValueError(f"Lighter {mode} {field} conflicts with environment={expected}")
    options["environment"] = expected


def parse_credential(field: str, value: str, label: str) -> Any:
    """The saved text of ``field`` as the native config takes it: the two indices become integers."""
    if field not in {"account_index", "api_key_index"}:
        return value
    # An explicit 0x/0X prefix means hexadecimal, no prefix means decimal (leading zeros
    # are kept); the native client only accepts integers.
    text = value.strip()
    hexadecimal = text.lower().startswith("0x")
    pattern = r"0[xX][0-9a-fA-F]+" if hexadecimal else r"[0-9]+"
    if re.fullmatch(pattern, text) is None:
        raise ValueError(f"{label} must be a whole number in decimal or 0x hexadecimal notation")
    parsed = int(text, 16 if hexadecimal else 10)
    lower, upper = (4, 254) if field == "api_key_index" else (0, 2**48 - 2)
    if not lower <= parsed <= upper:
        raise ValueError(f"{label} must be between {lower} and {upper}")
    return parsed
