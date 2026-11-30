"""Workspace settings rules: leverage options, managed sizing, fee defaults, the targets a preset offers and the validation of what the user entered. No file access."""

from __future__ import annotations

import math
from typing import Any


LOCKED_SIZING_FIELDS = ("order_fraction", "max_total_exposure_fraction")


# Capital fields stored twice, in the package parameters and in the execution configuration
# (QA1023): when a new revision changes one of them, the inherited execution configuration switches
# to the new value (the last change wins).
PACKAGE_SIZING_FIELDS = ("initial_capital", "leverage", "max_equivalent_leverage")


SUPPORTED_PERIOD_DAYS = (30, 90, 365)


_DEFAULT_MAKER_FEE_BPS = 2.0


_DEFAULT_TAKER_FEE_BPS = 5.0


_STANDARD_LEVERAGE_OPTIONS = (0.5, 1.0, 2.0, 3.0, 5.0, 20.0, 50.0, 100.0)


class UnsupportedVenueModelError(ValueError):
    """Raised when an execution path receives a multi-venue target in v1."""


def _leverage_options(default: float, maximum: float) -> list[float]:
    number = _number(default, "default_leverage", 0.0, maximum)
    if number == 0.0:
        raise ValueError("default_leverage must be greater than 0")
    options = [value for value in _STANDARD_LEVERAGE_OPTIONS if value <= maximum]
    if default > 0 and math.isfinite(default) and default not in options:
        options.append(default)
    return sorted(options)


def _maximum_supported_leverage(manifest: dict[str, Any]) -> float:
    execution = manifest.get("execution_profile")
    value = execution.get("maximum_supported_leverage", 125.0) if isinstance(execution, dict) else 125.0
    maximum = _number(value, "maximum_supported_leverage", 1.0, 125.0)
    assert maximum is not None
    return maximum


def _managed_sizing_contract(preset: dict[str, Any]) -> dict[str, Any] | None:
    from algorover_backtest_core.preset_schema import preset_strategy_values

    values = preset_strategy_values(preset)
    markers = {"order_fraction", "max_total_exposure_fraction"}
    fields = {
        "initial_capital",
        "leverage",
        "order_fraction",
        "max_total_exposure_fraction",
    }
    if not markers.intersection(values):
        return None
    missing = fields.difference(values)
    if missing:
        raise ValueError(f"managed sizing fields are incomplete: missing {sorted(missing)}")
    leverage = _number(values["leverage"], "leverage", 0.0, 125.0)
    if leverage == 0.0:
        raise ValueError("leverage must be greater than 0")
    max_equivalent_leverage = _number(
        values.get("max_equivalent_leverage", leverage),
        "max_equivalent_leverage",
        0.0,
        125.0,
    )
    if max_equivalent_leverage == 0.0:
        raise ValueError("max_equivalent_leverage must be greater than 0")
    return {
        "method": "capital_fraction",
        "scope": "single_position",
        "defaults": {
            "order_fraction": _number(values["order_fraction"], "order_fraction", 0.0, 1.0),
            "max_total_exposure_fraction": _number(
                values["max_total_exposure_fraction"],
                "max_total_exposure_fraction",
                0.0,
                100.0,
            ),
            "max_equivalent_leverage": max_equivalent_leverage,
        },
        "constraints": {
            "order_fraction": {"minimum_exclusive": 0.0, "maximum": 1.0},
            "max_total_exposure_fraction": {"minimum_exclusive": 0.0, "maximum": 100.0},
            "max_equivalent_leverage": {"minimum_exclusive": 0.0, "maximum": 125.0},
        },
    }


def _backtest_assumptions(venue: str) -> list[str]:
    """What a backtest on ``venue`` assumes, for the page to say before one is run."""
    from algorover_core.venue_catalog import CATALOG

    profile = CATALOG.get(venue)
    return list(profile.backtest_assumptions) if profile is not None else []


def _fee_or_default(values: dict[str, Any], field: str, default: float, venue: str = "") -> Any:
    value = values.get(field)
    # A venue whose backtests always run on the catalog's fees fills an empty fee with them; explicit
    # values (including 0) are kept as they are.
    from algorover_core.venue_catalog import CATALOG

    profile = CATALOG.get(venue)
    if value is None and profile is not None and profile.fixed_backtest_fees:
        return getattr(profile, field)
    return default if value is None else value


def _configured_order_leverage(preset: dict[str, Any], sizing: dict[str, Any] | None) -> float | None:
    """The order multiplier comes from the strategy's ``leverage`` and does not borrow the venue's ``default_leverage``."""

    if sizing is None:
        return None
    from algorover_backtest_core.preset_schema import preset_strategy_values

    return float(preset_strategy_values(preset)["leverage"])


def _configured_order_capital(preset: dict[str, Any], sizing: dict[str, Any] | None) -> float | None:
    """The backtest starting capital comes from the strategy's ``initial_capital`` and does not
    borrow the venue's ``starting_balance``."""

    if sizing is None:
        return None
    from algorover_backtest_core.preset_schema import preset_strategy_values

    return float(preset_strategy_values(preset)["initial_capital"])


def _shown_leverage(venue_values: dict[str, Any], order_leverage: float | None) -> float:
    if order_leverage is not None:
        return order_leverage
    return float(venue_values.get("default_leverage", 1.0))


def _shown_starting_balance(venue_values: dict[str, Any], order_capital: float | None) -> float:
    if order_capital is not None:
        return order_capital
    return float(venue_values.get("starting_balance", 100_000.0))


def _target_from_preset(
    target_id: str,
    preset: dict[str, Any],
    maximum_leverage: float,
    order_leverage: float | None = None,
    order_capital: float | None = None,
) -> dict[str, Any]:
    from algorover_backtest_core.preset_schema import preset_markets
    from algorover_backtest_core.preset_schema import preset_venues
    from algorover.venues.derivation import resolve_preset

    resolved = resolve_preset(preset, target_id)
    venue_values = preset_venues(resolved)
    markets = preset_markets(resolved)
    legs = []
    for venue, values in venue_values.items():
        venue_markets = [
            {
                "instrument_id": str(market["instrument_id"]),
                "bar_type": str(market["bar_type"]),
                "venue": str(market["venue"]).upper(),
                "data_type": str(market.get("data_type", "bars")),
            }
            for market in markets
            if str(market.get("venue", "")).upper() == venue
        ]
        if not venue_markets:
            raise ValueError(f"target {target_id} has no markets for venue {venue}")
        shown_leverage = _shown_leverage(values, order_leverage)
        legs.append({
            "id": venue,
            "venue": venue,
            "markets": venue_markets,
            "base_currency": str(values.get("base_currency", "USDT")),
            "account_type": str(values.get("account_type", "MARGIN")),
            "oms_type": str(values.get("oms_type", "NETTING")),
            "backtest_assumptions": _backtest_assumptions(venue),
            "defaults": {
                "starting_balance": _shown_starting_balance(values, order_capital),
                "leverage": shown_leverage,
                "maker_fee_bps": _fee_or_default(values, "maker_fee_bps", _DEFAULT_MAKER_FEE_BPS, venue),
                "taker_fee_bps": _fee_or_default(values, "taker_fee_bps", _DEFAULT_TAKER_FEE_BPS, venue),
            },
            "constraints": {
                "starting_balance": {"minimum": 1.0, "maximum": 1_000_000_000_000.0},
                "leverage_options": _leverage_options(shown_leverage, maximum_leverage),
                "fee_bps": {"minimum": 0.0, "maximum": 10_000.0},
            },
        })
    return {
        "id": target_id,
        "label": " + ".join(leg["venue"] for leg in legs),
        "venue_model": "single_venue" if len(legs) == 1 else "multi_venue",
        "legs": legs,
    }


def _targets(
    preset: dict[str, Any],
    maximum_leverage: float,
    order_leverage: float | None = None,
    order_capital: float | None = None,
) -> list[dict[str, Any]]:
    from algorover_backtest_core.preset_schema import preset_markets
    from algorover_backtest_core.preset_schema import preset_venues
    from algorover.venues.derivation import venue_options
    from algorover_core.venue_catalog import shown_on_dashboard

    options = venue_options(preset)
    if not options:
        configured = list(preset_venues(preset))
        options = configured if len(configured) == 1 else ["+".join(configured)]
    options = [item for item in options if shown_on_dashboard(item)]
    result = []
    for target_id in options:
        if "+" in target_id:
            resolved = dict(preset)
            venue_values = preset_venues(resolved)
            markets = preset_markets(resolved)
            legs = []
            for venue, values in venue_values.items():
                venue_markets = [dict(market) for market in markets if str(market.get("venue", "")).upper() == venue]
                if not venue_markets:
                    raise ValueError(f"target {target_id} has no markets for venue {venue}")
                shown_leverage = _shown_leverage(values, order_leverage)
                legs.append({
                    "id": venue,
                    "venue": venue,
                    "markets": venue_markets,
                    "base_currency": str(values.get("base_currency", "USDT")),
                    "account_type": str(values.get("account_type", "MARGIN")),
                    "oms_type": str(values.get("oms_type", "NETTING")),
                    "backtest_assumptions": _backtest_assumptions(venue),
                    "defaults": {
                        "starting_balance": _shown_starting_balance(values, order_capital),
                        "leverage": shown_leverage,
                        "maker_fee_bps": _fee_or_default(values, "maker_fee_bps", _DEFAULT_MAKER_FEE_BPS, venue),
                        "taker_fee_bps": _fee_or_default(values, "taker_fee_bps", _DEFAULT_TAKER_FEE_BPS, venue),
                    },
                    "constraints": {
                        "starting_balance": {"minimum": 1.0, "maximum": 1_000_000_000_000.0},
                        "leverage_options": _leverage_options(shown_leverage, maximum_leverage),
                        "fee_bps": {"minimum": 0.0, "maximum": 10_000.0},
                    },
                })
            result.append({"id": target_id, "label": " + ".join(venue_values), "venue_model": "multi_venue", "legs": legs})
        else:
            result.append(_target_from_preset(target_id, preset, maximum_leverage, order_leverage, order_capital))
    return result


def _default_settings(target: dict[str, Any], sizing: dict[str, Any] | None) -> dict[str, Any]:
    settings = {
        "starting_balances": {leg["id"]: leg["defaults"].get("starting_balance") for leg in target["legs"]},
        "leverages": {leg["id"]: leg["defaults"].get("leverage") for leg in target["legs"]},
        "maker_fee_bps": {leg["id"]: leg["defaults"].get("maker_fee_bps") for leg in target["legs"]},
        "taker_fee_bps": {leg["id"]: leg["defaults"].get("taker_fee_bps") for leg in target["legs"]},
    }
    if sizing is not None:
        defaults = sizing["defaults"]
        settings["order_fraction"] = defaults["order_fraction"]
        settings["max_total_exposure_fraction"] = defaults["max_total_exposure_fraction"]
        settings["max_equivalent_leverage"] = defaults["max_equivalent_leverage"]
    return settings


def _settings_with_fee_defaults(
    settings: dict[str, Any],
    target: dict[str, Any],
    sizing: dict[str, Any] | None,
) -> dict[str, Any]:
    normalized = {
        field: dict(values) if isinstance(values, dict) else values
        for field, values in settings.items()
    }
    defaults = _default_settings(target, sizing)
    if sizing is None:
        # Unmigrated strategies retain the v1 behavior: leverage remains a
        # package/venue default and cannot silently change strategy sizing.
        normalized["leverages"] = dict(defaults["leverages"])
    if sizing is not None:
        normalized["order_fraction"] = normalized.get("order_fraction", defaults["order_fraction"])
        normalized["max_total_exposure_fraction"] = normalized.get(
            "max_total_exposure_fraction",
            defaults["max_total_exposure_fraction"],
        )
        normalized["max_equivalent_leverage"] = normalized.get(
            "max_equivalent_leverage",
            defaults["max_equivalent_leverage"],
        )
    for field in ("maker_fee_bps", "taker_fee_bps"):
        values = normalized.get(field)
        if not isinstance(values, dict):
            continue
        for leg in target["legs"]:
            leg_id = leg["id"]
            if values.get(leg_id) is None:
                values[leg_id] = defaults[field][leg_id]
    return normalized


class SettingRejected(ValueError):
    """A panel setting outside its limits: which field, why, and the limits it must meet.

    ``reason`` is ``required`` (no finite number given) or ``range``. ``minimum_exclusive`` says the
    lower limit itself is not allowed. The save operation passes these to the page so it can name
    the field instead of a generic "invalid value".
    """

    def __init__(self, field: str, reason: str, minimum: float, maximum: float, *, minimum_exclusive: bool = False) -> None:
        super().__init__(
            f"{field} must be a finite number" if reason == "required"
            else f"{field} must be greater than {minimum:g} and at most {maximum:g}" if minimum_exclusive
            else f"{field} must be between {minimum:g} and {maximum:g}"
        )
        self.field = field
        self.reason = reason
        self.minimum = minimum
        self.maximum = maximum
        self.minimum_exclusive = minimum_exclusive

    def parameters(self) -> dict[str, Any]:
        return {"field": self.field, "reason": self.reason, "minimum": self.minimum, "maximum": self.maximum,
                "minimum_exclusive": self.minimum_exclusive}


def _number(
    value: Any,
    label: str,
    minimum: float,
    maximum: float,
    *,
    allow_none: bool = False,
    minimum_exclusive: bool = False,
) -> float | None:
    if value is None and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise SettingRejected(label, "required", minimum, maximum, minimum_exclusive=minimum_exclusive)
    number = float(value)
    if not minimum <= number <= maximum or (minimum_exclusive and number == minimum):
        raise SettingRejected(label, "range", minimum, maximum, minimum_exclusive=minimum_exclusive)
    return number


def validate_settings(
    settings: Any,
    target: dict[str, Any],
    sizing: dict[str, Any] | None = None,
    *,
    enforce_target_capabilities: bool = True,
    enforce_locked: bool = True,
) -> dict[str, Any]:
    required = {"starting_balances", "leverages", "maker_fee_bps", "taker_fee_bps"}
    optional = {"order_fraction", "max_total_exposure_fraction", "max_equivalent_leverage"}
    if not isinstance(settings, dict) or not required.issubset(settings) or set(settings) - required - optional:
        raise ValueError("configuration settings fields are invalid")
    leg_ids = {leg["id"] for leg in target["legs"]}
    result: dict[str, Any] = {}
    for field in ("starting_balances", "leverages", "maker_fee_bps", "taker_fee_bps"):
        values = settings.get(field)
        if not isinstance(values, dict) or set(values) != leg_ids:
            raise ValueError(f"{field} must cover exactly the target legs")
        result[field] = {}
        for leg in target["legs"]:
            leg_id = leg["id"]
            if field == "starting_balances":
                result[field][leg_id] = _number(values[leg_id], field, 1.0, 1_000_000_000_000.0)
            elif field == "leverages":
                leverage = _number(values[leg_id], field, 0.0, 125.0, minimum_exclusive=True)
                if enforce_target_capabilities and leverage not in leg["constraints"]["leverage_options"]:
                    raise ValueError(f"leverage is not supported for {leg_id}")
                result[field][leg_id] = leverage
            else:
                result[field][leg_id] = _number(values[leg_id], field, 0.0, 10_000.0, allow_none=True)
    if sizing is None:
        pass
    else:
        defaults = sizing["defaults"]
        for field, maximum in (("order_fraction", 1.0), ("max_total_exposure_fraction", 100.0),
                               ("max_equivalent_leverage", 125.0)):
            result[field] = _number(settings.get(field, defaults[field]), field, 0.0, maximum, minimum_exclusive=True)
        if enforce_locked:
            for field in LOCKED_SIZING_FIELDS:
                if result[field] != defaults[field]:
                    raise ValueError(f"{field} is locked to the strategy version")
    return result


def _apply_package_sizing(settings: dict[str, Any], target: dict[str, Any], change: dict[str, Any]) -> None:
    """Write one changed package sizing value into the configuration: capital and order
    multiplier per leg, the maximum equivalent leverage once. ``previous`` becomes what the
    configuration held, so a caller can tell the user what moved."""
    field, value = change["field"], change["current"]
    legs = [leg["id"] for leg in target["legs"]]
    if field == "initial_capital":
        balances = settings.get("starting_balances") if isinstance(settings.get("starting_balances"), dict) else {}
        change["previous"] = next((balances.get(leg) for leg in legs if balances.get(leg) is not None), change["previous"])
        settings["starting_balances"] = {leg: value for leg in legs}
    elif field == "leverage":
        leverages = settings.get("leverages") if isinstance(settings.get("leverages"), dict) else {}
        change["previous"] = next((leverages.get(leg) for leg in legs if leverages.get(leg) is not None), change["previous"])
        settings["leverages"] = {leg: value for leg in legs}
    elif field == "max_equivalent_leverage":
        if settings.get("max_equivalent_leverage") is not None:
            change["previous"] = settings["max_equivalent_leverage"]
        settings["max_equivalent_leverage"] = value


def _sizing_value(values: dict[str, Any], field: str) -> Any:
    """A preset without ``max_equivalent_leverage`` runs with its ``leverage`` (the sizing contract's default)."""
    value = values.get(field)
    return values.get("leverage") if field == "max_equivalent_leverage" and value is None else value


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def ensure_single_venue_workspace(workspace: dict[str, Any]) -> None:
    strategy = workspace.get("strategy", {})
    active = workspace.get("active_configuration", {})
    targets = active.get("targets", [])
    selected = next((target for target in targets if target.get("id") == active.get("selected_target_id")), None)
    if strategy.get("venue_model") != "single_venue" or not isinstance(selected, dict) or len(selected.get("legs", [])) != 1:
        raise UnsupportedVenueModelError("MULTI_VENUE_NOT_SUPPORTED: Live Strategy Workspace v1 supports one venue")
