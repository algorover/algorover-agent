from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unittest

from algorover.trading_engine.rules import state
from algorover_core.trading.footprint import EMPTY, Footprint
from algorover.trading_engine.rules.state import (
    ACTUAL_TRANSITIONS,
    INTENT_TRANSITIONS,
    TransitionError,
    check_transition,
    decide,
    failure_count_after,
)

NOW = datetime(2026, 9, 28, 12, 0, tzinfo=timezone.utc)
INSTRUMENT = "BTCUSDT-PERP.BINANCE"


def instance(**changes):
    value = {"instance_id": "si_1", "desired": "running", "stop_policy": None, "actual": "pending",
             "actual_reason": None, "package_digest": "sha256:a", "failure_count": 0, "last_failure_at": None,
             "strategy_slug": "s", "strategy_version": "1", "mode": "demo", "risk_mode": "normal",
             "risk_reasons": [], "updated_at": "2026-09-28T12:00:00Z"}
    value.update(changes)
    return value


def exposure(state_name: str, owner: str | None = None, detail: dict | None = None):
    return {INSTRUMENT: {"instrument_id": INSTRUMENT, "state": state_name, "instance_id": owner,
                         "position_qty": "0", "open_orders": 0, "detail": detail or {}, "updated_at": "t"}}


POSITION = Footprint(positions={INSTRUMENT: "0.5"})
ENTRY_ORDER = Footprint(opening={INSTRUMENT: frozenset({"O-1"})})
STOP_ORDER = Footprint(protective={INSTRUMENT: frozenset({"O-2"})})
# The platform's close order, accepted and held by the venue (a closed session).
CLOSING = Footprint(protective={INSTRUMENT: frozenset({"P-1"})}, positions={INSTRUMENT: "0.5"},
                    closing={INSTRUMENT: frozenset({"P-1"})})


def run(value, *, ready=True, exposures=None, digest="sha256:a", resume_supported=True, now=NOW, footprint=EMPTY,
        operation=None):
    return decide(value, engine_ready=ready, exposures=exposures or {}, instruments=[INSTRUMENT],
                  installed_digest=digest, now=now, resume_supported=resume_supported, footprint=footprint,
                  operation=operation)


def stop_operation(kind, state_name="active"):
    return {"operation_id": "op_1", "kind": kind, "state": state_name}


class DecideTests(unittest.TestCase):
    def test_nothing_happens_before_the_engine_is_ready(self) -> None:
        self.assertEqual(run(instance(), ready=False).effect, "none")

    def test_pending_instance_starts_when_admission_passes(self) -> None:
        self.assertEqual(run(instance()).effect, "start")
        self.assertEqual(run(instance(), exposures=exposure("owned", "si_1")).effect, "start")

    def test_admission_waits_or_explains_conflicts(self) -> None:
        self.assertEqual(run(instance(), exposures=exposure("syncing")).effect, "none")
        waiting = run(instance(), exposures=exposure("unattributed", detail={"ownership": "unproven"}))
        self.assertEqual(waiting.effect, "none")
        unattributed = run(instance(), exposures=exposure("unattributed"))
        self.assertEqual((unattributed.actual, unattributed.reason), ("failed", "exposure_unattributed"))
        other = run(instance(), exposures=exposure("owned", "si_2"))
        self.assertEqual((other.actual, other.reason, other.parameters["owner"]),
                         ("failed", "exposure_owned_by_other", "si_2"))

    def test_package_change_is_not_retried(self) -> None:
        changed = run(instance(), digest="sha256:b")
        self.assertEqual((changed.actual, changed.reason), ("failed", "strategy_package_changed"))
        self.assertEqual(run(instance(actual="failed", actual_reason="strategy_package_changed",
                                      failure_count=1, last_failure_at="2026-09-28T11:00:00Z")).effect, "none")

    def test_resume_unsupported_only_with_owned_exposure(self) -> None:
        refused = run(instance(), exposures=exposure("owned", "si_1"), resume_supported=False)
        self.assertEqual((refused.actual, refused.reason), ("failed", "resume_unsupported"))
        self.assertEqual(run(instance(), resume_supported=False).effect, "start")

    def test_failed_instance_retries_with_backoff_then_stops(self) -> None:
        def failed(count, seconds_ago):
            return instance(actual="failed", actual_reason="strategy_error", failure_count=count,
                            last_failure_at=(NOW - timedelta(seconds=seconds_ago)).isoformat())
        self.assertEqual(run(failed(1, 1)).effect, "none")
        self.assertEqual(run(failed(1, 6)).actual, "pending")
        self.assertEqual(run(failed(2, 20)).effect, "none")
        self.assertEqual(run(failed(2, 31)).actual, "pending")
        self.assertEqual(run(failed(3, 300)).effect, "none")      # limit reached inside the window
        # The limit holds after the window too: only a user retry or a stable run clears it.
        self.assertEqual(run(failed(3, 601)).effect, "none")
        self.assertTrue(state.retries_exhausted(failed(3, 601)))

    def test_failure_counter_resets_outside_the_window(self) -> None:
        recent = instance(failure_count=2, last_failure_at=(NOW - timedelta(minutes=1)).isoformat())
        old = instance(failure_count=2, last_failure_at=(NOW - timedelta(minutes=11)).isoformat())
        self.assertEqual(failure_count_after(recent, NOW), 3)
        self.assertEqual(failure_count_after(old, NOW), 1)

    def test_stop_follows_policy_and_is_resumed_after_restart(self) -> None:
        keep = run(instance(desired="stopped", stop_policy="keep", actual="running"))
        self.assertEqual((keep.effect, keep.operation_kind), ("begin_operation", "stop_keep"))
        flatten = run(instance(desired="stopped", stop_policy="flatten", actual="running"))
        self.assertEqual((flatten.effect, flatten.operation_kind), ("begin_operation", "stop_flatten"))
        # An open operation drives the stop; a changed policy replaces it.
        self.assertEqual(run(instance(desired="stopped", stop_policy="flatten", actual="flattening"),
                             operation=stop_operation("stop_flatten")).effect, "none")
        switched = run(instance(desired="stopped", stop_policy="keep", actual="flattening"),
                       operation=stop_operation("stop_flatten", "exhausted"))
        self.assertEqual((switched.effect, switched.operation_kind), ("begin_operation", "stop_keep"))
        self.assertEqual(run(instance(desired="stopped", actual="pending")).reason, "never_started")

    def test_failed_instance_stopped_with_exposure(self) -> None:
        kept = run(instance(desired="stopped", stop_policy="keep", actual="failed"), footprint=POSITION)
        self.assertEqual((kept.actual, kept.reason), ("stopped", "kept"))
        flatten = run(instance(desired="stopped", stop_policy="flatten", actual="failed"), footprint=POSITION)
        self.assertEqual((flatten.effect, flatten.operation_kind), ("begin_operation", "stop_flatten"))

    def test_user_resume_moves_stopped_to_pending(self) -> None:
        self.assertEqual(run(instance(actual="stopped")).actual, "pending")

    def test_resume_of_an_owned_position_starts_and_a_foreign_position_stays_failed(self) -> None:
        owned = run(instance(actual="stopped"))
        self.assertEqual(owned.actual, "pending")
        self.assertEqual(run(instance(), exposures=exposure("owned", "si_1")).effect, "start")
        blocked = run(instance(actual="failed", actual_reason="exposure_unattributed"),
                      exposures=exposure("unattributed"))
        self.assertEqual((blocked.actual, blocked.reason), ("failed", "exposure_unattributed"))
        self.assertEqual(run(instance(actual="failed", actual_reason="exposure_unattributed")).actual, "pending")

    def test_stop_without_a_strategy_in_the_node_needs_no_ready_engine(self) -> None:
        never = run(instance(desired="stopped", stop_policy="keep", actual="pending"), ready=False)
        self.assertEqual((never.actual, never.reason), ("stopped", "never_started"))
        failed = run(instance(desired="stopped", stop_policy="flatten", actual="failed"), ready=False)
        self.assertEqual((failed.actual, failed.reason), ("stopped", "never_started"))   # nothing to flatten
        kept = run(instance(desired="stopped", stop_policy="keep", actual="pending"), ready=False, footprint=POSITION)
        self.assertEqual((kept.actual, kept.reason), ("stopped", "kept"))
        kept = run(instance(desired="stopped", stop_policy="keep", actual="pending"), ready=False, footprint=STOP_ORDER)
        self.assertEqual((kept.actual, kept.reason), ("stopped", "kept"))

    def test_a_stop_that_must_act_at_the_venue_opens_an_operation_even_without_a_node(self) -> None:
        # The operation waits for the connection (decision 2): the instance shows it is stopping.
        for policy, footprint, kind in (("keep", ENTRY_ORDER, "stop_keep"), ("flatten", POSITION, "stop_flatten"),
                                        ("flatten", STOP_ORDER, "stop_flatten")):
            with self.subTest(policy=policy):
                decision = run(instance(desired="stopped", stop_policy=policy, actual="pending"), ready=False,
                               footprint=footprint)
                self.assertEqual((decision.effect, decision.operation_kind), ("begin_operation", kind))
        running = run(instance(desired="stopped", stop_policy="keep", actual="running"), ready=False)
        self.assertEqual(running.effect, "begin_operation")

    def test_a_stopped_instance_still_follows_its_stop_policy(self) -> None:
        # P3: flattening a kept position is a stop with the flatten policy.
        flatten = run(instance(desired="stopped", stop_policy="flatten", actual="stopped", actual_reason="kept"),
                      footprint=POSITION)
        self.assertEqual((flatten.effect, flatten.operation_kind), ("begin_operation", "stop_flatten"))
        self.assertEqual(run(instance(desired="stopped", stop_policy="keep", actual="stopped", actual_reason="kept"),
                             footprint=POSITION).effect, "none")
        closed = run(instance(desired="stopped", stop_policy="keep", actual="stopped", actual_reason="kept"))
        self.assertEqual((closed.actual, closed.reason), ("stopped", "closed"))

    def test_a_flatten_whose_close_orders_the_venue_holds_stays_stopped(self) -> None:
        flatten = instance(desired="stopped", stop_policy="flatten", actual="stopped", actual_reason="close_pending",
                           actual_parameters={"detail": INSTRUMENT})
        waiting = run(flatten, footprint=CLOSING)
        self.assertEqual((waiting.effect, waiting.actual, waiting.reason, waiting.parameters),
                         ("set_actual", "stopped", "close_pending", {"detail": INSTRUMENT}))  # unchanged: nothing is written
        filled = run(flatten)
        self.assertEqual((filled.actual, filled.reason), ("stopped", "flattened"))
        # The venue dropped the close order and the position is still there: flatten again.
        dropped = run(flatten, footprint=POSITION)
        self.assertEqual((dropped.effect, dropped.operation_kind), ("begin_operation", "stop_flatten"))
        # Keeping the position instead needs the close orders cancelled: a stop operation.
        keep = run({**flatten, "stop_policy": "keep"}, footprint=CLOSING)
        self.assertEqual((keep.effect, keep.operation_kind), ("begin_operation", "stop_keep"))
        # Not yet stopped: the operation decides when the stop is complete.
        pending = run(instance(desired="stopped", stop_policy="flatten", actual="failed"), footprint=CLOSING)
        self.assertEqual((pending.effect, pending.operation_kind), ("begin_operation", "stop_flatten"))

    def test_resume_while_stopping_left_from_before_finishes_the_stop_first(self) -> None:
        legacy = run(instance(desired="running", actual="stopping"))
        self.assertEqual((legacy.effect, legacy.operation_kind), ("begin_operation", "stop_keep"))
        self.assertEqual(run(instance(desired="running", actual="flattening"),
                             operation=stop_operation("stop_flatten")).effect, "none")

    def test_a_resumed_stopped_instance_returns_to_pending_before_the_first_ready(self) -> None:
        # Resuming is not a start: it must not wait for the first reconciliation, or an engine that never
        # becomes ready leaves the instance stopped forever and the startup failure limit never sees it.
        for reason in ("never_started", "kept", "flattened", "closed"):
            decision = run(instance(actual="stopped", actual_reason=reason), ready=False)
            self.assertEqual((decision.effect, decision.actual), ("set_actual", "pending"), reason)
        self.assertEqual(run(instance(actual="pending"), ready=False).effect, "none")

    def test_startup_failures_wait_for_the_user(self) -> None:
        failed = instance(actual="failed", actual_reason="connection_failed", failure_count=1,
                          last_failure_at=(NOW - timedelta(hours=1)).isoformat())
        self.assertEqual(run(failed).effect, "none")


class TransitionTableTests(unittest.TestCase):
    def test_every_actual_state_has_a_row_and_tables_reject_unknown_moves(self) -> None:
        self.assertEqual(set(ACTUAL_TRANSITIONS), {"pending", "starting", "running", "stopping", "flattening",
                                                   "stopped", "failed"})
        check_transition(ACTUAL_TRANSITIONS, "running", "stopping")
        with self.assertRaises(TransitionError):
            check_transition(ACTUAL_TRANSITIONS, "stopped", "running")
        with self.assertRaises(TransitionError):
            check_transition(INTENT_TRANSITIONS, "filled", "cancelled")

    def test_rejected_intent_can_be_corrected_by_venue_evidence(self) -> None:
        check_transition(INTENT_TRANSITIONS, "rejected", "filled")


class ActionTests(unittest.TestCase):
    def names(self, value, halted=False):
        return [item["action"] for item in state.instance_actions(value, halted_manually=halted)]

    def test_buttons_come_from_state(self) -> None:
        self.assertEqual(self.names(instance(actual="running")), ["stop", "stop_flatten", "halt"])
        unattributed = {"actual": "pending", "actual_reason": "exposure_unattributed",
                        "actual_parameters": {"instrument_id": "BTCUSDT-PERP.BINANCE"}}
        # Adopt only for a strategy that declares it can take over a position it did not open.
        self.assertEqual(self.names(instance(**unattributed, spec={"adopt_external_position": True})),
                         ["adopt", "flatten_market", "stop"])
        self.assertEqual(self.names(instance(**unattributed, spec={"adopt_external_position": False})),
                         ["flatten_market", "stop"])
        failed_exposure = {"actual": "failed", "actual_reason": "exposure_unattributed",
                           "actual_parameters": {"instrument_id": "BTCUSDT-PERP.BINANCE"}}
        self.assertEqual(self.names(instance(**failed_exposure, spec={"adopt_external_position": True})),
                         ["adopt", "flatten_market", "stop"])
        self.assertEqual(self.names(instance(**failed_exposure, spec={"adopt_external_position": False})),
                         ["flatten_market", "stop"])
        self.assertEqual(self.names(instance(actual="failed", actual_reason="exposure_owned_by_other")), ["stop"])
        self.assertEqual(self.names(instance(actual="failed", actual_reason="resume_unsupported")),
                         ["stop_flatten", "stop"])
        self.assertEqual(self.names(instance(actual="stopped", actual_reason="kept")), ["resume", "flatten_market"])
        self.assertEqual(self.names(instance(actual="stopped", actual_reason="never_started")), ["resume", "delete"])
        self.assertEqual(self.names(instance(actual="stopped", actual_reason="close_pending")), ["resume", "cancel_close"])
        self.assertEqual(self.names(instance(actual="stopping")), ["switch_to_flatten"])
        self.assertEqual(self.names(instance(actual="stopping", actual_reason="stop_retry_exhausted")),
                         ["retry_stop", "stop_flatten"])
        self.assertEqual(self.names(instance(actual="flattening")), ["switch_to_keep"])
        self.assertIn("release_halt", self.names(instance(actual="running"), halted=True))

    def test_resume_is_blocked_while_the_venue_holds_the_close_orders(self) -> None:
        waiting = instance(actual="stopped", actual_reason="close_pending")
        resume, cancel = state.instance_actions(waiting, halted_manually=False)
        self.assertEqual(resume["blocked"], {"code": "close_pending", "parameters": {}})
        self.assertEqual((cancel["operation"], cancel["arguments"], cancel["blocked"]),
                         ("trading.instance.stop", {"instance_id": "si_1", "stop_policy": "keep"}, None))

    def test_unproven_exposure_has_no_flatten_action(self) -> None:
        row = {"instrument_id": INSTRUMENT, "state": "unattributed", "instance_id": None, "position_qty": "0.13",
               "open_orders": 0, "updated_at": "t", "detail": {"ownership": "unproven", "reason": "rest_position_pending"}}
        self.assertEqual(state.exposure_state(row)["actions"], [])
        outside = {**row, "detail": {"position": "0.13"}}
        self.assertEqual([item["action"] for item in state.exposure_state(outside)["actions"]], ["flatten_market"])

    def test_dangerous_actions_are_marked_and_need_confirmation(self) -> None:
        actions = state.instance_actions(instance(actual="running"), halted_manually=False)
        flatten = next(item for item in actions if item["action"] == "stop_flatten")
        self.assertEqual((flatten["danger"], flatten["requires_confirmation"]), ("danger", True))
        self.assertEqual(flatten["arguments"], {"instance_id": "si_1", "stop_policy": "flatten"})

    def test_engine_actions(self) -> None:
        mismatch = state.engine_state("failed", reason="venue_account_mismatch")
        self.assertEqual([item["action"] for item in mismatch["actions"]], ["restore_credentials", "archive_and_rebind"])
        self.assertEqual(state.engine_state("ready")["actions"], [])


    def test_view_carries_what_tells_two_instances_of_one_strategy_apart(self) -> None:
        view = state.instance_state(instance(short_code="dyftga", created_at="2026-09-27T10:00:00Z"),
                                    halted_manually=False)
        self.assertEqual((view["short_code"], view["created_at"]), ("dyftga", "2026-09-27T10:00:00Z"))


if __name__ == "__main__":
    unittest.main()
