"""V2 start preflight: exception capability versions and logical market resolution."""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from algorover_core.venue_catalog import CATALOG, instrument_id as catalog_instrument_id
from algorover_core.trading.accounts import LIVE

_V2_LIVE_EXCEPTION_REQUIREMENTS = (
    "order_reject",
    "partial_fill",
    "unknown_fill",
    "disconnect",
    "restart_guard",
)
_PROVIDED_EXCEPTION_CAPABILITIES = {
    "missing_instrument_stop": "1.0.0",
    "emergency_stop": "1.0.0",
    "order_reject": "1.0.0",
    "partial_fill": "1.0.0",
    "unknown_fill": "1.0.0",
    "disconnect": "1.0.0",
    "restart_guard": "1.0.0",
}
_INTERVAL_PATTERN = re.compile(r"([1-9][0-9]*)(m|h|d|-minute|-hour|-day)\Z")
_INTERVAL_UNITS = {
    "m": "MINUTE",
    "h": "HOUR",
    "d": "DAY",
    "-minute": "MINUTE",
    "-hour": "HOUR",
    "-day": "DAY",
}

class RuntimePreflightError(ValueError):
    def __init__(self, code: str, detail: str = "", *, parameters: dict[str, Any] | None = None) -> None:
        message = code if not detail else f"{code}: {detail}"
        super().__init__(message)
        self.code = code
        self.detail = detail
        # A preflight failure carries only public contract constraints, so the service layer can
        # keep the structured diagnostics as they are.
        self.parameters = dict(parameters or {})


def validate_market_currencies(manifest: Mapping[str, Any], venue: str, instrument_ids: Sequence[str]) -> None:
    """The hard execution-currency constraint is independent of the changeable market resolution; omitting the
    declaration keeps the original derived behavior.

    A declaration is one ``{"quote", "settlement"}``; a strategy that supports several kinds of contract (DCA's USDT
    perpetuals and dYdX USD/USDC) writes a list of several, and an instrument matching any one of them passes.
    """
    if "execution_currency_requirements" not in manifest:
        return
    accepted = _accepted_currencies(manifest["execution_currency_requirements"])
    profile = CATALOG.get(venue.upper())
    if not instrument_ids:
        raise RuntimePreflightError("market_resolution", "instrument currency is unknown")
    for identifier in instrument_ids:
        actual = profile.currencies(identifier) if profile is not None else None
        if actual is None:
            raise RuntimePreflightError("market_resolution", "instrument currency is unknown")
        if actual in accepted:
            continue
        quote, settlement = actual
        parameters = {"reason": "market_currency_mismatch", "venue": venue.upper(), "instrument_id": identifier}
        if len(accepted) == 1:
            parameters["required_quote"], parameters["required_settlement"] = accepted[0]
        else:
            # Diagnostic parameters are short text only; several pairs do not change the parameters' value types.
            parameters["accepted_currencies"] = ", ".join(f"{pair[0]}/{pair[1]}" for pair in accepted)
        parameters["actual_quote"], parameters["actual_settlement"] = quote, settlement
        required = " or ".join(f"{pair[0]}/{pair[1]}" for pair in accepted)
        raise RuntimePreflightError(
            "market_resolution",
            f"requires {required} quote/settlement; {identifier} uses {quote}/{settlement}", parameters=parameters,
        )


def _accepted_currencies(value: Any) -> list[tuple[str, str]]:
    """The (quote, settlement) pairs ``execution_currency_requirements`` allows; an empty list or any incomplete entry makes the declaration invalid."""
    items = value if isinstance(value, list) and value else [value]
    pairs = []
    for item in items:
        if (not isinstance(item, dict) or set(item) != {"quote", "settlement"}
                or any(not isinstance(item[key], str) or not re.fullmatch(r"[A-Z0-9]+", item[key])
                       for key in ("quote", "settlement"))):
            raise RuntimePreflightError("market_resolution", "invalid execution currency requirements")
        pairs.append((item["quote"], item["settlement"]))
    return pairs


def _bar_interval(interval: object) -> str:
    # Published manifests may use 3-MINUTE; only the case is normalized, and whitespace, zero
    # values and invalid units are still rejected.
    match = _INTERVAL_PATTERN.fullmatch(str(interval).lower())
    if match is None:
        raise RuntimePreflightError("market_resolution", "data interval is unsupported")
    quantity, unit = match.groups()
    return f"{quantity}-{_INTERVAL_UNITS[unit]}"


def v2_live_exception_requirements() -> tuple[str, ...]:
    return _V2_LIVE_EXCEPTION_REQUIREMENTS


def provided_exception_capabilities() -> dict[str, str]:
    return dict(_PROVIDED_EXCEPTION_CAPABILITIES)


def evaluate_exception_preflight(
    provided: Mapping[str, str],
    required: Sequence[str],
    *,
    mode: str,
) -> tuple[str, ...]:
    missing = tuple(name for name in required if name not in provided or not str(provided[name]).strip())
    if missing and mode == LIVE:
        raise RuntimePreflightError(
            "exception_capability_unavailable",
            "missing " + ", ".join(missing),
        )
    return missing


def discover_venues_for_requirements(
    requirements: Mapping[str, Any],
    available_venues: Sequence[str],
) -> list[str]:
    _require_pair_perpetual_linear(requirements)
    quote = str(requirements.get("quote") or "").upper()
    known = []
    for venue in available_venues:
        name = str(venue).strip().upper()
        profile = CATALOG.get(name)
        # Pair requirements are linear crypto perpetuals. A broker names equities and cannot fill one.
        # A venue that only lists other quotes, such as KRW spot, cannot name this pair.
        if profile is None or profile.asset_class != "crypto":
            continue
        if profile.allowed_quotes and quote not in profile.allowed_quotes:
            continue
        known.append(name)
    return known


def resolve_logical_market(
    requirements: Mapping[str, Any],
    venue: str,
    *,
    preset_markets: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    _require_pair_perpetual_linear(requirements)
    selected = str(venue).strip().upper()
    profile = CATALOG.get(selected)
    if profile is None or profile.asset_class != "crypto":
        raise RuntimePreflightError("market_resolution", f"venue {selected} does not support the required market")
    interval = _bar_interval(requirements["data"]["interval"])
    instrument_id = catalog_instrument_id(
        selected, str(requirements["base"]).upper(), str(requirements["quote"]).upper(),
    )
    bar_type = f"{instrument_id}-{interval}-{str(requirements['data']['price_type']).upper()}-EXTERNAL"
    resolved = {
        "venue": selected,
        "instrument_id": instrument_id,
        "bar_type": bar_type,
        "data_type": str(requirements["data"]["type"]),
        "requirements": dict(requirements),
        "resolver": "algorover.market_resolution/v1",
    }
    if preset_markets is None:
        return resolved
    venue_markets = [
        market
        for market in preset_markets
        if str(market.get("venue", "")).strip().upper() == selected
    ]
    instrument_ids = {str(market.get("instrument_id", "")) for market in venue_markets}
    if len(instrument_ids) != 1:
        raise RuntimePreflightError(
            "market_resolution",
            "preset markets must contain exactly one instrument for the selected venue",
        )
    if instrument_id not in instrument_ids or not any(
        str(market.get("bar_type", "")) == bar_type for market in venue_markets
    ):
        raise RuntimePreflightError(
            "market_resolution",
            "preset instrument does not match resolved market_requirements",
        )
    return resolved


def discover_manifest_markets(
    manifest: Mapping[str, Any],
    available_venues: Sequence[str],
) -> dict[str, Any]:
    requirements = manifest.get("market_requirements")
    if not isinstance(requirements, dict):
        return {"market_requirements": None, "venues": [], "resolved_markets": []}
    markets = []
    for venue in discover_venues_for_requirements(requirements, available_venues):
        resolved = resolve_logical_market(requirements, venue)
        try:
            validate_market_currencies(manifest, venue, [resolved["instrument_id"]])
        except RuntimePreflightError as error:
            if error.parameters.get("reason") != "market_currency_mismatch":
                raise
            continue
        markets.append(resolved)
    return {
        "market_requirements": dict(requirements),
        "venues": [market["venue"] for market in markets],
        "resolved_markets": markets,
    }


def apply_manifest_market_resolution(
    manifest: Mapping[str, Any],
    venue: str,
    preset_markets: Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any] | None:
    requirements = manifest.get("market_requirements")
    resolved = None
    if isinstance(requirements, dict):
        if not str(venue).strip():
            raise RuntimePreflightError("market_resolution", "venue is required")
        resolved = resolve_logical_market(
            requirements, venue, preset_markets=_markets_of_required_instrument(requirements, venue, preset_markets),
        )
    # A custom copy whose instrument was changed may have no logical locator, but the hard
    # execution constraints must still check the actual configuration.
    if preset_markets is not None:
        identifiers = [str(market.get("instrument_id", "")) for market in preset_markets
                       if str(market.get("venue", "")).strip().upper() == venue.strip().upper()]
    elif resolved is not None:
        identifiers = [resolved["instrument_id"]]
    else:
        identifiers = []
    validate_market_currencies(manifest, venue, identifiers)
    return resolved


def _markets_of_required_instrument(
    requirements: Mapping[str, Any],
    venue: str,
    preset_markets: Sequence[Mapping[str, Any]] | None,
) -> Sequence[Mapping[str, Any]] | None:
    """``market_requirements`` describes one market.  A preset that trades several instruments
    on the venue (a pair strategy) is checked against the required instrument alone; one
    that does not trade it at all is still refused."""
    if preset_markets is None:
        return None
    selected = str(venue).strip().upper()
    venue_markets = [market for market in preset_markets if str(market.get("venue", "")).strip().upper() == selected]
    if len({str(market.get("instrument_id", "")) for market in venue_markets}) <= 1:
        return preset_markets
    required = resolve_logical_market(requirements, venue)["instrument_id"]
    narrowed = [market for market in venue_markets if str(market.get("instrument_id", "")) == required]
    if not narrowed:
        raise RuntimePreflightError("market_resolution", "preset instrument does not match resolved market_requirements")
    return narrowed


def apply_manifest_exception_preflight(manifest: Mapping[str, Any], *, mode: str) -> None:
    if not isinstance(manifest.get("market_requirements"), dict) and not isinstance(manifest.get("v2_admission"), dict):
        return
    evaluate_exception_preflight(
        provided_exception_capabilities(),
        v2_live_exception_requirements(),
        mode=mode,
    )


def preset_markets_from_config(config: Mapping[str, Any] | None) -> list[Mapping[str, Any]] | None:
    if not isinstance(config, Mapping):
        return None
    backtest = config.get("backtest")
    if isinstance(backtest, Mapping) and isinstance(backtest.get("markets"), list):
        return list(backtest["markets"])
    if isinstance(config.get("markets"), list):
        return list(config["markets"])
    return None


def pinned_market_cli_args(configuration: Mapping[str, Any]) -> list[str]:
    market = configuration.get("resolved_market")
    if not isinstance(market, Mapping):
        return []
    instrument_id = str(market.get("instrument_id", "")).strip()
    bar_type = str(market.get("bar_type", "")).strip()
    if not instrument_id or not bar_type:
        raise RuntimePreflightError("market_resolution", "resolved_market is incomplete")
    return ["--instrument-id", instrument_id, "--bar-type", bar_type]


def require_pinned_market(
    markets: Sequence[Any],
    *,
    instrument_id: str | None,
    bar_type: str | None,
) -> None:
    instrument = str(instrument_id or "").strip()
    bar = str(bar_type or "").strip()
    if not instrument and not bar:
        return
    if not instrument or not bar:
        raise RuntimePreflightError("market_resolution", "instrument-id and bar-type must be provided together")
    matches = [
        market
        for market in markets
        if _market_field(market, "instrument_id") == instrument and _market_field(market, "bar_type") == bar
    ]
    if len(matches) != 1:
        raise RuntimePreflightError("market_resolution", "pinned instrument does not match selected venue market")


def _market_field(market: Any, name: str) -> str:
    if isinstance(market, Mapping):
        return str(market.get(name, ""))
    return str(getattr(market, name, ""))


def _require_pair_perpetual_linear(requirements: Mapping[str, Any]) -> None:
    data = requirements.get("data")
    if (
        requirements.get("family") != "pair"
        or requirements.get("instrument_kind") != "perpetual"
        or requirements.get("contract_form") != "linear"
        or not isinstance(data, Mapping)
        or data.get("type") != "bars"
    ):
        raise RuntimePreflightError("market_resolution", "only pair linear perpetual bars are supported")
