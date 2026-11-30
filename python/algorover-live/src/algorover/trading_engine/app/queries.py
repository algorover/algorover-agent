"""Read-only answers of the account engine: snapshot, events, orders, fills, positions, the market view and logs.

Every query reads the journal and the engine's in-memory views; none of them writes."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import time
from typing import Any, Callable
from algorover_core.trading.protocol import ProtocolError
from algorover.trading_engine.rules import state as rules
from algorover.trading_engine.venue_specific import engine_venue
from algorover_core.trading.quantity_units import valid_unit
from algorover.trading_engine.app import commands as commands_module
from algorover.trading_engine.app import engine as engine_module
from algorover.trading_engine.store.journal import parse_time
from algorover.trading_engine.app import ledger as ledger_module
from algorover.trading_engine.store import account as account_store
from algorover.trading_engine.store import commands as commands_store
from algorover.trading_engine.store import exposures as exposures_store
from algorover.trading_engine.store import fills as fills_store
from algorover.trading_engine.store import instances as instances_store
from algorover.trading_engine.store import intents as intents_store


def _q_snapshot(engine: engine_module.Engine, arguments: dict[str, Any]) -> dict[str, Any]:
    seq = engine.journal.last_event_seq()
    instances = instances_store.live_by_creation(engine.journal)
    exposures = exposures_store.ordered(engine.journal)
    open_intents = intents_store.open_summary(engine.journal)
    resume_block = engine.instances._resume_block(instances)  # one read of the instance set for every view
    return {
        "trading_account_key": engine.config.trading_account_key,
        "venue": engine.config.venue, "mode": engine.config.mode,
        "engine": engine.engine_view(),
        "instances": [engine.instances._instance_view(row, resume_block) for row in instances],
        "exposures": [rules.exposure_state(row) for row in exposures],
        "open_intents": open_intents,
        "seq": seq,
    }


def _q_engine(engine: engine_module.Engine, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"engine": engine.engine_view(), "seq": engine.journal.last_event_seq()}


def _q_events(engine: engine_module.Engine, arguments: dict[str, Any]) -> dict[str, Any]:
    limit = max(1, min(int(arguments.get("limit", 200)), 500))
    types = tuple(str(item) for item in arguments.get("types") or ())
    if "before_seq" in arguments:
        if "since_seq" in arguments or "wait_seconds" in arguments:
            raise ProtocolError("arguments_invalid", "before_seq cannot be combined with since_seq or wait_seconds")
        rows = engine.journal.events_before(int(arguments["before_seq"]), limit + 1, types)
        return {"events": rows[:limit][::-1], "has_more": len(rows) > limit}
    since = int(arguments.get("since_seq", 0))
    wait = max(0.0, min(float(arguments.get("wait_seconds", 0)), 25.0))
    oldest = engine.journal.oldest_event_seq()
    if since and oldest and since < oldest - 1:
        return {"resync": True, "events": [], "last_seq": engine.journal.last_event_seq()}
    deadline = time.monotonic() + wait
    while True:
        events = engine.journal.events_since(since, limit, types)
        if events or time.monotonic() >= deadline:
            return {"resync": False, "events": events, "last_seq": events[-1]["seq"] if events else since}
        time.sleep(0.2)


def _q_command(engine: engine_module.Engine, arguments: dict[str, Any]) -> dict[str, Any]:
    if arguments.get("command_id"):
        row = commands_store.by_id(engine.journal, str(arguments["command_id"]))
    else:
        row = commands_store.by_idempotency_key(engine.journal, str(arguments.get("name")), str(arguments.get("idempotency_key")))
    if row is None:
        raise ProtocolError("command_not_found")
    return {"command": commands_module.command_view(row)}


def _paged(engine: engine_module.Engine, read: Callable[..., list[dict[str, Any]]], arguments: dict[str, Any]) -> dict[str, Any]:
    limit = max(1, min(int(arguments.get("limit", 50)), 200))
    offset = max(0, int(arguments.get("offset", 0)))
    rows = read(engine.journal, limit + 1, offset)
    return {"items": rows[:limit], "has_more": len(rows) > limit, "offset": offset}


def _q_orders(engine: engine_module.Engine, arguments: dict[str, Any]) -> dict[str, Any]:
    return _paged(engine, intents_store.page, arguments)


def _q_fills(engine: engine_module.Engine, arguments: dict[str, Any]) -> dict[str, Any]:
    # The fill that closed a position carries that position's realized P&L (after fees); other fills none.
    if arguments.get("group") == "order":
        return _q_order_fills(engine, arguments)
    page = _paged(engine, fills_store.page_with_realized_pnl, arguments)
    _complete_fill_order_types(engine, page["items"])
    return page


def _q_order_fills(engine: engine_module.Engine, arguments: dict[str, Any]) -> dict[str, Any]:
    limit = max(1, min(int(arguments.get("limit", 50)), 200))
    offset = max(0, int(arguments.get("offset", 0)))
    rows = fills_store.page_by_order(engine.journal, limit + 1, offset)
    orders: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        key = (row["venue"], row.pop("order_key"))
        row.pop("row_id")
        orders.setdefault(key, []).append(row)
    groups = list(orders.values())[:limit]
    _complete_fill_order_types(engine, [fill for fills in groups for fill in fills])
    return {"items": [_order_row(fills) for fills in groups], "has_more": len(orders) > limit, "offset": offset}


def _order_row(fills: list[dict[str, Any]]) -> dict[str, Any]:
    """One order of the fills list from its fills, newest first."""
    latest = fills[0]
    quantity = sum((Decimal(str(fill["quantity"])) for fill in fills), Decimal(0))
    notional = sum((Decimal(str(fill["quantity"])) * Decimal(str(fill["price"])) for fill in fills), Decimal(0))
    # The average price keeps 4 more decimal places than the finest fill price, to avoid the long tail
    # of a non-terminating division.
    places = max(-Decimal(str(fill["price"])).as_tuple().exponent for fill in fills) + 4
    average = (notional / quantity).quantize(Decimal(1).scaleb(-places)).normalize() if quantity else None
    # Commissions are totalled per currency; when one fill has no commission the total is unknown.
    fees: dict[str, Decimal] = {}
    parts = [ledger_module.commission_parts(fill.get("commission")) for fill in fills]
    for amount, currency in (part for part in parts if part is not None):
        fees[currency] = fees.get(currency, Decimal(0)) + amount
    commissions = None if None in parts else [f"{format(amount, 'f')} {currency}".strip() for currency, amount in fees.items()]
    # One order closes a position at most once, and the P&L is that of this close.
    closes = [(Decimal(str(fill["realized_pnl"])), fill["realized_currency"]) for fill in fills if fill.get("realized_pnl") is not None]
    currencies = {currency for _, currency in closes}
    realized_currency = next(iter(currencies)) if len(currencies) == 1 else None
    liquidity = {fill.get("liquidity_side") for fill in fills}
    order = latest.get("client_order_id")
    return {"client_order_id": order if order not in (None, "", "None") else None,
            "venue": latest["venue"], "instrument_id": latest["instrument_id"],
            "side": latest["side"], "order_type": next((fill["order_type"] for fill in fills if fill.get("order_type")), None),
            "instance_id": latest.get("instance_id"), "quantity": format(quantity, "f"),
            "price": format(average, "f") if average is not None else None, "commissions": commissions,
            "liquidity_side": next(iter(liquidity)) if len(liquidity) == 1 else None, "ts_event": latest["ts_event"],
            "realized_pnl": format(sum(amount for amount, _ in closes), "f") if realized_currency else None,
            "realized_currency": realized_currency, "fills": fills}


def _complete_fill_order_types(engine: engine_module.Engine, items: list[dict[str, Any]]) -> None:
    """Fills written without an order type are completed from the order they belong to.

    The stored row stays unchanged. A fill with no matching intent keeps a missing type, and the
    trading page shows that as unknown.
    """
    missing = [item for item in items if not item.get("order_type") and item.get("client_order_id")]
    if not missing:
        return
    ids = tuple(dict.fromkeys(item["client_order_id"] for item in missing))
    rows = intents_store.order_types(engine.journal, ids)
    types = {row["client_order_id"]: row["order_type"] for row in rows if row.get("order_type")}
    for item in missing:
        order_type = types.get(item["client_order_id"])
        if order_type:
            item["order_type"] = order_type


def _q_positions(engine: engine_module.Engine, arguments: dict[str, Any]) -> dict[str, Any]:
    return _paged(engine, exposures_store.page_with_position, arguments)


def _q_instance(engine: engine_module.Engine, arguments: dict[str, Any]) -> dict[str, Any]:
    row = instances_store.by_id(engine.journal, str(arguments.get("instance_id")))
    if row is None:
        raise ProtocolError("instance_not_found")
    segments = instances_store.recent_segments(engine.journal, row["instance_id"])
    return {"instance": engine.instances._view_of(row), "spec_summary": row["spec"].get("summary", {}), "segments": segments}


# A balance read or a latest reconciliation older than 3 reconciliation intervals is treated as
# "possibly stale".
ACCOUNT_STALE_SECONDS = 3 * engine_module.RECONCILE_INTERVAL_SECONDS


def _q_market(engine: engine_module.Engine, arguments: dict[str, Any]) -> dict[str, Any]:
    """What the trading page shows about money (D53): positions with price and P&L, realized
    P&L per instance, and the latest account balances with the time they were read.

    Positions and prices come from the running node; without one, positions are the
    journaled exposures (quantity only). Balances are the last healthy account read.
    """
    return engine_venue(engine.config).market_query(engine, arguments, _q_market_locked)


def _journal_position_owners(engine: engine_module.Engine) -> dict[str, tuple[str, Decimal]]:
    """Instrument -> (owning instance, signed quantity the journal accounted for), from the exposures
    an instance owns. After an engine restart ``syncing`` still names the last owner (07 section 6)."""
    owners: dict[str, tuple[str, Decimal]] = {}
    for row in exposures_store.position_owners(engine.journal):
        try:
            owners[row["instrument_id"]] = (row["instance_id"], Decimal(str(row["position_qty"] or "0")))
        except InvalidOperation:
            continue
    return owners


def _with_journal_owner(position: dict[str, Any], owners: dict[str, tuple[str, Decimal]]) -> dict[str, Any]:
    """A node position whose strategy Nautilus no longer knows (a node rebuilt without the instance
    holds it under EXTERNAL) keeps its owner (EP-416).

    The journal's owner is taken only when its direction and quantity are the venue position on
    screen; anything else would hang another strategy's position on this instance. A position that
    still has no owner is marked ``owner_unverified``: the page says so instead of calling it the
    platform's. The node's own view is copied, not rewritten."""
    if position.get("instance_id") is not None:
        return position
    owner = owners.get(position["instrument_id"])
    try:
        signed = Decimal(str(position["quantity"])) * (-1 if position.get("side") == "SHORT" else 1)
    except InvalidOperation:
        signed = None
    if owner is not None and signed is not None and owner[1] == signed:
        return {**position, "instance_id": owner[0]}
    return {**position, "owner_unverified": True}


def _account_rows_with_position_pnl(rows: list[dict[str, Any]], positions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """EP-590: when the venue reports equity but no account-level floating P&L (Bitget UTA ``assets`` rows), fill it
    in from the unrealized P&L of positions in the same settlement currency and mark
    ``unrealized_pnl_source="positions"``. Only rows that report equity (derivatives accounts) are filled in; spot
    cash rows are left alone. Nothing is filled in when any position in that currency has no current P&L (no mark
    price, stale market data), and no 0 is made up when there are no positions. Account-level fields the venue
    reported keep their values."""
    totals: dict[str, Decimal] = {}
    unknown: set[str] = set()
    for position in positions:
        currency = position.get("currency")
        if not isinstance(currency, str) or not currency:
            continue
        currency = currency.upper()
        pnl = position.get("unrealized_pnl")
        if pnl is None or position.get("mark_stale") is True:
            unknown.add(currency)
            continue
        try:
            totals[currency] = totals.get(currency, Decimal(0)) + Decimal(str(pnl))
        except InvalidOperation:
            unknown.add(currency)
    if not totals:
        return rows
    result = []
    for row in rows:
        currency = str(row.get("currency") or "").upper()
        if (row.get("unrealized_pnl") is None and row.get("equity") is not None
                and currency in totals and currency not in unknown):
            row = {**row, "unrealized_pnl": str(totals[currency]), "unrealized_pnl_source": "positions"}
        result.append(row)
    return result


def _q_market_locked(engine: engine_module.Engine, arguments: dict[str, Any]) -> dict[str, Any]:
    with engine._lock:
        view = engine._market
        live_account = engine._account
        reconciled = dict(engine._reconciled) if engine._reconciled else None
    realized: dict[tuple[str | None, str], Decimal] = {}
    # The same amounts per market (protocol 1.14): a strategy on several markets of the venue shows
    # which of them earned or lost. Each amount is added to both, so the two always agree.
    by_market: dict[tuple[str | None, str, str], Decimal] = {}

    def add(instance_id: str | None, currency: str, amount: str | None, instrument_id: str | None = None) -> None:
        if amount is not None:
            realized[(instance_id, currency)] = realized.get((instance_id, currency), Decimal(0)) + Decimal(amount)
            if instrument_id is not None and currency is not None:
                key = (instance_id, instrument_id, currency)
                by_market[key] = by_market.get(key, Decimal(0)) + Decimal(amount)

    for row in fills_store.realized_pnl_rows(engine.journal):
        add(row["instance_id"], row["currency"], row["realized_pnl"], row["instrument_id"])
    venue = engine_venue(engine.config)
    positions = venue.market_positions(engine, view, add)
    if positions is not None:
        pass
    elif view is not None:
        owners = _journal_position_owners(engine)
        positions = [_with_journal_owner(position, owners) for position in view["positions"]]
        for position in positions:
            add(position["instance_id"], position["currency"], position["realized_pnl"], position["instrument_id"])
    else:
        positions = []
        for row in exposures_store.not_flat(engine.journal):
            quantity = Decimal(row["position_qty"] or "0")
            if quantity == 0:
                continue
            positions.append({"instrument_id": row["instrument_id"], "instance_id": row.get("instance_id"),
                              "side": "LONG" if quantity > 0 else "SHORT", "quantity": str(abs(quantity)),
                              "avg_px_open": None, "mark_price": None, "unrealized_pnl": None, "realized_pnl": None,
                              "currency": None, "ts_opened": None})
    snapshot = account_store.latest_snapshot(engine.journal)
    # A running node reads the account every 6 s and keeps it only in memory; it is used when newer than
    # the one from the latest reconciliation in the journal.
    if live_account is not None and (snapshot is None or parse_time(live_account["read_at"]) > parse_time(snapshot["ts"])):
        snapshot = {"ts": live_account["read_at"], "payload": live_account["rows"]}
    read_at = snapshot["ts"] if snapshot else None
    stale = read_at is None or (engine.clock() - parse_time(read_at)).total_seconds() > ACCOUNT_STALE_SECONDS
    if reconciled is not None:
        reconciled["stale"] = (engine.clock() - parse_time(reconciled["at"])).total_seconds() > ACCOUNT_STALE_SECONDS
    # The time of the last success is kept apart from the currently valid data; during a failure old
    # balances and old positions are still not shown.
    snapshot, read_at, stale, reconciled, account_extra, top_extra = venue.market_account(
        engine, snapshot, read_at, stale, reconciled)
    return {
        "node_running": view is not None, "updated_at": view["updated_at"] if view else None,
        "positions": positions,
        "realized_pnl": [{"instance_id": instance_id, "currency": currency, "amount": str(amount)}
                         for (instance_id, currency), amount in sorted(realized.items(), key=lambda item: (item[0][0] or "", item[0][1]))],
        "realized_pnl_by_market": [
            {"instance_id": instance_id, "instrument_id": instrument_id, "currency": currency, "amount": str(amount)}
            for (instance_id, instrument_id, currency), amount
            in sorted(by_market.items(), key=lambda item: (item[0][0] or "", item[0][1], item[0][2]))],
        "account": {"rows": (_account_rows_with_position_pnl(snapshot["payload"], positions)
                             if snapshot and view is not None and venue.account_rows_include_position_pnl
                             else snapshot["payload"] if snapshot else []),
                    "read_at": read_at, "stale": stale,
                    **account_extra,
                    # Only a venue that names its registered settlement wallet sets it; USDT or a
                    # cross-currency valuation must not pass for that wallet.
                    "preferred_currency": venue.preferred_account_currency},
        "reconcile": reconciled,
        # Protocol 1.20: what a quantity of each instrument counts, for every instrument a node of this
        # account has loaded; an instrument without an entry is shown as a plain number.
        "quantity_units": {instrument_id: unit for instrument_id, unit
                           in ((key, valid_unit(value)) for key, value in sorted(account_store.quantity_units(engine.journal).items()))
                           if unit is not None},
        **top_extra,
    }


def _q_logs(engine: engine_module.Engine, arguments: dict[str, Any]) -> dict[str, Any]:
    """Recent engine and node log lines (D55); with ``instance_id``, only that strategy's."""
    from algorover.trading_engine.logs import query

    match: tuple[str, ...] = ()
    instance_id = arguments.get("instance_id")
    if instance_id:
        row = instances_store.short_code_of(engine.journal, str(instance_id))
        if row is None:
            raise ProtocolError("instance_not_found")
        # Nautilus names the strategy's log lines by its id, which ends with the short code.
        match = (row["instance_id"], f"-{row['short_code']}")
    return query(engine.journal.path.parent, arguments, match=match)


def _q_prepared(engine: engine_module.Engine, arguments: dict[str, Any]) -> dict[str, Any]:
    row = instances_store.prepared_by_ref(engine.journal, str(arguments.get("prepared_ref")))
    if row is None:
        raise ProtocolError("prepared_intent_not_found")
    if row["consumed_by"] is None and parse_time(row["expires_at"]) < engine.clock():
        raise ProtocolError("prepared_intent_expired")
    spec = row["spec"]
    return {"prepared": {"prepared_ref": row["prepared_ref"], "mode": row["mode"], "venue": spec.get("venue"),
                         "expires_at": row["expires_at"], "risk_digest": row["risk_digest"],
                         "consumed_by": row["consumed_by"], "summary": spec.get("summary", {}),
                         "plan": spec.get("plan")}}


# Protocol query name -> handler; commands.py::COMMANDS is protocol command name -> handler (all go through _command,
# which handles idempotency and journaling in one place).
_QUERIES: dict[str, Callable[[engine_module.Engine, dict[str, Any]], dict[str, Any]]] = {
    "state.snapshot": _q_snapshot, "engine.get": _q_engine, "events.list": _q_events, "command.get": _q_command, "orders.list": _q_orders,
    "fills.list": _q_fills, "positions.list": _q_positions, "instance.get": _q_instance, "market.view": _q_market,
    "logs.tail": _q_logs, "prepared.get": _q_prepared,
}
