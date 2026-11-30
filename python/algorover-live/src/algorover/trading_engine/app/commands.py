"""The engine's commands: one entry that makes a command idempotent, journals it and emits its event, and one handler per command.

A handler changes instances through ``engine.instances`` and starts platform work through ``engine.operations``;
it runs inside the engine's lock and one journal transaction. Reads are in ``queries.py``."""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
import threading
from typing import Any, Callable
from algorover_core.trading.protocol import ProtocolError
from algorover_core.trading.states import now_iso
from algorover.trading_engine.rules import state as rules
from algorover_core.trading.footprint import EMPTY, footprints
from algorover.trading_engine.store.journal import new_id, parse_time
from algorover.trading_engine.rules import entitlements as entitlement_rules
from algorover.trading_engine.rules.risk import RiskReasons
from algorover.trading_engine.store import commands as commands_store
from algorover.trading_engine.store import exposures as exposures_store
from algorover.trading_engine.store import instances as instances_store
from algorover.trading_engine.store import intents as intents_store
from algorover.trading_engine.store import operations as operations_store


# A prepare result is valid for 10 minutes.
PREPARED_TTL = timedelta(minutes=10)


# Not kept in the commands table: the frozen spec is in ``prepared``, entitlements in ``strategy_entitlements``.
_UNRECORDED = frozenset({"_spec", "strategy_entitlement", "entitlements"})


def _digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def command_view(row: dict[str, Any]) -> dict[str, Any]:
    return {"command_id": row["command_id"], "name": row["name"], "state": row["state"], "reason": row.get("reason"),
            "progress": row.get("progress"), "updated_at": row["updated_at"]}


class Commands:
    def __init__(self, engine: Any) -> None:
        self.engine = engine

    def _command(self, name: str, arguments: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        # A retry carries a freshly checked entitlement: it is not part of what the command asks for.
        digest = _digest({k: v for k, v in arguments.items() if k != "strategy_entitlement"})
        existing = self._existing_command(name, idempotency_key, digest)
        if existing is not None:
            return existing
        if name == "instance.prepare":
            # Building the spec imports strategy code and may take seconds; it must not hold
            # the journal's write lock that the node thread needs to journal intents.
            arguments = {**arguments, "_spec": self._prepare_spec(arguments)}
        with self.engine._lock:
            existing = self._existing_command(name, idempotency_key, digest)
            if existing is not None:
                return existing
            handler = COMMANDS[name]
            with self.engine.journal.transaction() as tx:
                command_id = new_id("cmd")
                now = now_iso()
                commands_store.insert(tx, {"command_id": command_id, "name": name, "arguments_digest": digest,
                                       "arguments": {k: v for k, v in arguments.items() if k not in _UNRECORDED},
                                       "state": "accepted", "progress": None, "reason": None,
                                       "created_at": now, "updated_at": now})
                commands_store.insert_idempotency(tx, {"name": name, "idempotency_key": idempotency_key, "command_id": command_id,
                                          "expires_at": (self.engine.clock() + timedelta(days=30)).isoformat().replace("+00:00", "Z")})
                result, command_state = handler(self, tx, command_id, arguments)
                commands_store.update(tx, command_id, {"state": command_state, "updated_at": now_iso(),
                                                                 "progress": result or None})
                row = commands_store.by_id(tx, command_id)
                tx.emit("command.state_changed", command_id, command_view(row))
        self.engine.wake()
        return {"command": command_view(row), "result": result, "snapshot_seq": self.engine.journal.last_event_seq()}

    def _existing_command(self, name: str, idempotency_key: str, digest: str) -> dict[str, Any] | None:
        existing = commands_store.by_idempotency_key(self.engine.journal, name, idempotency_key)
        if existing is None:
            return None
        if existing["arguments_digest"] != digest:
            raise ProtocolError("idempotency_conflict", name)
        # A replay returns the original outcome, including its result (04 section 6).
        return {"command": command_view(existing), "result": existing.get("progress") or {},
                "snapshot_seq": self.engine.journal.last_event_seq()}

    def _prepare_spec(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if arguments.get("mode") != self.engine.config.mode or str(arguments.get("venue", "")).upper() != self.engine.config.venue:
            raise ProtocolError("arguments_invalid", "venue and mode must match this trading account")
        spec = self.engine.preparer.prepare(arguments)
        self.engine._venue.freeze_account_identity(self.engine, spec)
        return spec

    def _cmd_prepare(self, tx, command_id: str, arguments: dict[str, Any]) -> tuple[dict, str]:
        spec = arguments["_spec"]
        entitlement = self.engine.instances._runnable_entitlement(arguments.get("strategy_entitlement"), spec["strategy_slug"])
        prepared_ref = new_id("pi")
        expires = (self.engine.clock() + PREPARED_TTL).isoformat().replace("+00:00", "Z")
        risk_digest = _digest(spec)
        instances_store.insert_prepared(tx, {"prepared_ref": prepared_ref, "mode": self.engine.config.mode, "spec": spec,
                               "risk_digest": risk_digest, "expires_at": expires, "consumed_by": None,
                               "strategy_entitlement": entitlement.to_dict()})
        return {"prepared_ref": prepared_ref, "risk_digest": risk_digest, "expires_at": expires,
                "summary": spec.get("summary", {})}, "applied"

    def _cmd_start(self, tx, command_id: str, arguments: dict[str, Any]) -> tuple[dict, str]:
        prepared = instances_store.prepared_by_ref(tx, str(arguments.get("prepared_ref")))
        if prepared is None:
            raise ProtocolError("prepared_intent_not_found")
        if prepared["consumed_by"]:
            return {"instance_id": prepared["consumed_by"]}, "applied"
        if parse_time(prepared["expires_at"]) < self.engine.clock():
            raise ProtocolError("prepared_intent_expired")
        spec = prepared["spec"]
        # If the venue account changed after the confirmation, prepare must be run again.
        self.engine._venue.require_account_identity(self.engine, spec)
        entitlement = self.engine.instances._runnable_entitlement(prepared.get("strategy_entitlement"), spec["strategy_slug"])
        self.engine.instances._admit_instance(tx, None)
        instance_id = new_id("si")
        now = now_iso()
        row = {"instance_id": instance_id, "short_code": self.engine.instances._short_code(tx), "mode": prepared["mode"],
               "strategy_slug": spec["strategy_slug"], "strategy_version": spec["strategy_version"],
               "package_digest": spec["package_digest"], "spec": spec, "desired": "running", "stop_policy": None,
               "actual": "pending", "actual_reason": None, "actual_parameters": {}, "risk_mode": "normal", "risk_reasons": [],
               "failure_count": 0, "last_failure_at": None, "created_at": now, "updated_at": now, "deleted_at": None}
        instances_store.insert(tx, row)
        instances_store.update_prepared(tx, prepared["prepared_ref"], {"consumed_by": instance_id})
        self.engine.instances._store_entitlement(tx, instance_id, entitlement)
        self.engine._risk[instance_id] = RiskReasons()
        self.engine.instances._emit_instance(tx, None, instances_store.by_id(tx, instance_id))
        for reason in self.engine._account_risk.to_list():
            self.engine.instances._change_risk(tx, instance_id, reason["code"], reason["scope"], True)
        return {"instance_id": instance_id}, "applied"

    def _cmd_set_desired(self, tx, command_id: str, arguments: dict[str, Any]) -> tuple[dict, str]:
        row = self.engine.instances._instance(tx, arguments)
        desired = arguments.get("desired")
        policy = arguments.get("stop_policy")
        if desired == "stopped":
            if policy not in {"keep", "flatten"}:
                raise ProtocolError("arguments_invalid", "stop_policy must be keep or flatten")
            instances_store.update(tx, row["instance_id"], {"desired": "stopped", "stop_policy": policy, "updated_at": now_iso()})
            operation = operations_store.open_stop(tx, row["instance_id"])
            if operation is not None:
                if operation["kind"] != rules.stop_kind(policy):
                    self.engine.operations.cancel(tx, operation)  # the next tick starts the new policy's stop
                elif operation["state"] == "exhausted":
                    self.engine.operations.reset(tx, operation)  # the user retries the same stop
        elif desired == "running":
            if row["actual"] in {"stopping", "flattening"}:
                raise ProtocolError("instance_state_conflict", "the instance is stopping; resume it once it stopped",
                                    {"actual": row["actual"]})
            if row["actual"] == "stopped" and row["actual_reason"] == rules.CLOSE_PENDING:
                # The venue still holds the orders that close this instance's positions: they would
                # close what the resumed strategy trades. Stop with stop_policy keep cancels them first.
                raise ProtocolError("instance_state_conflict", "close orders are resting at the venue; cancel them "
                                    "(stop with stop_policy keep) before resuming",
                                    {"actual": row["actual"], "reason": rules.CLOSE_PENDING})
            # Resuming is running the strategy again: it needs an entitlement that allows it now.
            entitlement = self.engine.instances._runnable_entitlement(arguments.get("strategy_entitlement"), row["strategy_slug"])
            if not rules.holds_slot(row):
                self.engine.instances._admit_instance(tx, row["instance_id"])
            self.engine.instances._store_entitlement(tx, row["instance_id"], entitlement)
            # A resume must still verify the current venue account; it cannot rely on the old instance
            # parameters.
            self.engine._venue.require_account_identity(self.engine, row["spec"])
            changes: dict[str, Any] = {"desired": "running", "stop_policy": None, "updated_at": now_iso()}
            if row["actual"] == "failed":
                changes.update(failure_count=0, last_failure_at=None)  # an explicit user retry
            instances_store.update(tx, row["instance_id"], changes)
            if row["actual"] == "stopped" or (row["actual"] == "failed"
                                               and row["actual_reason"] in rules.NODE_STARTUP_FAILURES):
                # Startup failures are only retried by the user: connect again from pending. A resumed
                # stopped instance goes to pending here too, so the startup failure limit covers it from
                # the start instead of leaving it stopped until the engine is ready for the first time.
                self.engine.instances._set_actual(tx, instances_store.by_id(tx, row["instance_id"]),
                                 "pending", None)
                self.engine._startup_failures = 0
        else:
            raise ProtocolError("arguments_invalid", "desired must be running or stopped")
        updated = instances_store.by_id(tx, row["instance_id"])
        self.engine.instances._emit_instance(tx, row, updated)
        return {"instance_id": row["instance_id"]}, "applied"

    def _cmd_halt(self, tx, command_id: str, arguments: dict[str, Any]) -> tuple[dict, str]:
        row = self.engine.instances._instance(tx, arguments)
        self.engine.instances._change_risk(tx, row["instance_id"], "manual_halt", "*", True)
        return {"instance_id": row["instance_id"]}, "applied"

    def _cmd_release_halt(self, tx, command_id: str, arguments: dict[str, Any]) -> tuple[dict, str]:
        row = self.engine.instances._instance(tx, arguments)
        self.engine.instances._change_risk(tx, row["instance_id"], "manual_halt", "*", False)
        return {"instance_id": row["instance_id"]}, "applied"

    def _cmd_delete(self, tx, command_id: str, arguments: dict[str, Any]) -> tuple[dict, str]:
        row = self.engine.instances._instance(tx, arguments)
        if row["actual"] != "stopped":
            raise ProtocolError("instance_state_conflict", "only stopped instances can be deleted",
                                {"actual": row["actual"]})
        left = footprints(intents_store.not_terminal_of_instance(tx, row["instance_id"]),
                          exposures_store.of_instance(tx, row["instance_id"]))
        if not left.get(row["instance_id"], EMPTY).empty:
            raise ProtocolError("exposure_conflict", "the instance still owns orders or positions")
        instances_store.update(tx, row["instance_id"], {"deleted_at": now_iso(), "updated_at": now_iso()})
        self.engine._entitlements.pop(row["instance_id"], None)
        deleted = instances_store.by_id(tx, row["instance_id"])
        self.engine.instances._emit_instance(tx, row, deleted, deleted=True)
        return {"instance_id": row["instance_id"]}, "applied"

    def _cmd_adopt(self, tx, command_id: str, arguments: dict[str, Any]) -> tuple[dict, str]:
        instrument = str(arguments.get("instrument_id", ""))
        row = self.engine.instances._instance(tx, arguments)
        exposure = exposures_store.by_instrument(tx, instrument)
        if rules.ownership_unproven(exposure):
            raise ProtocolError("exposure_conflict", "ownership is not confirmed")
        if exposure is None or exposure["state"] != "unattributed":
            raise ProtocolError("exposure_conflict", "only unattributed exposure can be adopted")
        spec = row["spec"]
        if instrument not in spec.get("instruments", []):
            raise ProtocolError("exposure_conflict", "the instance does not trade this instrument")
        if not spec.get("adopt_external_position", False):
            raise ProtocolError("strategy_contract_unsupported", "the strategy does not adopt external positions")
        # The adopted position is taken as it is: every fill so far is part of it.
        intents_store.reconcile_all_of_instrument(tx, instrument)
        exposures_store.update(tx, instrument, {"state": "owned", "instance_id": row["instance_id"], "unconfirmed_cycles": 0, "detail": {"adopted": True},
                   "updated_at": now_iso()})
        self.engine._emit_exposure(tx, instrument)
        return {"instrument_id": instrument, "instance_id": row["instance_id"]}, "applied"

    def _cmd_flatten(self, tx, command_id: str, arguments: dict[str, Any]) -> tuple[dict, str]:
        instrument = str(arguments.get("instrument_id", ""))
        if not instrument:
            raise ProtocolError("arguments_invalid", "instrument_id is required")
        exposure = exposures_store.by_instrument(tx, instrument)
        if rules.ownership_unproven(exposure):
            raise ProtocolError("exposure_conflict", "ownership is not confirmed")
        if exposure is not None and exposure["state"] == "owned":
            owner = instances_store.actual_of(tx, exposure["instance_id"])
            if owner and owner["actual"] in {"running", "starting"}:
                raise ProtocolError("exposure_conflict", "stop the owning instance with stop_policy=flatten instead")
        if operations_store.flatten_running(tx, instrument):
            raise ProtocolError("exposure_conflict", "this instrument is already being flattened")
        self.engine.operations.begin(tx, "flatten_instrument", instrument_id=instrument, command_id=command_id)
        return {"instrument_id": instrument}, "executing"

    def _cmd_entitlement_update(self, tx, command_id: str, arguments: dict[str, Any]) -> tuple[dict, str]:
        values = arguments.get("entitlements")
        limit = entitlement_rules.MAX_ENTITLEMENTS_PER_UPDATE
        if not isinstance(values, list) or not 0 < len(values) <= limit:
            raise ProtocolError("arguments_invalid", f"entitlements must list 1-{limit} entitlements")
        received = {entitlement.slug: entitlement for entitlement in map(entitlement_rules.parse, values)}
        updated: list[str] = []
        for row in instances_store.strategy_slugs(tx):
            try:
                entitlement = received.get(self.engine.preparer.access_slug(row["strategy_slug"]))
            except ProtocolError:
                continue  # its package no longer tells which strategy it came from; keep what it has
            if entitlement is None or self.engine._entitlements.get(row["instance_id"]) == entitlement:
                continue
            self.engine.instances._store_entitlement(tx, row["instance_id"], entitlement)
            updated.append(row["instance_id"])
        return {"instance_ids": updated}, "applied"

    def _cmd_archive_and_rebind(self, tx, command_id: str, arguments: dict[str, Any]) -> tuple[dict, str]:
        if not (self.engine.phase == "failed" and self.engine.phase_reason == "venue_account_mismatch"):
            raise ProtocolError("instance_state_conflict", "only available after a venue account mismatch")
        tx.set_meta("rebind_requested", command_id)
        threading.Timer(0.5, self.engine._request_restart).start()  # after the reply is sent
        return {"archived": True}, "applied"


COMMANDS: dict[str, Callable[..., tuple[dict[str, Any], str]]] = {
    "instance.prepare": Commands._cmd_prepare, "instance.start": Commands._cmd_start,
    "instance.set_desired": Commands._cmd_set_desired, "instance.halt": Commands._cmd_halt,
    "instance.release_halt": Commands._cmd_release_halt, "instance.delete": Commands._cmd_delete,
    "exposure.adopt": Commands._cmd_adopt, "exposure.flatten": Commands._cmd_flatten,
    "engine.archive_and_rebind": Commands._cmd_archive_and_rebind, "instance.entitlement_update": Commands._cmd_entitlement_update,
}
