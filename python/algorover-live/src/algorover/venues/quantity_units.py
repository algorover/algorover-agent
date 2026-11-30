"""The quantity unit of a Nautilus instrument (``algorover_core.trading.quantity_units`` defines the unit).

Nautilus quantities are in the instrument's own unit: coins where the contract multiplier is 1,
contracts of ``multiplier`` coins where it is not, shares for an equity.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from algorover_core.venue_catalog import CATALOG


def quantity_unit(instrument: Any) -> dict[str, str] | None:
    """The unit of ``instrument``'s quantities; ``None`` when the instrument does not say."""
    if type(instrument).__name__ == "Equity":
        return {"kind": "share"}
    if bool(getattr(instrument, "is_inverse", False)):
        return {"kind": "contract"}
    try:
        multiplier = Decimal(str(instrument.multiplier))
    except (AttributeError, InvalidOperation):
        return None
    name = _unit_name(instrument)
    if name is None or not multiplier.is_finite() or multiplier <= 0:
        return None
    if multiplier == 1:
        return {"kind": "coin", "unit": name}
    return {"kind": "contract", "unit": name, "multiplier": format(multiplier.normalize(), "f")}


def _unit_name(instrument: Any) -> str | None:
    """The name the instrument id uses for what is traded (``1000PEPE`` stays ``1000PEPE``: an adapter's
    base currency can drop that prefix, and the quantity counts the prefixed unit)."""
    instrument_id = str(instrument.id)
    profile = CATALOG.get(instrument_id.rsplit(".", 1)[-1].upper())
    if profile is not None and profile.asset_class != "broker":
        pair = profile.split(instrument_id)
        if pair is not None and pair[0]:
            return pair[0]
    base = getattr(instrument, "base_currency", None)
    code = getattr(base, "code", None) if base is not None else None
    return str(code) if code else None
