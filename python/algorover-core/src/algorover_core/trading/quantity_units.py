"""The unit of an instrument's quantities, as ``market.view.quantity_units`` and a backtest's fills carry it.

Quantities on the protocol are in the instrument's own unit, and that differs by venue: coins where a
contract is one coin, contracts of a fixed number of coins elsewhere, shares for an equity. A unit says
which, so a page can label the number and show contracts as coins (``quantity * multiplier``):

- ``{"kind": "coin", "unit": "SUI"}``
- ``{"kind": "contract", "unit": "ETH", "multiplier": "0.1"}``: one contract is 0.1 ETH
- ``{"kind": "contract"}``: contracts whose size in coins is not a fixed number (inverse contracts)
- ``{"kind": "share"}``

An instrument without a unit is shown as a plain number.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

KINDS = ("coin", "contract", "share")


def valid_unit(value: Any) -> dict[str, str] | None:
    """``value`` when it is a unit, cut to the known keys; else ``None`` (stored and received text is not trusted)."""
    if not isinstance(value, dict) or value.get("kind") not in KINDS:
        return None
    unit = {"kind": str(value["kind"])}
    name, multiplier = value.get("unit"), value.get("multiplier")
    if isinstance(name, str) and 0 < len(name) <= 32:
        unit["unit"] = name
    if "unit" in unit and unit["kind"] == "contract" and isinstance(multiplier, str) and len(multiplier) <= 64:
        try:
            if Decimal(multiplier).is_finite() and Decimal(multiplier) > 0:
                unit["multiplier"] = multiplier
        except InvalidOperation:
            pass
    if unit["kind"] == "coin" and "unit" not in unit:
        return None
    return unit


def base_quantity(quantity: Any, unit: dict[str, str] | None) -> Decimal | None:
    """A quantity in coins: itself for a coin unit, ``quantity * multiplier`` for a contract of a fixed
    size; ``None`` when the unit does not give coins or the quantity is not a number."""
    if not unit or isinstance(quantity, bool) or quantity is None:
        return None
    try:
        amount = Decimal(str(quantity))
    except InvalidOperation:
        return None
    if not amount.is_finite():
        return None
    if unit["kind"] == "coin":
        return amount
    if unit["kind"] == "contract" and "multiplier" in unit:
        return amount * Decimal(unit["multiplier"])
    return None


def _plain(amount: Decimal) -> str:
    text = format(amount, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def base_quantity_text(quantity: Any, unit: dict[str, str] | None) -> str | None:
    """``51.475 ETH``; ``None`` when the quantity cannot be given in coins."""
    amount = base_quantity(quantity, unit)
    return None if amount is None or unit is None else f"{_plain(amount)} {unit['unit']}"


def quantity_text(quantity: Any, unit: dict[str, str] | None) -> str:
    """A quantity in English with its unit, for text a model reads: ``130835.9 SUI``,
    ``51.475 ETH (514.75 contracts)``, ``100 shares``; the plain value when there is no unit."""
    plain = str(quantity)
    if not unit:
        return plain
    coins = base_quantity_text(quantity, unit)
    if unit["kind"] == "coin":
        return coins or plain
    if unit["kind"] == "share":
        return f"{plain} shares"
    return f"{coins} ({plain} contracts)" if coins else f"{plain} contracts"
