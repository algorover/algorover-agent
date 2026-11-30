"""Claiming and reconciliation rules (docs/architecture/design/07 sections 5-7). Pure logic.

The venue is the source of truth for orders and positions; the journal only says which
orders are ours (by client order id) and which instance an instrument belongs to.
Nautilus report APIs return empty results on errors (prototype Q5), so a venue view the
journal does not expect is only accepted after repeated cycles with proof of a healthy
connection.

Each exposure's ``position_qty`` is the venue position the journal has accounted for. Every
fill of our intents is counted into it exactly once: an intent's ``reconciled_filled`` is
the part of its ``filled_quantity`` already in ``position_qty``, so ``position_qty`` plus the
rest of our fills is the position the venue should show (the expected position).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
import uuid
from uuid import UUID

from algorover.venues.capabilities import no_liquidity_side_venues

# Healthy cycles a venue view the journal does not expect must persist before it is accepted.
CONFIRM_CYCLES = 2
ABSENT_CYCLES_REQUIRED = 3
# Cycles a position may wait for an in-flight intent's fill to be journaled before it is
# judged without it (the fill event and the venue report race by milliseconds).
ATTRIBUTION_WAIT_CYCLES = 2
# After our own open or close fill, the venue REST position can keep the previous quantity
# for a while (Bybit has kept a just-closed position for about a minute). During this window
# a mismatch is not an outside position. Configurable per call; this is the default.
REST_POSITION_CONFIRM_SECONDS = 90
# Healthy cycles the mismatched position must still be present after that window before it
# is an outside position. Cycles inside the window do not count: they are the lag itself.
POSITION_ANOMALY_CYCLES = 2
_IN_FLIGHT = frozenset({"new", "submitting", "accepted", "partially_filled", "unresolved"})
_ACKNOWLEDGED = frozenset({"accepted", "partially_filled"})  # the venue answered the submission
_FILL_SUMMARY = 4


@dataclass(frozen=True)
class VenueOrder:
    client_order_id: str | None
    venue_order_id: str | None
    instrument_id: str
    side: str
    quantity: str
    filled: str
    reduce_only: bool
    status: str


@dataclass(frozen=True)
class Snapshot:
    """One reconciliation cycle's view of the venue."""

    open_orders: tuple[VenueOrder, ...]
    positions: dict[str, str]                 # instrument -> signed quantity
    fills_client_order_ids: frozenset[str]    # client order ids seen in the fill report window
    healthy: bool                             # a direct account read succeeded in this cycle
    instruments: tuple[str, ...] = ()         # instruments this cycle covers
    account: tuple[dict[str, Any], ...] = ()  # balance rows of the direct account read
    problem: dict[str, Any] | None = None     # why an unhealthy cycle is unhealthy (step, code, detail, reference)
    # Proof from the whole-account reports before instrument filtering: no positions, no open orders. None means
    # no proof was provided, so a timed-out flatten hold cannot be released.
    account_clear: bool | None = None
    # When the read began (journal timestamp format). An order acknowledged later may be missing from
    # ``open_orders`` only because of that. None: unknown, so every missing order counts as missing.
    taken_at: str | None = None


@dataclass
class ExposureUpdate:
    instrument_id: str
    state: str
    instance_id: str | None
    position_qty: str
    open_orders: int
    unconfirmed_cycles: int
    detail: dict[str, Any] = field(default_factory=dict)
    check: dict[str, Any] | None = None         # reconcile.check payload: an unexpected view pending or settled
    discrepancy: dict[str, Any] | None = None   # reconcile.discrepancy payload: the venue differs from our fills
    reconciled: dict[str, str] = field(default_factory=dict)  # client order id -> filled quantity now accounted


def claim(snapshot: Snapshot, *, intents_by_client_order_id: dict[str, dict[str, Any]],
          previous: dict[str, dict[str, Any]], now: datetime | None = None,
          confirm_seconds: int = REST_POSITION_CONFIRM_SECONDS,
          running_instances: dict[str, set[str]] | None = None,
          preserve_unhealthy: bool = False) -> list[ExposureUpdate]:
    """Exposure of every instrument covered by ``snapshot`` (07 sections 6, 7).

    ``running_instances`` maps an instrument to the instances running on it. A start is refused while
    the market holds a position, so a position that appears under a single running instance is that
    instance's: its own fill, or the user trading by hand while it runs.
    """
    running = running_instances or {}
    updates: list[ExposureUpdate] = []
    instruments = set(snapshot.instruments) | {o.instrument_id for o in snapshot.open_orders} | set(snapshot.positions)
    if preserve_unhealthy and not snapshot.healthy:
        # On a venue with strict preservation enabled, missing reports or a failed query cannot confirm a
        # discrepancy or account fills. Keep the existing ownership and confirmation progress as they are; an
        # instrument with no prior record gets no ownership created from an incomplete snapshot.
        return [ExposureUpdate(instrument, row["state"], row.get("instance_id"), str(row.get("position_qty") or "0"),
                               int(row.get("open_orders") or 0), int(row.get("unconfirmed_cycles") or 0),
                               dict(row.get("detail") or {}))
                for instrument in sorted(instruments) if (row := previous.get(instrument))]
    for instrument in sorted(instruments):
        orders = [o for o in snapshot.open_orders if o.instrument_id == instrument]
        quantity = Decimal(snapshot.positions.get(instrument, "0"))
        before = previous.get(instrument) or {}
        before_state = before.get("state")
        before_owner = before.get("instance_id")
        before_detail = dict(before.get("detail") or {})
        recorded = Decimal(str(before.get("position_qty") or "0"))
        before_orders = int(before.get("open_orders") or 0)
        before_cycles = int(before.get("unconfirmed_cycles") or 0)
        shown_qty = str(before.get("position_qty") or "0")
        # While ownership is unproven, position_qty is the venue quantity on screen. The journal's
        # accounted quantity stays in detail so a stale REST read is not treated as the truth.
        if before_detail.get("ownership") == "unproven" and before_detail.get("accounted_qty") is not None:
            recorded = Decimal(str(before_detail["accounted_qty"]))
        # After an engine restart every exposure is "syncing" but keeps its owner; ownership
        # must survive the restart (the journal, not the process, is the record).
        if before_state == "syncing" and before_owner:
            before_state = "owned"
        ours = [intent for intent in intents_by_client_order_id.values() if intent.get("instrument_id") == instrument]
        owners: set[str] = set()
        foreign: list[dict[str, Any]] = []
        for order in orders:
            intent = intents_by_client_order_id.get(order.client_order_id or "")
            if intent is not None and intent.get("instance_id"):
                owners.add(intent["instance_id"])
            elif intent is not None:
                # Platform order for a user command on this instrument: ownership unchanged.
                if before_owner:
                    owners.add(before_owner)
            else:
                foreign.append({"client_order_id": order.client_order_id, "venue_order_id": order.venue_order_id,
                                "side": order.side, "quantity": order.quantity})
        # Our fills not yet in ``position_qty``, per instance (None: platform orders).
        unaccounted = unaccounted_fills(ours)
        expected = recorded + sum(unaccounted.values(), Decimal(0))
        in_flight = _in_flight(ours, orders)
        own_fills = _own_fills(ours)
        last_fill_at = _last_fill_at(own_fills, before_detail)
        recent_fill = _fill_is_recent(last_fill_at, now, confirm_seconds)
        position_owner = None
        if quantity != 0:
            if before_state == "owned" and before_owner:
                position_owner = before_owner
            else:
                # A new position is ours only when one instance's own fills explain all of it
                # (a filled market order leaves no open order; an open order alone proves nothing
                # about a position someone else opened).
                explained = [instance for instance, value in unaccounted.items() if instance and value == quantity]
                if len(explained) == 1 and owners <= {explained[0]}:
                    # A fill that merely equals the stale quantity is not a new owner while the
                    # previous read is still waiting for the exchange to catch up. A venue read that
                    # moved since that hold onto exactly our fills is the exchange catching up (EP-618).
                    stale_pending = (before_detail.get("reason") == "rest_position_pending" and recent_fill
                                     and _venue_unchanged(before_detail, quantity))
                    if not stale_pending:
                        position_owner = explained[0]
        joined_running = False
        if quantity != 0 and position_owner is None and not foreign and not recent_fill:
            # Our fills do not explain it, but exactly one instance is running on this market. Whoever opened
            # it, the instance keeps it; a manual trade is recorded as a change outside the platform. While
            # our own fill is recent the quantity may only be the previous venue read, so that case waits below.
            active = sorted(running.get(instrument, ()))
            if len(active) == 1 and owners <= {active[0]}:
                position_owner = active[0]
                joined_running = True
        if quantity != 0 and position_owner is None and not foreign:
            waited = int(before_detail.get("attribution_wait") or 0)
            if waited < ATTRIBUTION_WAIT_CYCLES and in_flight:
                # Our fill may not be journaled yet: keep the previous view for this cycle.
                waiting = {**before_detail, "attribution_wait": waited + 1}
                if last_fill_at:
                    waiting["last_own_fill_at"] = last_fill_at
                updates.append(ExposureUpdate(instrument, before_state or "flat", before_owner, shown_qty,
                                              before_orders, before_cycles, waiting))
                continue
            definitive = before_state == "unattributed" and before_detail.get("ownership") != "unproven"
            if not snapshot.healthy and not definitive:
                # The venue could not be read in full this cycle: nothing here may be called an outside position.
                updates.append(_unhealthy_position(instrument, quantity, recorded, len(orders), before_cycles,
                                                   before_detail))
                continue
            if _hold_rest_lag(before_detail, recent_fill, snapshot.healthy):
                updates.append(_pending_rest_position(
                    instrument, quantity, recorded, len(orders), before_cycles, before_detail, own_fills,
                    last_fill_at, recent_fill, snapshot.healthy, now))
                continue
        empty = not orders and quantity == 0
        detail: dict[str, Any] = {}
        if foreign or (quantity != 0 and position_owner is None) or len(owners | ({position_owner} - {None})) > 1:
            if foreign:
                detail["foreign_orders"] = foreign
            if quantity != 0 and position_owner is None:
                detail["position"] = str(quantity)
                # An in-flight order of ours can still explain this position. That is not
                # proof it was opened outside the platform.
                if not foreign and in_flight:
                    detail["ownership"] = "unproven"
                    detail["reason"] = "fill_not_journaled"
                    # Screen quantity is the venue's; the journal quantity stays put until the fill is journaled.
                    detail["accounted_qty"] = str(recorded)
                elif not foreign and before_detail.get("reason") == "rest_position_pending":
                    # The confirmation window and the following healthy cycles both elapsed.
                    detail["reason"] = "position_unexplained"
                    detail["position_anomaly_cycles"] = int(before_detail.get("position_anomaly_cycles") or 0) + (
                        1 if snapshot.healthy else 0)
                    for key in ("anomaly_started_at", "last_own_fill_at"):
                        if before_detail.get(key):
                            detail[key] = before_detail[key]
                    if own_fills:
                        detail["recent_fills"] = own_fills[-_FILL_SUMMARY:]
            state, owner = "unattributed", None
        elif empty:
            state, owner = "flat", None
        elif position_owner is None and not owners:
            # EP-620: no position and only platform orders no instance owns (a flatten_instrument
            # close still resting). Nothing is held by anyone, so the market is flat; the orders
            # stay on record and keep the instrument loaded (Engine.node_instruments).
            state, owner = "flat", None
            detail["platform_orders"] = sorted(str(order.client_order_id) for order in orders)
        else:
            state, owner = "owned", position_owner or next(iter(owners))
            if before_owner == owner and before_detail.get("adopted"):
                detail["adopted"] = True  # adoption is remembered while the owner is unchanged
        # The view the journal expects: an empty report where something was recorded or our fills
        # say something exists (Q5), or an owned position our fills do not explain.
        expects_something = recorded != 0 or expected != 0 or (
            before_state in {"owned", "unattributed"} and before_orders > 0)
        unexpected = (empty and expects_something) or (state == "owned" and before_state == "owned" and quantity != expected)
        facts = {"instrument_id": instrument, "instance_id": before_owner or _single(unaccounted),
                 "venue_qty": str(quantity), "recorded_qty": str(recorded), "expected_qty": str(expected)}
        check = discrepancy = None
        if joined_running and quantity != expected:
            discrepancy = {**facts, "instance_id": position_owner, "kind": "position_changed_outside_platform"}
        if unexpected and recent_fill and not (empty and expected == 0):
            # Our fills already say what the position should be, and the fill is recent: the venue
            # quantity can still be the previous REST read. Keep the owner; do not call it an
            # outside change and do not spend a confirmation cycle on the lag itself.
            held = dict(before_detail)
            if last_fill_at:
                held["last_own_fill_at"] = last_fill_at
            first_hold = held.get("reason") != "rest_position_pending"
            held["reason"] = "rest_position_pending"
            held["venue_qty"] = str(quantity)
            held["expected_qty"] = str(expected)
            if own_fills:
                held["recent_fills"] = own_fills[-_FILL_SUMMARY:]
            pending_check = {**facts, "result": "pending", "explained": False,
                             "reason": "rest_position_pending"} if first_hold else None
            hold_state, hold_owner = before_state or "flat", before_owner
            filler = _single(unaccounted)
            if (hold_state == "flat" and not foreign and filler and owners <= {filler}
                    and recorded == 0 and expected == unaccounted[filler]):
                # EP-618: one instance's journaled fill opened this from flat and REST has not caught up.
                # Keep it with that instance (journal quantity unchanged, reason says the venue is pending)
                # instead of reporting the market flat and then unattributed when REST shows it.
                hold_state, hold_owner = "owned", filler
            updates.append(ExposureUpdate(instrument, hold_state, hold_owner, shown_qty,
                                          before_orders if empty else len(orders), before_cycles, held, pending_check))
            continue
        if unexpected:
            cycles = before_cycles + (1 if snapshot.healthy else 0)
            explained_flat = empty and expected == 0
            settled = cycles >= CONFIRM_CYCLES and (
                explained_flat or not in_flight or cycles >= CONFIRM_CYCLES + ATTRIBUTION_WAIT_CYCLES)
            if not settled:
                # Keep what was recorded until the view repeats; a fill may still be on its way.
                pending = {**facts, "result": "pending", "explained": explained_flat} if before_cycles == 0 < cycles else None
                updates.append(ExposureUpdate(instrument, before_state or "flat", before_owner, str(recorded),
                                              before_orders if empty else len(orders), cycles, before_detail, pending))
                continue
            if explained_flat:
                check = {**facts, "result": "confirmed"}
            else:
                kind = "position_closed_outside_platform" if quantity == 0 else "position_changed_outside_platform"
                discrepancy = {**facts, "kind": kind}
        elif before_cycles:
            check = {**facts, "result": "confirmed"}  # the view the journal expects is back
        reconciled = {}
        if state in {"owned", "flat"}:
            # The venue now shows these fills (or was accepted as the truth): count them once.
            reconciled = {str(intent["client_order_id"]): str(intent.get("filled_quantity") or "0") for intent in ours
                          if Decimal(str(intent.get("filled_quantity") or "0")) != _reconciled(intent)}
        updates.append(ExposureUpdate(instrument, state, owner, str(quantity), len(orders), 0, detail, check,
                                      discrepancy, reconciled))
    return updates


def _own_fills(intents: Any) -> list[dict[str, Any]]:
    """Own open and close fills on one instrument, oldest first."""
    rows = []
    for intent in intents:
        filled = Decimal(str(intent.get("filled_quantity") or "0"))
        if filled == 0:
            continue
        rows.append({"client_order_id": str(intent.get("client_order_id") or ""), "side": intent.get("side"),
                     "filled": str(filled), "at": intent.get("updated_at") or None})
    rows.sort(key=lambda row: str(row.get("at") or ""))
    return rows


def _last_fill_at(rows: list[dict[str, Any]], before_detail: dict[str, Any]) -> str | None:
    stamped = [str(row["at"]) for row in rows if row.get("at")]
    if stamped:
        return stamped[-1]
    previous = before_detail.get("last_own_fill_at")
    return str(previous) if previous else None


def _as_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _fill_is_recent(at: str | None, now: datetime | None, confirm_seconds: int) -> bool:
    """True when ``at`` is inside the REST position confirmation window ending at ``now``."""
    if not at or now is None:
        return False
    filled_at = _as_utc(datetime.fromisoformat(at.replace("Z", "+00:00")))
    return (_as_utc(now) - filled_at).total_seconds() <= confirm_seconds


def _iso(moment: datetime) -> str:
    return _as_utc(moment).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _venue_unchanged(before_detail: dict[str, Any], quantity: Decimal) -> bool:
    """Whether the venue still shows the quantity it showed when the REST hold began.

    Holds written before ``venue_qty`` existed only know the unproven ``position``; with neither
    the read counts as unchanged (the conservative EP-240 behaviour)."""
    seen = before_detail.get("venue_qty", before_detail.get("position"))
    if seen is None:
        return True
    try:
        return Decimal(str(seen)) == quantity
    except InvalidOperation:
        return True


def _hold_rest_lag(before_detail: dict[str, Any], recent: bool, healthy: bool) -> bool:
    """Keep an unexplained position unproven while our fill is recent, then for further healthy cycles."""
    if recent:
        return True
    if before_detail.get("reason") != "rest_position_pending" or before_detail.get("ownership") != "unproven":
        return False
    cycles = int(before_detail.get("position_anomaly_cycles") or 0)
    return cycles + (1 if healthy else 0) < POSITION_ANOMALY_CYCLES


def _unhealthy_position(instrument: str, quantity: Decimal, recorded: Decimal, open_orders: int,
                        before_cycles: int, before_detail: dict[str, Any]) -> ExposureUpdate:
    """A position our fills do not explain, seen in a cycle that was not healthy: ownership stays unproven.

    Nothing counts toward an outside position in such a cycle; an earlier unproven reading is kept as it was.
    """
    detail = dict(before_detail) if before_detail.get("ownership") == "unproven" else {"reason": "snapshot_unhealthy"}
    detail.update(position=str(quantity), ownership="unproven")
    detail.setdefault("accounted_qty", str(recorded))
    return ExposureUpdate(instrument, "unattributed", None, str(quantity), open_orders, before_cycles, detail)


def _pending_rest_position(instrument: str, quantity: Decimal, recorded: Decimal, open_orders: int,
                           before_cycles: int, before_detail: dict[str, Any], own_fills: list[dict[str, Any]],
                           last_fill_at: str | None, recent: bool, healthy: bool,
                           now: datetime | None) -> ExposureUpdate:
    """Venue quantity on screen, journal quantity untouched, ownership not proved."""
    cycles = 0 if recent else int(before_detail.get("position_anomaly_cycles") or 0) + (1 if healthy else 0)
    started = before_detail.get("anomaly_started_at")
    if not started:
        started = _iso(now) if now is not None else last_fill_at
    detail: dict[str, Any] = {"position": str(quantity), "ownership": "unproven", "reason": "rest_position_pending",
                              "position_anomaly_cycles": cycles, "accounted_qty": str(recorded)}
    if last_fill_at:
        detail["last_own_fill_at"] = last_fill_at
    if started:
        detail["anomaly_started_at"] = started
    if own_fills:
        detail["recent_fills"] = own_fills[-_FILL_SUMMARY:]
    return ExposureUpdate(instrument, "unattributed", None, str(quantity), open_orders, before_cycles, detail)


def unaccounted_fills(intents: Any) -> dict[str | None, Decimal]:
    """Signed filled quantity of ``intents`` not yet counted in the exposure, per instance
    (None for platform intents): what our own fills changed since the last accounting."""
    net: dict[str | None, Decimal] = {}
    for intent in intents:
        delta = Decimal(str(intent.get("filled_quantity") or "0")) - _reconciled(intent)
        if delta:
            owner = intent.get("instance_id") or None
            net[owner] = net.get(owner, Decimal(0)) + (delta if intent.get("side") == "BUY" else -delta)
    return net


def inferred_reconciliation_fill(row: dict[str, Any]) -> bool:
    """True when ``row`` is a position-alignment fill, not a venue execution.

    Startup fill adjustment mints trade ids ``S-...`` and attaches them to the first real
    venue order, with zero commission and ``NO_LIQUIDITY_SIDE``. A position-diff order is
    tagged ``RECONCILIATION``. Either one must stay out of the fill history and out of
    ``filled_quantity``: counted again, the expected position exceeds the venue and a restart
    reports ``position_changed_outside_platform``.
    """
    trade_id = str(row.get("trade_id") or "")
    if trade_id.startswith("S-"):
        return True
    tags = row.get("tags") or ()
    if "RECONCILIATION" in tags:
        return True
    if row.get("liquidity_side") != "NO_LIQUIDITY_SIDE":
        return False
    if _venue(row) in no_liquidity_side_venues():
        # Every venue trade there is NO_LIQUIDITY_SIDE, so neither that nor a zero fee is evidence,
        # and a replayed venue fill report is flagged ``reconciliation`` too (EP-507). Only the id
        # Nautilus derives for a fill it infers from an order report identifies one.
        return bool(row.get("reconciliation")) and derived_inferred_trade_id(trade_id)
    # A replayed alignment event says so. A stored row with the same shape (no venue
    # liquidity, fee exactly zero) is the snapshot already written by an older runtime.
    # Venue executions carry maker/taker; a zero fee with maker/taker is a real fill.
    if row.get("reconciliation"):
        return True
    return _commission_is_zero(row.get("commission"))


def _venue(row: dict[str, Any]) -> str:
    venue = str(row.get("venue") or "").strip()
    if venue:
        return venue.upper()
    return str(row.get("instrument_id") or "").rpartition(".")[2].strip().upper()


def derived_inferred_trade_id(trade_id: str) -> bool:
    """True for the name-based UUID (version 5) ``create_inferred_reconciliation_trade_id`` returns.

    A venue's own trade ids on the venues this is consulted for are random UUIDs or other text.
    """
    try:
        parsed = uuid.UUID(trade_id)
    except ValueError:
        return False
    return parsed.version == 5 and str(parsed) == trade_id.lower()


def unmarked_inferred_fill(row: dict[str, Any]) -> bool:
    """True when ``row`` has the shape of a fill Nautilus inferred from an order report.

    The inferred fill carries a UUID trade id and, on venues whose client computes no
    commission, a fee of exactly zero. A venue execution can look the same, so this only
    names candidates inside an order whose fills already exceed its quantity; fills
    recorded since carry an explicit mark instead.
    """
    trade_id = str(row.get("trade_id") or "")
    if len(trade_id) != 36:
        return False
    try:
        UUID(trade_id)
    except ValueError:
        return False
    return _commission_is_zero(row.get("commission"))


def trim_placeholder_fills(placeholders: list[dict[str, Any]], allowance: Decimal) -> list[tuple[dict[str, Any], Decimal]]:
    """What each placeholder fill keeps when together they may cover only ``allowance``.

    An inferred fill stands for filled quantity the journal had no venue execution for. Once
    venue executions explain part of the order, the placeholders cover only the rest. The
    latest placeholder is cut first. Returns ``(row, kept quantity)`` for every row that
    changes; a kept quantity of zero means the row goes.
    """
    excess = sum((Decimal(str(row["quantity"])) for row in placeholders), Decimal(0)) - max(allowance, Decimal(0))
    changes: list[tuple[dict[str, Any], Decimal]] = []
    for row in sorted(placeholders, key=fill_time, reverse=True):
        if excess <= 0:
            break
        quantity = Decimal(str(row["quantity"]))
        cut = min(quantity, excess)
        changes.append((row, quantity - cut))
        excess -= cut
    return changes


def fill_time(row: dict[str, Any]) -> datetime:
    """A fill's event time for ordering; a row without a readable time sorts first."""
    try:
        parsed = _parse_time(str(row.get("ts_event") or ""))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def surplus_inferred_fills(fills: list[dict[str, Any]], order_quantity: Decimal) -> list[dict[str, Any]]:
    """Stored fills of one order that Nautilus inferred and that take it past its quantity.

    Before EP-416 was fixed a rebuilt node journaled the fill Nautilus infers for an order the
    journal already held. On a venue without fill reports (Alpaca) that row looks like a venue
    execution, taker with zero fee; only its trade id, the name-based UUID Nautilus derives, tells
    it apart. Real fills never add up past the order, and a fill journaled for a part missed while
    the node was down never takes it past either, so such rows go, newest first, only while the
    order's total exceeds its quantity.
    """
    total = sum((Decimal(str(row.get("quantity") or "0")) for row in fills), Decimal(0))
    surplus: list[dict[str, Any]] = []
    for row in sorted(fills, key=lambda item: str(item.get("ts_event") or ""), reverse=True):
        if total <= order_quantity:
            break
        if derived_inferred_trade_id(str(row.get("trade_id") or "")):
            surplus.append(row)
            total -= Decimal(str(row.get("quantity") or "0"))
    return surplus


def position_opened_at(fills: list[dict[str, Any]], signed_qty: Decimal) -> str | None:
    """When ``fills`` net to ``signed_qty``, the time that net position was opened.

    Inferred alignment rows are ignored. None when the real fills do not explain the
    quantity, so a cache position from somewhere else keeps its own open time.
    """
    net = Decimal(0)
    opened: str | None = None
    for row in fills:
        if inferred_reconciliation_fill(row):
            continue
        quantity = Decimal(str(row.get("quantity") or "0"))
        if quantity == 0:
            continue
        before = net
        net += quantity if row.get("side") == "BUY" else -quantity
        if net == 0:
            opened = None
        elif before == 0 or (before > 0) != (net > 0):
            opened = str(row.get("ts_event") or "") or None
    if net != signed_qty:
        return None
    return opened


def earlier_open_time(cache_opened: str | None, journal_opened: str | None) -> str | None:
    """The earlier of the cache open time and the journal open time, when both parse."""
    if not journal_opened:
        return cache_opened
    if not cache_opened:
        return journal_opened
    try:
        if _parse_time(journal_opened) < _parse_time(cache_opened):
            return journal_opened
    except ValueError:
        return cache_opened
    return cache_opened


# Nautilus takes a fee off realized P&L only when it is charged in the P&L currency. dYdX books
# P&L in USD and charges fees in USDC, so none were taken off (EP-498). These count 1:1 against
# each other, the same set Nautilus uses to tell a quanto contract
# (``nautilus_trader.model.instruments.base.USD_EQUIVALENT_CURRENCY_CODES``).
USD_EQUIVALENT_CURRENCIES = frozenset({"BUSD", "FDUSD", "pUSD", "TUSD", "USD", "USDC", "USDC.e", "USDP", "USDT"})


def fee_in(commission: Any, currency: str) -> Decimal:
    """A fee such as ``"0.0149 USDC"`` as an amount of ``currency``; zero when it does not count 1:1."""
    amount_text, _, code = str(commission or "").strip().partition(" ")
    if code != currency and not (code in USD_EQUIVALENT_CURRENCIES and currency in USD_EQUIVALENT_CURRENCIES):
        return Decimal(0)
    try:
        return Decimal(amount_text)
    except InvalidOperation:
        return Decimal(0)


def pnl_text(amount: Decimal, precision: int) -> str:
    """``amount`` rounded to the P&L currency's precision and written as ``Money.as_decimal()`` writes
    it: no trailing zeros, and a rounded-away loss is ``0``, not ``-0``."""
    text = format(amount.quantize(Decimal(1).scaleb(-precision)) + 0, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def closed_position_pnl(fills: list[dict[str, Any]], closing_trade_id: str, *, currency: str,
                        multiplier: Decimal, inverse: bool, require_closed: bool = True) -> Decimal | None:
    """Realized P&L after fees of the position ``closing_trade_id`` closed, from one instance's fills.

    ``fills`` are the instance's venue fills of one instrument. They are netted oldest first as
    Nautilus nets a NETTING position: a reversal closes the position and opens the rest at the
    same price, its fee split by quantity. None when that fill does not bring them back to flat:
    the instance's fills do not explain the position (it was opened by reconciliation or another
    instance), so no P&L can be given for it.
    ``require_closed=False`` also accepts an open position and includes its opening fees.
    """
    # The market view also needs the realized P&L of a partial close; in that case the target fill's opening fee
    # is included and returning to flat is not required.
    signed = average = pnl = Decimal(0)
    for row in sorted(fills, key=fill_time):
        quantity, price = Decimal(str(row["quantity"])), Decimal(str(row["price"]))
        if quantity <= 0 or price <= 0:
            return None
        fee = fee_in(row.get("commission"), currency)
        buying = row["side"] == "BUY"
        closing = min(quantity, abs(signed)) if signed != 0 and (signed > 0) != buying else Decimal(0)
        if closing:
            if inverse:
                points = 1 / average - 1 / price if signed > 0 else 1 / price - 1 / average
            else:
                points = price - average if signed > 0 else average - price
            pnl += closing * multiplier * points - fee * closing / quantity
            signed += closing if buying else -closing
        if require_closed and str(row["trade_id"]) == closing_trade_id:
            return pnl if closing and signed == 0 else None
        opening = quantity - closing
        if opening:
            if signed == 0:
                average, pnl = price, Decimal(0)
            else:
                average = (abs(signed) * average + opening * price) / (abs(signed) + opening)
            pnl -= fee * opening / quantity
            signed += opening if buying else -opening
        if not require_closed and str(row["trade_id"]) == closing_trade_id:
            return pnl
    return None


def _commission_is_zero(value: Any) -> bool:
    if value is None:
        return False
    text = str(value).strip()
    if not text:
        return False
    amount_text, _, _currency = text.partition(" ")
    try:
        return Decimal(amount_text) == 0
    except InvalidOperation:
        return False


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _reconciled(intent: dict[str, Any]) -> Decimal:
    return Decimal(str(intent.get("reconciled_filled") or "0"))


def _single(unaccounted: dict[str | None, Decimal]) -> str | None:
    instances = [instance for instance, value in unaccounted.items() if instance and value]
    return instances[0] if len(instances) == 1 else None


def unconfirmed_opening_ids(intents: Any, *, open_ids: frozenset[str], fill_ids: frozenset[str],
                            observed_at: str | None = None) -> list[str]:
    """Client order ids of our in-flight openings that this venue view neither lists nor fills.

    A new opening order must wait until each of these is confirmed. An order still on the
    open list, or already named by a fill, is confirmed enough to allow another order.

    ``observed_at`` is when the read of this venue view began (``Snapshot.taken_at``). An order
    whose acknowledgement was journalled after that may be missing only because the view is older
    than the order: the acknowledgement is its confirmation until a later view can list it.
    ``updated_at`` of an acknowledged, unfilled intent is when the venue last confirmed it (the
    journal rewrites the row only on a change). Without the time every missing order blocks, and
    an order with no acknowledgement yet always blocks.
    """
    found = set(open_ids) | set(fill_ids)
    blocked: list[str] = []
    for intent in intents:
        if intent.get("state") not in _IN_FLIGHT:
            continue
        if Decimal(str(intent.get("filled_quantity") or "0")) != 0:
            continue
        if (observed_at and intent.get("state") in _ACKNOWLEDGED
                and str(intent.get("updated_at") or "") > observed_at):
            continue
        client_order_id = str(intent.get("client_order_id") or "")
        if client_order_id and client_order_id not in found:
            blocked.append(client_order_id)
    return blocked


def _in_flight(intents: Any, orders: list[VenueOrder]) -> bool:
    """An intent of ours may have a fill the journal has not recorded yet: it is still open in
    the journal but not listed at the venue, or listed with a different filled quantity."""
    listed = {order.client_order_id: order for order in orders}
    for intent in intents:
        if intent.get("state") not in _IN_FLIGHT:
            continue
        order = listed.get(intent.get("client_order_id"))
        if order is None or Decimal(order.filled) != Decimal(str(intent.get("filled_quantity") or "0")):
            return True
    return False


def accepted_absence_confirmable(intent: dict[str, Any], snapshot: Snapshot) -> bool:
    """Whether an accepted order's not-found can count as evidence of absence (the caller confirms that the venue's not-found is authoritative)."""
    instrument = intent["instrument_id"]
    if not snapshot.healthy or instrument not in snapshot.instruments:
        return False
    try:
        position = Decimal(str(snapshot.positions.get(instrument, "0")))
        filled = Decimal(str(intent.get("filled_quantity") or "0"))
        reconciled = Decimal(str(intent.get("reconciled_filled") or "0"))
    except (TypeError, ValueError, InvalidOperation):
        return False
    return position.is_finite() and position == 0 and filled == reconciled


def resolve_absence(intent: dict[str, Any], snapshot: Snapshot, *, found: bool, now: datetime,
                    visibility_delay_seconds: int) -> tuple[str, dict[str, Any]]:
    """Decide an unresolved intent that a status query did not find (07 section 5).

    Returns the verdict plus the absence count and first/last observation times to persist; untrusted
    evidence cannot be used for the verdict.
    """
    client_order_id = intent["client_order_id"]
    empty = {"absent_cycles": 0, "absence_first_at": None, "absence_last_at": None}
    if found:
        return "found", empty
    listed = any(order.client_order_id == client_order_id for order in snapshot.open_orders)
    filled = client_order_id in snapshot.fills_client_order_ids
    # An unhealthy cycle or a sighting of the order breaks the absence streak; an old record without time
    # evidence cannot carry its count over either.
    if not snapshot.healthy or listed or filled:
        return "unresolved", empty
    cycles = int(intent.get("absent_cycles") or 0)
    first_value, last_value = intent.get("absence_first_at"), intent.get("absence_last_at")
    try:
        first = datetime.fromisoformat(first_value.replace("Z", "+00:00")) if first_value else None
        last = datetime.fromisoformat(last_value.replace("Z", "+00:00")) if last_value else None
        if not first or not last or cycles < 1 or first > last:
            first = last = None
            cycles = 0
        elif now < last:
            return "unresolved", empty
    except (TypeError, ValueError, AttributeError):
        first = last = None
        cycles = 0
    if last is not None and (now - last).total_seconds() < 60:
        return "unresolved", {"absent_cycles": cycles, "absence_first_at": first_value, "absence_last_at": last_value}
    first = first or now
    cycles += 1
    evidence = {"absent_cycles": cycles, "absence_first_at": first.isoformat(), "absence_last_at": now.isoformat()}
    if cycles >= ABSENT_CYCLES_REQUIRED and (now - first).total_seconds() > visibility_delay_seconds:
        return "not_found", evidence
    return "unresolved", evidence
