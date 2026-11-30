"""The engine's periodic reconciliation with the venue: one snapshot per cycle settles who owns each exposure and what became of the orders the engine could not confirm.

It works on the engine's own state (reached through ``self.engine``) under the engine's lock; nothing is copied."""

from __future__ import annotations

import logging
import json
from typing import Any
from algorover.venues.capabilities import capabilities
from algorover_core.trading.states import now_iso
from algorover.trading_engine.rules import reconcile as reconcile_rules
from algorover.trading_engine.store import account as account_store
from algorover.trading_engine.store import exposures as exposures_store
from algorover.trading_engine.store import instances as instances_store
from algorover.trading_engine.store import intents as intents_store
from algorover.trading_engine.errors import NodeUnavailable


LOGGER = logging.getLogger("algorover.trading_engine")


# Degraded reasons that a healthy reconciliation cycle resolves.
RESYNC_REASONS = frozenset({"resumed_from_suspend", "execution_disconnected"})


class Reconciler:
    def __init__(self, engine: Any) -> None:
        self.engine = engine

    def reconcile_cycle(self) -> None:
        """One periodic cycle: exposures and unresolved intents (07 sections 5, 6)."""
        if self.engine.node is None:
            return
        try:
            snapshot = self.engine.node.reconcile_snapshot()
            observed_at = self.engine.clock()
            self.apply_snapshot(snapshot)
            if (snapshot.healthy and self.engine._venue.resynced(self.engine) and self.engine.phase == "degraded"
                    and self.engine.phase_reason in RESYNC_REASONS):
                self.engine.node_phase("ready")  # a full healthy cycle completes the resync (07 section 3)
            visibility = capabilities(self.engine.config.venue).visibility_delay_seconds
            self._interrupt_accepted_absence(snapshot)
            for intent in self.engine.operations.reconciliation_intents(snapshot):
                try:
                    report = self.engine.node.query_order(intent["client_order_id"], intent["instrument_id"])
                except NodeUnavailable:
                    raise
                except Exception as error:  # noqa: BLE001 - classified below by intent state
                    if intent["state"] == "unresolved":
                        raise
                    # A failed query of an accepted order only means this cycle has no evidence (EP-601: a failed
                    # Gate order query no longer passes as not-found); break its run of absences and keep checking
                    # the other orders.
                    LOGGER.warning("order %s could not be queried: %s", intent["client_order_id"],
                                   type(error).__name__)
                    self._clear_accepted_absence(intent)
                    continue
                # An accepted order whose terminal state was lost from the private stream is closed out with the real
                # per-order report; when it is not found it keeps its state by default, and no cancel may be inferred.
                accepted_absent = (report is None and intent["state"] != "unresolved"
                                   and self._accepted_absence_provable(intent, snapshot))
                if intent["state"] != "unresolved" and not accepted_absent:
                    self._clear_accepted_absence(intent)
                    if report is None:
                        continue
                verdict, evidence = reconcile_rules.resolve_absence(intent, snapshot, found=report is not None,
                                                                    now=observed_at, visibility_delay_seconds=visibility)
                with self.engine.journal.transaction() as tx:
                    if report is not None:
                        self.engine.ledger._apply_intent_state(tx, intent, report["state"], filled=report.get("filled"),
                                                 venue_order_id=report.get("venue_order_id"),
                                                 pending_operation=report.get("pending_operation"))
                    else:
                        if self.engine._venue.absence_unprovable(self.engine, tx, intent, snapshot, observed_at):
                            # On this venue an empty query result does not prove the order does not exist.
                            verdict = "unresolved"
                            evidence = {"absent_cycles": 0, "absence_first_at": None, "absence_last_at": None}
                        current = intents_store.current(tx, intent)
                        # Another cycle may have updated the absence evidence during the query; the old
                        # verdict must not overwrite the newer result.
                        if current is None or any(current.get(key) != intent.get(key) for key in evidence):
                            continue
                        if verdict == "not_found":
                            # An order the venue had accepted and can no longer find is cancelled (EP-601); one never accepted is recorded as rejected.
                            self.engine.ledger._apply_intent_state(tx, intent, "cancelled" if accepted_absent else "rejected",
                                                     reason="not_found_at_venue")
                        else:
                            checked = {**evidence, "last_query_at": observed_at.isoformat()}
                            intents_store.update(tx, intent["intent_id"], checked)
                            if accepted_absent and any(intent.get(key) != value for key, value in evidence.items()):
                                # The trading page's order list shows the check progress from this; absence_check is not an order result.
                                tx.emit("intent.changed", intent["intent_id"], {**intent, **checked, "absence_check": True})
                    if self.engine._venue.refreshes_unresolved_risk_in_transaction:
                        # Even if the query of a later order fails, the state and risk already applied
                        # stay consistent.
                        self.engine._refresh_unresolved_risk_tx(tx)
        except Exception:
            # An unfinished cycle cannot prove consecutive absence: conservatively drop the old evidence of every unresolved
            # intent (and of accepted orders being counted), then re-raise the exception unchanged.
            with self.engine.journal.transaction() as tx:
                intents_store.clear_absence_evidence(tx)
            raise
        self.engine._refresh_unresolved_risk()

        # Once unresolved orders are cleared up, exhausted stop confirmations (Aster, Gate) can complete; this only writes
        # the journal and sends no further fund-moving operations.
        self.engine.operations.confirm_exhausted_stops(snapshot)

    def _accepted_absence_provable(self, intent: dict[str, Any], snapshot: reconcile_rules.Snapshot) -> bool:
        """Whether the venue's not-found for this accepted order can count as evidence of absence (EP-601)."""
        authoritative = getattr(self.engine.node, "order_absence_authoritative", None)
        return (callable(authoritative) and authoritative() is True
                and reconcile_rules.accepted_absence_confirmable(intent, snapshot))

    def _interrupt_accepted_absence(self, snapshot: reconcile_rules.Snapshot) -> None:
        """An unhealthy cycle, or the order reappearing among open orders, breaks an accepted order's run of absences (EP-601)."""
        listed = {order.client_order_id for order in snapshot.open_orders}
        for intent in intents_store.accepted_with_absence(self.engine.journal):
            if not snapshot.healthy or intent["client_order_id"] in listed:
                self._clear_accepted_absence(intent)

    def _clear_accepted_absence(self, intent: dict[str, Any]) -> None:
        if not int(intent.get("absent_cycles") or 0):
            return
        cleared = {"absent_cycles": 0, "absence_first_at": None, "absence_last_at": None}
        with self.engine.journal.transaction() as tx:
            if intents_store.current(tx, intent) is None:
                return
            intents_store.update(tx, intent["intent_id"], cleared)
            tx.emit("intent.changed", intent["intent_id"], {**intent, **cleared, "absence_check": True})

    def opening_block(self, instance_id: str, instrument_id: str) -> str | None:
        """Refuse another opening while one of ours is missing from both open orders and fills."""
        if self.engine._venue_open_ids is None:
            return None
        intents = intents_store.of_instance_on_instrument(self.engine.journal, instance_id, instrument_id)
        if reconcile_rules.unconfirmed_opening_ids(
            intents, open_ids=self.engine._venue_open_ids, fill_ids=self.engine._venue_fill_ids,
            observed_at=getattr(self.engine, "_venue_ids_at", None),
        ):
            return "order_unconfirmed"
        return None

    def apply_snapshot(self, snapshot: reconcile_rules.Snapshot) -> list[reconcile_rules.ExposureUpdate]:
        gate = self.engine._venue.order_gate(self.engine)
        with gate:
            applied = self.engine._venue.apply_snapshot(self.engine, snapshot)
            if applied is not None:
                return applied
            return self._apply_snapshot_locked(snapshot)

    def _apply_snapshot_locked(self, snapshot: reconcile_rules.Snapshot) -> list[reconcile_rules.ExposureUpdate]:
        # On strict venues an empty report from a failed query must not overwrite the last trusted
        # order/fill evidence.
        if snapshot.healthy or not self.engine._venue.strict_snapshots:
            self.engine._venue_open_ids = frozenset(
                order.client_order_id for order in snapshot.open_orders if order.client_order_id)
            self.engine._venue_fill_ids = snapshot.fills_client_order_ids
            self.engine._venue_ids_at = snapshot.taken_at
        intents = {row["client_order_id"]: row for row in intents_store.all_rows(self.engine.journal)}
        previous = {row["instrument_id"]: row for row in exposures_store.all_rows(self.engine.journal)}
        instruments = set(snapshot.instruments)
        for row in instances_store.live_specs(self.engine.journal):
            instruments.update(row["spec"].get("instruments", []))
        full = reconcile_rules.Snapshot(snapshot.open_orders, snapshot.positions, snapshot.fills_client_order_ids,
                                        snapshot.healthy, tuple(sorted(instruments)), snapshot.account, snapshot.problem,
                                        snapshot.account_clear)
        running: dict[str, set[str]] = {}
        for row in instances_store.running_specs(self.engine.journal):
            for market in row["spec"].get("instruments", []):
                running.setdefault(market, set()).add(row["instance_id"])
        updates = reconcile_rules.claim(full, intents_by_client_order_id=intents, previous=previous,
                                        now=self.engine.clock(), running_instances=running,
                                        # On strict venues a failed report does not advance ownership,
                                        # confirmation or the counting of fills.
                                        preserve_unhealthy=self.engine._venue.preserves_unhealthy_claims)
        # Taken before the journal transaction: commands hold this lock while they write the journal.
        with self.engine._lock:
            previous_check = self.engine._reconciled or {}
            before_health = previous_check.get("healthy")
            self.engine._reconciled = {"at": now_iso(), "healthy": snapshot.healthy}
            if not snapshot.healthy:
                self.engine._reconciled["last_success_at"] = (previous_check.get("at") if before_health
                                                       else previous_check.get("last_success_at"))
            if snapshot.problem is not None:
                self.engine._reconciled["problem"] = snapshot.problem
        with self.engine.journal.transaction() as tx:
            for update in updates:
                # The values read, not the current ones: a fill recorded since then is still to be counted;
                # a reconciliation that read later and wrote first is not undone.
                for client_order_id, filled in update.reconciled.items():
                    intents_store.advance_reconciled(tx, filled, client_order_id, intents[client_order_id].get("reconciled_filled") or "0")
                values = {"state": update.state, "instance_id": update.instance_id, "position_qty": update.position_qty,
                          "open_orders": update.open_orders, "unconfirmed_cycles": update.unconfirmed_cycles,
                          "detail": update.detail, "updated_at": now_iso()}
                before = previous.get(update.instrument_id)
                if before is None:
                    exposures_store.insert(tx, {"instrument_id": update.instrument_id, **values})
                elif any(before.get(key) != value for key, value in values.items() if key != "updated_at"):
                    exposures_store.update(tx, update.instrument_id, values)
                else:
                    continue
                self.engine._emit_exposure(tx, update.instrument_id)
                if update.check:
                    tx.emit("reconcile.check", update.instrument_id, update.check)
                if update.discrepancy:
                    tx.emit("reconcile.discrepancy", update.instrument_id, update.discrepancy)
            if snapshot.healthy and snapshot.account:
                account_store.save_snapshot(tx, now_iso(), json.dumps(list(snapshot.account), sort_keys=True, default=str))
            # A node's first cycle is news only when unhealthy; after that, only a change is.
            if snapshot.healthy != (True if before_health is None else before_health):
                payload: dict[str, Any] = {"healthy": snapshot.healthy}
                if snapshot.problem is not None:
                    payload["problem"] = snapshot.problem
                tx.emit("reconcile.completed", self.engine.config.trading_account_key, payload)
            # EP-355: reuse this cycle's trusted reconciliation to release the account hold of a timed-out
            # flatten; the failed command is not rewritten as a success.
            self.engine.operations.confirm_expired_flattens(tx, snapshot)
        return updates
