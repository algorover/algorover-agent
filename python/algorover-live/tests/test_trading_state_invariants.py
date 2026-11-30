"""Exhaustive invariants of the instance decision table (04 section 3.4).

I1 no dead end: every reachable combination either settles, makes progress by itself (a
decision, or an open stop operation that is active or waiting), or offers the user an action.
I2 a stop is finished only when the footprint satisfies the stop policy, or (flatten) the venue
holds a close order for every position and nothing else of the instance is open.

A new state, reason or footprint shape that the decision table does not handle fails here.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import itertools
import unittest

from algorover.trading_engine.rules import state
from algorover_core.trading.footprint import EMPTY, Footprint

NOW = datetime(2026, 10, 7, tzinfo=timezone.utc)
ME, OTHER, INSTRUMENT = "si_me", "si_other", "BTCUSDT-PERP.BINANCE"
FOOTPRINTS = {
    "empty": EMPTY,
    "opening": Footprint(opening={INSTRUMENT: frozenset({"O-1"})}),
    "protective": Footprint(protective={INSTRUMENT: frozenset({"O-2"})}),
    "position": Footprint(positions={INSTRUMENT: "0.1"}),
    "everything": Footprint({INSTRUMENT: frozenset({"O-1"})}, {INSTRUMENT: frozenset({"O-2"})}, {INSTRUMENT: "0.1"}),
    # A stop that flattens while the session is closed: the venue holds the platform's close order.
    "closing": Footprint(protective={INSTRUMENT: frozenset({"P-1"})}, positions={INSTRUMENT: "0.1"},
                         closing={INSTRUMENT: frozenset({"P-1"})}),
}
EXPOSURES = {
    "flat": {},
    "owned_self": {INSTRUMENT: {"state": "owned", "instance_id": ME}},
    "syncing_self": {INSTRUMENT: {"state": "syncing", "instance_id": ME}},
    "owned_other": {INSTRUMENT: {"state": "owned", "instance_id": OTHER}},
    "unattributed": {INSTRUMENT: {"state": "unattributed", "instance_id": None}},
}
REASONS = {
    "pending": [None, "exposure_unattributed", "exposure_owned_by_other"],
    "starting": [None],
    "running": [None],
    "stopping": [None, "waiting_for_connection", "stop_retry_exhausted"],
    "flattening": [None, "waiting_for_connection", "flatten_retry_exhausted"],
    "stopped": ["kept", "flattened", "never_started", "closed", "close_pending"],
    "failed": sorted(state.NON_RETRYABLE_FAILURES | state.NODE_STARTUP_FAILURES | {"strategy_error"}),
}
# An open stop operation exists only while the instance shows stopping or flattening.
OPERATION_STATES = [None, "active", "waiting", "exhausted"]
FAILURE_HISTORY = {"fresh": (0, None), "exhausted": (state.RETRY_LIMIT, NOW - timedelta(minutes=1))}
DESIRED = [("running", None), ("stopped", "keep"), ("stopped", "flatten")]


def combinations():
    for (desired, policy), (actual, reasons), history in itertools.product(DESIRED, REASONS.items(), FAILURE_HISTORY):
        for reason, footprint, exposure, operation in itertools.product(reasons, FOOTPRINTS, EXPOSURES, OPERATION_STATES):
            if operation and (desired != "stopped" or actual not in state.STOPPING_STATES.values()):
                continue
            yield desired, policy, actual, reason, history, footprint, exposure, operation


class DecisionTableInvariants(unittest.TestCase):
    def test_no_dead_end_and_no_unfinished_stop(self) -> None:
        dead_ends, unfinished, total = [], [], 0
        for combination in combinations():
            desired, policy, actual, reason, history, footprint_name, exposure_name, operation_state = combination
            total += 1
            count, last_failure = FAILURE_HISTORY[history]
            row = {"instance_id": ME, "desired": desired, "stop_policy": policy, "actual": actual,
                   "actual_reason": reason, "actual_parameters": {"instrument_id": INSTRUMENT},
                   "package_digest": "d", "failure_count": count,
                   "last_failure_at": last_failure.isoformat() if last_failure else None,
                   "spec": {"instruments": [INSTRUMENT]}}
            footprint = FOOTPRINTS[footprint_name]
            operation = {"kind": state.stop_kind(policy), "state": operation_state} if operation_state else None
            decision = state.decide(row, engine_ready=True, exposures=EXPOSURES[exposure_name],
                                    instruments=[INSTRUMENT], installed_digest="d", now=NOW, resume_supported=True,
                                    footprint=footprint, operation=operation)
            actions = state.instance_actions(row, halted_manually=False)
            settled = actual == ("running" if desired == "running" else "stopped")
            progressing = operation_state in {"active", "waiting"}
            if decision.effect == "none" and not actions and not settled and not progressing:
                dead_ends.append(combination)
            finished = decision.effect == "none" or (decision.effect == "set_actual" and decision.actual == "stopped")
            if desired == "stopped" and actual == "stopped" and finished and not footprint.satisfies(policy) \
                    and not (policy == "flatten" and footprint.close_pending):
                unfinished.append(combination)
        self.assertGreater(total, 1500)
        self.assertEqual(dead_ends, [], "I1: no automatic next step and no user action")
        self.assertEqual(unfinished, [], "I2: stopped while the footprint does not satisfy the policy")

    def test_stopped_close_pending_is_shown_only_while_the_venue_holds_the_close_orders(self) -> None:
        for name, footprint in FOOTPRINTS.items():
            row = {"instance_id": ME, "desired": "stopped", "stop_policy": "flatten", "actual": "stopped",
                   "actual_reason": "close_pending", "actual_parameters": {}, "package_digest": "d",
                   "spec": {"instruments": [INSTRUMENT]}}
            decision = state.decide(row, engine_ready=True, exposures={}, instruments=[INSTRUMENT], installed_digest="d",
                                    now=NOW, resume_supported=True, footprint=footprint)
            stays = decision.effect == "set_actual" and decision.reason == "close_pending"
            self.assertEqual(stays, name == "closing", name)

    def test_every_stopped_or_failed_instance_can_be_resumed_stopped_or_deleted(self) -> None:
        for actual, reasons in REASONS.items():
            if actual not in {"stopped", "failed"}:
                continue
            for reason in reasons:
                row = {"instance_id": ME, "actual": actual, "actual_reason": reason, "actual_parameters": {}}
                names = {item["action"] for item in state.instance_actions(row, halted_manually=False)}
                self.assertTrue(names & {"resume", "retry", "stop", "stop_flatten", "deploy_new_version", "delete"},
                                (actual, reason, names))


if __name__ == "__main__":
    unittest.main()
