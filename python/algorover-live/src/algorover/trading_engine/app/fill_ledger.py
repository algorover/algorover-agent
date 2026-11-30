"""The fill ledger's corrections: placeholders Nautilus inferred, the real fills that replace them, and
the realized P&L of a closed position.

Each function works on the open transaction it is given and on nothing else: no engine state.
"""

from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation
from typing import Any
from algorover_core.trading.states import now_iso
from algorover.trading_engine.rules import reconcile as reconcile_rules
from algorover.trading_engine.store.journal import INFERRED_FILL_MARK, JournalUnavailable, Tx, inferred_fill_mark
from algorover.trading_engine.store import account as account_store
from algorover.trading_engine.store import fills as fills_store
from algorover.trading_engine.store import intents as intents_store


LOGGER = logging.getLogger("algorover.trading_engine")


def reported_intent(tx: Tx, client_id: str | None, venue_id: str | None,
                    instrument_id: str, side: str | None = None) -> dict[str, Any] | None:
    # Some venues guarantee order ids are unique only within one instrument.
    rows = intents_store.reported_as(tx, client_id, venue_id, instrument_id)
    if not rows:
        return None
    order = rows[0]
    if (len(rows) != 1 or order["instrument_id"] != instrument_id
            or (venue_id and side is not None and order["side"] != side)
            or (venue_id and order["venue_order_id"] and order["venue_order_id"] != venue_id)):
        raise JournalUnavailable("Venue report conflicts with journaled order")
    if venue_id and not order["venue_order_id"]:
        intents_store.update(tx, order["intent_id"], {"venue_order_id": venue_id})
    return order


def drop_inferred_fills(tx) -> None:
    rows = fills_store.all_rows(tx)
    dropped = [row for row in rows if reconcile_rules.inferred_reconciliation_fill(row)]
    dropped += surplus_inferred_fills(tx, [row for row in rows if row not in dropped])
    if not dropped:
        return
    touched = {row["client_order_id"] for row in dropped if row.get("client_order_id")}
    for row in dropped:
        fills_store.delete(tx, row["venue"], row["trade_id"])
    for client_order_id in touched:
        intent = intents_store.by_client_order_id(tx, client_order_id)
        if intent is None:
            continue
        remaining = fills_store.accounting_of_order(tx, client_order_id)
        total = sum((Decimal(str(fill["quantity"])) for fill in remaining
                     if not reconcile_rules.inferred_reconciliation_fill(fill)), Decimal(0))
        filled = Decimal(str(intent.get("filled_quantity") or "0"))
        reconciled = Decimal(str(intent.get("reconciled_filled") or "0"))
        changes: dict[str, Any] = {}
        if filled > total:
            changes["filled_quantity"] = str(total)
        if reconciled > total:
            changes["reconciled_filled"] = str(total)
        if not changes:
            continue
        changes["updated_at"] = now_iso()
        intents_store.update(tx, intent["intent_id"], changes)
    LOGGER.info("dropped reconciliation fills", extra={
        "event": "trading.fill.reconciliation_dropped",
        "params": {"count": len(dropped)}})


def replace_inferred_fills(tx, intent: dict[str, Any], placeholders: list[dict[str, Any]],
                           real: list[dict[str, Any]], covered: Decimal,
                           replaced: list[tuple[dict[str, Any], Decimal, list[tuple[str, str]]]] | None = None) -> Decimal:
    """Cut ``placeholders`` to what ``real`` leaves unexplained of ``covered``; returns the quantity they keep."""
    explained = sum((Decimal(str(row["quantity"])) for row in real), Decimal(0))
    kept = sum((Decimal(str(row["quantity"])) for row in placeholders), Decimal(0))
    changes = reconcile_rules.trim_placeholder_fills(placeholders, covered - explained)
    if not changes:
        return kept
    # Several fills of one match share the same time: take the one journaled last after sorting by
    # time, the same fill that brings the position to zero when fills are replayed by time and then
    # by insertion order.
    latest = sorted(real, key=reconcile_rules.fill_time)[-1] if real else None
    for row, quantity in changes:
        kept -= Decimal(str(row["quantity"])) - quantity
        moved: list[tuple[str, str]] = []
        if quantity > 0:
            fills_store.set_quantity(tx, str(quantity), row["venue"], row["trade_id"])
        else:
            fills_store.delete(tx, row["venue"], row["trade_id"])
            account_store.delete_meta(tx, inferred_fill_mark(row["venue"], row["trade_id"]))
            if latest is not None:
                moved = [(close["position_id"], close["ts_closed"]) for close in fills_store.closed_positions_of_trade(tx, row["trade_id"], row["instrument_id"])]
                fills_store.rebook_closing_trade(tx, latest["trade_id"], row["trade_id"], row["instrument_id"])
        if replaced is not None:
            replaced.append((row, quantity, moved))
    LOGGER.info("replaced inferred fills with venue fills", extra={
        "event": "trading.fill.inferred_replaced",
        "params": {"client_order_id": intent["client_order_id"], "instrument_id": intent["instrument_id"],
                   "replaced": [row["trade_id"] for row, _ in changes], "kept_quantity": str(kept)}})
    return kept


def rebook_replaced_closes(tx, inserted: list[dict[str, Any]],
                           replaced: list[tuple[dict[str, Any], Decimal, list[tuple[str, str]]]]) -> None:
    moved = {key: row["trade_id"] for row, _, keys in replaced for key in keys}
    for pair in {(row["instance_id"], row["instrument_id"]) for row, _, _ in replaced}:
        new = [fill for fill in inserted if (fill["instance_id"], fill["instrument_id"]) == pair]
        originals = {(row["venue"], row["trade_id"]): row for row, _, _ in replaced
                     if (row["instance_id"], row["instrument_id"]) == pair}
        since = min(reconcile_rules.fill_time(fill) for fill in [*new, *originals.values()])
        closes = [close for close in fills_store.closed_positions_with_terms(tx, *pair)
            if reconcile_rules.fill_time({"ts_event": close["ts_closed"]}) >= since]
        if not closes:
            continue
        after = [fill for fill in fills_store.of_instance_on_instrument(tx, *pair)
            if not reconcile_rules.inferred_reconciliation_fill(fill)]
        added = {(fill["venue"], fill["trade_id"]) for fill in new}
        # The fills before the replacement: drop the ones just backfilled, restore the original
        # quantity of the reduced placeholders, and put the deleted placeholders back.
        before = [originals.pop((fill["venue"], fill["trade_id"]), fill) for fill in after
                  if (fill["venue"], fill["trade_id"]) not in added] + list(originals.values())
        for close in closes:
            terms = {"currency": close["currency"], "multiplier": Decimal(close["multiplier"]),
                     "inverse": bool(close["inverse"])}
            key = (close["position_id"], close["ts_closed"])
            was = reconcile_rules.closed_position_pnl(before, moved.get(key, close["closing_trade_id"]), **terms)
            now = reconcile_rules.closed_position_pnl(after, close["closing_trade_id"], **terms)
            if was is None or now is None or was == now:
                continue
            realized = reconcile_rules.pnl_text(Decimal(str(close["realized_pnl"])) + now - was, close["precision"])
            fills_store.set_realized_pnl(tx, realized, close["position_id"], close["ts_closed"])
            LOGGER.info("closed position rebooked with the venue fills that replaced inferred ones", extra={
                "event": "trading.position_closed.rebooked",
                "params": {"position_id": close["position_id"], "instance_id": close["instance_id"],
                           "instrument_id": close["instrument_id"], "closing_trade_id": close["closing_trade_id"],
                           "booked": close["realized_pnl"], "realized_pnl": realized}})


def inferred_fill_marks(tx) -> set[str]:
    return {row["key"] for row in account_store.meta_keys_between(tx, INFERRED_FILL_MARK, INFERRED_FILL_MARK[:-1] + ";")}


def drop_duplicated_inferred_fills(tx) -> None:
    marks = inferred_fill_marks(tx)
    repaired = 0
    for order in fills_store.orders_with_several_fills(tx):
        intent = intents_store.by_client_order_id(tx, order["client_order_id"])
        if intent is None:
            continue
        rows = fills_store.of_order(tx, order["client_order_id"])
        try:
            quantity = Decimal(str(intent["quantity"]))
            if sum((Decimal(str(row["quantity"])) for row in rows), Decimal(0)) <= quantity:
                continue
            placeholders = [row for row in rows if inferred_fill_mark(row["venue"], row["trade_id"]) in marks
                            or reconcile_rules.unmarked_inferred_fill(row)]
            real = [row for row in rows if row not in placeholders]
            if not placeholders or not real:
                continue
            total = (replace_inferred_fills(tx, intent, placeholders, real, quantity)
                     + sum((Decimal(str(row["quantity"])) for row in real), Decimal(0)))
            changes = {name: str(total) for name in ("filled_quantity", "reconciled_filled")
                       if Decimal(str(intent.get(name) or "0")) > total}
        except InvalidOperation:
            continue
        if changes:
            intents_store.update(tx, intent["intent_id"], {**changes, "updated_at": now_iso()})
        repaired += 1
    if repaired:
        LOGGER.info("repaired orders counted twice", extra={
            "event": "trading.fill.duplicates_repaired", "params": {"orders": repaired}})


def surplus_inferred_fills(tx, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_order: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("client_order_id"):
            by_order.setdefault(row["client_order_id"], []).append(row)
    surplus: list[dict[str, Any]] = []
    for client_order_id, fills in by_order.items():
        if len(fills) < 2 or not any(reconcile_rules.derived_inferred_trade_id(str(fill.get("trade_id") or ""))
                                     for fill in fills):
            continue
        intent = intents_store.quantity_of(tx, client_order_id)
        if intent is None or not intent.get("quantity"):
            continue
        surplus += reconcile_rules.surplus_inferred_fills(fills, Decimal(str(intent["quantity"])))
    return surplus


def order_closing_fill(tx, row: dict[str, Any]) -> dict[str, Any] | None:
    order = row.get("closing_client_order_id")
    if not order or not reconcile_rules.derived_inferred_trade_id(str(row.get("closing_trade_id") or "")):
        return None
    fills = [fill for fill in fills_store.of_order_on_instrument(tx, order, row["instrument_id"])
             if not reconcile_rules.inferred_reconciliation_fill(fill)]
    if not fills:
        return None
    latest = sorted(fills, key=reconcile_rules.fill_time)[-1]
    if fills_store.closed_position_exists(tx, latest["trade_id"], row["instrument_id"]) is not None:
        return None
    return latest


def closed_position_pnl(tx, row: dict[str, Any]) -> str | None:
    # Classifying fills needs the venue identity, so a real zero-commission fill on Upbit/Bithumb is
    # not mistaken for an alignment fill.
    fills = [fill for fill in fills_store.of_instance_on_instrument(tx, row["instance_id"], row["instrument_id"])
        if not reconcile_rules.inferred_reconciliation_fill(fill)]
    foreign = set(row["trade_ids"]) - {fill["trade_id"] for fill in fills}
    if not foreign:
        return row["realized_pnl"]
    params = {"position_id": row["position_id"], "instance_id": row["instance_id"],
              "instrument_id": row["instrument_id"], "closing_trade_id": row["closing_trade_id"],
              "nautilus_pnl": row["realized_pnl"], "currency": row["currency"],
              "foreign_trade_ids": sorted(foreign)[:20]}
    realized = None
    if row.get("multiplier") is not None:
        realized = reconcile_rules.closed_position_pnl(
            fills, row["closing_trade_id"], currency=row["currency"],
            multiplier=Decimal(row["multiplier"]), inverse=bool(row.get("inverse")))
    if realized is None:
        LOGGER.warning("position close not booked: the instance's fills do not explain it", extra={
            "event": "trading.position_closed.unexplained", "params": params})
        return None
    text = reconcile_rules.pnl_text(realized, row["precision"])
    LOGGER.warning("position close booked from the instance's fills, not Nautilus", extra={
        "event": "trading.position_closed.recomputed", "params": {**params, "realized_pnl": text}})
    return text
