"""What a custom strategy trades: bar type syntax, changing the market of an ordinary
single-market preset (one symbol and one timeframe on every venue it offers), and replacing,
adding and removing symbols of a preset that trades several markets of one venue, or names its
one market in lists (``basket_choice``, ``retarget_basket``).

A preset names its market twice -- ``strategy.instrument_id``/``strategy.bar_type`` and
``backtest.markets`` (the data a backtest loads) -- once more per venue variant. Changing
only one of them saves a copy that fails its check or, worse, backtests other data than
the strategy trades. ``retarget`` rewrites every one of them together; a venue that does
not list the chosen symbol is removed from the copy, which the caller must confirm.
The package's other presets that trade the same symbol take the change too
(``retarget_followers``), so every configuration of the copy trades what the user chose.

Pure functions over preset dictionaries: no files, no NautilusTrader.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Sequence
from typing import Any

from algorover_core.venue_catalog import CATALOG

# The tokens NautilusTrader reads (``BarType.from_str``): ``<instrument_id>-<step>-<aggregation>-
# <price type>-<source>``, a composite one followed by ``@<step>-<aggregation>-<source>``.
AGGREGATIONS = frozenset({
    "TICK", "TICK_IMBALANCE", "TICK_RUNS", "VOLUME", "VOLUME_IMBALANCE", "VOLUME_RUNS", "VALUE",
    "VALUE_IMBALANCE", "VALUE_RUNS", "MILLISECOND", "SECOND", "MINUTE", "HOUR", "DAY", "WEEK",
    "MONTH", "YEAR", "RENKO",
})
PRICE_TYPES = frozenset({"BID", "ASK", "MID", "LAST", "MARK"})
SOURCES = frozenset({"EXTERNAL", "INTERNAL"})
_SPEC_PARTS = ("step", "aggregation", "price_type", "source")
_STEP = re.compile(r"[1-9][0-9]*\Z")
_VENUE = re.compile(r"[A-Z][A-Z0-9_]*\Z")

# The timeframes a user picks from: those the published strategies run on.
TIMEFRAMES = ("1-MINUTE", "3-MINUTE", "5-MINUTE", "15-MINUTE", "30-MINUTE", "1-HOUR", "2-HOUR", "4-HOUR",
              "6-HOUR", "8-HOUR", "12-HOUR", "1-DAY", "3-DAY", "1-WEEK", "1-MONTH")
QUOTE = "USDT"
# The symbols the published strategies trade on each venue (the markets whose data is known to
# load); a symbol outside the list is not offered to switch to. The symbol a preset already trades
# is never checked against it: the list is a shortlist, not what the venue lists, and changing only
# the timeframe changes no symbol. How a venue spells the perpetual is the catalog's
# (``venue_catalog.CATALOG``).
VENUE_SYMBOLS: dict[str, tuple[str, ...]] = {
    "BINANCE": ("BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "HYPE", "ADA", "AVAX", "LINK", "SUI"),
    "OKX": ("BTC", "ETH", "SOL", "DOGE", "HYPE"),
    "GATEIO": ("BTC", "ETH", "BNB", "HYPE"),
}
SYMBOLS = ("BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "HYPE", "ADA", "AVAX", "LINK", "SUI")
_MARKET_KEYS = ("instrument_id", "bar_type")
_MARKET_SUFFIXES = ("instrument_id", "instrument_ids", "bar_type", "bar_types")
_LIST_SUFFIXES = ("instrument_ids", "bar_types")


class MarketChangeError(ValueError):
    """The preset cannot take the requested market; ``reason`` says why."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


# -- bar types ----------------------------------------------------------------------------

def bar_type_problem(value: object) -> dict[str, Any] | None:
    """``None`` for a well-formed bar type, else ``{"missing": [...], "invalid": [...], "message"}``
    naming the parts (``instrument_id``, ``step``, ``aggregation``, ``price_type``, ``source``)
    that are absent or not readable."""
    if not isinstance(value, str) or not value.strip():
        return _bar_problem(value, ["instrument_id", *_SPEC_PARTS], [])
    standard, _, composite = value.partition("@")
    instrument, dot, rest = standard.rpartition(".")
    if not dot or not instrument:
        return _bar_problem(value, ["instrument_id"], [])
    venue, *spec = rest.split("-")
    missing = [name for index, name in enumerate(_SPEC_PARTS) if index >= len(spec)]
    invalid = [] if _VENUE.fullmatch(venue.upper()) else ["instrument_id"]
    checks = (lambda token: bool(_STEP.fullmatch(token)), lambda token: token.upper() in AGGREGATIONS,
              lambda token: token.upper() in PRICE_TYPES, lambda token: token.upper() in SOURCES)
    invalid += [name for name, token, valid in zip(_SPEC_PARTS, spec, checks) if not valid(token)]
    if len(spec) > len(_SPEC_PARTS):
        invalid.append("format")
    if "@" in value:
        parts = composite.split("-")
        if (len(parts) != 3 or not _STEP.fullmatch(parts[0]) or parts[1].upper() not in AGGREGATIONS
                or parts[2].upper() not in SOURCES):
            invalid.append("composite")
    return _bar_problem(value, missing, invalid) if missing or invalid else None


def _bar_problem(value: object, missing: list[str], invalid: list[str]) -> dict[str, Any]:
    text = value if isinstance(value, str) else ""
    instrument = text.split("@")[0]
    if "." in instrument:
        head, _, tail = instrument.rpartition(".")
        instrument = f"{head}.{tail.split('-')[0]}"
    example = f"{instrument or 'BTCUSDT-PERP.BINANCE'}-1-HOUR-LAST-EXTERNAL"
    words = [name.replace("_", " ") for name in missing]
    message = (f"bar type {text!r} lacks the {', '.join(words)}" if missing
               else f"bar type {text!r} has an unreadable {', '.join(item.replace('_', ' ') for item in invalid)}")
    return {"missing": missing, "invalid": invalid, "example": example,
            "message": f"{message}; expected <instrument_id>-<step>-<aggregation>-<price type>-<source>, e.g. {example}"}


def bar_instrument(bar_type: str) -> str:
    """The instrument a well-formed bar type belongs to."""
    head, _, tail = bar_type.split("@")[0].rpartition(".")
    return f"{head}.{tail.split('-')[0]}"


def bar_covered(bar_type: str, markets: list[dict[str, Any]]) -> bool:
    """Whether the backtest data covers ``bar_type``: an external bar must be one of the markets'
    bar types; a bar the engine aggregates itself (``INTERNAL``) needs its instrument's data."""
    if bar_type in {str(market.get("bar_type", "")) for market in markets}:
        return True
    standard = bar_type.split("@")[0]
    if standard.rsplit("-", 1)[-1].upper() != "INTERNAL":
        return False
    return bar_instrument(bar_type) in {str(market.get("instrument_id", "")).strip() for market in markets}


# -- symbols ------------------------------------------------------------------------------

def instrument_id(venue: str, base: str, quote: str = QUOTE) -> str:
    if venue not in VENUE_SYMBOLS:
        raise KeyError(venue)
    return CATALOG[venue].instrument_template.format(base=base, quote=quote)


def _instrument_base(venue: str, value: str) -> str | None:
    if venue not in VENUE_SYMBOLS:
        return None
    template = re.escape(CATALOG[venue].instrument_template)
    match = re.fullmatch(template.replace(r"\{base\}", "(?P<base>[A-Z0-9]+?)").replace(r"\{quote\}", QUOTE), value)
    return match.group("base") if match else None


def symbol_venues(symbol: str) -> list[str]:
    return [venue for venue, symbols in VENUE_SYMBOLS.items() if symbol in symbols]


# -- one preset's market ------------------------------------------------------------------

def market_choice(preset: dict[str, Any]) -> dict[str, Any]:
    """What the preset trades and what it may be changed to. ``retargetable`` is false (with a
    ``reason``) when the preset is not an ordinary one-market preset whose market can be chosen;
    its market fields are then edited by hand and checked when the revision is saved."""
    try:
        legs = _legs(preset)
    except MarketChangeError as error:
        if error.reason == "markets_complex":
            # Several markets of one venue: each symbol is a slot that can be replaced (basket_choice).
            try:
                return basket_choice(preset)
            except MarketChangeError:
                pass
        return {"retargetable": False, "reason": error.reason, "message": str(error)}
    base = legs[0]
    venues = [leg["venue"] for leg in legs]
    offered = [symbol for symbol in SYMBOLS if symbol in VENUE_SYMBOLS[base["venue"]]]
    if base["symbol"] not in offered:
        offered.insert(0, base["symbol"])
    return {
        "retargetable": True, "reason": None,
        "symbol": base["symbol"], "quote": QUOTE, "timeframe": base["timeframe"],
        "venues": [{key: leg[key] for key in ("venue", "instrument_id", "bar_type")} for leg in legs],
        "symbols": [{"symbol": symbol, "venues": [leg["venue"] for leg in legs if _keeps(leg, symbol)]} for symbol in offered],
        "timeframes": _timeframes(base["timeframe"]),
    }


def retarget(preset: dict[str, Any], symbol: str, timeframe: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The preset trading ``symbol`` on ``timeframe`` everywhere, and the change per venue
    (``update``, ``unchanged`` or ``remove`` for a variant whose venue does not list the symbol).
    A venue already trading ``symbol`` keeps its instrument, so a timeframe-only change is taken
    for any symbol the preset trades."""
    legs = _legs(preset)
    if timeframe not in _timeframes(legs[0]["timeframe"]):
        raise MarketChangeError("timeframe_unsupported", f"timeframe {timeframe!r} is not offered; choose one of {list(TIMEFRAMES)}")
    base_venue = legs[0]["venue"]
    if not _keeps(legs[0], symbol):
        raise MarketChangeError("symbol_unsupported", f"{symbol!r} is not offered on {base_venue}")
    result = copy.deepcopy(preset)
    variants = result["backtest"].get("venue_variants") or {}
    variant_keys = {str(name).strip().upper(): name for name in variants}
    changes = []
    for leg in legs:
        venue = leg["venue"]
        if not _keeps(leg, symbol):
            del variants[variant_keys[venue]]
            changes.append({"venue": venue, "action": "remove", "instrument_id": {"from": leg["instrument_id"], "to": None},
                            "bar_type": {"from": leg["bar_type"], "to": None}})
            continue
        instrument = leg["instrument_id"] if leg["symbol"] == symbol else instrument_id(venue, symbol)
        bar = f"{instrument}-{timeframe}-{leg['price_type']}-EXTERNAL"
        if venue == base_venue:
            strategy, markets = result["strategy"], result["backtest"]["markets"]
        else:
            variant = variants[variant_keys[venue]]
            strategy, markets = variant.setdefault("strategy", {}), variant["markets"]
        strategy.update(instrument_id=instrument, bar_type=bar)
        markets[0].update(instrument_id=instrument, bar_type=bar)
        unchanged = (instrument, bar) == (leg["instrument_id"], leg["bar_type"])
        changes.append({"venue": venue, "action": "unchanged" if unchanged else "update",
                        "instrument_id": {"from": leg["instrument_id"], "to": instrument},
                        "bar_type": {"from": leg["bar_type"], "to": bar}})
    if "venue_variants" in result["backtest"] and not variants:
        del result["backtest"]["venue_variants"]
    return result, changes


def _keeps(leg: dict[str, Any], symbol: str) -> bool:
    """Whether the venue of ``leg`` stays when the preset trades ``symbol``: it already trades it
    there, or the symbol is one offered on that venue."""
    return leg["symbol"] == symbol or symbol in VENUE_SYMBOLS.get(leg["venue"], ())


def _timeframes(current: str) -> list[str]:
    """The offered timeframes; the preset's own stays available even when it is not one of them."""
    return list(TIMEFRAMES) if current in TIMEFRAMES else [current, *TIMEFRAMES]


def _legs(preset: dict[str, Any]) -> list[dict[str, Any]]:
    """The preset's venues, benchmark venue first, each with the one market it trades."""
    from algorover_backtest_core.preset_schema import benchmark_venue, preset_markets, preset_venue_options, resolve_preset

    try:
        preset_markets(preset)
        base_venue = benchmark_venue(preset)
        options = preset_venue_options(preset)
    except (ValueError, TypeError) as error:
        raise MarketChangeError("preset_invalid", str(error)[:300]) from error
    if base_venue is None:
        raise MarketChangeError("markets_complex", "the preset trades on several venues at once")
    if base_venue not in VENUE_SYMBOLS:
        raise MarketChangeError("venue_unsupported", f"markets on {base_venue} cannot be chosen here")
    legs = []
    for venue in options:
        try:
            resolved = resolve_preset(preset, venue)
        except (ValueError, TypeError) as error:
            raise MarketChangeError("preset_invalid", str(error)[:300]) from error
        strategy = resolved.get("strategy")
        markets = resolved["backtest"].get("markets")
        if not isinstance(strategy, dict) or not isinstance(markets, list) or len(markets) != 1 or not isinstance(markets[0], dict):
            raise MarketChangeError("markets_complex", f"the preset does not trade exactly one market on {venue}")
        keys = sorted(key for key in strategy if key.endswith(_MARKET_SUFFIXES))
        if keys != sorted(_MARKET_KEYS):
            raise MarketChangeError("markets_complex", f"the strategy names its markets in {keys}")
        market = markets[0]
        instrument, bar = strategy["instrument_id"], strategy["bar_type"]
        if (instrument, bar) != (market.get("instrument_id"), market.get("bar_type")) or not isinstance(bar, str):
            raise MarketChangeError("markets_inconsistent", f"strategy and backtest.markets name different markets on {venue}")
        match = re.fullmatch(rf"{re.escape(str(instrument))}-([1-9][0-9]*-(?:MINUTE|HOUR|DAY|WEEK|MONTH))-([A-Z]+)-EXTERNAL", bar)
        if match is None or match.group(2) not in PRICE_TYPES:
            raise MarketChangeError("markets_complex", f"the bar type on {venue} is not an external time bar of its instrument")
        symbol = _instrument_base(venue, str(instrument)) if venue in VENUE_SYMBOLS else None
        if venue == base_venue and symbol is None:
            raise MarketChangeError("venue_unsupported", f"{instrument} is not a {QUOTE} perpetual this page can change")
        legs.append({"venue": venue, "instrument_id": instrument, "bar_type": bar, "symbol": symbol,
                     "timeframe": match.group(1), "price_type": match.group(2)})
    legs.sort(key=lambda leg: leg["venue"] != base_venue)
    return legs


# -- the package's other presets ----------------------------------------------------------
# A package may ship more presets than the one being changed (``configs/minimum_balance.json`` next
# to ``default.json``); each is a configuration the user can backtest and deploy. One that trades
# the same symbols follows the change, or the copy would go on trading the old market under that
# configuration. One on other symbols (a preset tuned for ETH) names a market of its own and stays.

def retarget_followers(preset: dict[str, Any], others: dict[str, Any], *, symbol: str | None = None,
                       timeframe: str | None = None, replacements: dict[str, str] | None = None,
                       add: Sequence[str] = (), remove: Sequence[str] = ()) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """What the package's other presets do when ``preset`` takes a market change (``symbol`` and
    ``timeframe``, or ``replacements``, ``add`` and ``remove`` for a basket): the rewritten presets by
    name, and one entry per preset of ``others`` (name -> preset; anything but an object is a file
    that could not be read).

    An entry is ``{"preset", "action", "reason", "symbols", "remove_venues"}``. ``update`` and
    ``unchanged`` are presets that trade ``preset``'s symbols and follow it; a one-market preset on
    another timeframe keeps that timeframe (``timeframe`` says which it ends on). ``keep`` stays as
    it is, with the ``reason``: ``other_symbol``, or why its market cannot be changed here."""
    basket = replacements is not None or bool(add) or bool(remove)
    if basket:
        venue, slots, _ = _slots(preset)
        leading: Any = (venue, frozenset(slot["symbol"] for slot in slots))
    else:
        legs = _legs(preset)
        leading = legs[0]["symbol"]
    changed: dict[str, dict[str, Any]] = {}
    entries: list[dict[str, Any]] = []
    for name in sorted(others):
        other = others[name]
        symbols: list[str] = []
        ends_on: str | None = None
        try:
            if not isinstance(other, dict):
                raise MarketChangeError("preset_invalid", f"configs/{name}.json is not a readable JSON object")
            try:
                if basket:
                    other_venue, other_slots, _ = _slots(other)
                    symbols = [slot["symbol"] for slot in other_slots]
                    if (other_venue, frozenset(symbols)) != leading:
                        raise MarketChangeError("other_symbol", f"configs/{name}.json trades other markets")
                    result, changes = retarget_basket(other, replacements or {}, add=add, remove=remove)
                else:
                    other_legs = _legs(other)
                    symbols = [other_legs[0]["symbol"]]
                    if symbols[0] != leading:
                        raise MarketChangeError("other_symbol", f"configs/{name}.json trades {symbols[0]}")
                    own = other_legs[0]["timeframe"]
                    ends_on = str(timeframe) if own == legs[0]["timeframe"] else own
                    result, changes = retarget(other, str(symbol), ends_on)
            except (KeyError, AttributeError, TypeError) as error:
                raise MarketChangeError("preset_invalid", str(error)[:300]) from error
        except MarketChangeError as error:
            entries.append({"preset": name, "action": "keep", "reason": error.reason, "symbols": symbols, "remove_venues": []})
            continue
        entry = {"preset": name, "action": "update" if result != other else "unchanged", "reason": None, "symbols": symbols,
                 "remove_venues": sorted(item["venue"] for item in changes if item["action"] == "remove")}
        if ends_on is not None:
            entry["timeframe"] = ends_on
        entries.append(entry)
        if result != other:
            changed[name] = result
    return changed, entries


# -- several markets of one venue ---------------------------------------------------------
# A preset that trades (or reads) several markets of one venue names them in many places: scalar
# and list strategy parameters under any name (``instrument_ids``, ``signal_instrument_id``, ...),
# their bar types, ``backtest.markets`` and per-instrument venue settings. Each symbol it uses is a
# slot; replacing a slot's symbol rewrites that instrument everywhere at once, so the strategy, the
# backtest data and the venue settings cannot drift apart. A preset naming its one market in lists
# (``instrument_ids``, ``bar_types``) is a basket of one slot (ADR 0034).
# Adding or removing a slot changes the number of markets, so it is offered only where every place
# naming them is a list in step with ``backtest.markets`` on one shared bar specification
# (``resizable``); how many and which markets the strategy accepts is its own code's to say, which
# the revision check runs. A hand-written venue variant trading the same symbols follows with its own
# spelling; one whose venue does not offer a new symbol is removed, which the caller must confirm.

def basket_choice(preset: dict[str, Any]) -> dict[str, Any]:
    """What a basket trades per slot, what each slot may be replaced by, and whether slots can be
    added and removed (``resize_reason`` says why not)."""
    venue, slots, variants = _slots(preset)
    offered = list(VENUE_SYMBOLS[venue])
    resize_reason = _resize_reason(preset)
    return {
        "retargetable": True, "reason": None, "kind": "basket", "venue": venue, "quote": QUOTE,
        "variant_venues": sorted(variants),
        "slots": [{"symbol": slot["symbol"], "instrument_id": slot["instrument_id"], "bar_types": slot["bar_types"]}
                  for slot in slots],
        # A slot keeps its own symbol even when it is not on the shortlist (it already loads).
        "symbols": offered,
        "resizable": resize_reason is None, "resize_reason": resize_reason,
    }


def retarget_basket(preset: dict[str, Any], replacements: dict[str, str], *, add: Sequence[str] = (),
                    remove: Sequence[str] = ()) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The preset with each ``replacements`` symbol (``{"BTC": "SOL"}``) swapped everywhere, then the
    ``remove`` slots taken out and the ``add`` symbols appended, and one change per slot (``update``,
    ``unchanged`` or ``drop``, then ``add`` per new symbol) followed by one per venue variant
    (``update``, ``unchanged`` or ``remove``). The result must again name distinct markets, at least one."""
    venue, slots, variants = _slots(preset)
    current = [slot["symbol"] for slot in slots]
    add, remove = list(add), list(remove)
    unknown = sorted((set(replacements) | set(remove)) - set(current))
    if unknown:
        raise MarketChangeError("symbol_unsupported", f"{unknown[0]!r} is not a market of this preset")
    both = sorted(set(replacements) & set(remove))
    if both:
        raise MarketChangeError("symbol_conflict", f"{both[0]!r} cannot be replaced and removed at once")
    target = [replacements.get(symbol, symbol) for symbol in current]
    for old, new in zip(current, target):
        if new != old and new not in VENUE_SYMBOLS[venue]:
            raise MarketChangeError("symbol_unsupported", f"{new!r} is not offered on {venue}")
    for new in add:
        if new not in VENUE_SYMBOLS[venue]:
            raise MarketChangeError("symbol_unsupported", f"{new!r} is not offered on {venue}")
    final = [new for old, new in zip(current, target) if old not in remove] + add
    duplicate = sorted({symbol for symbol in final if final.count(symbol) > 1})
    if duplicate:
        raise MarketChangeError("symbol_duplicate", f"{duplicate[0]!r} would be used by two markets of the preset")
    if not final:
        raise MarketChangeError("markets_empty", "the preset must keep at least one market")
    if add or remove:
        reason = _resize_reason(preset)
        if reason is not None:
            raise MarketChangeError("markets_fixed", f"markets cannot be added or removed here ({reason})")
    renames = {slot["instrument_id"]: instrument_id(venue, new)
               for slot, new in zip(slots, target) if new != slot["symbol"]}
    result = copy.deepcopy(preset)
    for section in ("strategy", "backtest"):
        result[section] = _rename_instruments(result[section], renames)
    changes = []
    for slot, new in zip(slots, target):
        if slot["symbol"] in remove:
            changes.append({"venue": venue, "action": "drop", "symbol": {"from": slot["symbol"], "to": None},
                            "instrument_id": {"from": slot["instrument_id"], "to": None},
                            "bar_types": {"from": slot["bar_types"], "to": []}})
            continue
        to = renames.get(slot["instrument_id"], slot["instrument_id"])
        changes.append({"venue": venue, "action": "update" if to != slot["instrument_id"] else "unchanged",
                        "symbol": {"from": slot["symbol"], "to": new},
                        "instrument_id": {"from": slot["instrument_id"], "to": to},
                        "bar_types": {"from": slot["bar_types"], "to": [_rename_text(bar, renames) for bar in slot["bar_types"]]}})
    if add or remove:
        # Remove by slot position from before the replacement, so an instrument of the same name
        # that another slot was renamed to is kept.
        dropped = {index for index, slot in enumerate(slots) if slot["symbol"] in remove}
        added = _resize(result.get("strategy"), result["backtest"]["markets"], dropped, [instrument_id(venue, new) for new in add])
        changes += [{"venue": venue, "action": "add", "symbol": {"from": None, "to": new},
                     "instrument_id": {"from": None, "to": instrument}, "bar_types": {"from": [], "to": [bar]}}
                    for new, (instrument, bar) in zip(add, added)]
    kept = result["backtest"].get("venue_variants") or {}
    for other, (name, spelled) in sorted(variants.items()):
        moved = {old: new for old, new in zip(current, target) if new != old}
        if any(new not in VENUE_SYMBOLS[other] for new in [*moved.values(), *add]):
            del kept[name]
            changes.append({"venue": other, "action": "remove"})
            continue
        other_renames = {spelled[old]: instrument_id(other, new) for old, new in moved.items()}
        original_variant = preset["backtest"]["venue_variants"][name]
        kept[name] = _rename_instruments(original_variant, other_renames)
        if add or remove:
            # A variant may order its markets differently; the positions to remove come from the
            # variant's own original markets.
            dropped_ids = {spelled[old] for old in remove}
            dropped = {index for index, market in enumerate(original_variant["markets"]) if market["instrument_id"] in dropped_ids}
            _resize(kept[name].get("strategy"), kept[name]["markets"], dropped,
                    [instrument_id(other, new) for new in add])
        changes.append({"venue": other, "action": "update" if other_renames or add or remove else "unchanged"})
    if "venue_variants" in result["backtest"] and not kept:
        del result["backtest"]["venue_variants"]
    return result, changes


def _resize(strategy: Any, markets: list[dict[str, Any]], dropped: set[int], added: list[str]) -> list[tuple[str, str]]:
    """Update the market and strategy lists in place by the same slot indexes; return the added
    (instrument ID, bar type) pairs."""
    template = copy.deepcopy(markets[0])
    spec = str(template["bar_type"])[len(str(template["instrument_id"])):]
    pairs = [(instrument, f"{instrument}{spec}") for instrument in added]
    kept = [index for index in range(len(markets)) if index not in dropped]
    markets[:] = ([markets[index] for index in kept]
                  + [{**copy.deepcopy(template), "instrument_id": instrument, "bar_type": bar} for instrument, bar in pairs])
    if isinstance(strategy, dict):
        for key, value in strategy.items():
            if key.endswith("instrument_ids") and isinstance(value, list):
                strategy[key] = [value[index] for index in kept] + [instrument for instrument, _ in pairs]
            elif key.endswith("bar_types") and isinstance(value, list):
                strategy[key] = [value[index] for index in kept] + [bar for _, bar in pairs]
    return pairs


def _resize_reason(preset: dict[str, Any]) -> str | None:
    """Why slots cannot be added to or removed from ``preset``, ``None`` when they can: on every venue
    the strategy must name its markets only in lists in step with ``backtest.markets`` (each
    ``*instrument_ids`` the markets' instruments, each ``*bar_types`` their bars, in order), one bar per
    market on one shared specification, and nothing else in the preset may name a market."""
    from algorover_backtest_core.preset_schema import preset_venue_options, resolve_preset

    try:
        resolved = [resolve_preset(preset, venue) for venue in preset_venue_options(preset) or [None]]
    except (ValueError, TypeError):
        return "preset_invalid"
    for value in resolved:
        strategy = value.get("strategy") if isinstance(value.get("strategy"), dict) else {}
        backtest = value.get("backtest") if isinstance(value.get("backtest"), dict) else {}
        markets = [market for market in backtest.get("markets") or [] if isinstance(market, dict)]
        instruments = [str(market.get("instrument_id", "")) for market in markets]
        bars = [str(market.get("bar_type", "")) for market in markets]
        specs = {bar[len(instrument):] for instrument, bar in zip(instruments, bars)}
        if (len(set(instruments)) != len(instruments) or len(specs) != 1
                or any(not bar.startswith(f"{instrument}-") for instrument, bar in zip(instruments, bars))):
            return "timeframes_mixed"
        named = {key: item for key, item in strategy.items() if key.endswith(_MARKET_SUFFIXES)}
        if not any(key.endswith("instrument_ids") for key in named) or not all(key.endswith(_LIST_SUFFIXES) for key in named):
            return "market_fields_single"
        if any(item != (instruments if key.endswith("instrument_ids") else bars) for key, item in named.items()):
            return "market_lists_unaligned"
        rest = ({key: item for key, item in strategy.items() if key not in named},
                {key: item for key, item in backtest.items() if key not in ("markets", "venue_variants")})
        if _names_market(rest, set(instruments)):
            return "market_named_elsewhere"
    return None


def _names_market(value: Any, instruments: set[str]) -> bool:
    """Whether ``value`` names one of ``instruments`` anywhere: as a value, a bar type of one, or a key."""
    if isinstance(value, str):
        return value in instruments or any(value.startswith(f"{instrument}-") for instrument in instruments)
    if isinstance(value, (list, tuple)):
        return any(_names_market(item, instruments) for item in value)
    if isinstance(value, dict):
        return any(_names_market(key, instruments) or _names_market(item, instruments) for key, item in value.items())
    return False


def _rename_text(value: str, renames: dict[str, str]) -> str:
    """``value`` with its instrument replaced when it is an instrument id or a bar type of one."""
    if value in renames:
        return renames[value]
    for old, new in renames.items():
        # A bar type is the instrument id followed by its specification; a composite one (``@``) repeats nothing.
        if value.startswith(old + "-"):
            return new + value[len(old):]
    return value


def _rename_instruments(value: Any, renames: dict[str, str]) -> Any:
    """Deep copy of ``value`` with every instrument id and bar type renamed, in values and in keys
    (per-instrument settings are keyed by instrument id). All renames apply at once, so two slots
    can swap symbols."""
    if isinstance(value, str):
        return _rename_text(value, renames)
    if isinstance(value, list):
        return [_rename_instruments(item, renames) for item in value]
    if isinstance(value, dict):
        return {(_rename_text(key, renames) if isinstance(key, str) else key): _rename_instruments(item, renames)
                for key, item in value.items()}
    return value


def _slots(preset: dict[str, Any]) -> tuple[str, list[dict[str, Any]], dict[str, tuple[str, dict[str, str]]]]:
    """The benchmark venue and the symbols (in ``backtest.markets`` order) of a several-market preset,
    and per hand-written venue variant its key in the preset and how it spells each symbol."""
    from algorover_backtest_core.preset_schema import benchmark_venue, preset_markets

    try:
        markets = preset_markets(preset)
        venue = benchmark_venue(preset)
    except (ValueError, TypeError) as error:
        raise MarketChangeError("preset_invalid", str(error)[:300]) from error
    backtest = preset.get("backtest") if isinstance(preset.get("backtest"), dict) else {}
    if venue is None:
        raise MarketChangeError("markets_complex", "the preset trades on several venues at once")
    if venue not in VENUE_SYMBOLS:
        raise MarketChangeError("venue_unsupported", f"markets on {venue} cannot be chosen here")
    slots: dict[str, dict[str, Any]] = {}
    for market in markets if isinstance(markets, list) else []:
        instrument = str(market.get("instrument_id", "")) if isinstance(market, dict) else ""
        symbol = _instrument_base(venue, instrument)
        if symbol is None:
            raise MarketChangeError("venue_unsupported", f"{instrument} is not a {QUOTE} perpetual this page can change")
        slot = slots.setdefault(instrument, {"symbol": symbol, "instrument_id": instrument, "bar_types": []})
        bar = market.get("bar_type")
        if isinstance(bar, str) and bar and bar not in slot["bar_types"]:
            slot["bar_types"].append(bar)
    strategy = preset.get("strategy")
    lists = isinstance(strategy, dict) and any(key.endswith(_LIST_SUFFIXES) and isinstance(value, list)
                                               for key, value in strategy.items())
    if not slots or (len(slots) < 2 and not lists):
        raise MarketChangeError("markets_complex", "the preset does not trade several markets or name its market in lists")
    symbols = [slot["symbol"] for slot in slots.values()]
    if len(set(symbols)) != len(symbols):
        raise MarketChangeError("markets_complex", "two markets of the preset share a symbol")
    # Every instrument the strategy names must be one of the markets, or a rename would miss it.
    named = _named_instruments(preset.get("strategy"))
    outside = sorted(named - set(slots))
    if outside:
        raise MarketChangeError("markets_inconsistent", f"the strategy names {outside[0]}, which backtest.markets does not load")
    return venue, list(slots.values()), _variant_spellings(backtest.get("venue_variants"), set(symbols))


def _variant_spellings(variants: Any, symbols: set[str]) -> dict[str, tuple[str, dict[str, str]]]:
    """venue -> (key in ``venue_variants``, symbol -> that venue's instrument id). A variant must trade
    exactly the benchmark's symbols on a venue whose spelling is known, or it cannot be renamed safely."""
    result: dict[str, tuple[str, dict[str, str]]] = {}
    if not variants:
        return result
    if not isinstance(variants, dict):
        raise MarketChangeError("preset_invalid", "backtest.venue_variants must be an object")
    for name, variant in variants.items():
        other = str(name).strip().upper()
        markets = variant.get("markets") if isinstance(variant, dict) else None
        if other not in VENUE_SYMBOLS or not isinstance(markets, list):
            raise MarketChangeError("markets_complex", f"the {other} variant cannot be changed here; edit its markets by hand")
        spelled: dict[str, str] = {}
        for market in markets:
            instrument = str(market.get("instrument_id", "")) if isinstance(market, dict) else ""
            symbol = _instrument_base(other, instrument)
            if symbol is None:
                raise MarketChangeError("markets_complex", f"{instrument} on {other} is not a {QUOTE} perpetual this page can change")
            spelled[symbol] = instrument
        if set(spelled) != symbols:
            raise MarketChangeError("markets_complex", f"the {other} variant trades other symbols than the preset")
        result[other] = (str(name), spelled)
    return result


def _named_instruments(value: Any) -> set[str]:
    """Instrument ids of the preset's venue family named anywhere in the strategy parameters."""
    found: set[str] = set()
    if isinstance(value, str):
        head = value.split("@")[0]
        candidate = bar_instrument(head) if bar_type_problem(value) is None else head
        if re.fullmatch(r"[A-Za-z0-9_\-]+\.[A-Z][A-Z0-9_]*", candidate):
            found.add(candidate)
    elif isinstance(value, list):
        for item in value:
            found |= _named_instruments(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and (key.endswith(_MARKET_SUFFIXES)):
                found |= _named_instruments(item)
    return found
