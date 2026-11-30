"""dYdX behaviour of the account engine.

``DydxEngineVenue`` is dYdX in any mode. ``DydxDemoEngineVenue`` adds the demo account's dedicated order
recovery: a single order gate that linearizes every decision about an order, fills recorded by their own
identity, a background recovery while no node runs, and a read-only account view while the account is
not verified. The recovery itself lives in the other modules of this package.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from datetime import datetime
from decimal import Decimal, InvalidOperation, localcontext
import threading
from typing import Any

from algorover_core.trading.states import INTENT_TERMINAL

from algorover.trading_engine.store.journal import JournalUnavailable
from algorover.trading_engine.venue_specific.base import EngineVenue
from algorover.trading_engine.store import account as account_store
from algorover.trading_engine.store import fills as fills_store
from algorover.trading_engine.store import intents as intents_store
from algorover_core.trading.accounts import DEMO

# How long closing waits for the recovery task to leave the journal.
_RECOVERY_GATE_TIMEOUT = 5.0
IDENTITY_MISMATCH = "dydx_account_identity_mismatch"


def stop_recovery(engine: Any) -> None:
    """Cancel the recovery task and raise the journal access barrier; only then may the journal be closed."""
    with engine._lock:
        recovery = engine._dydx_recovery_runtime
    if recovery is not None:
        recovery.close()
        # Even if the network task does not respond, draining must not block on it forever; the stop
        # token forbids any later journal access.
        if not engine._dydx_recovery_journal_gate.acquire(timeout=_RECOVERY_GATE_TIMEOUT):
            raise JournalUnavailable("dYdX recovery journal gate did not drain")
        engine._dydx_recovery_journal_gate.release()


def wait_for_recovery(engine: Any) -> bool:
    """Only a dYdX demo account with no active node recovers abnormal orders in the background."""
    if engine.config.venue.upper() != "DYDX" or engine.config.mode != DEMO or engine._stopping.is_set():
        return False
    with engine._dydx_order_gate:
        if retiring_pending(engine):
            return True
    with engine._lock:
        if engine._dydx_recovery_runtime is None:
            from algorover.trading_engine.venue_specific.dydx.recovery_runtime import RecoveryRuntime
            engine._dydx_recovery_runtime = RecoveryRuntime(engine)
        recovery = engine._dydx_recovery_runtime
    return recovery.tick()


def retiring_pending(engine: Any) -> bool:
    """The caller holds the order gate; no new node may start until the old node is confirmed to have exited."""
    node = engine._retiring_dydx_node
    if node is None:
        return False
    ended = getattr(node, "_ended", None)
    if engine._retiring_dydx_stop_pending and not (ended is not None and ended.is_set()):
        return True
    if getattr(node, "running", True):
        return True
    engine._retiring_dydx_node = None
    engine._retiring_dydx_stop_pending = False
    return False


def insert_fill_tx(engine: Any, tx: Any, fill: dict[str, Any]) -> bool:
    """Record or verify one real fill inside the caller's existing transaction."""
    # A reused trade id or a missing identity must abort the call chain, so the intent is not later
    # advanced to filled.
    required = ("trade_id", "instrument_id", "client_order_id", "venue_order_id", "side", "ts_event")
    if any(not isinstance(fill.get(key), str) or not fill[key].strip() or fill[key] == "None"
           for key in required) or fill["side"] not in {"BUY", "SELL"}:
        raise JournalUnavailable("dYdX fill identity is incomplete")
    # The same trade id must keep the same commission; missing on both sides only means equally unknown.
    from algorover.trading_engine.venue_specific.dydx.demo_session import _same_dydx_commission
    commission = fill.get("commission")
    if commission is not None and not _same_dydx_commission(commission, commission):
        raise JournalUnavailable("dYdX fill commission is invalid")
    try:
        quantity, price = Decimal(str(fill["quantity"])), Decimal(str(fill["price"]))
        timestamp = datetime.fromisoformat(fill["ts_event"].replace("Z", "+00:00"))
        if (not quantity.is_finite() or not price.is_finite() or quantity <= 0 or price <= 0
                or timestamp.utcoffset() is None):
            raise ValueError("invalid fill values")
    except (KeyError, InvalidOperation, TypeError, ValueError, OverflowError) as error:
        raise JournalUnavailable("dYdX fill values are invalid") from error
    intent = intents_store.by_client_order_id(tx, fill["client_order_id"])
    if (intent is None or not intent["venue_order_id"]
            or intent["venue_order_id"] != fill["venue_order_id"]
            or intent["instrument_id"] != fill["instrument_id"] or intent["side"] != fill["side"]
            or (fill.get("instance_id") is not None and fill["instance_id"] != intent["instance_id"])):
        raise JournalUnavailable("dYdX fill conflicts with journaled order")
    existing = fills_store.by_trade(tx, "DYDX", fill["trade_id"])
    if existing:
        try:
            previous_time = datetime.fromisoformat(str(existing["ts_event"]).replace("Z", "+00:00"))
            same = (previous_time.utcoffset() is not None and previous_time == timestamp
                    and Decimal(str(existing["quantity"])) == quantity
                    and Decimal(str(existing["price"])) == price
                    and all(existing.get(key) == fill.get(key) for key in
                            ("client_order_id", "instrument_id", "side", "order_type", "liquidity_side"))
                    and ((existing.get("commission") is None and commission is None)
                         or _same_dydx_commission(existing.get("commission"), commission))
                    and existing.get("instance_id") == intent["instance_id"])
        except (InvalidOperation, TypeError, ValueError, OverflowError):
            same = False
        if not same:
            raise JournalUnavailable("dYdX fill identity conflicts with the journal")
    else:
        # venue_order_id was already checked against the intent; the fills table has no such column,
        # so this temporary verification field must not be written.
        record = {key: value for key, value in fill.items() if key != "venue_order_id"}
        record["instance_id"] = intent["instance_id"]
        tx.insert("fills", record)
        tx.emit("fill.recorded", record["trade_id"], record)
    return existing is None


def reconcile_fill_tx(engine: Any, tx: Any, client_order_id: str, venue_order_id: str) -> None:
    """Accumulate the intent from the journal's unique fills; a batch recovery calls this only after
    every insert."""
    intent = intents_store.by_client_order_id(tx, client_order_id)
    if intent is None or intent["venue_order_id"] != venue_order_id:
        raise JournalUnavailable("dYdX cumulative order identity changed")
    try:
        # Only fills with distinct trade_ids in the journal are accumulated; the in-memory cache may
        # double count and cannot be trusted.
        rows = tx.all("SELECT quantity, instrument_id, side, instance_id FROM fills "
                      "WHERE venue = 'DYDX' AND client_order_id = ?",
                      (client_order_id,))
        amounts = [Decimal(str(row["quantity"])) for row in rows]
        order_quantity = Decimal(str(intent["quantity"]))
        previous = Decimal(str(intent["filled_quantity"]))
        if (any(row["instrument_id"] != intent["instrument_id"] or row["side"] != intent["side"]
                or row["instance_id"] != intent["instance_id"] for row in rows)
                or any(not item.is_finite() or item <= 0 or len(item.as_tuple().digits) > 256
                       or not -256 <= item.adjusted() <= 256 for item in amounts)
                or not order_quantity.is_finite() or order_quantity <= 0
                or len(order_quantity.as_tuple().digits) > 256 or not -256 <= order_quantity.adjusted() <= 256
                or not previous.is_finite() or previous < 0 or len(previous.as_tuple().digits) > 256
                or not -256 <= previous.adjusted() <= 256):
            raise ValueError("invalid journal quantities")
        with localcontext() as context:
            # When large and small fills are summed together, keep the exact decimal digits instead
            # of truncating at the default precision.
            context.prec = 1024
            total = sum(amounts, Decimal(0))
        if total > order_quantity or previous > total:
            raise ValueError("incomplete or conflicting cumulative fills")
    except (InvalidOperation, TypeError, ValueError) as error:
        raise JournalUnavailable("dYdX fill cumulative quantity is not verifiable") from error
    if total == order_quantity:
        state_name = "filled"
    elif intent["state"] in {"cancelled", "expired"}:
        state_name = intent["state"]  # a partial fill must not reopen a cancelled order
    elif intent["state"] in {"filled", "rejected"}:
        raise JournalUnavailable("dYdX fill conflicts with terminal order state")
    else:
        state_name = "partially_filled"
    engine.ledger._apply_intent_state(tx, intent, state_name, filled=str(total), venue_order_id=venue_order_id)
    updated = tx.one("SELECT filled_quantity, state FROM intents WHERE intent_id = ?", (intent["intent_id"],))
    if updated is None or Decimal(str(updated["filled_quantity"])) != total:
        raise JournalUnavailable("dYdX fill could not update the journaled order")
    engine._refresh_unresolved_risk_tx(tx)


def record_fill_tx(engine: Any, tx: Any, fill: dict[str, Any]) -> bool:
    """The normal path records and accumulates the fill in the same transaction."""
    inserted = insert_fill_tx(engine, tx, fill)
    reconcile_fill_tx(engine, tx, fill["client_order_id"], fill["venue_order_id"])
    return inserted


def _demo_session(engine: Any) -> Any:
    return getattr(engine.node, "_dydx_demo_session", None) if engine.node is not None else None


def _verified(engine: Any) -> bool:
    session = getattr(engine.node, "_dydx_demo_session", None)
    return bool(session and session.allows_new_order())


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class DydxEngineVenue(EngineVenue):
    """dYdX in any mode."""

    refreshes_unresolved_risk_in_transaction = True
    # dYdX keeps its own resume block.
    supports_netting_resume = False
    fatal_node_stop_reasons = frozenset({IDENTITY_MISMATCH})

    verifies_instance_accounts = True

    def blueprint_options(self, specs: list[dict[str, Any]]) -> dict[str, Any]:
        return {"expected_accounts": [spec.get("dydx_account") for spec in specs]}

    def freeze_account_identity(self, engine: Any, spec: dict[str, Any]) -> None:
        from algorover.venues.dydx.node_config import current_dydx_identity

        # The confirmed content freezes the main wallet, the subaccount and the public signing address;
        # the private key is never persisted.
        identity = current_dydx_identity(engine.config.mode)
        spec["dydx_account"] = identity
        spec.setdefault("summary", {})["dydx_account"] = identity.copy()

    def require_account_identity(self, engine: Any, spec: dict[str, Any]) -> None:
        from algorover.venues.dydx.node_config import current_dydx_identity, require_dydx_identity

        # If the account changed after the confirmation, prepare must be run again; a resume must still
        # verify the current main account and signing identity. Identity is never inferred from old
        # intents or old instance parameters.
        require_dydx_identity(spec.get("dydx_account"), current_dydx_identity(engine.config.mode))

    def absence_unprovable(self, engine: Any, tx: Any, intent: dict[str, Any], snapshot: Any, now: Any) -> bool:
        # When the Indexer lacks a recoverable client ID mapping, an empty query result does not prove
        # the order does not exist.
        return True


class DydxDemoEngineVenue(DydxEngineVenue):
    """The dYdX demo account."""

    preserves_unhealthy_claims = True
    keeps_idle_starting_node = True
    # The dedicated reconciliation handles unresolved orders; the general query is not widened.
    widens_reconciliation_intents = False
    account_rows_include_position_pnl = False

    # When the recovery thread has not safely detached from the journal, the journal stays open and the
    # exception propagates.
    closes_engine_with_resources = True

    def begin_drain(self, engine: Any, draining: Any) -> bool:
        # On a drain request, linearize the send ban immediately; do not wait for the control thread or
        # the network while holding the lock.
        with engine.journal.write_lock:
            if draining.is_set():
                return False
            draining.set()
            engine._stopping.set()
        return True

    def init_engine(self, engine: Any) -> None:
        # Guards only the final approval of a dYdX opening order and the write of its pending state; never
        # wait for a network request while holding this lock.
        engine._dydx_order_gate = threading.RLock()
        engine._dydx_evidence_lock = threading.Lock()
        engine._dydx_recovery_journal_gate = threading.Lock()
        engine._dydx_recovery_runtime = None
        engine._retiring_dydx_node = None
        engine._retiring_dydx_stop_pending = False
        engine._dydx_readonly = None

    def state_guard(self, engine: Any) -> AbstractContextManager[Any]:
        # Shares the journal write lock with the final check of the single broadcast, so a risk or stop
        # change and a dispatch happen in a definite order.
        return engine.journal.write_lock

    def order_gate(self, engine: Any) -> AbstractContextManager[Any]:
        return engine._dydx_order_gate

    def stop_background_work(self, engine: Any) -> None:
        stop_recovery(engine)

    def background_work(self, engine: Any, *, failed: bool = False) -> bool:
        if failed and engine.phase_reason == IDENTITY_MISMATCH:
            return False
        return wait_for_recovery(engine)

    def node_start_blocked(self, engine: Any) -> bool:
        if retiring_pending(engine):
            return True
        if engine._stopping.is_set():
            # When closing races with a node start, the trading node must not be started again after
            # the stop token is set.
            return True
        # Shares the gate with the recovery commit: when a pending-recovery marker appears before the
        # start, the account verification must be waited for again.
        return bool(engine.journal.query_one("SELECT 1 FROM meta WHERE key LIKE 'dydx_recovery_pending:%' LIMIT 1"))

    def stop_node(self, engine: Any) -> None:
        """After a stop that timed out the old node is remembered; a new node may start only once it has
        really exited."""
        gate = engine._dydx_order_gate
        with gate:
            node, engine.node = engine.node, None
            if node is not None:
                # Register it first, then wait for stop, so another thread cannot start a new node in the
                # gap after node is cleared.
                engine._retiring_dydx_node = node
                engine._retiring_dydx_stop_pending = True
        with engine._lock:
            engine._market = None
            engine._account = None
            engine._reconciled = None
        stopped = node is None
        try:
            if node is not None:
                node.stop()
                stopped = True
        finally:
            with gate:
                if node is not None and engine._retiring_dydx_node is node and stopped:
                    engine._retiring_dydx_stop_pending = False
                retiring_pending(engine)
            engine._clear_session_risk()

    def resynced(self, engine: Any) -> bool:
        session = getattr(engine.node, "_dydx_demo_session", None)
        return session is not None and session.allows_new_order()

    def apply_snapshot(self, engine: Any, snapshot: Any) -> list[Any] | None:
        if not engine.journal.query_one("SELECT 1 FROM fills WHERE venue = 'DYDX' LIMIT 1"):
            return None
        # The generic snapshot lacks the private-stream consumption watermark and the Indexer height, so
        # it must not overwrite the trusted ownership of an account that has fills. It only checks
        # whether a failed flatten can release its hold; this entry still requires the session to have
        # completed its dedicated reconciliation and does not rewrite exposures.
        with engine.journal.transaction() as tx:
            engine.operations.confirm_expired_flattens(tx, snapshot)
        return []

    def unresolved_instruments(self, engine: Any, tx: Any) -> set[str]:
        # When historical fills were backfilled but the account still awaits verification, the original
        # unresolved risk must not be cleared early.
        return {row["instrument_id"] for row in tx.all(
            "SELECT i.instrument_id FROM intents i JOIN meta m "
            "ON m.key = 'dydx_recovery_pending:' || i.intent_id")}

    def confirms_expired_flatten(self, engine: Any) -> bool:
        # An ordinary empty REST report on dYdX cannot stand in for the two-round baseline, the private
        # stream watermark and the fill accounting verification.
        session = getattr(engine.node, "_dydx_demo_session", None)
        return session is not None and session.allows_new_order()

    def intent_change(self, engine: Any, tx: Any, intent: dict[str, Any], state_name: str, venue_order_id: str | None,
                      pending_operation: str | None, operation_not_sent: str | None
                      ) -> tuple[str, str | None, bool]:
        if venue_order_id and intent.get("venue_order_id") and venue_order_id != intent["venue_order_id"]:
            # A conflicting venue order identity cannot lift the unresolved state or overwrite the
            # existing identity.
            state_name, venue_order_id, operation_not_sent = "unresolved", None, None
        # The unconfirmed operation is recorded under a meta key in the same transaction as the intent,
        # so even after a restart an in-flight cancel is not taken as confirmed.
        marker = f"dydx_pending_operation:{intent['client_order_id']}"
        pending = tx.one("SELECT value FROM meta WHERE key = ?", (marker,))
        if (pending is None and pending_operation and pending_operation.split(":", 1)[0] in {"cancel", "update"}
                and intent["state"] not in INTENT_TERMINAL):
            # Record that the state was already unresolved before the operation; the operation not being
            # sent cannot remove the earlier uncertainty.
            value = pending_operation + (":prior_unresolved" if intent["state"] == "unresolved" else "")
            tx.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (marker, value))
            pending = {"value": value}
        matches_unsent = bool(pending and operation_not_sent and
                              pending["value"] in {operation_not_sent, operation_not_sent + ":prior_unresolved"})
        if pending and (state_name in INTENT_TERMINAL or matches_unsent):
            account_store.delete_meta(tx, marker)
            if matches_unsent and pending["value"].endswith(":prior_unresolved"):
                state_name = "unresolved"
        elif pending:
            # While a cancel or amend is in flight, OPEN or a partial fill does not prove that the
            # operation has finished.
            state_name = "unresolved"
        # The real dYdX order ID may arrive later than the state; only a missing value is filled in, and
        # an existing identity is not overwritten.
        return state_name, venue_order_id, bool(venue_order_id and not intent.get("venue_order_id"))

    def after_intent_change(self, engine: Any, tx: Any) -> None:
        # Risk is committed together with the intent; it cannot wait for the controller thread's next
        # reconciliation.
        engine._refresh_unresolved_risk_tx(tx)

    def record_fill(self, engine: Any, fill: dict[str, Any]) -> tuple[bool, bool | None]:
        # Only a dYdX fill of the demo account uses the dedicated fill identity and atomic accumulation.
        if fill["venue"] != "DYDX":
            return False, None
        with engine._dydx_order_gate, engine.journal.transaction() as tx:
            return True, record_fill_tx(engine, tx, fill)

    def market_query(self, engine: Any, arguments: dict[str, Any], query: Any) -> dict[str, Any]:
        """While the account is not verified the page shows a read-only Indexer view instead of the
        journal's balances and positions, and the recovery evidence of an order awaiting recovery."""
        gate = engine._dydx_order_gate
        with gate:
            result = query(engine, arguments)
            session = _demo_session(engine)
            dydx_unverified = not session or not session.allows_new_order()
        # Read-only queries and diagnostics may wait for a SQLite read connection, so the trading gate must
        # be released first.
        reconciled = result.get("reconcile")
        if dydx_unverified:
            with engine._lock:
                provider = engine._dydx_readonly
                if provider is None:
                    from algorover.trading_engine.venue_specific.dydx.readonly import ReadonlyView
                    provider = engine._dydx_readonly = ReadonlyView()
            readonly, readonly_error = provider.get(engine)
            if readonly is not None:
                # The state may have changed during the read; verify the trading state again and show the
                # read-only snapshot only while it is still not reconciled.
                readonly_result = None
                with gate:
                    result = query(engine, arguments)
                    reconciled = result.get("reconcile")
                    current_session = _demo_session(engine)
                    still_unverified = not current_session or not current_session.allows_new_order()
                    bound = engine.journal.query_one("SELECT value FROM meta WHERE key='venue_account_id'")
                    has_instance = engine.journal.query_one("SELECT 1 FROM instances WHERE deleted_at IS NULL LIMIT 1")
                    if (still_unverified
                            and ((bound is not None and bound["value"] == readonly.get("fingerprint"))
                                 or (bound is None and engine.node is None and not has_instance))):
                        read_at, age = readonly["read_at"], readonly["age"]
                        stale = age is None or age + max(0, (engine.clock() - _parse(read_at)).total_seconds()) > 5
                        readonly_result = {**result, "positions": readonly["positions"],
                                           "account": {"rows": readonly["account"], "read_at": read_at, "stale": stale},
                                           "readonly_snapshot": {"state": "available"},
                                           "readonly": {"source": "dydx_testnet_indexer", "response_age_seconds": age,
                                                        "indexer_height": readonly["indexer_height"]}}
                # The final file generation / account binding check must not hold the trading gate, nor may
                # it be done before waiting for that gate.
                if readonly_result is not None and provider.is_current(engine, readonly):
                    result = readonly_result
                    reconciled = result.get("reconcile")
                elif still_unverified and bound is None and has_instance and provider.is_current(engine, readonly):
                    # When historical instances are not bound, the read-only snapshot of the current
                    # credentials must not be taken as the original account.
                    result["readonly_snapshot"] = {"state": "failed", "problem": {
                        "step": "account_snapshot", "code": "readonly_account_unbound"}}
                    result["account"]["last_success_at"] = None
            elif readonly_error and provider.is_current(engine, readonly_error):
                # A single failed query is shown on its own, keeping the trading reconciliation's original
                # step, failure code and diagnostic reference.
                result["readonly_snapshot"] = {"state": "failed", "problem": {"step": "account_snapshot", **{
                    key: readonly_error[key] for key in ("code", "diagnostic_ref") if key in readonly_error}}}
                if readonly_error.get("last_success_at"):
                    previous = result["account"].get("last_success_at")
                    if previous is None or _parse(readonly_error["last_success_at"]) > _parse(previous):
                        result["account"]["last_success_at"] = readonly_error["last_success_at"]
                if readonly_error["code"] in {"readonly_account_unbound", "readonly_account_mismatch"}:
                    result["account"]["last_success_at"] = None
        if (reconciled and not reconciled.get("healthy")
                and (reconciled.get("problem") or {}).get("code") == "snapshot_unavailable"):
            with engine._lock:
                preview = getattr(engine, "_dydx_recovery_preview", None)
                if preview is None:
                    from algorover.trading_engine.venue_specific.dydx.recovery_preview import RecoveryPreview
                    preview = engine._dydx_recovery_preview = RecoveryPreview()
            evidence = preview.get(engine)
            if evidence is not None:
                if evidence.get("matched"):
                    detail = (f"交易所只读证据显示 {evidence['instrument_id']} 成交 {evidence['quantity']}，"
                              f"订单状态 {evidence['order_status']}，Indexer 高度 {evidence.get('indexer_height', '未知')}，"
                              f"读取时间 {evidence.get('observed_at', '未知')}；{evidence['reason']}")
                else:
                    detail = f"交易所只读订单证据未能核对；{evidence['reason']}"
                # The page result copied only the outer reconcile object; the nested object must be copied
                # too before the detail is changed, so the engine's cache is not polluted.
                reconciled["problem"] = dict(reconciled["problem"])
                original_detail = reconciled["problem"].get("detail")
                reconciled["problem"]["detail"] = f"{original_detail}\n{detail}" if original_detail else detail
        return result

    def market_positions(self, engine: Any, view: dict[str, Any] | None, add: Any) -> list[dict[str, Any]] | None:
        if not _verified(engine):
            # While the private stream is changing or connecting, a stale cache must not be taken as
            # currently holding no position.
            return []
        # The verified journal is the source of ownership and quantity; the cached market view is merged
        # only when identity and quantity agree.
        positions = []
        cached = view["positions"] if view else []
        for row in engine.journal.query_all("SELECT * FROM exposures WHERE state = 'owned' ORDER BY instrument_id"):
            quantity = Decimal(row["position_qty"] or "0")
            if quantity == 0:
                continue
            side = "LONG" if quantity > 0 else "SHORT"
            item = {"instrument_id": row["instrument_id"], "instance_id": row.get("instance_id"),
                    "side": side, "quantity": str(abs(quantity)), "avg_px_open": None, "mark_price": None,
                    "unrealized_pnl": None, "realized_pnl": None, "currency": None, "ts_opened": None}
            for candidate in cached:
                try:
                    if (candidate["instrument_id"] == item["instrument_id"] and candidate["instance_id"] == item["instance_id"]
                            and candidate["side"] == side and Decimal(candidate["quantity"]) == abs(quantity)):
                        item = dict(candidate)
                        add(item["instance_id"], item["currency"], item["realized_pnl"], item["instrument_id"])
                        break
                except (KeyError, TypeError, InvalidOperation):
                    continue
            positions.append(item)
        return positions

    def market_account(self, engine: Any, snapshot: Any, read_at: Any, stale: bool, reconciled: Any
                       ) -> tuple[Any, Any, bool, Any, dict[str, Any], dict[str, Any]]:
        # The time of the last success is kept apart from the currently valid data; during a failure old
        # balances and old positions are still not shown.
        if _verified(engine):
            return snapshot, read_at, stale, reconciled, {}, {}
        last_success_at = read_at
        snapshot, read_at, stale = None, None, True
        if reconciled is not None and reconciled.get("healthy") is False:
            reconciled["stale"] = True
        # The market view may not exist yet; decide by the actual node and the pending work, not by
        # node_running.
        elif (engine.node is None and engine._retiring_dydx_node is None
              and (engine.phase, engine.phase_reason) == ("standby", None) and not engine.needs_node()
              and not engine.journal.query_one("SELECT 1 FROM meta WHERE key LIKE 'dydx_recovery_pending:%' LIMIT 1")
              and not engine.journal.query_one("SELECT 1 FROM exposures WHERE state = 'syncing' LIMIT 1")):
            reconciled = None
        else:
            reconciled = {"at": engine.phase_since, "healthy": False, "stale": True, "pending": True,
                          "problem": {"step": "account_snapshot", "code": "snapshot_unavailable"}}
        return (snapshot, read_at, stale, reconciled, {"last_success_at": last_success_at},
                {"readonly_snapshot": {"state": "loading"}})


VENUE = DydxEngineVenue
# The demo account additionally recovers orders the venue's indexer lost.
VENUE_BY_MODE = {"demo": DydxDemoEngineVenue}
