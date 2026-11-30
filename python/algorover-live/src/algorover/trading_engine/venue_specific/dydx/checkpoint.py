"""Checkpoint of real Nautilus events for dYdX demo accounts."""

from __future__ import annotations

import base64
from decimal import Decimal
from datetime import datetime, timezone
import hashlib
import json
from typing import Any

import msgspec
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.functions import liquidity_side_to_str, order_side_to_str, order_type_to_str
from nautilus_trader.serialization.serializer import MsgSpecSerializer

from algorover.trading_engine.node import strategy_state
from algorover.trading_engine.store import exposures as exposures_store
from algorover.trading_engine.store import intents as intents_store


def capture_checkpoint(host: Any) -> bool:
    """Save only the real events of a stopped strategy; when any piece of evidence is missing, the old checkpoint is not overwritten."""
    session = host._dydx_demo_session
    kernel = host.node.kernel
    client = session.client
    if len(host._declared) != 1 or not session.allows_new_order():
        return False
    instance_id, declared = next(iter(host._declared.items()))
    if (declared.resume != "stateful" or not declared.strategy.is_stopped
            or host._starting_capital.get(instance_id) is None):
        return False
    serializer = MsgSpecSerializer(encoding=msgspec.msgpack, timestamps_as_str=True)
    with host.engine._dydx_order_gate, host.engine.journal.transaction() as tx:
        cursor = client.current_stream_cursor()
        if (cursor is None or not session.allows_new_order() or kernel.exec_engine.cmd_qsize()
                or kernel.exec_engine.evt_qsize() or not session._local_ready(tx, require_bound=True)):
            return False
        cache = kernel.cache
        positions = cache.positions_open()
        if len(positions) != 1 or cache.orders_open() or cache.orders_inflight():
            return False
        position = positions[0]
        if (getattr(client, "account_id", None) is None or position.account_id != client.account_id
                or position.strategy_id != declared.strategy.id or position.adjustments
                or not (position.is_long or position.is_short)
                or str(position.instrument_id) not in declared.binding.instruments):
            return False
        signed_quantity = Decimal(str(position.quantity)) * (1 if position.is_long else -1)
        exposure = exposures_store.by_instrument(tx, str(position.instrument_id))
        if (exposure is None or exposure["state"] != "owned" or exposure["instance_id"] != instance_id
                or exposure["open_orders"] != 0 or Decimal(str(exposure["position_qty"])) != signed_quantity):
            return False
        for other in tx.all("SELECT * FROM exposures WHERE instrument_id != ?", (str(position.instrument_id),)):
            if (Decimal(str(other["position_qty"])) != 0 or other["open_orders"] != 0
                    or other["state"] not in {"flat", "syncing"}):
                return False
        instrument = cache.instrument(position.instrument_id)
        if instrument is None:
            return False
        journal_fills = {row["trade_id"]: row for row in
                         tx.all("SELECT * FROM fills WHERE venue = 'DYDX' ORDER BY trade_id")}
        if not journal_fills or any(row["instance_id"] != instance_id for row in journal_fills.values()):
            return False
        orders = sorted(cache.orders(), key=lambda order: str(order.client_order_id))
        if any(order.strategy_id != declared.strategy.id for order in orders):
            return False
        seen: set[str] = set()
        seen_events: dict[str, str] = {}
        encoded_orders = []
        for order in orders:
            if not order.is_closed:
                return False
            intent = intents_store.by_client_order_id(tx, str(order.client_order_id))
            if intent is None:
                # on_stop can produce a closing order that the gateway explicitly denies; only a locally denied order that has an audit record with the same order ID and was never submitted may be skipped.
                events = order.events
                if len(events) != 2:
                    return False
                notes = tx.all("SELECT payload FROM events WHERE type = 'strategy.order_blocked' AND subject = ?",
                               (instance_id,))
                proven = any(note["payload"].get("client_order_id") == str(order.client_order_id)
                             and note["payload"].get("initial_event_id") == str(events[0].id)
                             and note["payload"].get("instrument_id") == str(order.instrument_id)
                             and note["payload"].get("reason") == "stop_policy_suppressed"
                             and note["payload"].get("operation") == "submit" for note in notes)
                if (not proven or order.account_id is not None or order.venue_order_id is not None
                        or Decimal(str(order.filled_qty)) != 0
                        or type(events[0]).__name__ != "OrderInitialized" or type(events[1]).__name__ != "OrderDenied"
                        or events[1].reason != "stop_policy_suppressed"):
                    return False
                continue
            if (order.account_id != position.account_id or intent["instance_id"] != instance_id
                    or intent["venue_order_id"] != str(order.venue_order_id)
                    or Decimal(str(intent["filled_quantity"])) != Decimal(str(intent["reconciled_filled"]))):
                return False
            order_filled = Decimal(0)
            for event in order.events:
                if not isinstance(event, OrderFilled):
                    continue
                trade_id = str(event.trade_id)
                recorded = journal_fills.get(trade_id)
                if (trade_id in seen or recorded is None or recorded["client_order_id"] != str(event.client_order_id)
                        or recorded["instrument_id"] != str(event.instrument_id)
                        or recorded["side"] != order_side_to_str(event.order_side)
                        or recorded["order_type"] != order_type_to_str(event.order_type)
                        or recorded["liquidity_side"] != liquidity_side_to_str(event.liquidity_side)
                        or event.strategy_id != declared.strategy.id
                        or str(event.venue_order_id) != intent["venue_order_id"]
                        or event.account_id != position.account_id
                        or datetime.fromisoformat(recorded["ts_event"].replace("Z", "+00:00")) !=
                           datetime.fromtimestamp(event.ts_event / 1e9, timezone.utc)
                        or Decimal(str(recorded["quantity"])) != Decimal(str(event.last_qty))
                        or Decimal(str(recorded["price"])) != Decimal(str(event.last_px))
                        or recorded["commission"] != str(event.commission)):
                    return False
                seen.add(trade_id)
                seen_events[trade_id] = str(event.id)
                order_filled += Decimal(str(event.last_qty))
            if order_filled != Decimal(str(intent["filled_quantity"])):
                return False
            encoded_orders.append({"client_order_id": str(order.client_order_id),
                                   "position_id": str(order.position_id) if order.position_id else None,
                                   "events": [base64.b64encode(serializer.serialize(event)).decode() for event in order.events]})
        position_ids = [str(event.trade_id) for event in position.events]
        if (seen != set(journal_fills) or not position_ids or len(set(position_ids)) != len(position_ids)
                or not set(position_ids) <= seen
                or any(seen_events[str(event.trade_id)] != str(event.id) for event in position.events)):
            return False
        captured = strategy_state.capture(declared.strategy, declared.resume)
        if captured is None or captured[0] != "stateful" or len(captured[1]) > strategy_state.MAX_STATE_BYTES:
            return False
        state = json.loads(captured[1])
        if set(state) != {"netting_dca_test_v1"}:
            return False
        raw_state = base64.b64decode(state["netting_dca_test_v1"], validate=True)
        parsed = json.loads(raw_state)
        if (parsed.get("package_digest") != declared.instance["package_digest"]
                or parsed.get("instrument_id") != str(position.instrument_id)
                or parsed.get("pending_key") is not None
                or parsed.get("execution_uncertain") is not False
                or parsed.get("awaiting_terminal") or parsed.get("cancel_requested")
                or parsed.get("configuration_contract") != {
                    "config_sha256": hashlib.sha256(declared.strategy.config.json()).hexdigest(),
                    "price_precision": instrument.price_precision, "size_precision": instrument.size_precision}):
            return False
        model = parsed["model"]
        cost = Decimal(model["cost"]["decimal"])
        if (not cost.is_finite() or cost <= 0
                or abs(Decimal(str(position.avg_px_open)) - cost) > max(Decimal("1e-12"), abs(cost) * Decimal("1e-12"))
                or Decimal(model["position"]["decimal"]) != signed_quantity
                or model["funding_events"] != {"set": []}
                or Decimal(model["funding"]["decimal"]) != 0 or Decimal(model["cycle_funding"]["decimal"]) != 0
                or Decimal(str(declared.strategy.config.initial_capital)) !=
                   Decimal(str(host._starting_capital[instance_id]))):
            return False
        model_trades = [trade for _, value in model["orders"]["dict"]
                        for trade in value["order"]["fills"]["set"]]
        if len(set(model_trades)) != len(model_trades) or set(model_trades) != seen:
            return False
        # Strategy quiescence is a necessary condition for recovery; the funding watermark still has to be proven separately.
        record = {"version": 1, "recovery_eligible": False, "fingerprint": session.fingerprint,
                  "strategy_quiescent": True,
                  "account_id": str(client.account_id),
                  "instance_id": instance_id,
                  "package_digest": declared.instance["package_digest"], "spec": declared.instance["spec"],
                  "initial_capital": str(host._starting_capital[instance_id]),
                  "strategy_payload": base64.b64encode(captured[1]).decode(),
                  "state_sha256": hashlib.sha256(raw_state).hexdigest(),
                  "instrument": {"id": str(instrument.id), "price_precision": instrument.price_precision,
                                 "size_precision": instrument.size_precision,
                                 "price_increment": str(instrument.price_increment),
                                 "size_increment": str(instrument.size_increment),
                                 "multiplier": str(instrument.multiplier)},
                  "position": {"id": str(position.id), "signed_quantity": str(signed_quantity),
                               "events": [base64.b64encode(serializer.serialize(event)).decode() for event in position.events]},
                  "orders": encoded_orders, "fills": list(journal_fills.values()),
                  "intents": tx.all("SELECT * FROM intents ORDER BY intent_id"),
                  "exposures": exposures_store.ordered(tx),
                  "cursor": list(cursor)}
        canonical = json.dumps(record, sort_keys=True, separators=(",", ":"))
        record["checkpoint_id"] = "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()
        raw = json.dumps(record, sort_keys=True, separators=(",", ":"))
        if len(raw.encode()) > 16 * 1024 * 1024:
            return False
        # The delivered private-stream watermark, the execution queues and the journal are checked once more within the same node loop and account lock.
        if (client.current_stream_cursor() != cursor or not session.allows_new_order()
                or kernel.exec_engine.cmd_qsize() or kernel.exec_engine.evt_qsize()):
            return False
        if tx.meta("dydx_event_checkpoint") != raw:
            tx.set_meta("dydx_event_checkpoint", raw)
        # The marker is bound only to the final snapshot of the same transaction; it must be revoked before the strategy starts again.
        tx.set_meta("dydx_checkpoint_quiescent_id", record["checkpoint_id"])
        return True
