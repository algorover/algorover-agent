"""Account trading engine core (docs/architecture/design/04, 07).

The engine is the only writer of its trading account's journal. Requests arrive from
protocol threads, the Nautilus node reports through ``NodeBridge`` callbacks, and a
controller thread keeps every instance's actual state moving toward its desired state.
State lives in the journal (read-your-writes); the in-memory fields are only the process
phase, the node handle and per-instance risk reason sets.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import logging
import math
import threading
import time
from typing import Any, Callable, Iterable, Protocol
from algorover.packages.entitlement import EntitlementInvalid, StrategyEntitlement, parse_entitlement
from algorover.venues.capabilities import history_start_required_venues, no_position_report_venues
from algorover_core.trading.protocol import ProtocolError
from algorover_core.trading.states import now_iso
from algorover.trading_engine.rules import reconcile as reconcile_rules
from algorover.trading_engine.rules import state as rules
from algorover_core.trading.footprint import EMPTY, Footprint, footprints, spot_holdings
from algorover.trading_engine.store.journal import STRATEGY_STATES_KEPT, Journal, JournalUnavailable, parse_time
from algorover.trading_engine.rules import entitlements as entitlement_rules
from algorover.trading_engine.app.operations import OperationRunner
from algorover.trading_engine.rules import risk as risk_rules
from algorover.trading_engine.rules.risk import RiskReasons
from algorover.trading_engine.venue_specific import engine_venue
from algorover.trading_engine.venue_specific.base import EngineVenue
from algorover.trading_engine.store import account as account_store
from algorover.trading_engine.store import exposures as exposures_store
from algorover.trading_engine.store import fills as fills_store
from algorover.trading_engine.store import instances as instances_store
from algorover.trading_engine.store import intents as intents_store
from algorover.trading_engine.app import fill_ledger
from algorover.trading_engine.app.commands import COMMANDS, Commands
from algorover.trading_engine.app.instances import Instances
from algorover.trading_engine.app.ledger import Ledger
from algorover.trading_engine.app.reconciliation import Reconciler
from algorover.trading_engine.errors import NodeUnavailable


# Module overview: the account engine core. Each trading account (environment x user x venue x demo/live)
# has one process and one Engine object.
# - It is the only writer of the account's journal, journal.sqlite3; all state lives in the journal, and
#   memory holds only the process phase, the node handle and the risk reason sets.
# - Three kinds of threads call it:
#   1) protocol threads: handle_request serves the queries and commands the Host forwards through tradingd;
#   2) the controller thread: _control_loop ticks every 0.5 s, reconciles each instance's actual toward its
#      desired, and decides whether a node is needed;
#   3) the node thread: the Nautilus node reports phases, orders and fills through the node_* / intent_* /
#      fill_* callbacks.
# - The decision rules are in state.py (pure logic) and the claiming rules in reconcile.py; this module
#   "reads facts -> applies the rules -> journals and emits events".
# - Every journal.transaction() rolls back as a whole on any exception; events reach subscribers only
#   after the commit.


LOGGER = logging.getLogger("algorover.trading_engine")


# Constants: the node is released only after 60 s without
# unfinished work (to avoid rebuilding it over and over); periodic reconciliation every 60 s; the control
# loop runs every 0.5 s (attempt counts and backoff of platform operations such as stop and flatten are in
# operations.py); after the node ends unexpectedly it is rebuilt with a 1-60 s backoff and counts as stable
# only after running 60 s; a submission with no response for 10 s becomes unresolved; the journal is pruned
# once a day.
# A prepare result's lifetime is in commands.py.
IDLE_NODE_SECONDS = 60.0


RECONCILE_INTERVAL_SECONDS = 60.0


TICK_SECONDS = 0.5


NODE_RESTART_BACKOFF = (1.0, 2.0, 5.0, 10.0, 30.0, 60.0)


NODE_STABLE_SECONDS = 60.0


# When calls to a ready node time out, or find it no longer running, this many times between two successful
# reconciliations, the node is treated as stuck: stop it and rebuild it with backoff or return to standby,
# instead of retrying every minute forever.
NODE_CALL_FAILURE_LIMIT = 3


SUBMIT_TIMEOUT = timedelta(seconds=10)


RECONCILIATION_WINDOW_MARGIN = timedelta(minutes=5)  # local and venue clocks differ


RECONCILIATION_WINDOW_LIMIT = timedelta(hours=24)


PRUNE_INTERVAL_SECONDS = 24 * 3600.0


@dataclass(frozen=True)
class EngineConfig:
    environment: str
    trading_account_key: str
    account_ref: str
    venue: str
    mode: str
    runtime_id: str
    max_instances: int = 1
    # Seconds this engine waits before its first node build: the supervisor spaces the accounts that
    # had work when the service starts, so their nodes do not all build at once (ADR 0032).
    first_node_delay: float = 0.0


class Preparer(Protocol):
    def prepare(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Build an instance spec; raises ``ProtocolError`` on invalid configuration."""

    def installed_digest(self, strategy_slug: str, strategy_version: str) -> str | None: ...

    def prepare_strategy_modules(self, spec: dict[str, Any]) -> None:
        """Make the instance's installed package importable before its strategy is built."""

    def access_slug(self, strategy_slug: str) -> str:
        """The Marketplace strategy whose entitlement governs ``strategy_slug`` (a custom copy's source);
        raises ``ProtocolError("entitlement_required")`` when it cannot be told."""


class NodeHost(Protocol):
    running: bool
    instance_ids: frozenset[str]

    def start(self, instances: list[dict[str, Any]]) -> None: ...

    def stop(self, *, timeout: float = 30.0) -> None: ...

    def stop_strategy(self, instance_id: str) -> bool: ...

    def cancel_orders(self, client_order_ids: list[str], instance_id: str | None, command_id: str | None) -> bool: ...

    def cancel_instrument_orders(self, instruments: list[str], instance_id: str | None,
                                 command_id: str | None, keep: frozenset[str] = frozenset()) -> bool: ...

    def close_positions(self, instruments: list[str], instance_id: str | None, command_id: str | None) -> bool: ...

    def reconcile_snapshot(self) -> reconcile_rules.Snapshot: ...

    def query_order(self, client_order_id: str, instrument_id: str) -> dict[str, Any] | None: ...

    def order_absence_authoritative(self) -> bool: ...


class Engine:
    def __init__(self, config: EngineConfig, journal: Journal, preparer: Preparer,
                 node_host_factory: Callable[["Engine"], NodeHost],
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self.config = config
        self.journal = journal
        self.preparer = preparer
        self._node_host_factory = node_host_factory
        self.clock = clock
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self.phase = "starting"
        self.phase_reason: str | None = None
        self.phase_parameters: dict[str, Any] = {}
        self.phase_since = now_iso()
        # Whether this process has reached ready at least once; before that the venue's real state is
        # unknown and instances can only stay in pending.
        self.first_ready = False
        self.node: NodeHost | None = None
        self._node_started_at = 0.0
        self._last_work_at = 0.0
        # Spot holdings (``_spot_holdings``) and the fills/wallet state they were computed from.
        self._spot_cache: tuple[Any, dict[str, dict[str, str]]] = (None, {})
        self._last_reconcile = 0.0
        # Instances that were running before the previous process exited and must be resumed automatically.
        self._resumed_instances: set[str] = set()
        # Risk reason set of each instance (in-memory copy; written to instances.risk_reasons on change).
        # _account_risk holds the account-level reasons (disconnected, resumed from suspend and awaiting
        # reconciliation, journal not writable) that decide whether platform intents may be sent.
        self._risk: dict[str, RiskReasons] = {}
        self._account_risk = RiskReasons()
        self._controller: threading.Thread | None = None
        # The only executor of platform operations (stop, flatten, risk cancels); operations are recorded
        # in the journal's operations table.
        self.operations = OperationRunner(self)
        self.ledger = Ledger(self)
        self.reconciler = Reconciler(self)
        self.instances = Instances(self)
        self.commands = Commands(self)
        # _node_failures counts the times the node ended unexpectedly shortly (<60 s) after starting; it
        # decides the rebuild backoff.
        self._node_failures = 0
        self._startup_failures = 0          # consecutive node builds that never became ready
        self._node_call_failures = 0        # failed calls to a ready node since its last good reconciliation
        self._next_node_start = 0.0
        self._first_node_delay_pending = config.first_node_delay > 0
        # Set to True when the node thread fails to write the journal; the controller thread then enters failed.
        self._journal_broken = False
        # Client order ids from the latest venue snapshot. None until the first cycle,
        # so an opening is not blocked before the venue has been read.
        self._venue_open_ids: frozenset[str] | None = None
        self._venue_fill_ids: frozenset[str] = frozenset()
        # When the read that produced those ids began (``Snapshot.taken_at``): an order acknowledged
        # later may be missing from them only because of that.
        self._venue_ids_at: str | None = None
        self._last_prune = 0.0
        # Mark-to-market view of the running node (positions, prices, unrealized P&L),
        # refreshed by the node loop and not journaled (D53); None while no node runs.
        self._market: dict[str, Any] | None = None
        # The running node's latest account read ({rows, read_at}), every 6 s and not journaled (the
        # journal keeps the one of each healthy reconciliation); None while no node runs.
        self._account: dict[str, Any] | None = None
        # The running node's latest reconciliation ({at, healthy}); None while no node runs.
        # Only a change of health is journaled, so a quiet account does not fill the journal.
        self._reconciled: dict[str, Any] | None = None
        # Strategy entitlement per instance (entitlements.py); None when the journal holds one that no longer parses.
        # Instances without an entry are not restricted until the Host pushes one.
        self._entitlements: dict[str, StrategyEntitlement | None] = {}
        # Set by the process owner: called when the engine must restart (archive and rebind).
        self.restart_requested: Callable[[], None] | None = None
        # True while an upgrade waits for ``service.resume_after_upgrade`` (11 section 3 step 6).
        self.held: Callable[[], bool] = lambda: False

    def start(self, *, run_controller: bool = True) -> None:
        with self.journal.transaction() as tx:
            for key, value in (("environment", self.config.environment), ("account_ref", self.config.account_ref),
                               ("venue", self.config.venue), ("mode", self.config.mode),
                               ("trading_account_key", self.config.trading_account_key)):
                existing = tx.meta(key)
                if existing is not None and existing != value:
                    raise JournalUnavailable(f"journal belongs to another trading account ({key})")
                tx.set_meta(key, value)
            tx.set_meta("engine_runtime_id", self.config.runtime_id)
            fill_ledger.drop_inferred_fills(tx)
            fill_ledger.drop_duplicated_inferred_fills(tx)
            # 07 section 1: after a restart nothing in flight is trusted.
            for row in intents_store.in_submission(tx):
                intents_store.update(tx, row["intent_id"], {"state": "unresolved", "updated_at": now_iso()})
                tx.emit("intent.changed", row["intent_id"], {**row, "state": "unresolved"})
            for row in instances_store.starting_or_running(tx):
                self._resumed_instances.add(row["instance_id"])
                self.instances._set_actual(tx, row, "pending", None)
            for row in exposures_store.all_rows(tx):
                if _exposure_holds(row):
                    exposures_store.update(tx, row["instrument_id"], {"state": "syncing", "updated_at": now_iso()})
                elif row["state"] != "flat":
                    # An empty row (including an empty syncing row left by a restart of an older version)
                    # is recorded as flat, so it no longer makes the node load this market.
                    exposures_store.update(tx, row["instrument_id"], {"state": "flat", "updated_at": now_iso()})
            # Only the user's halt survives a restart (08 section 1.1): session reasons belong to
            # a node session that no longer exists, derived ones are recomputed from the journal.
            for row in instances_store.risk_rows(tx):
                self._risk[row["instance_id"]] = RiskReasons()
                for item in row["risk_reasons"]:
                    if item["code"] in risk_rules.USER_REASONS:
                        self._risk[row["instance_id"]].add(item["code"], item.get("scope", "*"))
                if row["actual"] in rules.STOPPING_STATES.values():
                    self._risk[row["instance_id"]].add("strategy_stopping")
                if self._risk[row["instance_id"]].to_list() != list(row["risk_reasons"]):
                    reasons = self._risk[row["instance_id"]]
                    instances_store.update(tx, row["instance_id"], {"risk_mode": reasons.mode(), "risk_reasons": reasons.to_list(), "updated_at": now_iso()})
            # Entitlements are kept; whether each still allows running is decided again on the first tick.
            for row in instances_store.live_entitlements(tx):
                try:
                    self._entitlements[row["instance_id"]] = parse_entitlement(row["entitlement"])
                except EntitlementInvalid:
                    self._entitlements[row["instance_id"]] = None
        self._refresh_unresolved_risk()
        self._set_phase("standby" if not self.needs_node() else "connecting")
        if run_controller:
            self._controller = threading.Thread(target=self._control_loop, name="algorover-engine-controller",
                                                daemon=True)
            self._controller.start()

    def close(self, *, drain: bool = False) -> None:
        if drain:
            self._set_phase("draining")
            self._save_all_strategy_states()
        # Shares the journal write lock with the final check of the dYdX single broadcast, so stopping and
        # dispatching happen in a definite order.
        with self._venue.state_guard(self):
            self._stopping.set()
        self._wake.set()
        if self._controller is not None:
            self._controller.join(timeout=5)
        try:
            self._venue.stop_background_work(self)
        finally:
            # Even when the venue's background work fails to stop, the old node must still be told to stop;
            # the exception keeps propagating to the caller.
            self._stop_node()

    @property
    def _venue(self) -> EngineVenue:
        """What this account's venue does differently (``venue_specific``); the engine names no venue."""
        return engine_venue(self.config)

    @property
    def config(self) -> EngineConfig:
        return self._config

    @config.setter
    def config(self, config: EngineConfig) -> None:
        # The venue's own engine fields exist from the moment the account's venue is known.
        self._config = config
        venue = engine_venue(config)
        initialized = self.__dict__.setdefault("_venue_state", set())
        if type(venue) not in initialized:
            initialized.add(type(venue))
            venue.init_engine(self)

    def wake(self) -> None:
        self._wake.set()

    def _set_phase(self, phase: str, reason: str | None = None, parameters: dict[str, Any] | None = None) -> None:
        with self._lock:
            if self._journal_broken:
                phase, reason, parameters = "failed", "journal_unavailable", None
            if (phase, reason) == (self.phase, self.phase_reason) and (parameters or {}) == self.phase_parameters:
                return
            self.phase, self.phase_reason, self.phase_parameters = phase, reason, dict(parameters or {})
            self.phase_since = now_iso()
            if phase == "ready":
                self.first_ready = True
        with self.journal.transaction() as tx:
            tx.emit("engine.state_changed", self.config.trading_account_key, self.engine_view())

    def engine_view(self) -> dict[str, Any]:
        view = rules.engine_state(self.phase, reason=self.phase_reason, parameters=self.phase_parameters,
                                  since=self.phase_since)
        return self._venue.engine_view(self, view)

    def needs_node(self) -> bool:
        if self.operations.has_runnable():
            return True
        for row in instances_store.live(self.journal):
            if row["actual"] in {"starting", "running"}:
                return True
            if row["desired"] == "running" and not _waits_for_user(row):
                return True
        return intents_store.any_not_terminal(self.journal)

    def handle_request(self, name: str, arguments: dict[str, Any], idempotency_key: str | None) -> dict[str, Any]:
        # Imported here: the queries module reads this module's constants while it loads.
        from algorover.trading_engine.app.queries import _QUERIES

        if name in _QUERIES:
            return _QUERIES[name](self, arguments)
        if name not in COMMANDS:
            raise ProtocolError("unknown_request", name)
        # A command the venue does not support must be rejected before the idempotent replay, so an old
        # success result does not keep being reported.
        self._venue.refuse_command(self, name)
        return self.commands._command(name, arguments, idempotency_key or "")

    def _emit_exposure(self, tx, instrument: str) -> None:
        row = exposures_store.by_instrument(tx, instrument)
        if row is not None:
            tx.emit("exposure.changed", instrument, rules.exposure_state(row))

    def _control_loop(self) -> None:
        while not self._stopping.is_set():
            self._wake.wait(TICK_SECONDS)
            self._wake.clear()
            if self._stopping.is_set():
                return
            try:
                self.tick()
            except JournalUnavailable:
                LOGGER.exception("journal unavailable; halting trading")
                self.journal_failed()
                self._set_phase_safely("failed", "journal_unavailable")
                self._stop_node()
                return
            except Exception:  # noqa: BLE001 - the controller must keep running
                LOGGER.exception("engine controller tick failed", extra={"event": "trading.engine.tick_failed"})

    def _set_phase_safely(self, phase: str, reason: str | None = None) -> None:
        try:
            self._set_phase(phase, reason)
        except JournalUnavailable:
            with self._lock:
                self.phase, self.phase_reason = phase, reason

    def tick(self) -> None:
        if self._journal_broken:
            raise JournalUnavailable("journal write failed on the node thread")
        if self.phase == "failed":
            # A failed engine trades nothing: its node stops.
            if self.node is not None:
                self._stop_node()
            self._venue.background_work(self, failed=True)
            return
        if self.phase == "draining":
            return
        if account_store.rebind_requested(self.journal):
            return
        now = time.monotonic()
        # Step 6 of the upgrade flow: the new version's engine first stays in standby(upgrade_pending) and
        # requests a node only after the readiness gate is lifted.
        if self.held():
            if self.node is not None:
                self._stop_node()
            self._set_phase("standby", "upgrade_pending")
            return
        if now - self._last_prune >= PRUNE_INTERVAL_SECONDS:
            self._last_prune = now
            self.journal.prune()
        self._expire_submissions()
        self._clear_stable_failures()
        self._enforce_entitlements()
        node_alive = self.node is not None and self.node.running
        node_ready = node_alive and self.phase in {"ready", "degraded"}
        try:
            rebuild = self._apply_decisions(node_ready=node_ready)
            self._drive_risk_cancels()
            rebuild |= bool(self.operations.run(node_ready=node_ready))
        except NodeUnavailable:
            self._node_call_failed(now, counted=node_ready)
            return
        if rebuild and node_ready:
            self._rebuild()
            return
        # The unfinished-work decision, recomputed from the journal on every tick.
        needs = self.needs_node()
        if needs:
            self._last_work_at = now
        # Recovery is scheduled only after the old node is torn down; it does not interfere with a running
        # node handling ordinary pending orders.
        if not node_alive and self.node is not None:
            if needs:
                if now - self._node_started_at < NODE_STABLE_SECONDS:
                    self._node_failures += 1
                else:
                    self._node_failures = 0
                delay = NODE_RESTART_BACKOFF[min(self._node_failures, len(NODE_RESTART_BACKOFF) - 1)]
                self._next_node_start = now + delay
            self._stop_node()
        if not node_alive and self._venue.background_work(self):
            return
        # No work and no node: stay in or enter standby (standby does not import Nautilus or use the network).
        if not needs and not node_alive:
            if self.node is not None:
                self._stop_node()
            if (self.phase, self.phase_reason) != ("standby", None):
                self._set_phase("standby")
            return
        # Work but no usable node: it must be built or rebuilt.
        if not node_alive:
            if self._first_node_delay_pending:
                # The first node build delay given by the supervisor counts from the first time a node
                # must be built (after the upgrade hold is lifted).
                self._first_node_delay_pending = False
                self._next_node_start = max(self._next_node_start, now + self.config.first_node_delay)
                if self.phase == "standby":
                    self._set_phase("connecting")  # it has work and is about to build: not idle
            if now < self._next_node_start:
                return
            self._start_node(self._instances_for_node())
            return
        # The node is still connecting or reconciling: the node thread advances the phase through the
        # node_phase callback; here we only wait.
        if not node_ready:
            # The work went away during startup (for example the user stopped the only instance): the node
            # has not started any strategy yet, so it is stopped as soon as the idle period is over,
            # without waiting for it to finish connecting and reconciling (20 minutes in EP-448). A dYdX
            # demo startup carries the recovery handoff and is still left to finish on its own.
            if (not needs and now - self._last_work_at >= IDLE_NODE_SECONDS
                    and not self._venue.keeps_idle_starting_node):
                self._stop_node()
                self._set_phase("standby")
            return
        try:
            fast = self._venue.fast_reconcile(self, now)
            if fast is not None or now - self._last_reconcile >= RECONCILE_INTERVAL_SECONDS:
                self._last_reconcile = now
                self.reconciler.reconcile_cycle()
                if fast is not None:
                    self._venue.fast_reconcile_done(self, fast)
                self._node_call_failures = 0
        except NodeUnavailable:
            self._node_call_failed(now)
            return
        # Instances are driven even when no work needs the node: a pending instance whose
        # blocking exposure was just resolved must be admitted before the node idles out.
        idle = not needs and not self.needs_node()
        # An idle node is kept for IDLE_NODE_SECONDS, so an immediate redeployment on the same account does
        # not have to rebuild it.
        if idle and now - self._last_work_at >= IDLE_NODE_SECONDS:
            self._stop_node()
            self._set_phase("standby")
            return
        self._mark_idle(idle)

    def _enforce_entitlements(self) -> None:
        with self._lock:
            if not self._entitlements:
                return
            now = self.clock()
            changes = []
            for instance_id, entitlement in self._entitlements.items():
                restricted = entitlement is None or entitlement_rules.expired(entitlement, now)
                if restricted != self.instances.risk_for(instance_id).has("entitlement_expired"):
                    changes.append((instance_id, restricted))
            if not changes:
                return
            with self.journal.transaction() as tx:
                for instance_id, restricted in changes:
                    self.instances._change_risk(tx, instance_id, "entitlement_expired", "*", restricted)
            for instance_id, restricted in changes:
                LOGGER.warning("strategy entitlement %s", "lapsed: reduce only" if restricted else "valid again",
                               extra={"event": "trading.engine.entitlement_changed",
                                      "params": {"instance_id": instance_id, "restricted": restricted}})

    def _mark_idle(self, idle: bool) -> None:
        if self.phase != "ready" or self.phase_reason not in (None, "idle"):
            return
        reason = "idle" if idle else None
        if reason != self.phase_reason:
            self._set_phase("ready", reason)

    def _node_call_failed(self, now: float, *, counted: bool = True) -> None:
        if counted:
            self._node_call_failures += 1
        if self._node_call_failures < NODE_CALL_FAILURE_LIMIT:
            LOGGER.warning("node call failed; the controller retries on the next tick")
            return
        self._node_call_failures = 0
        LOGGER.error("trading node did not answer %d calls in a row; stopping it", NODE_CALL_FAILURE_LIMIT,
                     extra={"event": "trading.engine.node_unresponsive",
                            "params": {"venue": self.config.venue, "failures": NODE_CALL_FAILURE_LIMIT}})
        self._stop_node()
        if self.needs_node():
            self._node_failures += 1
            self._next_node_start = now + NODE_RESTART_BACKOFF[min(self._node_failures, len(NODE_RESTART_BACKOFF) - 1)]
            self._set_phase("connecting", "node_unresponsive")
        else:
            self._set_phase("standby")

    def _apply_decisions(self, *, node_ready: bool) -> bool:
        """One reconciliation step for every instance; returns True when the node must be rebuilt."""
        exposures = {row["instrument_id"]: row for row in exposures_store.all_rows(self.journal)}
        prints = self.footprints()
        operations = self.operations.stop_operations()
        rebuild = False
        for row in instances_store.live(self.journal):
            instance_id = row["instance_id"]
            decision = rules.decide(
                row, engine_ready=self.first_ready, exposures=exposures, instruments=row["spec"].get("instruments", []),
                installed_digest=self.preparer.installed_digest(row["strategy_slug"], row["strategy_version"]),
                now=self.clock(), resume_supported=row["spec"].get("resume", "auto") != "none",
                footprint=prints.get(instance_id, EMPTY), operation=operations.get(instance_id),
            )
            if decision.effect == "none":
                continue
            if decision.effect == "start" and not node_ready:
                continue
            with self.journal.transaction() as tx:
                current = instances_store.current(tx, row)
                if current is None:
                    continue  # changed meanwhile (a command or the node thread): decide again next tick
                if decision.effect == "set_actual":
                    if (decision.actual, decision.reason, decision.parameters) != (
                            current["actual"], current.get("actual_reason"), current.get("actual_parameters") or {}):
                        self.instances._set_actual(tx, current, decision.actual, decision.reason, decision.parameters)
                elif decision.effect == "begin_operation":
                    operation = self.operations.begin(tx, decision.operation_kind, instance_id=instance_id)
                    self.operations._project(tx, operation)
                elif decision.effect == "start":
                    self.instances._set_actual(tx, current, "starting", None)
                    rebuild = True
        return rebuild

    def footprints(self) -> dict[str | None, Footprint]:
        intents = intents_store.not_terminal(self.journal)
        holdings = self._spot_holdings() if self.config.venue.upper() in no_position_report_venues() else None
        return footprints(intents, exposures_store.all_rows(self.journal), holdings)

    def _spot_holdings(self) -> dict[str, dict[str, str]]:
        marker = fills_store.holdings_watermark(self.journal)
        account = account_store.latest_snapshot(self.journal)
        key = (marker["n"], marker["last"], marker["live"], account["ts"] if account else None)
        cached_key, cached = self._spot_cache
        if cached_key == key:
            return cached
        wallet = None
        if account is not None:
            try:
                wallet = {str(row["currency"]).upper(): Decimal(str(row.get("total") or "0"))
                          for row in json.loads(account["payload"]) if row.get("currency")}
            except (ValueError, TypeError, KeyError, InvalidOperation):
                wallet = None
        fills = fills_store.of_live_instances(self.journal)
        held = spot_holdings(fills, wallet, account["ts"] if account else None)
        self._spot_cache = (key, held)
        return held

    def _clear_stable_failures(self) -> None:
        cutoff = (self.clock() - rules.RETRY_WINDOW).isoformat().replace("+00:00", "Z")
        rows = instances_store.running_with_failures_since(self.journal, cutoff)
        for row in rows:
            with self.journal.transaction() as tx:
                instances_store.update(tx, row["instance_id"], {"failure_count": 0, "last_failure_at": None, "updated_at": now_iso()})

    def _expire_submissions(self) -> None:
        """Submissions without an answer become unresolved (04 section 4: 10 s)."""
        with self._venue.order_gate(self):
            self._expire_submissions_locked()

    def _expire_submissions_locked(self) -> None:
        cutoff = (self.clock() - SUBMIT_TIMEOUT).isoformat().replace("+00:00", "Z")
        rows = intents_store.in_submission_before(self.journal, cutoff)
        if not rows:
            return
        with self.journal.transaction() as tx:
            for row in rows:
                self.ledger._apply_intent_state(tx, row, "unresolved", reason="submit_timeout")
            if self._venue.refreshes_unresolved_risk_in_transaction:
                self._refresh_unresolved_risk_tx(tx)
        if not self._venue.refreshes_unresolved_risk_in_transaction:
            self._refresh_unresolved_risk()

    def _instances_for_node(self) -> list[dict[str, Any]]:
        """Instances whose strategies are declared in the next node build (07 section 9).

        Only instances that passed admission on a synced node are included; a fresh start
        first builds a node without strategies to evaluate exposures (controlled rebuild).
        """
        rows = instances_store.on_node(self.journal)
        return [dict(row, risk_reasons=self.instances.risk_for(row["instance_id"]).to_list()) for row in rows]

    def _start_node(self, instances: list[dict[str, Any]]) -> None:
        gate = self._venue.order_gate(self)
        with gate:
            if self._venue.node_start_blocked(self):
                return
            self._clear_session_risk()
            self.node = self._node_host_factory(self)
            self._node_started_at = time.monotonic()
            self._node_call_failures = 0
            # Keep the reason of a failed previous attempt visible while retrying.
            self._set_phase("connecting", self.phase_reason if self.phase in {"connecting", "syncing"} else None,
                            self.phase_parameters if self.phase in {"connecting", "syncing"} else None)
            self.node.start(instances)

    def _stop_node(self) -> None:
        self._venue.stop_node(self)

    def _drive_risk_cancels(self) -> None:
        """Cancel opening orders of instruments under an L3 halt (08 section 1.3)."""
        stopping = set(self.operations.stop_operations())
        wanted = {(instance_id, instrument) for instance_id, print_ in self.footprints().items()
                  if instance_id and instance_id not in stopping
                  for instrument in print_.opening if self.instances.risk_for(instance_id).cancels_opening(instrument)}
        current = {(op["instance_id"], op["instrument_id"]): op for op in self.operations.open_operations()
                   if op["kind"] == "risk_cancel"}
        missing = wanted - set(current)
        withdrawn = [op for (instance_id, instrument), op in current.items()
                     if not self.instances.risk_for(instance_id).cancels_opening(instrument) or instance_id in stopping]
        if not missing and not withdrawn:
            return
        with self.journal.transaction() as tx:
            for instance_id, instrument in sorted(missing):
                self.operations.begin(tx, "risk_cancel", instance_id=instance_id, instrument_id=instrument)
            for op in withdrawn:
                self.operations.cancel(tx, op)

    def _clear_session_risk(self, codes: frozenset[str] = risk_rules.SESSION_REASONS) -> None:
        lock = self._venue.state_guard(self)
        with lock:
            self._clear_session_risk_locked(codes)

    def _clear_session_risk_locked(self, codes: frozenset[str]) -> None:
        for code in codes:
            self._account_risk.clear(code)
        stale = {instance_id: codes & reasons.codes() for instance_id, reasons in list(self._risk.items())}
        stale = {instance_id: found for instance_id, found in stale.items() if found}
        if not stale or self._journal_broken:
            return
        with self.journal.transaction() as tx:
            for instance_id, found in stale.items():
                for code in sorted(found):
                    self.instances._change_risk(tx, instance_id, code, None, False)

    def _rebuild(self) -> None:
        self._stop_node()
        self._start_node(self._instances_for_node())

    def _save_all_strategy_states(self) -> None:
        """Best effort before draining: states are also saved every second while they change."""
        if self.node is None or not self.node.running or not hasattr(self.node, "save_all_strategy_states"):
            return
        try:
            self.node.save_all_strategy_states()
        except NodeUnavailable:
            LOGGER.warning("strategy states could not be saved before draining; the last saved states remain")

    def _refresh_unresolved_risk(self) -> None:
        with self.journal.transaction() as tx:
            self._refresh_unresolved_risk_tx(tx)

    def _refresh_unresolved_risk_tx(self, tx) -> None:
        # Reading and updating the risk share the journal transaction lock, so an old snapshot cannot
        # overwrite an unresolved intent written concurrently.
        unresolved = {row["instrument_id"] for row in intents_store.unresolved_instruments(tx)}
        unresolved.update(self._venue.unresolved_instruments(self, tx))
        for instance_id, reasons in list(self._risk.items()):
            for item in reasons.to_list():
                if item["code"] == "order_unresolved" and item["scope"] not in unresolved:
                    self.instances._change_risk(tx, instance_id, "order_unresolved", item["scope"], False)
            for instrument in unresolved:
                self.instances._change_risk(tx, instance_id, "order_unresolved", instrument, True)

    def node_phase(self, phase: str, reason: str | None = None, parameters: dict[str, Any] | None = None) -> None:
        if phase == "ready":
            self._startup_failures = 0
        if phase == "ready":
            # Every ready follows a healthy reconciliation: connected and resynced (07 section 4),
            # whether it ends a degradation, a rebuild or an engine restart.
            self._clear_session_risk(risk_rules.READY_CLEARS)
        self._set_phase(phase, reason, parameters)
        self.wake()

    def node_degraded(self, reason: str, risk_code: str) -> None:
        """After first readiness, account-level problems degrade instead of failing (04 section 2.2)."""
        lock = self._venue.state_guard(self)
        with lock:
            self._node_degraded_locked(reason, risk_code)
        self._set_phase("degraded", reason)

    def _node_degraded_locked(self, reason: str, risk_code: str) -> None:
        self._account_risk.add(risk_code)
        self._account_risk.add("resync_pending")
        with self.journal.transaction() as tx:
            for instance_id in list(self._risk):
                self.instances._change_risk(tx, instance_id, risk_code, "*", True)
                self.instances._change_risk(tx, instance_id, "resync_pending", "*", True)

    def bind_venue_account(self, venue_account_id: str, *, verified_snapshot: bool = False) -> bool:
        """Check the exchange account behind the credentials (04 section 2.5)."""
        decided = self._venue.bind_venue_account(self, venue_account_id, verified_snapshot=verified_snapshot)
        if decided is not None:
            return decided
        with self.journal.transaction() as tx:
            bound = tx.meta("venue_account_id")
            if bound is None:
                tx.set_meta("venue_account_id", venue_account_id)
                return True
            if bound == venue_account_id:
                return True
            left = footprints(intents_store.not_terminal(tx),
                              exposures_store.all_rows(tx))
            clean = all(print_.empty for print_ in left.values())
            if clean:
                # Nothing is tracked on the old account: archive and start over automatically.
                tx.set_meta("rebind_requested", "automatic")
                tx.emit("account.rebound", self.config.trading_account_key, {"automatic": True})
        if clean:
            self._set_phase("failed", "venue_account_rebinding")
            self._request_restart()
        else:
            self._set_phase("failed", "venue_account_mismatch")
        return False

    def _request_restart(self) -> None:
        """Ask the process owner to restart the engine (archive and rebind happen at startup)."""
        if self.restart_requested is not None:
            self.restart_requested()

    def node_admission(self, snapshot: reconcile_rules.Snapshot) -> list[str]:
        """Called on the node thread after reconciliation, before strategies start.

        Returns the ids of ``starting`` instances that are still admitted; the others
        fail with the exposure reason because the venue changed since the admission check.
        """
        self.reconciler.apply_snapshot(snapshot)
        exposures = {row["instrument_id"]: row for row in exposures_store.all_rows(self.journal)}
        admitted: list[str] = []
        for row in instances_store.starting(self.journal):
            refusal = None
            for instrument in row["spec"].get("instruments", []):
                exposure = exposures.get(instrument) or {}
                if exposure.get("state") == "unattributed" and not rules.ownership_unproven(exposure):
                    refusal = ("exposure_unattributed", instrument)
                elif exposure.get("state") == "owned" and exposure.get("instance_id") != row["instance_id"]:
                    refusal = ("exposure_owned_by_other", instrument)
                if refusal:
                    break
            if refusal is None:
                admitted.append(row["instance_id"])
                continue
            with self.journal.transaction() as tx:
                self.instances._set_actual(tx, row, "failed", refusal[0], {"instrument_id": refusal[1]})
        return admitted

    def node_stopped(self, reason: str | None) -> None:
        """The node session ended. An unexpected end fails the instances that were running in
        it, so the retry limit (3 in 10 minutes) bounds a crash loop and shows it to the user."""
        if reason:
            LOGGER.warning("trading node stopped: %s", reason)
        if reason in self._venue.fatal_node_stop_reasons:
            # An identity error is not network jitter: halt at once, keeping the instances that ran and
            # their orders, positions and stop operations.
            self._set_phase("failed", reason)
            with self.journal.transaction() as tx:
                for row in instances_store.wanted_active(tx):
                    self.instances._set_actual(tx, row, "failed", reason)
                # One node carries every instance of the account: when the node stops, the current
                # segment ends for all of them, including instances that are stopping.
                instances_store.end_open_segments(tx, now_iso(), reason)
        elif reason == "node_stopped_unexpectedly":
            for row in instances_store.ids_starting_or_running(self.journal):
                self.instances.instance_failed(row["instance_id"], "node_stopped_unexpectedly")
        elif reason in rules.NODE_STARTUP_FAILURES:
            self._startup_failures += 1
            if self.phase_reason == reason:
                # The page shows how far the retries are ("attempt 2 of 3"), not only the reason.
                self._set_phase(self.phase, reason, {**self.phase_parameters, "startup_attempts": self._startup_failures,
                                                     "startup_limit": rules.STARTUP_FAILURE_LIMIT})
            if self._startup_failures >= rules.STARTUP_FAILURE_LIMIT:
                parameters = self.phase_parameters if self.phase_reason == reason else {}
                self.instances._fail_waiting_instances(reason, parameters)
        self.wake()

    def node_instruments(self) -> list[str]:
        """Instruments a node must load besides its instances' markets: exposures that are
        not flat, instruments of anything left at the venue and of open platform operations."""
        instruments = {row["instrument_id"] for row in exposures_store.held_or_with_orders(self.journal)
            if _exposure_holds(row)}
        for print_ in self.footprints().values():
            instruments.update(print_.instruments)
        for operation in self.operations.open_operations():
            if operation.get("instrument_id"):
                instruments.add(str(operation["instrument_id"]))
            elif operation.get("instance_id"):
                instruments.update(self.instances.instance_instruments(operation["instance_id"]))
        return sorted(instruments)

    def reconciliation_skipped_orders(self, claims: dict[str, str]) -> list[str]:
        """Client order ids startup reconciliation skips: finished orders on an instrument an
        instance claims (instrument -> instance id) that are not that instance's."""
        skipped: list[str] = []
        for instrument, instance_id in sorted(claims.items()):
            skipped.extend(row["client_order_id"] for row in intents_store.finished_of_other_instances(
                self.journal, instrument, instance_id))
        return skipped

    def reconciliation_owners(self, instance_ids: Iterable[str]) -> dict[str, dict[str, str]]:
        """Which of ``instance_ids`` owns each known order and each held position, from the journal."""
        instance_ids = list(instance_ids)
        owners: dict[str, dict[str, str]] = {"client_order_ids": {}, "venue_order_ids": {}, "positions": {}}
        if not instance_ids:
            return owners
        for row in intents_store.owners_among(self.journal, instance_ids):
            owners["client_order_ids"][str(row["client_order_id"])] = row["instance_id"]
            if row.get("venue_order_id"):
                owners["venue_order_ids"][str(row["venue_order_id"])] = row["instance_id"]
        for row in exposures_store.owners_among(self.journal, instance_ids):
            owners["positions"][str(row["instrument_id"])] = row["instance_id"]
        return owners

    def reconciliation_lookback_mins(self, instance_ids: Iterable[str], instruments: Iterable[str]) -> int | None:
        """Minutes startup reconciliation looks back for this node's instances, None for all history."""
        instance_ids, instruments = list(instance_ids), list(instruments)
        starts: list[str] = []
        if instance_ids:
            starts.append(instances_store.earliest_created(self.journal, instance_ids))
        if instruments:
            starts.append(intents_store.earliest_open_on(self.journal, instruments))
        earliest = min((parse_time(value) for value in starts if value), default=None)
        if earliest is None:
            return None
        window = self.clock() - earliest + RECONCILIATION_WINDOW_MARGIN
        if window > RECONCILIATION_WINDOW_LIMIT and self.config.venue.upper() not in history_start_required_venues():
            return None
        return max(1, math.ceil(window.total_seconds() / 60))

    def prepare_strategy_modules(self, spec: dict[str, Any]) -> None:
        self.preparer.prepare_strategy_modules(spec)

    def power_resumed(self) -> None:
        """The machine resumed from suspend: reduce-only until a full reconciliation (07 section 3)."""
        if self.phase in {"ready", "degraded"}:
            self.node_degraded("resumed_from_suspend", "resync_pending")
            self._last_reconcile = 0.0
            self.wake()

    def platform_blocked(self) -> str | None:
        """Reason a platform intent cannot be sent now (08 section 3), or None."""
        if self._journal_broken:
            return "journal_unavailable"
        if self._account_risk.blocks_platform_intent():
            return self._account_risk.top_reason()
        return None

    def journal_failed(self) -> None:
        """The node thread could not write the journal: stop trading (06 section 3 item 5)."""
        with self._venue.state_guard(self):
            self._journal_broken = True
            self._account_risk.add("journal_unavailable")
        self.wake()

    def market_updated(self, view: dict[str, Any]) -> None:
        """Node loop: the current mark-to-market view (positions, prices, P&L)."""
        with self._lock:
            if self.node is not None:
                self._market = view

    def quantity_units_seen(self, units: dict[str, dict[str, str]]) -> None:
        """Node loop: what a quantity of each loaded instrument counts (coins, contracts, shares). Kept
        in the journal, so fills and positions keep their unit while no node runs."""
        if units:
            with self.journal.transaction() as tx:
                account_store.save_quantity_units(tx, units)

    def account_updated(self, rows: list[dict[str, Any]]) -> None:
        """Node loop: the account as the venue just reported it (balances, equity, unrealized P&L)."""
        with self._lock:
            if self.node is not None:
                self._account = {"rows": rows, "read_at": now_iso()}

    def risk_event(self, instance_id: str | None, code: str, scope: str, active: bool) -> None:
        """Raise or clear a risk reason for one instance, or account-wide (``instance_id`` None)."""
        lock = self._venue.state_guard(self)
        with lock:
            self._risk_event_locked(instance_id, code, scope, active)

    def _risk_event_locked(self, instance_id: str | None, code: str, scope: str, active: bool) -> None:
        if instance_id is None:
            (self._account_risk.add if active else self._account_risk.clear)(code, scope)
        with self.journal.transaction() as tx:
            targets = [instance_id] if instance_id else list(self._risk)
            for target in targets:
                self.instances._change_risk(tx, target, code, scope, active)

    def note(self, event_type: str, subject: str, payload: dict[str, Any]) -> None:
        with self.journal.transaction() as tx:
            tx.emit(event_type, subject, payload)

    def save_strategy_state(self, instance_id: str, kind: str, payload: bytes, package_digest: str) -> None:
        with self.journal.transaction() as tx:
            instances_store.insert_strategy_state(tx, {"instance_id": instance_id,
                                         "saved_at": f"{time.time_ns():020d}",
                                         "package_digest": package_digest, "kind": kind, "payload": payload})
            # Only the most recent states are kept (17 section 5).
            instances_store.trim_strategy_states(tx, instance_id, instance_id, STRATEGY_STATES_KEPT)

    def load_strategy_state(self, instance_id: str, package_digest: str) -> tuple[str, bytes] | None:
        row = instances_store.latest_strategy_state(self.journal, instance_id)
        if row is None or row["package_digest"] != package_digest:
            return None
        return row["kind"], bytes(row["payload"])


# ---------------------------------------------------------------------- views


def _waits_for_user(row: dict[str, Any]) -> bool:
    if row["actual"] == "failed":
        return (row["actual_reason"] in rules.NON_RETRYABLE_FAILURES or row["actual_reason"] in rules.NODE_STARTUP_FAILURES
                or rules.retries_exhausted(row))
    return row["actual"] == "pending" and row["actual_reason"] in rules.EXPOSURE_CONFLICTS


def _exposure_holds(row: dict[str, Any]) -> bool:
    try:
        quantity = Decimal(str(row.get("position_qty") or "0"))
    except InvalidOperation:
        return True  # an unreadable quantity is not proof of nothing
    return (quantity != 0 or int(row.get("open_orders") or 0) != 0 or bool(row.get("instance_id"))
            or int(row.get("unconfirmed_cycles") or 0) != 0 or row.get("state") == "unattributed")


# The outward view of a command (the protocol's queries are in ``app/queries.py``).
