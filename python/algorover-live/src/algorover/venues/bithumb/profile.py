"""Bithumb profile: what the venue fixes about environments, credentials and adapter options."""

from __future__ import annotations

from typing import Any
from algorover_core.trading.accounts import LIVE



def apply_mode_constraints(mode: str, options: dict[str, Any]) -> None:
    """Apply the fields the trading mode owns and reject a preset that overrides them."""
    if mode.lower() != LIVE:
        raise ValueError("Bithumb has no demo environment")
    options["environment"] = "LIVE"
