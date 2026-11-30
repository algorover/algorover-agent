"""Pure state logic of the trading engine (docs/architecture/design/04).

Nothing here performs I/O. The engine feeds current facts in and applies the returned
decision, which keeps the rules testable in isolation and gives one place to read them.
"""

# Module note: pure state logic of the trading engine, with no I/O at all.
# The engine passes in the current facts (instance row, exposure ownership, whether the engine is ready, ...)
# and this module returns what to do next (a Decision); engine.py persists and executes it. The transition
# tables, start admission, automatic retry backoff and the UI buttons (actions) all live here.
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from algorover_core.trading.states import (
    ENGINE_STATES, EXPOSURE_STATES, INSTANCE_ACTUAL, action, state_object,
)

from algorover_core.trading.footprint import EMPTY, Footprint
from algorover.trading_engine.rules.risk import RiskReasons, summary as risk_summary

# The three transition tables: instance / intent / command.
# -- transition tables (04 sections 3.2, 4, 6) -------------------------------------
# Legal transitions of an instance's actual state: the key is the current state, the value the states it may
# move to. A transition outside the table is a bug and check_transition raises.
ACTUAL_TRANSITIONS: dict[str, frozenset[str]] = {
    # pending / failed / stopped -> stopping / flattening: a stop operation for what the instance
    # still has at the venue (04 section 3.4).
    "pending": frozenset({"starting", "stopped", "failed", "stopping", "flattening", "pending"}),
    # starting -> pending: the venue changed between admission and the node rebuild.
    "starting": frozenset({"running", "failed", "stopping", "flattening", "pending"}),
    "running": frozenset({"stopping", "flattening", "failed", "pending"}),
    "stopping": frozenset({"stopped", "stopping", "flattening"}),
    "flattening": frozenset({"stopped", "flattening", "stopping"}),
    "stopped": frozenset({"pending", "stopped", "stopping", "flattening"}),
    "failed": frozenset({"pending", "stopped", "stopping", "flattening", "failed"}),
}
# Legal transitions of an order intent. Terminal states (rejected / cancelled / expired) may be corrected only
# when the venue gives evidence to the contrary.
INTENT_TRANSITIONS: dict[str, frozenset[str]] = {
    "new": frozenset({"submitting", "rejected", "unresolved"}),
    "submitting": frozenset({"accepted", "rejected", "unresolved", "partially_filled", "filled", "cancelled"}),
    "accepted": frozenset({"partially_filled", "filled", "cancelled", "expired", "unresolved"}),
    "partially_filled": frozenset({"partially_filled", "filled", "cancelled", "expired", "unresolved"}),
    "unresolved": frozenset({"accepted", "partially_filled", "filled", "cancelled", "rejected", "expired", "unresolved"}),
    # Terminal states may only be corrected by venue evidence (07 section 5 item 6).
    "rejected": frozenset({"accepted", "partially_filled", "filled", "cancelled", "expired"}),
    "filled": frozenset(),
    "cancelled": frozenset({"filled", "partially_filled"}),
    "expired": frozenset({"filled", "partially_filled"}),
}
# Legal transitions of a command: accepted -> executing / applied / rejected / failed; the three terminal
# states never change again.
COMMAND_TRANSITIONS: dict[str, frozenset[str]] = {
    "accepted": frozenset({"executing", "applied", "rejected", "failed"}),
    "executing": frozenset({"applied", "failed", "executing"}),
    "applied": frozenset(),
    "rejected": frozenset(),
    "failed": frozenset(),
}

# Failure reasons that must not be retried automatically (04 section 3.2).
# Failure reasons that are not retried automatically: the strategy does not support resume, the strategy package
# changed, the state snapshot is invalid, the configuration is invalid, the contract is unsupported, the strategy
# code failed to load, or the venue leverage differs from the execution plan. The user must handle all of them
# (they are deterministic, so an automatic retry would only rebuild the node over and over).
# A position this instance does not own blocks startup until the user adopts or flattens it.
# These are not backoff retries: admission runs again when the exposure changes.
EXPOSURE_CONFLICTS = frozenset({"exposure_unattributed", "exposure_owned_by_other"})
NON_RETRYABLE_FAILURES = frozenset({
    "resume_unsupported", "strategy_package_changed", "strategy_state_invalid", "configuration_invalid",
    "strategy_contract_unsupported", "strategy_load_failed", "leverage_mismatch",
    "starting_capital_insufficient",  # the user funds the account the run reads (futures or spot), then retries
}) | EXPOSURE_CONFLICTS
# Node startup failures: the node session ended before it became ready (build, connection,
# reconciliation or account read). After ``STARTUP_FAILURE_LIMIT`` consecutive ones, instances
# that never ran fail with the reason and wait for the user's retry (04 section 2.2).
# Failures of the node startup phase (the node never became ready). Ordinary errors stop after
# STARTUP_FAILURE_LIMIT consecutive ones; a dYdX identity mismatch stops immediately.
NODE_STARTUP_FAILURES = frozenset({"connection_failed", "reconciliation_failed", "startup_incomplete",
                                   "account_unavailable", "account_empty", "account_address_is_agent",
                                   "account_key_mismatch", "account_type_unsupported",
                                   "credentials_missing", "venue_capability_insufficient",
                                   "node_configuration_invalid", "node_failed", "position_mode_unsupported",
                                   "dydx_account_identity_mismatch"})
STARTUP_FAILURE_LIMIT = 3
# Reasons an API key problem can cause: the state offers the credential check
# (``credentials.test`` with the account's venue and mode).
# Reasons an API key may have caused: the UI additionally offers the "test credentials" button.
CREDENTIAL_REASONS = frozenset({"connection_failed", "account_unavailable", "account_empty",
                                "account_address_is_agent", "account_key_mismatch", "account_type_unsupported",
                                "credentials_missing",
                                "starting_capital_authentication_failed", "starting_capital_read_failed",
                                "starting_capital_insufficient"})  # the check shows the account's balances
# Automatic retry of retryable failures: at most 3 within 10 minutes, with backoff 5 s, 30 s, 2 min; once
# exhausted it stops and waits for the user's retry. The engine resets the count after the instance has run
# stably for a full RETRY_WINDOW (it no longer "starts over once the window has passed").
RETRY_LIMIT = 3
RETRY_WINDOW = timedelta(minutes=10)
RETRY_BACKOFF = (timedelta(seconds=5), timedelta(seconds=30), timedelta(minutes=2))


class TransitionError(ValueError):
    pass


def check_transition(table: dict[str, frozenset[str]], current: str, target: str) -> None:
    if target not in table.get(current, frozenset()):
        raise TransitionError(f"{current} -> {target} is not allowed")


@dataclass(frozen=True)
class Decision:
    """What the controller should do next for one instance."""

    effect: str                       # none | start | set_actual | begin_operation
    actual: str | None = None         # new actual state when effect == set_actual
    reason: str | None = None
    parameters: dict[str, Any] = field(default_factory=dict)
    operation_kind: str | None = None  # stop_keep | stop_flatten when effect == begin_operation


NONE = Decision("none")
STOP_KINDS = {"keep": "stop_keep", "flatten": "stop_flatten"}
STOPPING_STATES = {"stop_keep": "stopping", "stop_flatten": "flattening"}
# stopped(close_pending): a stop that flattens is complete, the venue holds its close orders until it
# trades again (a closed session). The instance yields its slot like any stopped one.
# Stopped (waiting for the close to fill): the stop-and-flatten is complete, the venue accepted the close orders
# and they wait to fill when the market opens; it yields its slot like any other stopped instance.
CLOSE_PENDING = "close_pending"


def stop_kind(policy: str | None) -> str:
    return STOP_KINDS[policy or "keep"]


def close_pending_parameters(footprint: Footprint) -> dict[str, Any]:
    """Parameters of stopped(close_pending): the markets whose close order the venue still holds."""
    return {"detail": ", ".join(sorted(footprint.closing))}


def decide(instance: dict[str, Any], *, engine_ready: bool, exposures: dict[str, dict[str, Any]],
           instruments: list[str], installed_digest: str | None, now: datetime,
           resume_supported: bool, footprint: Footprint = EMPTY,
           operation: dict[str, Any] | None = None) -> Decision:
    """Next step for one instance given current facts (04 sections 3.2 and 3.3).

    ``footprint`` is what the instance has at the venue; ``operation`` its open stop
    operation, if any (state active, waiting or exhausted).
    """
    if instance["desired"] == "stopped":
        return decide_stop(instance, footprint=footprint, operation=operation)
    actual = instance["actual"]
    if actual in {"stopping", "flattening"}:
        # Left over from before resume-while-stopping was refused: finish the stop, then
        # the stopped instance resumes like any other.
        kind = "stop_flatten" if actual == "flattening" else "stop_keep"
        return NONE if operation is not None else Decision("begin_operation", operation_kind=kind)
    # Everything below is desired=running. Resume (stopped -> pending) is not a start action and does not wait
    # for the first reconciliation: otherwise, when the engine never becomes ready, the instance would stay
    # stopped forever, out of reach of the node startup failure limit (_fail_waiting_instances only looks at
    # pending / starting / failed).
    if actual == "stopped":
        return Decision("set_actual", "pending")
    # Until the first reconciliation completes an instance can only stay in pending.
    if not engine_ready:
        return NONE
    reason = instance.get("actual_reason")
    if actual == "failed" and reason in EXPOSURE_CONFLICTS:
        # The position is not this instance's. Keep the failure until it is adopted or the
        # market is flat, then return to pending so the next pass can start. failed cannot
        # jump straight to starting. An owned position never takes this path.
        decision = admission(instance, exposures=exposures, instruments=instruments,
                             installed_digest=installed_digest, resume_supported=resume_supported)
        if decision.effect == "start":
            return Decision("set_actual", "pending")
        return decision
    if actual == "failed":
        if reason in NON_RETRYABLE_FAILURES or reason in NODE_STARTUP_FAILURES or not _retry_due(instance, now):
            return NONE
        return Decision("set_actual", "pending")
    if actual != "pending":
        return NONE
    return admission(instance, exposures=exposures, instruments=instruments, installed_digest=installed_digest,
                     resume_supported=resume_supported)


def decide_stop(instance: dict[str, Any], *, footprint: Footprint = EMPTY,
                operation: dict[str, Any] | None = None) -> Decision:
    """Next stop step of an instance whose desired state is ``stopped`` (04 section 3.4)."""
    policy = instance.get("stop_policy") or "keep"
    kind = stop_kind(policy)
    actual = instance["actual"]
    if operation is not None:
        # An open stop operation drives the instance; a changed policy replaces it.
        return NONE if operation["kind"] == kind else Decision("begin_operation", operation_kind=kind)
    if actual in {"starting", "running", "stopping", "flattening"}:
        return Decision("begin_operation", operation_kind=kind)
    if footprint.satisfies(policy):
        if actual == "stopped":
            # A kept position or order that is gone (closed by its stop, or by the user at the
            # venue) leaves nothing behind: the instance can be deleted.
            if instance.get("actual_reason") == "kept" and footprint.empty:
                return Decision("set_actual", "stopped", "closed")
            # The close orders the venue was holding have filled.
            if instance.get("actual_reason") == CLOSE_PENDING and footprint.empty:
                return Decision("set_actual", "stopped", "flattened")
            return NONE
        return Decision("set_actual", "stopped", "never_started" if footprint.empty else "kept")
    if policy == "flatten" and actual == "stopped" and footprint.close_pending:
        # Nothing to send: the venue holds a close order for every position. The parameters name the
        # markets still waiting, so they follow the orders as they fill one by one.
        return Decision("set_actual", "stopped", CLOSE_PENDING, close_pending_parameters(footprint))
    return Decision("begin_operation", operation_kind=kind)


def admission(instance: dict[str, Any], *, exposures: dict[str, dict[str, Any]], instruments: list[str],
              installed_digest: str | None, resume_supported: bool) -> Decision:
    """Start admission from current state only (04 section 3.3)."""
    if installed_digest != instance["package_digest"]:
        return Decision("set_actual", "failed", "strategy_package_changed",
                        {"installed": installed_digest, "deployed": instance["package_digest"]})
    owned_here = False
    for instrument in instruments:
        exposure = exposures.get(instrument)
        state = exposure["state"] if exposure else "flat"
        if state == "syncing":
            return NONE
        if state == "unattributed" and ownership_unproven(exposure):
            # The venue position may still be catching up with our own fill. Waiting is not a failure
            # and must not offer flattening it as an outside position.
            return NONE
        if state == "unattributed":
            return Decision("set_actual", "failed", "exposure_unattributed", {"instrument_id": instrument})
        if state == "owned" and exposure["instance_id"] != instance["instance_id"]:
            return Decision("set_actual", "failed", "exposure_owned_by_other",
                            {"instrument_id": instrument, "owner": exposure["instance_id"]})
        owned_here = owned_here or state == "owned"
    # 17 section 1: a strategy declaring resume "none" never continues from existing
    # exposure, whether after a crash or a user resume; it may start again once flat.
    if owned_here and not resume_supported:
        return Decision("set_actual", "failed", "resume_unsupported")
    return Decision("start")


def _retry_due(instance: dict[str, Any], now: datetime) -> bool:
    """Automatic retry after a retryable failure: backoff 5 s, 30 s, 2 min; after three
    failures inside ten minutes it stops until the user retries (the count is cleared by
    a user retry or by the instance running stably, not by time passing)."""
    count = int(instance.get("failure_count") or 0)
    last = instance.get("last_failure_at")
    if not last or count <= 0:
        return True
    if count >= RETRY_LIMIT:
        return False
    elapsed = now - datetime.fromisoformat(str(last).replace("Z", "+00:00"))
    return elapsed >= RETRY_BACKOFF[count - 1]


def retries_exhausted(instance: dict[str, Any]) -> bool:
    """A retryable failure that reached the automatic retry limit (waits for the user)."""
    return instance["actual"] == "failed" and int(instance.get("failure_count") or 0) >= RETRY_LIMIT


def failure_count_after(instance: dict[str, Any], now: datetime) -> int:
    """Failures inside the retry window; older failures no longer count."""
    last = instance.get("last_failure_at")
    if not last:
        return 1
    last_at = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
    return int(instance.get("failure_count") or 0) + 1 if now - last_at < RETRY_WINDOW else 1


# -- actions (04 section 8) ---------------------------------------------------------

def _instance_action(name: str, operation: str, instance_id: str, danger: str = "normal", *,
                     blocked: dict[str, Any] | None = None, **arguments: Any) -> dict:
    return action(name, operation, {"instance_id": instance_id, **arguments},
                  requires_confirmation=operation not in {"trading.instance.release_halt"}, danger=danger,
                  blocked=blocked)


def holds_slot(instance: dict[str, Any]) -> bool:
    """Whether the instance counts against the account's instance limit (start and resume admission)."""
    return instance.get("deleted_at") is None and not (
        instance["actual"] == "stopped" and instance["desired"] == "stopped")


def admission_block(instance_id: str | None, instances: list[dict[str, Any]], limit: int) -> dict[str, Any] | None:
    """Why a new or resumed instance cannot run now, or None (04 section 3.2)."""
    holders = [row for row in instances if holds_slot(row) and row["instance_id"] != instance_id]
    if len(holders) < limit:
        return None
    return {"code": "instance_limit_reached", "parameters": {
        "limit": limit, "instance_ids": [row["instance_id"] for row in holders],
        "holders": [{"instance_id": row["instance_id"], "strategy": row["strategy_slug"], "state": row["actual"]}
                    for row in holders]}}


def instance_actions(instance: dict[str, Any], *, halted_manually: bool,
                     resume_blocked: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    instance_id = instance["instance_id"]
    actual = instance["actual"]
    reason = instance.get("actual_reason")
    instrument = (instance.get("actual_parameters") or {}).get("instrument_id")
    stop_keep = _instance_action("stop", "trading.instance.stop", instance_id, stop_policy="keep")
    stop_flatten = _instance_action("stop_flatten", "trading.instance.stop", instance_id, "danger", stop_policy="flatten")
    actions: list[dict[str, Any]] = []
    if actual in {"running", "starting"}:
        actions += [stop_keep, stop_flatten, _instance_action("halt", "trading.instance.halt", instance_id)]
    elif actual == "pending":
        if reason == "exposure_unattributed" and instrument:
            # Adopting is offered only when the strategy declares it can take over a position it
            # did not open (17 section 1); otherwise the engine refuses it.
            if (instance.get("spec") or {}).get("adopt_external_position"):
                actions.append(_instance_action("adopt", "trading.exposure.adopt", instance_id, instrument_id=instrument))
            actions.append(action("flatten_market", "trading.exposure.flatten", {"instrument_id": instrument},
                                  requires_confirmation=True, danger="danger"))
        actions.append(stop_keep)
    elif actual == "failed":
        if reason == "exposure_unattributed" and instrument:
            if (instance.get("spec") or {}).get("adopt_external_position"):
                actions.append(_instance_action("adopt", "trading.exposure.adopt", instance_id, instrument_id=instrument))
            actions.append(action("flatten_market", "trading.exposure.flatten", {"instrument_id": instrument},
                                  requires_confirmation=True, danger="danger"))
            actions.append(stop_keep)
        elif reason == "exposure_owned_by_other":
            actions.append(stop_keep)
        elif reason == "resume_unsupported":
            actions += [stop_flatten, stop_keep]
        elif reason == "strategy_package_changed":
            actions += [_instance_action("deploy_new_version", "trading.instance.prepare", instance_id), stop_keep]
        else:
            actions += [_instance_action("retry", "trading.instance.resume", instance_id), stop_keep, stop_flatten]
            if reason in CREDENTIAL_REASONS:
                actions.append(action("test_credentials", "credentials.test"))
    elif actual == "stopping":
        if reason == "stop_retry_exhausted":
            actions += [_instance_action("retry_stop", "trading.instance.stop", instance_id, stop_policy="keep"),
                        stop_flatten]
        else:
            actions.append(_instance_action("switch_to_flatten", "trading.instance.stop", instance_id, "danger",
                                            stop_policy="flatten"))
    elif actual == "flattening":
        if reason == "flatten_retry_exhausted":
            actions += [_instance_action("retry_flatten", "trading.instance.stop", instance_id, "danger",
                                         stop_policy="flatten"), stop_keep]
        else:
            actions.append(_instance_action("switch_to_keep", "trading.instance.stop", instance_id,
                                            stop_policy="keep"))
    elif actual == "stopped" and reason == CLOSE_PENDING:
        # The venue still holds the orders that close this instance's positions: running the strategy
        # again would have them close what it trades. Cancelling them is a stop that keeps the position.
        actions.append(_instance_action("resume", "trading.instance.resume", instance_id,
                                        blocked={"code": CLOSE_PENDING, "parameters": {}}))
        actions.append(_instance_action("cancel_close", "trading.instance.stop", instance_id, stop_policy="keep"))
    elif actual == "stopped":
        actions.append(_instance_action("resume", "trading.instance.resume", instance_id, blocked=resume_blocked))
        if reason == "kept":
            # Flattening a kept position goes through the instance's own stop steps.
            actions.append(_instance_action("flatten_market", "trading.instance.stop", instance_id, "danger",
                                            stop_policy="flatten"))
        else:
            # Only an instance that left nothing at the venue can be deleted.
            actions.append(_instance_action("delete", "trading.instance.delete", instance_id, "danger"))
    if halted_manually:
        actions.append(_instance_action("release_halt", "trading.instance.release_halt", instance_id))
    return actions


def ownership_unproven(exposure: dict[str, Any] | None) -> bool:
    """True when the position is on screen but its owner is not settled (not an outside position)."""
    return bool(exposure) and (exposure.get("detail") or {}).get("ownership") == "unproven"


def instance_state(instance: dict[str, Any], *, halted_manually: bool,
                   resume_blocked: dict[str, Any] | None = None) -> dict[str, Any]:
    reason = instance.get("actual_reason")
    summary = (instance.get("spec") or {}).get("summary") or {}
    instruments = list((instance.get("spec") or {}).get("instruments") or [])
    multi_market = (instance.get("spec") or {}).get("multi_market") or {}
    actual = state_object(instance["actual"], INSTANCE_ACTUAL, reason=reason,
                          parameters=instance.get("actual_parameters") or {}, since=instance["updated_at"],
                          actions=instance_actions(instance, halted_manually=halted_manually,
                                                   resume_blocked=resume_blocked))
    if instance["actual"] == "failed" and instance["desired"] == "running":
        exhausted = retries_exhausted(instance)
        manual = exhausted or reason in NON_RETRYABLE_FAILURES or reason in NODE_STARTUP_FAILURES
        actual["recovery"] = {"mode": "manual" if manual else "automatic", "exhausted": exhausted}
    view = {
        "instance_id": instance["instance_id"],
        # What tells two instances of one strategy version apart on the page: the short code is the tag of
        # the instance's strategy id and order ids in the logs; created_at is when it was deployed.
        "short_code": instance.get("short_code"),
        "created_at": instance.get("created_at"),
        "strategy": {"slug": instance["strategy_slug"], "version": instance["strategy_version"]},
        "mode": instance["mode"],
        "desired": {"state": instance["desired"], "stop_policy": instance.get("stop_policy")},
        "actual": actual,
        "risk": risk_summary(RiskReasons(instance["risk_reasons"]), instruments=instruments,
                             all_markets=multi_market.get("opening_requires") == "all_markets"),
        # What the trading page names the instance by (D53): its markets and preset.
        "instruments": instruments,
        "preset": summary.get("preset"),
    }
    # Markets the strategy reads and never trades (17 section 6.3): present only for a package that declares them.
    signal = [value for value in multi_market.get("signal_instruments") or [] if value in instruments]
    if signal:
        view["signal_instruments"] = signal
    return view


def engine_state(state: str, *, reason: str | None = None, parameters: dict[str, Any] | None = None,
                 since: str | None = None) -> dict[str, Any]:
    actions = []
    if state == "failed":
        if reason == "venue_account_mismatch":
            actions = [action("restore_credentials", "credentials.list"),
                       action("archive_and_rebind", "trading.engine.archive_and_rebind", requires_confirmation=True,
                              danger="danger")]
        else:
            actions = [action("restart_engine", "trading.engine.restart", requires_confirmation=True),
                       action("view_diagnostics", "diagnostics.failure.list")]
    elif state in {"connecting", "syncing"} and reason:
        actions = [action("view_diagnostics", "diagnostics.failure.list")]
        if reason in CREDENTIAL_REASONS:
            actions.append(action("test_credentials", "credentials.test"))
    return state_object(state, ENGINE_STATES, reason=reason, parameters=parameters, since=since, actions=actions)


def exposure_state(exposure: dict[str, Any]) -> dict[str, Any]:
    actions = []
    if exposure["state"] == "unattributed" and not ownership_unproven(exposure):
        actions = [action("flatten_market", "trading.exposure.flatten", {"instrument_id": exposure["instrument_id"]},
                          requires_confirmation=True, danger="danger")]
    value = state_object(exposure["state"], EXPOSURE_STATES, since=exposure["updated_at"], actions=actions)
    value.update(instrument_id=exposure["instrument_id"], instance_id=exposure.get("instance_id"),
                 position_qty=exposure["position_qty"], open_orders=exposure["open_orders"],
                 detail=exposure.get("detail") or {})
    return value
