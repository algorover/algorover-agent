"""Apply Manifest parameter_definitions constraints to resolved strategy values."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from algorover.venues.preflight import RuntimePreflightError


def manifest_parameter_definitions(manifest: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    definitions = manifest.get("parameter_definitions") if isinstance(manifest, Mapping) else None
    if not isinstance(definitions, list):
        return []
    return [dict(item) for item in definitions if isinstance(item, dict)]


def apply_parameter_definition_constraints(
    strategy_values: Mapping[str, Any],
    definitions: Sequence[Mapping[str, Any]] | None,
) -> None:
    if not definitions:
        return
    for item in definitions:
        path = str(item.get("path", "")).strip()
        if not path.startswith("strategy."):
            continue
        name = path.split(".", 1)[1]
        if name not in strategy_values:
            continue
        _reject_if_invalid(name, strategy_values[name], item)


def _reject_if_invalid(name: str, value: Any, definition: Mapping[str, Any]) -> None:
    constraints = definition.get("constraints")
    if not isinstance(constraints, Mapping):
        return
    number = _finite_number(value)
    if number is None:
        if any(key in constraints for key in ("minimum", "maximum", "exclusive_minimum", "exclusive_maximum")):
            raise RuntimePreflightError("parameter_constraint", f"{name} must be a finite number")
        return
    if "minimum" in constraints and number < float(constraints["minimum"]):
        raise RuntimePreflightError("parameter_constraint", f"{name} is below minimum")
    if "maximum" in constraints and number > float(constraints["maximum"]):
        raise RuntimePreflightError("parameter_constraint", f"{name} is above maximum")
    if "exclusive_minimum" in constraints and number <= float(constraints["exclusive_minimum"]):
        raise RuntimePreflightError("parameter_constraint", f"{name} must be greater than exclusive_minimum")
    if "exclusive_maximum" in constraints and number >= float(constraints["exclusive_maximum"]):
        raise RuntimePreflightError("parameter_constraint", f"{name} must be less than exclusive_maximum")


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number in {float("inf"), float("-inf")}:
        return None
    return number
