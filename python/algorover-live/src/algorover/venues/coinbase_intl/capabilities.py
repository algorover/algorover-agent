"""Coinbase International capabilities: what its adapter is measured to do in a live run and a history download."""

from __future__ import annotations

from functools import lru_cache
from importlib import metadata
import json
import os
from pathlib import Path
import platform
import sys

from algorover.venues.capabilities import Gap, GapHit, VenueTrading, bars
from algorover_core.trading.accounts import LIVE

TRADING = VenueTrading(bars("1 3 5 10 15 30", "1"), "venue_account", "configured", native_oms="NETTING")

# Without a start these adapters return only recent fills; once an instance is more than a day old the actual start must still be passed.
REQUIRES_HISTORY_START = True

# Measured gaps that close a mode of this venue (PRD 4.11); each is closed again by a passing retest.
GAPS = (
    Gap("COINBASE_INTL", "demo", "demo_environment",
        "Coinbase Global Derivatives SDK provides a production gateway only", "2026-11-19"),
)

SUBMIT_ORDER_TYPES = frozenset({"MARKET", "LIMIT", "STOP_MARKET", "STOP_LIMIT",
                                "MARKET_IF_TOUCHED", "LIMIT_IF_TOUCHED", "TRAILING_STOP_MARKET"})

SUBMIT_OPERATIONS = frozenset({"modify"})

UNSUPPORTED_TIME_IN_FORCES = frozenset({"GTD", "DAY", "AT_THE_OPEN", "AT_THE_CLOSE"})

# No live capability is registered; the native daily bar at UTC 08:00 is excluded, and 4h and
# UTC daily bars are both synthesized from 1h.
HISTORY_ONLY_BARS = frozenset({"1-MINUTE", "3-MINUTE", "5-MINUTE", "10-MINUTE", "15-MINUTE", "30-MINUTE", "1-HOUR"})


@lru_cache(maxsize=4)
def _runtime_gap(runtime_root: str | None):
    # Both the deploy picker and a direct deploy run in the target Runtime; backtests do not read the live SDK.
    if runtime_root:
        manifest = json.loads((Path(runtime_root) / "RUNTIME.json").read_text(encoding="utf-8"))
        feature = manifest["payload"]["capabilities"].get("coinbase_intl_sdk", {})
        if feature.get("available") is True:
            return None
    else:
        package = next(iter(metadata.distributions(name="coinbase-advanced-py")), None)
        if package is not None and package.version == "2.0.0rc1" and next(iter(metadata.distributions(name="aiohttp")), None) is not None:
            return None
    intel = sys.platform == "darwin" and platform.machine().lower() == "x86_64"
    reason = "coinbase_sdk_intel_mac" if intel else "coinbase_sdk_missing"
    message = ("The cryptography dependency has no supported Intel macOS wheel for Coinbase live features"
               if intel else "The target Runtime lacks the Coinbase Global Derivatives SDK")
    return GapHit(reason, message, {"venue": "COINBASE_INTL", "capability": reason})


def runtime_gaps(mode: str) -> list[GapHit] | None:
    """Live trading needs the SDK in the target Runtime; None leaves the other modes to the registered gaps."""
    if mode != LIVE:
        return None
    reason = _runtime_gap(os.environ.get("ALGOROVER_RUNTIME_ROOT"))
    return [reason] if reason is not None else []
