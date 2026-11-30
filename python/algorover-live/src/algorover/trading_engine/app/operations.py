"""Platform operations: durable stops, flattens and risk cancels (docs/architecture/design/04 section 3.5).

Everything the platform itself does at the venue for a user command or a risk rule is an
operation row in the journal (``operations``): which steps it has, which one is next, how
many attempts failed and what it waits for. One runner on the controller thread executes
them, so every operation gets the same rules:

* a step that needs the venue waits (``waiting``) while the node is not ready or platform
  orders are blocked; waiting does not count as an attempt. Instrument flattens expire
  after a bounded wait and retain read-only reconciliation until the account is clear;
* a failed or timed-out step counts one attempt and restarts the steps after a backoff;
  ``OPERATION_ATTEMPTS`` failures make the operation ``exhausted`` and the instance offers
  a retry (the user's same stop command resets it);
* ``confirm`` only reads: it reconciles and resolves the orders still open, and checks the
  venue again later instead of sending orders again;
* a close order the venue accepted but holds (a closed session keeps market orders until it
  opens) is neither a failure nor sent again: ``cancel_all`` leaves it and ``close`` skips its
  market. Once every position has one and no other order of the instance is open, the stop is
  complete: the instance is ``stopped`` with reason ``close_pending`` and yields its slot; the
  orders fill when the venue trades again (``state.decide_stop`` follows them from there);
* after an engine restart an operation continues from its recorded step (steps read the
  current state first, so repeating one is safe).

Stop operations drive their instance: while one is open the instance is ``stopping`` or
``flattening`` and shows the operation's progress, wait or exhaustion as its reason.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import logging
import secrets
import time
from typing import TYPE_CHECKING, Any

from algorover_core.trading.states import now_iso

from algorover.trading_engine.rules import reconcile as reconcile_rules
from algorover.trading_engine.rules import state as rules
from algorover_core.trading.footprint import EMPTY, Footprint
from algorover.trading_engine.venue_specific import engine_venue
from algorover.trading_engine.store import commands as commands_store
from algorover.trading_engine.store import exposures as exposures_store
from algorover.trading_engine.store import instances as instances_store
from algorover.trading_engine.store import intents as intents_store
from algorover.trading_engine.store import operations as operations_store

if TYPE_CHECKING:
    from algorover.trading_engine.app.engine import Engine

LOGGER = logging.getLogger("algorover.trading_engine.app.operations")

OPERATION_ATTEMPTS = 3
OPERATION_BACKOFF = (5.0, 15.0, 30.0)     # seconds before the steps start again after a failed attempt
CONFIRM_CHECKS = 4                        # venue checks of one attempt before it counts as failed
CONFIRM_INTERVAL = 5.0                    # seconds between venue checks
# A per-instrument flatten waits at most two consecutive minutes for the connection / platform protection; the
# timeout only ends the command, the account still has to be confirmed by reconciliation.
FLATTEN_WAIT_SECONDS = 120.0
FLATTEN_RECONCILE_WAIT = "flatten_reconciliation"
STEPS: dict[str, tuple[str, ...]] = {
    "stop_keep": ("stop_strategy", "cancel_opening", "confirm"),
    "stop_flatten": ("stop_strategy", "cancel_all", "close", "confirm"),
    "flatten_instrument": ("cancel_all", "close", "confirm"),
    "risk_cancel": ("cancel_opening", "confirm"),
}
STOP_KINDS = frozenset({"stop_keep", "stop_flatten"})
OPEN_STATES = ("active", "waiting", "exhausted")
RUNNABLE_STATES = ("active", "waiting")
EXHAUSTED_REASONS = {"stop_keep": "stop_retry_exhausted", "stop_flatten": "flatten_retry_exhausted"}
STOP_OUTCOMES = {"stop_keep": "kept", "stop_flatten": "flattened"}
WAITING_REASON = "waiting_for_connection"


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _operation_id() -> str:
    return f"op_{int(time.time() * 1000):012x}{secrets.token_hex(7)}"


class StepFailed(Exception):
    """A step did not complete; the attempt counts as failed."""


class OperationRunner:
    def __init__(self, engine: "Engine") -> None:
        self.engine = engine

    def open_operations(self, states: tuple[str, ...] = OPEN_STATES) -> list[dict[str, Any]]:
        return operations_store.in_states(self.engine.journal, states)

    def stop_operations(self) -> dict[str, dict[str, Any]]:
        """Open stop operation of each instance."""
        return {op["instance_id"]: op for op in self.open_operations() if op["kind"] in STOP_KINDS}

    def has_runnable(self) -> bool:
        # A timed-out operation no longer cancels or flattens, but the node must stay to read the account: an
        # unknown state cannot be taken as flat.
        return any(op["state"] in RUNNABLE_STATES or self._awaiting_reconciliation(op)
                   for op in self.open_operations())

    @staticmethod
    def _awaiting_reconciliation(op: dict[str, Any]) -> bool:
        return (op["kind"] == "flatten_instrument" and op["state"] == "exhausted"
                and op["wait_reason"] == FLATTEN_RECONCILE_WAIT)

    def confirm_expired_flattens(self, tx, snapshot: reconcile_rules.Snapshot) -> None:
        """Release timed-out operations through the normal reconciliation; a failed command stays failed, no trade is re-sent and no API polling is added."""
        if (not snapshot.healthy or snapshot.account_clear is not True or snapshot.open_orders
                or any(Decimal(qty) != 0 for qty in snapshot.positions.values())):
            return
        if not engine_venue(self.engine.config).confirms_expired_flatten(self.engine):
            return
        pending = operations_store.exhausted_flattens(tx, FLATTEN_RECONCILE_WAIT)
        if not pending:
            return
        # The whole account's positions, open orders and unresolved orders must all be settled; a single empty
        # response, or only the target instrument being flat, does not unlock.
        if exposures_store.any_unsettled(tx):
            return
        if intents_store.any_not_terminal(tx):
            return
        # flat may only be the old state kept during the REST delay after a fill; wait until the fill is really
        # accounted into the exposure.
        if any(Decimal(row["filled_quantity"]) != Decimal(row["reconciled_filled"])
               for row in intents_store.unreconciled_fills(tx)):
            return
        for op in pending:
            if op["instrument_id"] in snapshot.instruments:
                operations_store.update(tx, op["operation_id"], {"state": "done", "wait_reason": None, "updated_at": _iso(self.engine.clock())})

    def reconciliation_intents(self, snapshot: reconcile_rules.Snapshot) -> list[dict[str, Any]]:
        """Reuse the periodic reconciliation query; an accepted order that vanished from the open-order list
        must also have its terminal state settled, and is never re-sent.

        Always queried while a failed flatten awaits its check (EP-355); otherwise only on a healthy snapshot
        (EP-409: an order the venue cancelled after a stop would otherwise stay accepted forever, and neither
        the node nor the account could be released). dYdX demo is handled by its dedicated reconciliation and
        is not widened here; dYdX live has no dedicated reconciliation and queries by venue order id (EP-498:
        an order filled on chain stayed partially filled locally)."""
        widen = snapshot.healthy and engine_venue(self.engine.config).widens_reconciliation_intents
        rows = intents_store.to_reconcile(self.engine.journal, int(widen), FLATTEN_RECONCILE_WAIT)
        open_ids = {order.client_order_id for order in snapshot.open_orders}
        return [row for row in rows if row["state"] == "unresolved" or row["client_order_id"] not in open_ids]

    def confirm_exhausted_stops(self, snapshot: reconcile_rules.Snapshot) -> None:
        """Complete the old confirm step of a stopped strategy from read-only evidence; never retry a cancel or
        flatten, or restart the strategy.

        Aster completes only keep stops. On Gate an order the venue cannot find takes several reconciliation cycles
        to be closed out as cancelled (EP-601), and by then the confirm step of a flatten stop has usually run out
        of retries, so both kinds of stop can be completed."""
        engine = self.engine
        # The venue declares which exhausted stops can be completed from a flat account snapshot alone (EngineVenue.evidence_confirmed_stops).
        kinds = engine_venue(engine.config).evidence_confirmed_stops
        if not kinds or not snapshot.healthy or snapshot.account_clear is not True or snapshot.open_orders:
            return
        if intents_store.any_not_terminal(engine.journal):
            return
        for op in self.open_operations(("exhausted",)):
            # Being at confirm proves the earlier stop, cancel (and flatten) steps finished; other failed steps still need the user.
            if op["kind"] not in kinds or op["step"] != "confirm" or not op.get("instance_id"):
                continue
            row = instances_store.desired_and_actual(engine.journal, op["instance_id"])
            if row is None or row["desired"] != "stopped" or row["actual"] not in {"stopping", "flattening"}:
                continue
            instruments = self._instruments(op)
            # Aster requires an explicit zero-position report for every instrument; Gate does not report flat contracts, and account_clear already proves the whole account has no positions.
            explicit = engine_venue(engine.config).explicit_flat_positions
            try:
                flat = bool(instruments) and all(
                    value in snapshot.instruments and (value in snapshot.positions or not explicit)
                    and Decimal(snapshot.positions.get(value, "0")).is_finite()
                    and Decimal(snapshot.positions.get(value, "0")) == 0
                    for value in instruments)
            except (TypeError, ValueError, InvalidOperation):
                flat = False
            if flat and self._footprint(op["instance_id"]).empty:
                self._finish(op)

    def begin(self, tx, kind: str, *, instance_id: str | None = None, instrument_id: str | None = None,
              command_id: str | None = None) -> dict[str, Any]:
        """Open an operation; an open one it replaces (same instance stop, same instance and
        instrument risk cancel, same instrument flatten) is cancelled first."""
        if kind in STOP_KINDS:
            replaced = operations_store.open_stops(tx, instance_id)
        elif kind == "risk_cancel":
            replaced = operations_store.open_risk_cancels(tx, instance_id, instrument_id)
        else:
            replaced = operations_store.open_flattens(tx, instrument_id)
        for row in replaced:
            self.cancel(tx, row)
        now = now_iso()
        row = {"operation_id": _operation_id(), "kind": kind, "instance_id": instance_id, "instrument_id": instrument_id,
               "command_id": command_id, "state": "active", "step": STEPS[kind][0], "attempts": 0, "checks": 0,
               "next_attempt_at": None, "wait_reason": None, "last_error": None, "created_at": now, "updated_at": now}
        operations_store.insert(tx, row)
        return row

    def cancel(self, tx, op: dict[str, Any]) -> None:
        operations_store.update(tx, op["operation_id"], {"state": "cancelled", "updated_at": now_iso()})
        if op["kind"] == "flatten_instrument" and op.get("command_id"):
            self._finish_command(tx, op["command_id"], "failed", "flatten_replaced")

    def reset(self, tx, op: dict[str, Any]) -> None:
        """The user retries an exhausted operation: all attempts again, from the first step."""
        operations_store.update(tx, op["operation_id"], {"state": "active", "step": STEPS[op["kind"]][0], "attempts": 0, "checks": 0,
                   "next_attempt_at": None, "wait_reason": None, "last_error": None, "updated_at": now_iso()})
        if op.get("instance_id") and op["kind"] in STOP_KINDS:
            self._project(tx, {**op, "state": "active", "step": STEPS[op["kind"]][0], "attempts": 0})

    def run(self, *, node_ready: bool) -> set[str]:
        """Advance runnable operations; returns instances whose stop finished while their
        strategy is declared in the node (the controller rebuilds the node without them)."""
        finished: set[str] = set()
        for op in self.open_operations(RUNNABLE_STATES):
            now = self.engine.clock()
            # Check the persisted wait start first: even if the connection came back in this very tick, an old
            # command that has already timed out must not be executed.
            if (op["kind"] == "flatten_instrument" and op["state"] == "waiting"
                    and (now - _parse(op["updated_at"])).total_seconds() >= FLATTEN_WAIT_SECONDS):
                self._expire_flatten_wait(op)
                continue
            if op.get("next_attempt_at") and _parse(op["next_attempt_at"]) > now:
                continue
            blocked = None if node_ready else "connection"
            if blocked is None and self.engine.platform_blocked():
                blocked = "platform_blocked"
            if blocked is not None:
                self._wait(op, blocked)
                continue
            try:
                outcome = self._run_step(op)
            except StepFailed as error:
                self._fail(op, str(error))
                continue
            except Exception as error:  # noqa: BLE001 - NodeUnavailable (timeout) and venue errors count as an attempt
                LOGGER.warning("operation step %s of %s failed: %s", op["step"], op["kind"], type(error).__name__)
                self._fail(op, type(error).__name__)
                continue
            if outcome == "next":
                self._advance(op)
            elif outcome == "check_again":
                self._check_again(op)
            elif outcome == "venue_pending" and op["kind"] == "flatten_instrument":
                self._pending_at_venue(op)
            elif outcome in {"done", "venue_pending"} and self._finish(op, close_pending=outcome == "venue_pending"):
                node = self.engine.node
                if op.get("instance_id") and node is not None and op["instance_id"] in node.instance_ids:
                    finished.add(op["instance_id"])
        return finished

    def _run_step(self, op: dict[str, Any]) -> str:
        node = self.engine.node
        assert node is not None
        step = op["step"]
        instance_id = op.get("instance_id")
        command_id = op.get("command_id")
        if step == "stop_strategy":
            if not node.stop_strategy(instance_id):
                raise StepFailed("strategy did not stop")
            return "next"
        if step == "cancel_opening":
            orders = self._orders_to_cancel(op, self._footprint(instance_id))
            if orders and not node.cancel_orders(sorted(orders), instance_id, command_id):
                raise StepFailed("orders were not cancelled in time")
            return "next"
        if step == "cancel_all":
            # Platform close orders the venue has accepted and still queues are not cancelled: cancelling could
            # only be followed by re-sending, which never gets queued in a closed session.
            keep = frozenset(order for orders in self._resting_closes(op).values() for order in orders)
            if not node.cancel_instrument_orders(self._instruments(op), instance_id, command_id, keep=keep):
                raise StepFailed("orders were not cancelled in time")
            return "next"
        if step == "close":
            resting = self._resting_closes(op)
            todo = [instrument for instrument in self._instruments(op) if instrument not in resting]
            if todo and not node.close_positions(todo, instance_id, command_id):
                raise StepFailed("positions were not closed in time")
            return "next"
        if step == "confirm":
            return self._confirmed(op)
        raise StepFailed(f"unknown step {step}")

    def _resting_closes(self, op: dict[str, Any]) -> dict[str, list[str]]:
        """Platform close orders the venue accepted and still holds, by instrument (client order ids)."""
        instruments = self._instruments(op)
        if not instruments:
            return {}
        rows = intents_store.resting_platform_closes(self.engine.journal, list(instruments))
        resting: dict[str, list[str]] = {}
        for row in rows:
            resting.setdefault(row["instrument_id"], []).append(row["client_order_id"])
        return resting

    def _close_orders_resting(self, op: dict[str, Any], snapshot: reconcile_rules.Snapshot,
                              open_at_venue: set[str | None]) -> bool:
        """Every market still holding a position has a close order the venue is holding for it."""
        held = {instrument for instrument in self._instruments(op)
                if Decimal(snapshot.positions.get(instrument, "0")) != 0}
        resting = {instrument for instrument, orders in self._resting_closes(op).items()
                   if open_at_venue.intersection(orders)}
        return bool(held) and held <= resting

    def _confirmed(self, op: dict[str, Any]) -> str:
        """Reconcile, resolve the operation's orders that are still open, then check what is left.

        ``done``; ``venue_pending`` when a close order rests at the venue for every market that
        still has a position and nothing else of the instance is open (a closed session holds
        market orders until it opens: nothing is wrong and nothing is to be sent again);
        otherwise ``check_again``."""
        engine = self.engine
        node = engine.node
        assert node is not None
        snapshot = node.reconcile_snapshot()
        engine.reconciler.apply_snapshot(snapshot)
        if not snapshot.healthy:
            return "check_again"
        open_at_venue = {order.client_order_id for order in snapshot.open_orders}
        footprint = self._footprint(op.get("instance_id"))
        pending = set(self._orders_to_cancel(op, footprint)) if op["kind"] in {"stop_keep", "risk_cancel"} \
            else set(footprint.opening_orders) | set(footprint.protective_orders)
        for client_order_id in sorted(pending - open_at_venue):
            intent = intents_store.by_client_order_id(engine.journal, client_order_id)
            if intent is None:
                continue
            report = node.query_order(client_order_id, intent["instrument_id"])
            if report is not None:
                engine.ledger.resolve_intent(client_order_id, report)
        footprint = self._footprint(op.get("instance_id"))
        if op["kind"] in {"stop_keep", "risk_cancel"}:
            if self._orders_to_cancel(op, footprint):
                return "check_again"
            if op["kind"] == "stop_keep":
                from algorover.trading_engine.app.netting_resume import enabled
                instance = instances_store.spec_of(engine.journal, op["instance_id"])
                if instance is not None and enabled(instance["spec"]):
                    # The final state is confirmed only for the two new stateful strategies; other strategies'
                    # paths stay as they were.
                    return "done" if node.finalize_keep(op["instance_id"]) else "check_again"
            return "done"
        instruments = set(self._instruments(op))
        venue_flat = all(Decimal(snapshot.positions.get(instrument, "0")) == 0 for instrument in instruments) and not any(
            order.instrument_id in instruments for order in snapshot.open_orders)
        # A view the journal did not expect is only accepted after it repeats (07 section 6):
        # the exposure is confirmed, not just this one empty answer.
        exposures = {row["instrument_id"]: row for row in exposures_store.confirmation_states(engine.journal)}
        confirmed = venue_flat and not any(
            int((exposures.get(instrument) or {}).get("unconfirmed_cycles") or 0) for instrument in instruments)
        if op["kind"] == "stop_flatten" and engine_venue(engine.config).confirms_flatten_on_settled_exposure:
            # When the parent order's child fills only show up after the position has gone to zero, keep taking
            # independent snapshots until the journal's exposure settles.
            confirmed = confirmed and all(
                (exposures.get(instrument) or {}).get("state", "flat") == "flat"
                for instrument in instruments
            )
        if op["kind"] == "flatten_instrument":
            exposure = exposures.get(op["instrument_id"])
            done = confirmed and (exposure is None or exposure["state"] == "flat")
        else:
            done = confirmed and footprint.empty
        if done:
            return "done"
        if not self._close_orders_resting(op, snapshot, open_at_venue):
            return "check_again"
        # A stop is complete only when the journal agrees: no order of the strategy is left and every
        # position it owns has its close order (an exposure still catching up is checked again).
        return "venue_pending" if op["kind"] == "flatten_instrument" or footprint.close_pending else "check_again"

    def _footprint(self, instance_id: str | None) -> Footprint:
        return self.engine.footprints().get(instance_id, EMPTY)

    @staticmethod
    def _orders_to_cancel(op: dict[str, Any], footprint: Footprint) -> frozenset[str]:
        """Orders a cancel-only operation removes: a risk cancel the opening orders of its market; a stop
        that keeps positions every opening order and the platform close orders the venue still holds
        (left by a stop that flattens: they would close the position the user now keeps)."""
        if op["kind"] == "risk_cancel":
            return footprint.opening.get(op["instrument_id"], frozenset())
        return footprint.opening_orders | footprint.closing_orders

    def _instruments(self, op: dict[str, Any]) -> list[str]:
        if op["kind"] == "flatten_instrument":
            return [op["instrument_id"]]
        instruments = set(self.engine.instances.instance_traded_instruments(op["instance_id"]))
        return sorted(instruments | set(self._footprint(op["instance_id"]).instruments))

    def _update(self, op: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any] | None:
        """Apply ``changes`` unless the row changed since it was read (a user command won)."""
        with self.engine.journal.transaction() as tx:
            current = operations_store.current(tx, op)
            if current is None:
                return None
            changes = {**changes, "updated_at": _iso(self.engine.clock())}
            operations_store.update(tx, op["operation_id"], changes)
            updated = {**current, **changes}
            if updated.get("instance_id") and updated["kind"] in STOP_KINDS:
                self._project(tx, updated)
            return updated

    def _wait(self, op: dict[str, Any], reason: str) -> None:
        # A reason change within the same wait does not refresh its start, so alternating
        # connection/platform_blocked cannot stretch the time limit.
        if op["state"] != "waiting" or (op["kind"] != "flatten_instrument" and op.get("wait_reason") != reason):
            self._update(op, {"state": "waiting", "wait_reason": reason})

    def _expire_flatten_wait(self, op: dict[str, Any]) -> None:
        """The operation and the command are closed in one transaction, so crash recovery leaves no executing command and never replays the flatten."""
        self._exhaust_flatten(op, "flatten_wait_timeout", "flatten_wait_timeout", int(op["attempts"]))

    def _exhaust_flatten(self, op: dict[str, Any], reason: str, error: str, attempts: int) -> None:
        """Wait timeout and retry exhaustion share one terminal transaction; the failure must not drop the account hold that still awaits its check."""
        with self.engine.journal.transaction() as tx:
            if operations_store.current(tx, op) is None:
                return
            operations_store.update(tx, op["operation_id"], {"state": "exhausted", "wait_reason": FLATTEN_RECONCILE_WAIT,
                       "last_error": error[:300], "attempts": attempts, "next_attempt_at": None,
                       "updated_at": _iso(self.engine.clock())})
            if op.get("command_id"):
                self._finish_command(tx, op["command_id"], "failed", reason)

    def _advance(self, op: dict[str, Any]) -> None:
        steps = STEPS[op["kind"]]
        self._update(op, {"state": "active", "wait_reason": None, "checks": 0,
                          "step": steps[steps.index(op["step"]) + 1], "next_attempt_at": None})

    def _pending_at_venue(self, op: dict[str, Any]) -> None:
        """The venue holds the close order of a per-instrument flatten (EP-410): nothing is sent again.

        The command must end, so it ends the way an expired wait does: the order stays at the venue and
        the account is released once it is flat. (A stop ends as ``stopped(close_pending)``, see ``_finish``.)"""
        self._exhaust_flatten(op, "flatten_pending_at_venue", "close order resting at the venue",
                              int(op.get("attempts") or 0))

    def _check_again(self, op: dict[str, Any]) -> None:
        checks = int(op.get("checks") or 0) + 1
        if checks >= CONFIRM_CHECKS:
            self._fail(op, "the venue did not confirm the result")
            return
        self._update(op, {"state": "active", "wait_reason": None, "checks": checks,
                          "next_attempt_at": _iso(self.engine.clock() + timedelta(seconds=CONFIRM_INTERVAL))})

    def _fail(self, op: dict[str, Any], error: str) -> None:
        attempts = int(op.get("attempts") or 0) + 1
        if attempts >= OPERATION_ATTEMPTS:
            if op["kind"] == "flatten_instrument":
                self._exhaust_flatten(op, "flatten_retry_exhausted", error, attempts)
            else:
                self._update(op, {"state": "exhausted", "attempts": attempts, "wait_reason": None,
                                  "last_error": error[:300], "next_attempt_at": None})
            return
        delay = OPERATION_BACKOFF[min(attempts - 1, len(OPERATION_BACKOFF) - 1)]
        self._update(op, {"state": "active", "attempts": attempts, "checks": 0, "step": STEPS[op["kind"]][0],
                          "wait_reason": None, "last_error": error[:300],
                          "next_attempt_at": _iso(self.engine.clock() + timedelta(seconds=delay))})

    def _finish(self, op: dict[str, Any], *, close_pending: bool = False) -> bool:
        """Close the operation; a stop moves its instance to ``stopped``. ``close_pending``: the stop
        flattens and the venue holds its close orders, so the instance stops with that reason."""
        engine = self.engine
        with engine.journal.transaction() as tx:
            if operations_store.current(tx, op) is None:
                return False
            operations_store.update(tx, op["operation_id"], {"state": "done", "updated_at": now_iso()})
            if op["kind"] in STOP_KINDS and op.get("instance_id"):
                row = instances_store.by_id(tx, op["instance_id"])
                if row is not None and row["actual"] in {"stopping", "flattening"}:
                    outcome, parameters = STOP_OUTCOMES[op["kind"]], None
                    footprint = self._footprint(op["instance_id"])
                    if close_pending:
                        outcome, parameters = rules.CLOSE_PENDING, rules.close_pending_parameters(footprint)
                    elif outcome == "kept" and footprint.empty:
                        outcome = "closed"  # nothing was left to keep: deletable at once
                    engine.instances._set_actual(tx, row, "stopped", outcome, parameters)
            if op["kind"] == "flatten_instrument" and op.get("command_id"):
                self._finish_command(tx, op["command_id"], "applied", None)
        return True

    def _finish_command(self, tx, command_id: str, state_name: str, reason: str | None) -> None:
        from algorover.trading_engine.app.commands import command_view

        command = commands_store.by_id(tx, command_id)
        if command is None or command["state"] == state_name or command["state"] not in {"accepted", "executing"}:
            return
        rules.check_transition(rules.COMMAND_TRANSITIONS, command["state"], state_name)
        commands_store.update(tx, command_id, {"state": state_name, "reason": reason, "updated_at": now_iso()})
        tx.emit("command.state_changed", command_id,
                command_view(commands_store.by_id(tx, command_id)))

    def _project(self, tx, op: dict[str, Any]) -> None:
        """Show a stop operation's progress on its instance (reason and parameters)."""
        row = instances_store.by_id(tx, op["instance_id"])
        if row is None:
            return
        target = rules.STOPPING_STATES[op["kind"]]
        if op["state"] == "waiting":
            reason = WAITING_REASON
        elif op["state"] == "exhausted":
            reason = EXHAUSTED_REASONS[op["kind"]]
        else:
            reason = None
        parameters = {"step": op["step"], "attempts": int(op.get("attempts") or 0)}
        if op["state"] == "exhausted" and op.get("last_error"):
            parameters["detail"] = op["last_error"]
        if (row["actual"], row.get("actual_reason"), row.get("actual_parameters") or {}) != (target, reason, parameters):
            self.engine.instances._set_actual(tx, row, target, reason, parameters)
