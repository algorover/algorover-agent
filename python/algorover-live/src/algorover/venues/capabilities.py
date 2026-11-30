"""Exchange adapter capabilities that the recovery model depends on.

Source: a reading of the NautilusTrader 1.228 adapters. Every adapter returns ``None``/empty on both "not found" and
transport errors, so absence is only ever concluded with the multi-cycle rule in
docs/architecture/design/07 section 5. ``order_lookup`` states whether an order can be
looked up by client order id including recent closed history.

Customized adapters without recorded validation remain unverified.
Unverified is not a reason to refuse:
the confirmation shows ``order_lookup_unverified`` and a whole venue is closed only by a
recorded, measured gap (a venue's ``GAPS``, ``known_gaps``) (docs/architecture/adr/0024 supersedes decision D3).
A measured submit boundary can still refuse one strategy on that venue when the strategy
source asks for an order type, an order list, an order modification, or a time in force
the adapter rejects before it sends the order.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from algorover.venues.registry import venue_hook, venues_with


@dataclass(frozen=True)
class AdapterCapabilities:
    order_lookup: str            # reliable | recent_only | none | unverified
    fill_history: bool
    visibility_delay_seconds: int
    account_identity: bool       # adapter can report the exchange account id

    @property
    def live_allowed(self) -> bool:
        """The order lookup is verified reliable. Reported as a fact; it no longer gates live trading."""
        return self.order_lookup == "reliable" and self.fill_history


_UNVERIFIED = AdapterCapabilities("unverified", False, 30, False)


def _declared(venue: str, name: str, default: Any = None) -> Any:
    """What the venue's ``capabilities`` module declares under ``name``; ``default`` when it declares nothing.

    Each venue's facts are in ``venues/<venue>/capabilities.py``; a venue without the fact is not measured."""
    value = venue_hook(venue.upper(), "capabilities", name)
    return default if value is None else value


def _venues_declaring(name: str) -> frozenset[str]:
    return frozenset(venue for venue in venues_with("capabilities") if _declared(venue, name) is not None)


def capabilities(venue: str) -> AdapterCapabilities:
    return _declared(venue, "ADAPTER", _UNVERIFIED)


def verified_venues() -> tuple[str, ...]:
    return tuple(sorted(_venues_declaring("ADAPTER")))


def no_liquidity_side_venues() -> frozenset[str]:
    """Venues whose execution clients report every fill without a liquidity side (``NO_LIQUIDITY_SIDE``):
    a missing liquidity side or a zero fee there says nothing about whether a fill is real."""
    return _venues_declaring("NO_LIQUIDITY_SIDE")


def no_position_report_venues() -> frozenset[str]:
    """Spot venues whose execution clients never report a position (``NO_POSITION_REPORTS``); a run there
    does not schedule Nautilus' periodic position check."""
    return _venues_declaring("NO_POSITION_REPORTS")


def history_start_required_venues() -> frozenset[str]:
    """Venues whose adapters return only recent fills when the start is omitted (``REQUIRES_HISTORY_START``)."""
    return _venues_declaring("REQUIRES_HISTORY_START")


@dataclass(frozen=True)
class VenueTrading:
    # Live bar specs ("<step>-<aggregation>", LAST price, EXTERNAL aggregation) the adapter's
    # bar-spec parser accepts; ``None``: not measured, so nothing is refused here (the adapter
    # reports an unsupported bar when it subscribes). Venues that publish none register a gap (``GAPS``).
    live_bars: frozenset[str] | None
    # set_and_verify: set at connect and read back; set_unverified: set at connect without
    # a read-back (an explicit set error fails the connection); venue_account: the platform
    # can neither set nor read it.
    leverage_control: str
    # readable: read at connect (dual side refused); configured: one-way is configured
    # explicitly; unverified: the platform cannot read it (the plan tells the user).
    position_mode: str
    # "internal": the venue streams no candles, so the node aggregates the EXTERNAL bars a strategy asks for
    # from the trade stream (``apply_live_bar_source`` rewrites them to INTERNAL when a run is prepared).
    external_bars_as: str = "external"
    # OMS the live execution client is constructed with. None: not measured, so a HEDGING preset is not
    # refused. "NETTING": one net position per instrument; a preset that keeps separate position ids cannot run.
    native_oms: str | None = None


def bars(minutes: str, hours: str, days: str = "", weeks: str = "", months: str = "") -> frozenset[str]:
    specs = set()
    for steps, aggregation in ((minutes, "MINUTE"), (hours, "HOUR"), (days, "DAY"), (weeks, "WEEK"), (months, "MONTH")):
        specs.update(f"{step}-{aggregation}" for step in steps.split())
    return frozenset(specs)


_UNKNOWN_TRADING = VenueTrading(None, "venue_account", "unverified")


def venue_trading(venue: str) -> VenueTrading:
    return _declared(venue, "TRADING", _UNKNOWN_TRADING)


_EXTERNAL_SUFFIX = "-EXTERNAL"


def live_bar_type(venue: str, bar_type: str) -> str:
    """The bar type a run subscribes: INTERNAL on a venue that streams no candles, else ``bar_type`` itself."""
    if venue_trading(venue).external_bars_as == "internal" and bar_type.upper().endswith(_EXTERNAL_SUFFIX):
        return bar_type[: -len(_EXTERNAL_SUFFIX)] + "-INTERNAL"
    return bar_type


def apply_live_bar_source(venue: str, record: dict) -> dict:
    """Rewrite the record's EXTERNAL bar types to what ``venue`` can deliver (see ``live_bar_type``), in place.

    Covers the record's markets and every string in the strategy parameters that is exactly one of the
    record's instruments followed by a bar spec (so ``bar_type`` and ``bar_types`` values, however nested).
    """
    if venue_trading(venue).external_bars_as != "internal":
        return record
    instruments = {str(market["instrument_id"]) for market in record.get("markets", []) if market.get("instrument_id")}

    def rewrite(value):
        if isinstance(value, str):
            return live_bar_type(venue, value) if any(value.startswith(f"{item}-") for item in instruments) else value
        if isinstance(value, list):
            return [rewrite(item) for item in value]
        if isinstance(value, dict):
            return {key: rewrite(item) for key, item in value.items()}
        return value

    for market in record.get("markets", []):
        if market.get("bar_type"):
            market["bar_type"] = live_bar_type(venue, str(market["bar_type"]))
    parameters = (record.get("strategy") or {}).get("parameters")
    if isinstance(parameters, dict):
        record["strategy"]["parameters"] = rewrite(parameters)
    return record


def leverage_control(venue: str, account_type: str) -> str:
    """How leverage is set for a run on ``account_type``: the venue's own answer where it depends on the
    account type (its ``leverage_control`` function), else the one in its ``TRADING`` row."""
    own = _declared(venue, "leverage_control")
    return own(account_type) if own is not None else venue_trading(venue).leverage_control


def run_account_type(venue: str, preset_account_type: str) -> str:
    """The account type a run uses: the adapter's own when it defines one, else the preset's."""
    return _declared(venue, "ADAPTER_ACCOUNT_TYPE", preset_account_type.upper())


@dataclass(frozen=True)
class Gap:
    """A capability a venue is measured to lack. Registering one closes ``mode`` for the venue."""

    venue: str
    mode: str          # "demo", "live" or "any"
    capability: str    # "bars", "reduce_only", "order_reports" or "order_type"
    evidence: str      # the test, log or code reading the claim rests on
    date: str


# Only measured facts belong here (PRD 4.11). Each entry is closed again by a passing retest.
# Gate.io was removed on 2026-10-24 after the public futures socket delivered a quote and a
# closed 1-minute bar. Bitget was removed the same day after the demo public socket delivered a
# quote, a five-level book, a trade, and a kline snapshot whose next window advanced. Its reduce-only and
# order-report gaps were removed on 2026-10-24 after scripts/dev/venue_smoke.py on a one-way demo account
# found the resting order by client id and in the open-order list, and refused a reduce-only order with no position.
# Kraken Futures streams no candles (its public socket has book, ticker, trade only), so it is not a gap: a run gets
# its candles aggregated from the trade stream (``VenueTrading.external_bars_as``).
_GAP_MESSAGES = {
    "execution_client": "execution client is not implemented; historical backtests only",
    "demo_environment": "has no demo environment",
    "reduce_only": "does not forward reduce-only orders, which flatten and stop rely on",
    "order_reports": "does not report resting orders, so unresolved orders cannot be reconciled",
}


def known_gaps() -> tuple[Gap, ...]:
    """Every registered gap, from each venue's ``GAPS``."""
    return tuple(gap for venue in venues_with("capabilities") for gap in _declared(venue, "GAPS", ()))


def _gap(venue: str, mode: str | None, capability: str) -> Gap | None:
    return next((gap for gap in known_gaps() if gap.venue == venue.upper() and gap.capability == capability
                 and (mode is None or gap.mode in ("any", mode))), None)


def registered_gaps(venue: str, mode: str) -> list["GapHit"]:
    """Registered gaps that close ``venue`` in ``mode`` whatever the strategy (no demo host, no execution client).

    Prepare refuses these before it asks for credentials, so Upbit demo says it has no demo
    environment instead of naming demo API keys that cannot exist (V4.1 UP-18).
    """
    venue = venue.upper()
    runtime_gaps = _declared(venue, "runtime_gaps")
    if runtime_gaps is not None and (hits := runtime_gaps(mode)) is not None:
        return hits
    return [GapHit(capability, f"{venue} {message}", {"venue": venue, "capability": capability})
            for capability, message in _GAP_MESSAGES.items() if _gap(venue, mode, capability) is not None]


def unsupported_live_bar(venue: str, bar_type: str, mode: str | None = None) -> str | None:
    """Why ``bar_type`` cannot be traded live on ``venue``, or None when nothing is known against it.

    ``bar_type`` is Nautilus' text form ``<instrument>-<step>-<aggregation>-<price>-<source>``.
    INTERNAL bars are aggregated by the node itself and need no venue support. A venue whose
    adapter streams no bars at all is a known gap (``no_live_bars``). A measured venue keeps a
    native interval, builds a missing one from a finer streamed candle, or — when it streams no
    candles — from trades. Anything left over is refused (``interval``). An unmeasured venue
    refuses nothing.
    """
    from algorover.venues.bar_synthesis import duration_ns, parse_bar, stream_source_bar_type

    parsed = parse_bar(bar_type)
    if parsed is None:
        return "unparseable"
    if parsed.source == "INTERNAL":
        return None
    if _gap(venue, mode, "bars") is not None:
        return "no_live_bars"
    trading = venue_trading(venue)
    if trading.live_bars is None:
        return None
    if parsed.price != "LAST":
        return "price_type"
    if parsed.spec in trading.live_bars:
        return None
    if trading.external_bars_as == "internal" and duration_ns(parsed.step, parsed.aggregation) is not None:
        return None
    if stream_source_bar_type(venue, bar_type) is not None:
        return None
    return "interval"


@dataclass(frozen=True)
class GapHit:
    """One reason a configuration cannot run on a venue; ``parameters`` are the failure's parameters."""

    capability: str
    message: str
    parameters: dict


def manifest_session_dependent(manifest: object) -> bool:
    """True only when a marketplace manifest sets the boolean ``session_dependent`` to true.

    The flag records that the strategy itself filters by the US cash session. It does not
    limit a venue. Stock tokens and stock contracts stay 24-hour markets until the venue
    declares ``trading_hours``; only that declaration is compared with this flag.
    A missing field or a non-boolean is not true. The publisher rejects a non-boolean,
    and nothing here guesses from strategy code.
    """
    return isinstance(manifest, dict) and manifest.get("session_dependent") is True


def manifest_shorting_required(manifest: object) -> bool:
    """True only when a marketplace manifest sets ``execution_profile.shorting_required`` to the boolean true.

    The flag says the strategy cannot do its job without selling short. A missing profile or a
    non-boolean is not true, and nothing is guessed from ``benchmark_directionality`` or source code.
    """
    profile = manifest.get("execution_profile") if isinstance(manifest, dict) else None
    return isinstance(profile, dict) and profile.get("shorting_required") is True


def session_hours_block(trading_hours: str | None, session_dependent: bool) -> dict | None:
    """The session mismatch for a venue that declared trading hours, or None.

    No declaration means the venue has not limited its stock tokens or stock contracts,
    so they trade 24 hours and this returns None. ``us_equity`` matches a strategy that
    filters by the US cash session. Any other declaration does not. A strategy that does
    not set ``session_dependent`` is left to the venue's own hours.
    """
    from algorover_core.venue_catalog import US_EQUITY_SESSION

    if trading_hours is None or session_dependent is not True or trading_hours == US_EQUITY_SESSION:
        return None
    return {"code": "session_hours_mismatch", "parameters": {"trading_hours": trading_hours}}


# Nautilus order-type names a strategy may declare in ``required_order_types``.
# The publisher rejects anything else; a malformed declaration is ignored here.
ORDER_TYPE_NAMES = frozenset({
    "MARKET", "LIMIT", "STOP_MARKET", "STOP_LIMIT", "MARKET_TO_LIMIT",
    "MARKET_IF_TOUCHED", "LIMIT_IF_TOUCHED", "TRAILING_STOP_MARKET", "TRAILING_STOP_LIMIT",
})

# Nautilus ``TimeInForce`` names an ``order_factory`` call may pass. A comparison against
# one of these names is not a submit. Only a value in ``_UNSUPPORTED_TIME_IN_FORCES`` closes a venue.
TIME_IN_FORCE_NAMES = frozenset({
    "GTC", "IOC", "FOK", "GTD", "DAY", "AT_THE_OPEN", "AT_THE_CLOSE",
})

# Order types each catalog venue's adapter submit path accepts (2026-10-31, read from the installed
# adapters, not from a failed run). A venue outside this map is not measured and is not refused.
# A strategy that asks for a type outside a listed set is refused before the run starts.
#
# BINANCE futures: binance/futures/enums.py ``futures_valid_order_types``.
# OKX: crates/adapters/okx ``OKX_SUPPORTED_ORDER_TYPES`` (conditional types go through the algo API).
# BYBIT: crates/adapters/bybit submit_order match. TrailingStopMarket is the unsupported arm.
#         The position trading-stop endpoint is a different call and is not this submit path.
#         Reproduced 2026-10-31 on nautilus_pyo3 1.231.0, demo=True, loopback: no request was sent.
# GATEIO, BITGET, ALPACA: each execution module's ``_ORDER_TYPES`` is MARKET and LIMIT.
#         Anything else returns ``UNSUPPORTED_ORDER_TYPE`` before a request is built.
# LONGBRIDGE: execution ``_ORDER_TYPES`` is MARKET and LIMIT (MO/LO). Stops are denied
#         before submit. ``_modify_order`` exists; ``_submit_order_list`` does not.
# HYPERLIQUID: crates/adapters/hyperliquid websocket submit match (trigger orders included).
# KRAKEN: the catalog is USD perpetuals, so this is the futures send-order match
#         (crates/adapters/kraken http/futures/client.rs). Spot trailing stops are a different path.
TRIGGER_ORDER_TYPES = frozenset({
    "MARKET", "LIMIT", "STOP_MARKET", "STOP_LIMIT", "MARKET_IF_TOUCHED", "LIMIT_IF_TOUCHED",
})
# ``order_list`` and ``modify`` when the execution client overrides the live base methods.
# An empty set means the client still raises ``NotImplementedError`` from
# ``LiveExecutionClient._submit_order_list`` / ``_modify_order``. A venue outside this map
# is not measured and is not refused.
ORDER_LIST_AND_MODIFY = frozenset({"order_list", "modify"})
def supports_order_modification(venue: str) -> bool:
    return "modify" in _declared(venue, "SUBMIT_OPERATIONS", ())


# Time-in-force values the installed adapter denies before it builds a request.
# A venue outside this map is not measured and is not refused. A name that is not listed
# for a measured venue is not treated as a confirmed failure.
#
# HYPERLIQUID: ``HyperliquidExecutionClient._check_time_in_force`` returns False for GTD
# (``UNSUPPORTED_TIME_IN_FORCE: GTD not supported by Hyperliquid``) and True for GTC and IOC.
# Reproduced offline on the installed client with an in-memory event stub; ``_submit_order``
# returns before ``submit_order`` when that check fails. No other time in force is recorded here.
# Order combinations (``execution_requirements.order_combinations``) an adapter denies before it
# sends the order. A venue outside this map is not measured and is not refused.
#
# KALSHI: the execution client rejects GTC reduce-only limit orders.
# BITHUMB refuses reduce-only orders. UPBIT accepts reduce-only sells as ordinary spot sells,
# retaining the local marker, but refuses reduce-only buys. Both still refuse base-quantity
# market buys because the venue expects quote currency instead.
SPOT_WALLET_REFUSALS = {
    "MARKET:BUY": ("market buys spend the quote currency, so the adapter refuses a base-quantity market buy "
                   "before sending the order", {"order_type": "MARKET", "order_side": "BUY"}),
    "REDUCE_ONLY": ("spot has no position to reduce, so the adapter refuses reduce-only orders "
                    "before sending the order", {"reduce_only": True}),
}
def unsupported_time_in_forces_of(venue: str) -> frozenset[str] | None:
    """Time-in-force values the venue's adapter denies before it builds a request; None when not measured."""
    return _declared(venue, "UNSUPPORTED_TIME_IN_FORCES")


def manifest_required_order_types(manifest: object) -> tuple[str, ...]:
    """Order types a marketplace manifest says the strategy will submit.

    A missing field, or a value the publisher would reject, leaves this declaration empty.
    Callers union it with ``package_execution_requirements``; this function does not infer
    order types from a strategy name.
    """
    if not isinstance(manifest, dict):
        return ()
    declared = manifest.get("required_order_types")
    if declared is None:
        return ()
    if (not isinstance(declared, list) or not declared or len(declared) != len(set(declared))
            or any(not isinstance(item, str) or item not in ORDER_TYPE_NAMES for item in declared)):
        return ()
    return tuple(declared)


def combined_order_requirements(
    declared: tuple[str, ...], source: dict | None,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Manifest order types unioned with types, operations, and time in force from strategy source.

    Declaration order is kept. Source types follow. Unknown names are dropped.
    Time in force comes only from the source scan; a manifest cannot declare it.
    """
    order_types: list[str] = []
    seen: set[str] = set()
    source_types = () if not isinstance(source, dict) else source.get("order_types") or ()
    for item in (*declared, *source_types):
        if isinstance(item, str) and item in ORDER_TYPE_NAMES and item not in seen:
            seen.add(item)
            order_types.append(item)
    operations: list[str] = []
    seen_operations: set[str] = set()
    source_operations = () if not isinstance(source, dict) else source.get("operations") or ()
    for item in source_operations:
        if item in {"order_list", "modify"} and item not in seen_operations:
            seen_operations.add(item)
            operations.append(item)
    time_in_forces: list[str] = []
    seen_time_in_forces: set[str] = set()
    source_time_in_forces = () if not isinstance(source, dict) else source.get("time_in_forces") or ()
    for item in source_time_in_forces:
        if isinstance(item, str) and item in TIME_IN_FORCE_NAMES and item not in seen_time_in_forces:
            seen_time_in_forces.add(item)
            time_in_forces.append(item)
    return tuple(order_types), tuple(operations), tuple(time_in_forces)


def venue_gaps(venue: str, mode: str, record: dict, *,
               required_order_types: tuple[str, ...] = (),
               required_operations: tuple[str, ...] = (),
               required_time_in_forces: tuple[str, ...] = (),
               required_order_combinations: tuple[str, ...] = (),
               shorting_required: bool = False) -> list[GapHit]:
    """Everything known against running ``record`` on ``venue`` in ``mode`` (PRD 4.11, AC-15).

    The deploy check and the venue selector both call this, so they cannot disagree.
    ``required_order_types`` is the manifest declaration unioned with order-factory calls in
    the strategy source. ``required_operations`` is ``order_list`` and ``modify`` from that
    source. ``required_time_in_forces`` is the time in force on those same calls.
    A measured venue that cannot do one of them is closed; an unmeasured venue is not.
    ``shorting_required`` is the manifest's ``execution_profile.shorting_required``
    (``manifest_shorting_required``): a run on a cash account cannot sell what it does not hold.
    """
    venue = venue.upper()
    venue_record = record["venues"][0]
    account_type = run_account_type(venue, str(venue_record.get("account_type") or ""))
    instruments = [str(market["instrument_id"]) for market in record.get("markets", [])]
    hits: list[GapHit] = []
    own_gaps = _declared(venue, "configuration_gaps")
    if own_gaps is not None:
        hits.extend(own_gaps(mode, account_type, instruments))
    # A cash spot wallet cannot borrow the coin it would sell (Upbit and Bithumb are CASH; broker runs
    # are MARGIN through ``run_account_type``). A strategy that requires shorting would lose its short side.
    if shorting_required and account_type == "CASH":
        hits.append(GapHit("shorting", f"{venue} trades from a cash spot account, which cannot sell short; "
                                       "this strategy requires shorting",
                           {"venue": venue, "capability": "shorting", "account_type": account_type}))
    hits.extend(registered_gaps(venue, mode))
    required_oms = str(venue_record.get("oms_type") or "").upper()
    native_oms = venue_trading(venue).native_oms
    if required_oms == "HEDGING" and native_oms == "NETTING":
        hits.append(GapHit(
            "oms_type",
            f"{venue} execution keeps one net position per instrument and cannot run a HEDGING preset",
            {"venue": venue, "capability": "oms_type", "required": "HEDGING", "available": "NETTING"},
        ))
    for market in record.get("markets", []):
        bar_type = str(market.get("bar_type") or "")
        problem = unsupported_live_bar(venue, bar_type, mode) if bar_type else None
        if problem is not None:
            message = (f"{venue} futures cannot stream the EXTERNAL candles strategies subscribe to, "
                       "so a run would never receive a bar" if problem == "no_live_bars"
                       else f"{venue} does not stream {bar_type} live")
            hits.append(GapHit("bars", message,
                               {"venue": venue, "capability": "bars", "bar_type": bar_type, "problem": problem}))
    # The selector passes in the source scan result; prepare takes the value from the existing
    # record, and old records default to empty.
    source = record.get("execution_requirements")
    combinations = (source.get("order_combinations") or ()) if isinstance(source, dict) else ()
    requested = {*combinations, *required_order_combinations}
    for combination, (message, fields) in _declared(venue, "REFUSED_ORDER_COMBINATIONS", {}).items():
        if combination in requested:
            hits.append(GapHit(
                "order_combination",
                f"{venue} {message}",
                {"venue": venue, "capability": "order_combination", **fields},
            ))
    supported_orders = _declared(venue, "SUBMIT_ORDER_TYPES")
    if supported_orders is not None:
        for order_type in required_order_types:
            if order_type not in supported_orders:
                hits.append(GapHit(
                    "order_type",
                    f"{venue} rejects {order_type} before sending the order",
                    {"venue": venue, "capability": "order_type", "order_type": order_type},
                ))
    supported_operations = _declared(venue, "SUBMIT_OPERATIONS")
    if supported_operations is not None:
        for operation, message in (
            ("order_list", f"{venue} does not submit order lists, so a bracket cannot be sent"),
            ("modify", f"{venue} does not modify resting orders, so a stop or target cannot be moved"),
        ):
            if operation in required_operations and operation not in supported_operations:
                hits.append(GapHit(
                    operation,
                    message,
                    {"venue": venue, "capability": operation},
                ))
    unsupported_time_in_forces = unsupported_time_in_forces_of(venue)
    if unsupported_time_in_forces is not None:
        for time_in_force in required_time_in_forces:
            if time_in_force in unsupported_time_in_forces:
                hits.append(GapHit(
                    "time_in_force",
                    f"{venue} rejects {time_in_force} before sending the order",
                    {"venue": venue, "capability": "time_in_force", "time_in_force": time_in_force},
                ))
    return hits
