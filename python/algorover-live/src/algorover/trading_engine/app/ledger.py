"""The engine's ledger of intents and fills: what the node reports about orders and trades, written to the journal.

The node thread calls these (``node/node_host.py``, ``node/gateway.py``). The ledger uses two things of the
engine: its journal and the hooks of its venue, which receive the engine itself.
"""

from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation
from typing import Any
from algorover_core.trading.states import INTENT_TERMINAL, now_iso
from algorover.trading_engine.rules import reconcile as reconcile_rules
from algorover.trading_engine.rules import state as rules
from algorover.trading_engine.store.journal import JournalUnavailable, inferred_fill_mark, new_id
from algorover.trading_engine.store import account as account_store
from algorover.trading_engine.store import fills as fills_store
from algorover.trading_engine.store import intents as intents_store
from algorover.trading_engine.app import fill_ledger


LOGGER = logging.getLogger("algorover.trading_engine")


def _same_commission(left: str | None, right: str | None) -> bool:
    """Same money regardless of trailing zeros (``0.04000000 USDT`` and ``0.04 USDT``)."""
    return commission_parts(left) == commission_parts(right)


def commission_parts(value: str | None) -> tuple[Decimal, str] | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    amount_text, _, currency = text.partition(" ")
    try:
        amount = Decimal(amount_text)
    except InvalidOperation:
        return None
    return amount, currency


class Ledger:
    def __init__(self, engine: Any) -> None:
        self.engine = engine

    @property
    def journal(self) -> Any:
        return self.engine.journal

    def register_intent(self, intent: dict[str, Any]) -> str | None:
        """Journal an intent before it is submitted (06 section 3 item 2).

        Returns None when journalled, or the state of an existing intent with the same
        client order id (the gateway refuses the reuse: 08 section 2 ``retry_of_rejected``).
        """
        now = now_iso()
        with self.journal.transaction() as tx:
            existing = intents_store.state_of(tx, intent["client_order_id"])
            if existing is not None:
                return existing["state"]
            row = {"intent_id": new_id("oi"), "venue_order_id": None, "state": "new", "filled_quantity": "0",
                   "absent_cycles": 0, "last_query_at": None, "created_at": now, "updated_at": now,
                   "command_id": None, "price": None, **intent}
            row["reduce_only"] = 1 if intent.get("reduce_only") else 0
            intents_store.insert(tx, row)
            tx.emit("intent.changed", row["intent_id"], row)
        return None

    def intent_event(self, client_order_id: str, state_name: str, *, filled: str | None = None,
                     venue_order_id: str | None = None, reason: str | None = None,
                     pending_operation: str | None = None, operation_not_sent: str | None = None,
                     strict: bool = False, dispatch: bool = False) -> None:
        gate = self.engine._venue.order_gate(self.engine)
        with gate:
            self._intent_event_locked(client_order_id, state_name, filled=filled, venue_order_id=venue_order_id,
                                      reason=reason, pending_operation=pending_operation,
                                      operation_not_sent=operation_not_sent, strict=strict, dispatch=dispatch)

    def _intent_event_locked(self, client_order_id: str, state_name: str, *, filled: str | None = None,
                             venue_order_id: str | None = None, reason: str | None = None,
                             pending_operation: str | None = None, operation_not_sent: str | None = None,
                             strict: bool = False, dispatch: bool = False) -> None:
        with self.journal.transaction() as tx:
            intent = intents_store.by_client_order_id(tx, client_order_id)
            # A strict callback requires the intent to exist; ordinary duplicate/late events still go to
            # the normal state machine and must not be treated as a disk failure.
            if strict and intent is None:
                raise JournalUnavailable("strict event requires a journaled intent")
            # Only a real outbound dispatch is restricted to the first new->submitting; writing an event
            # back does not itself create any order.
            if dispatch and (intent is None or state_name != "submitting" or intent["state"] != "new"):
                raise JournalUnavailable("strict dispatch requires a new journaled intent")
            if intent is not None:
                self._apply_intent_state(tx, intent, state_name, filled=filled, venue_order_id=venue_order_id, reason=reason,
                                         pending_operation=pending_operation, operation_not_sent=operation_not_sent)
            if dispatch:
                updated = intents_store.state_of(tx, client_order_id)
                if updated is None or updated["state"] != state_name:
                    raise JournalUnavailable("strict dispatch state was not recorded")
            self.engine._venue.after_intent_change(self.engine, tx)

    def resolve_intent(self, client_order_id: str, report: dict[str, Any]) -> None:
        gate = self.engine._venue.order_gate(self.engine)
        with gate:
            self._resolve_intent_locked(client_order_id, report)

    def _resolve_intent_locked(self, client_order_id: str, report: dict[str, Any]) -> None:
        with self.journal.transaction() as tx:
            intent = intents_store.by_client_order_id(tx, client_order_id)
            if intent is not None:
                self._apply_intent_state(tx, intent, report["state"], filled=report.get("filled"),
                                         venue_order_id=report.get("venue_order_id"),
                                         pending_operation=report.get("pending_operation"))
            self.engine._venue.after_intent_change(self.engine, tx)

    def _apply_intent_state(self, tx, intent: dict[str, Any], state_name: str, *, filled: str | None = None,
                            venue_order_id: str | None = None, reason: str | None = None,
                            pending_operation: str | None = None, operation_not_sent: str | None = None) -> None:
        # The node thread may have recorded a fill since ``intent`` was read (P11): apply only to
        # the row as read; otherwise the next pass decides again from the current row.
        intent = intents_store.current(tx, intent)
        if intent is None:
            return
        state_name, venue_order_id, adds_order_id = self.engine._venue.intent_change(
            self.engine, tx, intent, state_name, venue_order_id, pending_operation, operation_not_sent)
        if state_name == intent["state"] and filled in (None, intent["filled_quantity"]) and not adds_order_id:
            return
        if state_name != intent["state"]:
            try:
                rules.check_transition(rules.INTENT_TRANSITIONS, intent["state"], state_name)
            except rules.TransitionError:
                LOGGER.warning("ignored intent transition %s -> %s for %s", intent["state"], state_name,
                               intent["client_order_id"])
                return
            if intent["state"] in INTENT_TERMINAL:
                tx.emit("reconcile.discrepancy", intent["intent_id"],
                        {"kind": "intent_corrected", "instrument_id": intent["instrument_id"],
                         "instance_id": intent.get("instance_id"), "from": intent["state"], "to": state_name})
        changes: dict[str, Any] = {"state": state_name, "updated_at": now_iso(), "absent_cycles": 0,
                                   "absence_first_at": None, "absence_last_at": None}
        if filled is not None:
            changes["filled_quantity"] = filled
        if venue_order_id:
            changes["venue_order_id"] = venue_order_id
        intents_store.update(tx, intent["intent_id"], changes)
        payload = {**intent, **changes}
        if reason:
            payload["reason"] = reason
        tx.emit("intent.changed", intent["intent_id"], payload)

    def order_terms(self, client_id: str | None, venue_id: str | None, instrument_id: str,
                    quantity: Any, price: Any, timestamp: int) -> None:
        if not venue_id:
            raise JournalUnavailable("Order update has no venue order id")
        with self.journal.transaction() as tx:
            row = fill_ledger.reported_intent(tx, client_id, venue_id, instrument_id)
            if row is None:
                return
            key = "order_terms." + row["intent_id"]
            # Older ledgers use a key with a Coinbase prefix; judge by the newer timestamp and leave the old record where it is.
            times = account_store.meta_values(tx, key, "coinbase." + key)
            last = max((int(item["value"]) for item in times), default=None)
            if last is not None and last > timestamp:
                return
            qty = Decimal(str(quantity))
            previous_price = Decimal(row["price"]) if row["price"] is not None else None
            # Only limit-type orders have an order price; an amendment that reports only a quantity keeps the original limit price.
            amount = previous_price
            if price is not None and "LIMIT" in row["order_type"]:
                amount = Decimal(str(price))
            if not qty.is_finite() or qty <= 0 or qty < Decimal(row["filled_quantity"]):
                raise JournalUnavailable("Reported order quantity is invalid or below the filled quantity")
            if amount is not None and (not amount.is_finite() or amount <= 0):
                raise JournalUnavailable("Reported order price is invalid")
            changed = Decimal(row["quantity"]) != qty or previous_price != amount
            if last == timestamp:
                if changed:
                    raise JournalUnavailable("Order terms conflict at the same timestamp")
                return
            if changed:
                intents_store.update(tx, row["intent_id"], {"quantity": str(qty), "price": str(amount) if amount is not None else None})
            tx.set_meta(key, str(timestamp))

    def intent_client_order_id(self, client_order_id: str | None, venue_order_id: str | None) -> str | None:
        """The journal's client order id for a venue report naming ``client_order_id`` / ``venue_order_id``."""
        if client_order_id and intents_store.exists(self.journal, client_order_id) is not None:
            return client_order_id
        if venue_order_id:
            intent = intents_store.client_order_id_of(self.journal, venue_order_id)
            if intent is not None:
                return intent["client_order_id"]
        return client_order_id

    def fill_recorded(self, fill: dict[str, Any], *, replayed_filled_after: str | None = None) -> bool | None:
        """Journal one fill of our order.

        ``replayed_filled_after`` is set for a fill Nautilus marked ``reconciliation`` (replayed from a
        fill report, or inferred from an order report when the venue has none): the order's cumulative
        filled quantity once that fill is applied. A fill the journal already holds in full is not
        recorded again. Venue-looking inferred fills (market orders carry TAKER and zero commission)
        would otherwise add a second fill at the rebuild time and the position would lose its real
        opening time (EP-416)."""
        if reconcile_rules.inferred_reconciliation_fill(fill):
            LOGGER.info("ignored reconciliation fill", extra={
                "event": "trading.fill.ignored",
                "params": {"trade_id": fill.get("trade_id"), "client_order_id": fill.get("client_order_id"),
                           "instrument_id": fill.get("instrument_id"), "reason": "reconciliation"}})
            return None
        handled, recorded = self.engine._venue.record_fill(self.engine, fill)
        if handled:
            return recorded
        with self.journal.transaction() as tx:
            fill = dict(fill)
            venue_id = fill.pop("venue_order_id", None)
            client_order_id = fill.get("client_order_id")
            if client_order_id or venue_id:
                intent = fill_ledger.reported_intent(tx, client_order_id, venue_id, fill["instrument_id"], fill["side"])
                if intent is None:
                    LOGGER.info("ignored fill with no intent", extra={
                        "event": "trading.fill.ignored",
                        "params": {"trade_id": fill.get("trade_id"), "client_order_id": client_order_id,
                                   "instrument_id": fill.get("instrument_id")}})
                    return
                client_order_id = intent["client_order_id"]
                fill["client_order_id"] = client_order_id
            existing = fills_store.order_of_trade(tx, fill["venue"], fill["trade_id"])
            if existing is not None:
                if existing["client_order_id"] and client_order_id and existing["client_order_id"] != client_order_id:
                    raise JournalUnavailable("Trade id belongs to another journaled order")
                return
            if client_order_id:
                if replayed_filled_after is not None:
                    recorded = sum((Decimal(str(row["quantity"])) for row in fills_store.quantities_of_order(tx, client_order_id)), Decimal(0))
                    if recorded >= Decimal(str(replayed_filled_after)):
                        LOGGER.info("ignored reconciliation fill", extra={
                            "event": "trading.fill.ignored",
                            "params": {"trade_id": fill.get("trade_id"), "client_order_id": client_order_id,
                                       "instrument_id": fill.get("instrument_id"), "reason": "already_journaled"}})
                        return
                carried = {}
                if fill.get("instance_id") is None and intent["instance_id"]:
                    carried["instance_id"] = intent["instance_id"]
                # A venue event can omit the order type. The intent recorded it when the order was sent.
                if not fill.get("order_type") and intent.get("order_type"):
                    carried["order_type"] = intent["order_type"]
                if carried:
                    fill = {**fill, **carried}
            fills_store.insert(tx, fill)
            if replayed_filled_after is not None and client_order_id:
                # A placeholder until the venue's fill report lists the order's executions (backfill_venue_fills).
                tx.set_meta(inferred_fill_mark(fill["venue"], fill["trade_id"]), str(client_order_id))
            tx.emit("fill.recorded", fill["trade_id"], fill)

    def backfill_venue_fills(self, rows: list[dict[str, Any]]) -> int:
        """Record venue fills of our intents the journal missed; returns how many were added."""
        added = 0
        with self.journal.transaction() as tx:
            touched: dict[str, dict[str, Any]] = {}
            inserted: list[dict[str, Any]] = []
            replaced: list[tuple[dict[str, Any], Decimal, list[tuple[str, str]]]] = []
            marks = fill_ledger.inferred_fill_marks(tx)
            for row in rows:
                if reconcile_rules.inferred_reconciliation_fill(row):
                    continue
                recorded = self.engine._venue.backfill_fill(self.engine, tx, row)
                if recorded is not None:
                    added += recorded
                    continue
                intent = fill_ledger.reported_intent(tx, row.get("client_order_id"), row.get("venue_order_id"),
                                               row["instrument_id"], row["side"])
                if intent is None:
                    continue
                existing = fills_store.order_of_trade(tx, row["venue"], row["trade_id"])
                if existing is not None:
                    if existing["client_order_id"] and existing["client_order_id"] != intent["client_order_id"]:
                        raise JournalUnavailable("Trade id belongs to another journaled order")
                    # A fill the venue lists is a real fill: one replayed into the journal from a fill report at startup no longer counts as a placeholder.
                    mark = inferred_fill_mark(row["venue"], row["trade_id"])
                    if mark in marks:
                        account_store.delete_meta(tx, mark)
                        marks.discard(mark)
                    # If the process was interrupted between a live fill and the order's cumulative quantity, bring the cumulative quantity up from the recorded fills.
                    if existing["client_order_id"] and Decimal(intent["filled_quantity"]) < Decimal(intent["quantity"]):
                        touched[intent["intent_id"]] = intent
                    continue
                fill = {key: row.get(key) for key in (
                    "trade_id", "venue", "instrument_id", "side", "quantity", "price", "commission",
                    "order_type", "liquidity_side", "ts_event")}
                fill["client_order_id"] = intent["client_order_id"]
                fill["instance_id"] = intent["instance_id"]
                # Gate.io reports omit the order type. The intent still has MARKET or LIMIT.
                if not fill.get("order_type"):
                    fill["order_type"] = intent.get("order_type")
                fills_store.insert(tx, fill)
                inserted.append(fill)
                tx.emit("fill.recorded", fill["trade_id"], fill)
                LOGGER.info("backfilled a venue fill of our intent", extra={
                    "event": "trading.fill.backfilled",
                    "params": {"trade_id": fill["trade_id"], "client_order_id": intent["client_order_id"],
                               "instrument_id": fill["instrument_id"]}})
                touched[intent["intent_id"]] = intent
                added += 1
            for intent in touched.values():
                recorded = [fill for fill in fills_store.of_order_in_order(tx, intent["client_order_id"])
                            if not reconcile_rules.inferred_reconciliation_fill(fill)]
                placeholders = [fill for fill in recorded if inferred_fill_mark(fill["venue"], fill["trade_id"]) in marks]
                real = [fill for fill in recorded if fill not in placeholders]
                filled = Decimal(str(intent.get("filled_quantity") or "0"))
                # The placeholder fills and the real fills just backfilled are the same quantity: first
                # cut the placeholders to what the real fills cannot explain, then total them.
                total = (fill_ledger.replace_inferred_fills(tx, intent, placeholders, real, filled, replaced)
                         + sum((Decimal(str(fill["quantity"])) for fill in real), Decimal(0)))
                if total > Decimal(str(intent["quantity"])):
                    # The venue's fill details themselves exceed the journaled order quantity (the order
                    # was amended, or a fill matched another intent): record them anyway and leave a
                    # log to trace it.
                    LOGGER.warning("venue fills exceed the journaled order quantity", extra={
                        "event": "trading.fill.exceeds_order",
                        "params": {"client_order_id": intent["client_order_id"],
                                   "instrument_id": intent["instrument_id"],
                                   "quantity": str(intent["quantity"]), "filled": str(total)}})
                if total <= filled:
                    continue
                # A cancelled or expired order that traded keeps its state: only the quantity is corrected.
                if intent["state"] in ("cancelled", "expired"):
                    state = intent["state"]
                else:
                    state = "filled" if total >= Decimal(str(intent["quantity"])) else "partially_filled"
                self._apply_intent_state(tx, intent, state, filled=str(total))
            if replaced:
                fill_ledger.rebook_replaced_closes(tx, inserted, replaced)
        if added:
            self.engine._venue.fills_backfilled(self.engine, added)
        return added

    def apply_venue_fill_commissions(self, venue: str, reports: list[Any]) -> None:
        try:
            self._apply_venue_fill_commissions(venue, reports)
        except Exception:
            # The reconciliation entry point swallows exceptions; trading must not continue after a failed
            # commit, query or event notification.
            self.engine._venue.commission_reports_failed(self.engine)
            raise

    def _apply_venue_fill_commissions(self, venue: str, reports: list[Any]) -> None:
        updates = []
        for report in reports:
            trade_id = getattr(report, "trade_id", None)
            commission = getattr(report, "commission", None)
            instrument_id = getattr(report, "instrument_id", None)
            venue_order_id = getattr(report, "venue_order_id", None)
            self.engine._venue.check_commission_report(trade_id, commission, instrument_id, venue_order_id)
            if trade_id is None or commission is None:
                continue
            updates.append((str(trade_id), str(commission), str(instrument_id) if instrument_id is not None else None,
                            str(venue_order_id) if venue_order_id is not None else None))
        if not updates:
            return
        with self.journal.transaction() as tx:
            changed = False
            for trade_id, commission, instrument_id, venue_order_id in updates:
                current = fills_store.by_trade(tx, venue, trade_id)
                if current is None:
                    self.engine._venue.commission_without_fill()
                    continue
                self.engine._venue.check_commission_fill(tx, current, instrument_id, venue_order_id)
                if _same_commission(current.get("commission"), commission):
                    continue
                fills_store.set_commission(tx, commission, venue, trade_id)
                changed = True
            if changed:
                tx.emit("fill.commission_corrected", venue, {"venue": venue})

    def position_closed(self, row: dict[str, Any]) -> None:
        """Node loop: a position closed; its realized P&L counts for its instance (D53)."""
        with self.journal.transaction() as tx:
            closing = row.get("closing_trade_id")
            fill = fills_store.instance_of_trade(tx, closing, row["instrument_id"]) if closing else None
            if fill is None:
                # When the venue fill was backfilled first, the closing fill Nautilus infers afterwards is
                # not journaled (the order already has its full quantity recorded): the close is attached
                # to that order's last recorded fill, and the P&L is recomputed from this instance's
                # fills (EP-516).
                fill = fill_ledger.order_closing_fill(tx, row)
                if fill is not None:
                    closing = fill["trade_id"]
                    row = {**row, "closing_trade_id": closing}
            if fill is None or fill["instance_id"] != row["instance_id"]:
                LOGGER.info("ignored position close without a fill of its instance", extra={
                    "event": "trading.position_closed.ignored",
                    "params": {"position_id": row["position_id"], "instance_id": row["instance_id"],
                               "instrument_id": row["instrument_id"], "closing_trade_id": closing,
                               "fill_instance_id": fill["instance_id"] if fill else None}})
                return
            realized = fill_ledger.closed_position_pnl(tx, row)
            if realized is None:
                return
            closed = {key: row[key] for key in ("position_id", "ts_closed", "instance_id", "instrument_id", "currency")}
            closed.update(realized_pnl=realized, closing_trade_id=closing)
            # The contract terms are for re-recording the P&L after inferred fills are replaced
            # (fill_ledger.rebook_replaced_closes); if any one is missing none is stored, and that close is not rebooked.
            terms = (row["multiplier"], int(bool(row.get("inverse"))), row["precision"]) \
                if row.get("multiplier") is not None and row.get("precision") is not None else (None, None, None)
            inserted = fills_store.record_closed_position(tx, closed["position_id"], closed["ts_closed"], closed["instance_id"], closed["instrument_id"], closed["realized_pnl"], closed["currency"], closing, *terms).rowcount
            # Nautilus reports the close after its closing fill: readers of fills.list reload on this.
            if inserted:
                tx.emit("position.closed", row["position_id"], closed)
