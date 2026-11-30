"""Resolve a preset for any registered venue, deriving the variant it does not declare.

``algorover_core.venue_catalog`` is the single place that knows how a venue spells
an instrument and which account it uses.  This module is the Host-safe seam that
every preset resolution goes through, so a venue no strategy declared still
reduces to an ordinary single-venue preset through the unchanged core
``resolve_preset``.  Explicit ``venue_variants`` win, subject to the legacy dYdX
settlement correction applied to the resolved copy.
"""

from __future__ import annotations

from typing import Any, Mapping

from algorover_backtest_core import preset_schema
from algorover_core.venue_catalog import derivable_venues
from algorover_core.venue_catalog import with_derived_variant


def venue_options(preset: Mapping[str, Any]) -> list[str]:
    """Venues a preset can run on: the declared ones, then the derivable ones."""
    declared = list(preset_schema.preset_venue_options(preset))
    if not declared:
        return declared
    return declared + [venue for venue in derivable_venues(preset) if venue not in declared]


def resolve_preset(preset: dict[str, Any], venue: str | None) -> dict[str, Any]:
    """``algorover_backtest_core`` ``resolve_preset`` that also accepts a derivable venue."""
    source = preset if venue is None else with_derived_variant(preset, venue)
    resolved = preset_schema.resolve_preset(source, venue)
    backtest = resolved.get("backtest")
    venues = backtest.get("venues") if isinstance(backtest, dict) else None
    if not isinstance(venues, dict):
        return resolved
    for name, settings in venues.items():
        if (str(name).strip().upper() == "DYDX" and isinstance(settings, dict)
                and isinstance(settings.get("base_currency"), str)
                and settings["base_currency"].strip().upper() == "USD"):
            # Older installed presets label the account currency as USD; the contract is still quoted
            # in USD, while margin and the account balance are actually USDC.
            # Only the copy of the resolved result is changed; nothing is written back to the
            # installed strategy or the workspace configuration.
            resolved["backtest"] = {**backtest, "venues": {
                **venues, name: {**settings, "base_currency": "USDC"},
            }}
            break
    return resolved
