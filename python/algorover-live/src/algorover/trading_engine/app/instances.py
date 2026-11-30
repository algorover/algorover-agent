"""The engine's strategy instances: their actual state, risk reasons, entitlements and the view each change publishes.

Commands, the control loop and the node all change an instance through these methods. They work on the engine's
own state (reached through ``self.engine``); a caller that writes holds the engine's lock or an open transaction."""

from __future__ import annotations

import json
import secrets
import string
from typing import Any
from algorover.packages.entitlement import StrategyEntitlement
from algorover_core.trading.protocol import ProtocolError
from algorover_core.trading.states import now_iso
from algorover.trading_engine.rules import state as rules
from algorover.trading_engine.store.journal import new_id
from algorover.trading_engine.rules import entitlements as entitlement_rules
from algorover.trading_engine.rules.risk import RiskReasons
from algorover.trading_engine.store import exposures as exposures_store
from algorover.trading_engine.store import instances as instances_store


def _yields_slot(row: dict[str, Any]) -> bool:
    """A stopped instance that gave up its slot: resuming it is admitted against the limit again."""
    return row.get("deleted_at") is None and not rules.holds_slot(row)


class Instances:
    def __init__(self, engine: Any) -> None:
        self.engine = engine

    def _short_code(self, tx) -> str:
        alphabet = string.ascii_lowercase + string.digits
        while True:
            code = "".join(secrets.choice(alphabet) for _ in range(6))
            if instances_store.short_code_taken(tx, code) is None:
                return code

    def _runnable_entitlement(self, value: object, strategy_slug: str) -> StrategyEntitlement:
        entitlement = entitlement_rules.verify(value, access_slug=self.engine.preparer.access_slug(strategy_slug))
        entitlement_rules.require_runnable(entitlement, self.engine.clock())
        return entitlement

    def _store_entitlement(self, tx, instance_id: str, entitlement: StrategyEntitlement) -> None:
        instances_store.save_entitlement(tx, instance_id, json.dumps(entitlement.to_dict(), sort_keys=True), now_iso())
        self.engine._entitlements[instance_id] = entitlement

    def _instance(self, tx, arguments: dict[str, Any]) -> dict[str, Any]:
        row = instances_store.live_by_id(tx, str(arguments.get("instance_id", "")))
        if row is None:
            raise ProtocolError("instance_not_found")
        return row

    def _set_actual(self, tx, row: dict[str, Any], actual: str, reason: str | None,
                    parameters: dict[str, Any] | None = None) -> dict[str, Any]:
        rules.check_transition(rules.ACTUAL_TRANSITIONS, row["actual"], actual)
        changes: dict[str, Any] = {"actual": actual, "actual_reason": reason,
                                   "actual_parameters": dict(parameters or {}), "updated_at": now_iso()}
        if actual == "failed" and reason not in rules.NON_RETRYABLE_FAILURES:
            changes["failure_count"] = rules.failure_count_after(row, self.engine.clock())
            changes["last_failure_at"] = now_iso()
        instances_store.update(tx, row["instance_id"], changes)
        updated = instances_store.by_id(tx, row["instance_id"])
        self._emit_instance(tx, row, updated)
        if actual in {"stopping", "flattening"}:
            self._change_risk(tx, row["instance_id"], "strategy_stopping", "*", True)
        elif actual in {"stopped", "pending", "failed"}:
            self._change_risk(tx, row["instance_id"], "strategy_stopping", "*", False)
        return updated

    def _change_risk(self, tx, instance_id: str, code: str, scope: str | None, active: bool) -> None:
        row = instances_store.live_by_id(tx, instance_id)
        if row is None:
            return
        instruments = row["spec"].get("instruments") or []
        if active and scope not in (None, "*") and scope not in instruments:
            return
        reasons = self.engine._risk.setdefault(instance_id, RiskReasons())
        changed = reasons.add(code, scope) if active else reasons.clear(code, scope)
        if not changed:
            return
        instances_store.update(tx, instance_id, {"risk_mode": reasons.mode(), "risk_reasons": reasons.to_list(), "updated_at": now_iso()})
        # The instance's actions depend on its risk (halt / release halt): send the whole view too.
        row = instances_store.by_id(tx, instance_id)
        if row is not None:
            view = self._view_of(row, tx)
            tx.emit("instance.risk_changed", instance_id, {"instance_id": instance_id, **view["risk"],
                    "actual_state": row["actual"], "desired_state": row["desired"]})
            tx.emit("instance.state_changed", instance_id, view)

    def risk_for(self, instance_id: str) -> RiskReasons:
        return self.engine._risk.setdefault(instance_id, RiskReasons())

    def _instance_view(self, row: dict[str, Any], resume_block: dict[str, Any] | None) -> dict[str, Any]:
        halted = any(item["code"] == "manual_halt" for item in row["risk_reasons"])
        return rules.instance_state(row, halted_manually=halted,
                                    resume_blocked=resume_block if _yields_slot(row) else None)

    def _view_of(self, row: dict[str, Any], tx=None) -> dict[str, Any]:
        block = None
        if _yields_slot(row):
            block = self._resume_block(instances_store.slot_rows(tx if tx is not None else self.engine.journal))
        return self._instance_view(row, block)

    def _resume_block(self, rows: list[dict[str, Any]]) -> dict[str, Any] | None:
        return rules.admission_block(None, rows, self.engine.config.max_instances)

    def _admit_instance(self, tx, instance_id: str | None) -> None:
        blocked = rules.admission_block(instance_id, instances_store.slot_rows(tx), self.engine.config.max_instances)
        if blocked is not None:
            raise ProtocolError("instance_limit_reached", "the trading account's instance slots are taken (failed instances "
                                "hold theirs too); stop one before starting or resuming another", blocked["parameters"])

    def _emit_instance(self, tx, before: dict[str, Any] | None, after: dict[str, Any], *, deleted: bool = False) -> None:
        view = self._view_of(after, tx)
        tx.emit("instance.state_changed", after["instance_id"], {**view, "deleted": True} if deleted else view)
        slot_changed = (before is not None and rules.holds_slot(before)) != rules.holds_slot(after)
        # A holder that fails or recovers keeps its slot, but the reason shown for the block changes.
        failure_changed = before is not None and (before["actual"] == "failed") != (after["actual"] == "failed")
        if not slot_changed and not failure_changed:
            return
        rows = instances_store.slot_rows(tx)
        # stopped(close_pending) is left out: its resume is blocked by its close orders, not by the slot.
        waiting = [row["instance_id"] for row in rows if _yields_slot(row) and row["instance_id"] != after["instance_id"]
                   and row["actual_reason"] != rules.CLOSE_PENDING]
        if waiting:
            tx.emit("instance.admission_changed", self.engine.config.trading_account_key,
                    {"resume_blocked": self._resume_block(rows), "instance_ids": waiting})

    def _fail_waiting_instances(self, reason: str, parameters: dict[str, Any]) -> None:
        """Stop retrying a node that never became ready for instances that never ran.

        They fail with the startup reason and wait for the user's retry, so the engine stops
        rebuilding the node. Instances that ran before keep retrying: they may hold positions and
        must resume once the venue is reachable again.
        """
        with self.engine.journal.transaction() as tx:
            rows = instances_store.wanted_never_started(tx)
            for row in rows:
                if row["actual"] == "failed" and (row["actual_reason"] in rules.NON_RETRYABLE_FAILURES
                                                  or row["actual_reason"] == reason):
                    continue
                self._set_actual(tx, row, "failed", reason, parameters)

    def instance_started(self, instance_id: str, *, segment_id: str | None = None,
                         starting_equity: str | None = None) -> None:
        with self.engine.journal.transaction() as tx:
            row = instances_store.by_id(tx, instance_id)
            if row is not None and row["actual"] in {"starting", "running"}:
                if row["actual"] == "starting":
                    self._set_actual(tx, row, "running", None)
                instances_store.end_segment_restarted(tx, now_iso(), instance_id)
                instances_store.insert_segment(tx, {"segment_id": segment_id or new_id("seg"), "instance_id": instance_id,
                                                "started_at": now_iso(), "ended_at": None, "end_reason": None,
                                                "starting_equity": starting_equity})
        self.engine._resumed_instances.discard(instance_id)

    def instance_actual(self, instance_id: str) -> str | None:
        row = instances_store.actual_of(self.engine.journal, instance_id)
        return row["actual"] if row else None

    def instance_instruments(self, instance_id: str) -> list[str]:
        row = instances_store.spec_of(self.engine.journal, instance_id)
        return list(row["spec"].get("instruments", [])) if row else []

    def instance_traded_instruments(self, instance_id: str) -> list[str]:
        row = instances_store.spec_of(self.engine.journal, instance_id)
        if not row:
            return []
        signal = set((row["spec"].get("multi_market") or {}).get("signal_instruments") or ())
        return [value for value in row["spec"].get("instruments", []) if value not in signal]

    def resume_context(self, instance_id: str) -> dict[str, Any]:
        """``algorover_context`` for the next start (17 section 3)."""
        ran_before = instances_store.has_segment(self.engine.journal, instance_id)
        owned = exposures_store.owned_details(self.engine.journal, instance_id)
        return {"resumed": bool(ran_before or owned), "segment_id": new_id("seg"),
                "adopted_instruments": sorted(row["instrument_id"] for row in owned if row["detail"].get("adopted"))}

    def instance_failed(self, instance_id: str, reason: str, detail: dict[str, Any] | None = None) -> None:
        with self.engine.journal.transaction() as tx:
            row = instances_store.by_id(tx, instance_id)
            if row is not None and row["actual"] in {"starting", "running", "pending"}:
                self._set_actual(tx, row, "failed", reason, detail)
                instances_store.end_segment(tx, now_iso(), reason, instance_id)
        self.engine.wake()
