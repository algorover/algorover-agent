"""Account engine processes (docs/architecture/design/04 section 2.6, 07 section 2).

Every trading account that has been used on this machine has an engine process while the
service runs. Liveness never uses a process id:

- an engine this supervisor started: its child handle;
- an engine found running after a supervisor restart: its account instance lock is held
  and its endpoint answers the handshake → adopted; the lock becoming free means it ended;
- lock held but no handshake for ``UNRESPONSIVE_SECONDS`` → ``unresponsive`` (the only
  process-level state that needs the user: restart the trading service).

Crashed engines restart with backoff. A run shorter than ``ENGINE_STABLE_SECONDS`` is
unstable: consecutive unstable crashes pick the delay (1, 2, 5, 10, 30, 60 s) and a crash
after a stable run starts over at 1 s. Five consecutive unstable crashes, or five crashes
within ``CRASH_LOOP_WINDOW`` (10 minutes), stop automatic restarts (``crash_loop``) until
``engine.restart``. An adopted engine's run length is unknown and counts as stable.

Whether an account has open work (sleep prevention, the confirmation before an upgrade or a
placement switch) is the last engine phase the supervisor saw, also while the engine is down;
after a supervisor restart, before the engine reports, a hint persisted per account decides
(``accounts/<key>/supervisor-state.json``).

Trading accounts run side by side: nothing here limits how many trade at once and no account
waits for another (ADR 0032). The accounts that had work when the service starts are told to
build their first node ``ENGINE_START_SPACING_SECONDS`` apart.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from algorover.platform.memory import available_memory_bytes
from algorover_core.trading.accounts import AccountIdentity, account_directory, list_accounts, write_account_identity
from algorover_core.trading.endpoints import engine_address, ensure_private_directory, read_auth_token, transport_family
from algorover_core.trading.locks import account_lock_path, lock_is_free
from algorover_core.trading.protocol import ProtocolError
from algorover_core.trading.states import now_iso
from algorover_core.trading.transport import TradingClient

LOGGER = logging.getLogger("algorover.tradingd.supervisor")
RESTART_BACKOFF = (1.0, 2.0, 5.0, 10.0, 30.0, 60.0)
CRASH_LOOP_COUNT = 5
CRASH_LOOP_WINDOW = 600.0
# An engine that ran at least this long before crashing was stable: the backoff starts over.
ENGINE_STABLE_SECONDS = 60.0
UNRESPONSIVE_SECONDS = 30.0
PROBE_INTERVAL_SECONDS = 1.0
START_TIMEOUT_SECONDS = 60.0
EXIT_ACCOUNT_BUSY = 3
EXIT_RESTART = 75
OUTPUT_LIMIT_BYTES = 20 * 1024 * 1024
# Engine phases in which the account has open work (the node is needed): 09 section 1.
WORKING_PHASES = frozenset({"connecting", "syncing", "ready", "degraded", "draining"})
# Engines started together by ``start_all`` for accounts that had work build their first node this
# far apart: the nodes do not all load Nautilus and read the venues' instruments at the same moment.
ENGINE_START_SPACING_SECONDS = 10.0


def works(engine: dict[str, Any] | None) -> bool:
    """The engine's reported state means open work: a working phase, except a node that only idles
    (``ready`` with reason ``idle``: no work left, kept briefly for this account's next deployment)."""
    if not engine or engine.get("state") not in WORKING_PHASES:
        return False
    return not (engine.get("state") == "ready" and (engine.get("reason") or {}).get("code") == "idle")
HINT_FILE = "supervisor-state.json"


@dataclass
class EngineSlot:
    identity: AccountIdentity
    process: subprocess.Popen | None = None
    adopted: bool = False
    state: str = "stopped"          # starting | running | backoff | crash_loop | unresponsive | stopped
    crashes: deque = field(default_factory=deque)   # crash times within CRASH_LOOP_WINDOW
    unstable_crashes: int = 0                        # consecutive crashes after a short run
    next_start: float = 0.0
    started_at: float = 0.0
    lock_held_since: float | None = None
    engine: dict[str, Any] | None = None     # last engine state object (engine.state_changed)
    seq: int = 0
    client: TradingClient | None = None
    watcher: threading.Thread | None = None
    stop_watch: threading.Event = field(default_factory=threading.Event)
    restarting: bool = False
    # Liveness probe: at most one outstanding per engine, so a frozen engine (whose socket
    # accepts but never answers) cannot pile up blocked threads.
    probe: threading.Thread | None = None
    probe_result: bool | None = None
    last_probe: float = 0.0
    suspect_since: float | None = None   # a request to a running engine timed out
    work_hint: bool = False              # persisted work_open (supervisor-state.json)

    @property
    def key(self) -> str:
        return self.identity.key


def default_spawn(state_root: Path, key: str, runtime_id: str, first_node_delay: float = 0.0) -> subprocess.Popen:
    logs = account_directory(state_root, key) / "logs"
    logs.mkdir(parents=True, exist_ok=True, mode=0o700)
    output = logs / "engine-output.log"
    if output.exists() and output.stat().st_size > OUTPUT_LIMIT_BYTES:
        output.replace(output.with_suffix(".log.1"))
    options: dict[str, Any] = {}
    if os.name == "nt":  # pragma: no cover - Windows hosts
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    else:
        # Own session: a supervisor restart must not take the engines with it (07 section 2).
        options["start_new_session"] = True
    command = [sys.executable, "-B", "-m", "algorover.trading_engine", "--key", key, "--runtime-id", runtime_id]
    if first_node_delay > 0:
        command += ["--first-node-delay", f"{first_node_delay:g}"]
    with output.open("ab") as handle:
        return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.STDOUT, **options)


class EngineManager:
    def __init__(self, state_root: Path, environment: str, runtime_id: str, *,
                 spawn: Callable[..., subprocess.Popen] = default_spawn,
                 on_change: Callable[[], None] = lambda: None) -> None:
        self.state_root = state_root
        self.environment = environment
        self.runtime_id = runtime_id
        self._spawn = spawn
        self._on_change = on_change
        self._slots: dict[str, EngineSlot] = {}
        self._lock = threading.RLock()
        self.draining = False

    def slots(self) -> list[EngineSlot]:
        with self._lock:
            return list(self._slots.values())

    def slot(self, key: str) -> EngineSlot | None:
        with self._lock:
            return self._slots.get(key)

    def start_all(self) -> None:
        """Start every known account's engine; those that had work build their first node spaced apart."""
        waiting = 0
        for identity in list_accounts(self.state_root, self.environment):
            spaced = self._read_hint(identity.key) and lock_is_free(account_lock_path(account_directory(self.state_root, identity.key)))
            self.ensure(identity, first_node_delay=waiting * ENGINE_START_SPACING_SECONDS if spaced else 0.0)
            waiting += 1 if spaced else 0

    def ensure(self, identity: AccountIdentity, *, first_node_delay: float = 0.0) -> EngineSlot:
        """The slot of ``identity``, creating its account directory and engine on first use."""
        with self._lock:
            slot = self._slots.get(identity.key)
            if slot is not None:
                return slot
            write_account_identity(self.state_root, identity)
            slot = EngineSlot(identity, work_hint=self._read_hint(identity.key))
            self._slots[identity.key] = slot
        self._launch(slot, first_node_delay=first_node_delay)
        return slot

    def _lock_path(self, slot: EngineSlot) -> Path:
        return account_lock_path(account_directory(self.state_root, slot.key))

    def _launch(self, slot: EngineSlot, *, first_node_delay: float = 0.0) -> None:
        if self.draining:
            return
        if not lock_is_free(self._lock_path(slot)):
            # An engine from before a supervisor restart (07 section 2.1): adopt it once it answers.
            slot.process, slot.adopted = None, True
            slot.lock_held_since = slot.lock_held_since or time.monotonic()
            self._set_state(slot, "starting")
            return
        slot.adopted = False
        slot.lock_held_since = None
        # The delay is passed only when there is one: a restart after a crash builds its node at once.
        delay = {"first_node_delay": first_node_delay} if first_node_delay > 0 else {}
        slot.process = self._spawn(self.state_root, slot.key, self.runtime_id, **delay)
        slot.started_at = time.monotonic()
        self._set_state(slot, "starting")

    def _set_state(self, slot: EngineSlot, state: str) -> None:
        if slot.state != state:
            slot.state = state
            LOGGER.info("engine process %s", state, extra={"event": "tradingd.engine.state",
                                                          "params": {"trading_account_key": slot.key, "state": state}})
            self._on_change()

    def monitor_once(self) -> None:
        now = time.monotonic()
        for slot in self.slots():
            if slot.process is not None:
                code = slot.process.poll()
                if code is not None:
                    slot.process = None
                    self._exited(slot, code)
                    continue
            elif slot.adopted and slot.state in {"running", "starting", "unresponsive"}:
                if lock_is_free(self._lock_path(slot)):
                    self._exited(slot, None)
                    continue
            if slot.state == "backoff" and now >= slot.next_start:
                self._launch(slot)
            elif slot.state in {"starting", "unresponsive"}:
                self._check_started(slot, now)
            elif slot.state == "running" and slot.suspect_since is not None:
                self._check_suspect(slot, now)

    def _check_started(self, slot: EngineSlot, now: float) -> None:
        answered = self._probe(slot, now)
        if answered:
            slot.suspect_since = None
            self._set_state(slot, "running")
            self._watch(slot)
            return
        since = slot.lock_held_since if slot.adopted else slot.started_at
        if slot.adopted and since is not None and now - since > UNRESPONSIVE_SECONDS:
            self._set_state(slot, "unresponsive")
        elif not slot.adopted and now - slot.started_at > START_TIMEOUT_SECONDS:
            self._set_state(slot, "unresponsive")

    def _check_suspect(self, slot: EngineSlot, now: float) -> None:
        answered = self._probe(slot, now)
        if answered:
            slot.suspect_since = None
        elif now - slot.suspect_since > UNRESPONSIVE_SECONDS:
            self._set_state(slot, "unresponsive")

    def _probe(self, slot: EngineSlot, now: float) -> bool | None:
        """Result of the last finished handshake probe (None while none finished); starts a new
        probe when none is outstanding and the interval passed."""
        if slot.probe is not None and slot.probe.is_alive():
            return None
        result, slot.probe_result = slot.probe_result, None
        slot.probe = None
        if result:
            return True
        if now - slot.last_probe >= PROBE_INTERVAL_SECONDS:
            slot.last_probe = now

            def probe() -> None:
                slot.probe_result = self._handshake(slot)

            slot.probe = threading.Thread(target=probe, name=f"tradingd-probe-{slot.key[:10]}", daemon=True)
            slot.probe.start()
        return result

    def _handshake(self, slot: EngineSlot) -> bool:
        try:
            _engine_position(self.client(slot), slot.key)
            return True
        except (ProtocolError, FileNotFoundError, PermissionError):
            return False

    def _exited(self, slot: EngineSlot, code: int | None) -> None:
        adopted, slot.adopted = slot.adopted, False
        slot.stop_watch.set()
        if slot.client is not None:
            slot.client.close()
        if self.draining or slot.state == "stopped":
            self._set_state(slot, "stopped")
            return
        if code in (0, EXIT_RESTART) or slot.restarting:
            # Drained on request (engine.restart) or archive-and-rebind (04 section 2.5):
            # start again at once; this is not a crash.
            slot.restarting = False
            self._launch(slot)
            return
        if code == EXIT_ACCOUNT_BUSY:
            self._launch(slot)  # another engine holds the account: adopt it
            return
        now = time.monotonic()
        stable = adopted or now - slot.started_at >= ENGINE_STABLE_SECONDS
        slot.unstable_crashes = 0 if stable else slot.unstable_crashes + 1
        slot.crashes.append(now)
        while slot.crashes and now - slot.crashes[0] > CRASH_LOOP_WINDOW:
            slot.crashes.popleft()
        # Free memory at the exit: an engine the system ended for memory leaves no reason of its own.
        LOGGER.warning("engine exited unexpectedly", extra={"event": "tradingd.engine.exited", "params": {
            "trading_account_key": slot.key, "code": code, "unstable_crashes": slot.unstable_crashes,
            "available_memory_bytes": available_memory_bytes()}})
        if slot.unstable_crashes >= CRASH_LOOP_COUNT or len(slot.crashes) >= CRASH_LOOP_COUNT:
            self._set_state(slot, "crash_loop")
            return
        # The first unstable crash (and any crash after a stable run) waits RESTART_BACKOFF[0].
        delay = RESTART_BACKOFF[min(max(slot.unstable_crashes - 1, 0), len(RESTART_BACKOFF) - 1)]
        slot.next_start = now + delay
        self._set_state(slot, "backoff")

    def restart(self, key: str) -> None:
        """``engine.restart``: user-requested restart after a crash loop or failure."""
        slot = self.slot(key)
        if slot is None:
            raise ProtocolError("instance_not_found", "unknown trading account")
        slot.crashes.clear()
        slot.unstable_crashes = 0
        if slot.state == "running":
            slot.restarting = True  # relaunched when it exits (see _exited)
            try:
                self.client(slot).request("service.drain", idempotency_key=_key(), timeout=10)
            except ProtocolError:
                pass
            return
        if slot.state == "unresponsive":
            raise ProtocolError("engine_unavailable", "the engine does not respond; restart the trading service",
                                {"process": "unresponsive", "delivery": "not_sent"})
        self._launch(slot)

    def drain(self, timeout: float = 120.0) -> None:
        """Drain every engine and wait until each has released its account lock (11 section 1.3)."""
        self.draining = True

        def notify(slot: EngineSlot) -> None:
            try:
                self.client(slot).request("service.drain", idempotency_key=_key(), timeout=10)
            except ProtocolError:
                pass

        notices = [threading.Thread(target=notify, args=(slot,), name=f"tradingd-drain-{slot.key[:10]}", daemon=True)
                   for slot in self.slots() if slot.state in {"running", "starting", "unresponsive"}]
        for notice in notices:
            notice.start()
        for notice in notices:
            notice.join(15)
        deadline = time.monotonic() + timeout
        for slot in self.slots():
            while not lock_is_free(self._lock_path(slot)) and time.monotonic() < deadline:
                time.sleep(0.2)
            slot.stop_watch.set()
            if slot.process is not None:
                try:
                    slot.process.wait(max(0.1, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    LOGGER.error("engine did not exit after drain", extra={"params": {"trading_account_key": slot.key}})
            self._set_state(slot, "stopped")

    def client(self, slot: EngineSlot) -> TradingClient:
        if slot.client is None:
            address = engine_address(self.environment, slot.key, self.state_root)
            if transport_family() == "AF_UNIX":
                ensure_private_directory(Path(address).parent)
            slot.client = TradingClient(address, transport_family(), read_auth_token(self.state_root),
                                        environment=self.environment, client_name="tradingd",
                                        runtime_id=self.runtime_id)
        return slot.client

    def forward(self, key: str, name: str, arguments: dict[str, Any], idempotency_key: str | None) -> dict[str, Any]:
        slot = self.slot(key)
        if slot is None or slot.state != "running":
            raise ProtocolError("engine_unavailable", "", {"process": slot.state if slot else "absent",
                                                           "delivery": "not_sent"})
        try:
            return self.client(slot).request(name, trading_account_key=key, arguments=arguments,
                                             idempotency_key=idempotency_key, timeout=60)
        except ProtocolError as error:
            # trading_service_busy (all connections to the engine in use) passes through
            # unchanged: the engine answers, it is only busy, so it is not suspected.
            if error.code == "trading_service_unavailable":
                if slot.suspect_since is None:
                    slot.suspect_since = time.monotonic()  # verified by the monitor's probe
                delivery = error.parameters.get("delivery", "sent")  # unknown counts as sent
                raise ProtocolError("engine_unavailable", error.detail,
                                    {"process": slot.state, "delivery": delivery}) from error
            raise

    def logs_tail(self, key: str, arguments: dict[str, Any]) -> dict[str, Any]:
        from algorover.trading_engine.logs import query  # a file reader only (no Nautilus, no journal)

        instance_id = arguments.get("instance_id")
        return query(account_directory(self.state_root, key), arguments,
                     match=(str(instance_id),) if instance_id else ())

    def wait_running(self, slot: EngineSlot, timeout: float = START_TIMEOUT_SECONDS) -> None:
        deadline = time.monotonic() + timeout
        while slot.state != "running" and time.monotonic() < deadline:
            if slot.state in {"crash_loop", "unresponsive", "stopped"}:
                break
            time.sleep(0.1)
        if slot.state != "running":
            raise ProtocolError("engine_unavailable", "", {"process": slot.state, "delivery": "not_sent"})

    def _watch(self, slot: EngineSlot) -> None:
        """Track the engine's state object (for power and ``service.status``); one watcher per
        engine run (an engine answering again after ``unresponsive`` keeps its watcher)."""
        if slot.watcher is not None and slot.watcher.is_alive() and not slot.stop_watch.is_set():
            return
        slot.stop_watch = threading.Event()
        stop = slot.stop_watch

        def watch() -> None:
            watcher = TradingClient(engine_address(self.environment, slot.key, self.state_root), transport_family(),
                                    read_auth_token(self.state_root), environment=self.environment,
                                    client_name="tradingd-watch", runtime_id=self.runtime_id)
            while not stop.is_set():
                try:
                    position = _engine_position(watcher, slot.key)
                    self._engine_changed(slot, position["engine"], position["seq"])
                    watcher.subscribe({slot.key: slot.seq}, lambda message: self._on_engine_message(slot, message), stop)
                except ProtocolError:
                    pass
                stop.wait(1.0)
            watcher.close()

        slot.watcher = threading.Thread(target=watch, name=f"tradingd-watch-{slot.key[:10]}", daemon=True)
        slot.watcher.start()

    def _on_engine_message(self, slot: EngineSlot, message: dict[str, Any]) -> None:
        if message.get("type") != "event":
            return
        slot.seq = max(slot.seq, int(message["seq"]))
        if message["event_type"] == "engine.state_changed":
            self._engine_changed(slot, message["payload"], slot.seq)

    def _engine_changed(self, slot: EngineSlot, engine: dict[str, Any], seq: int) -> None:
        slot.seq = max(slot.seq, int(seq))
        if engine != slot.engine:
            slot.engine = engine
            work = works(engine)
            if work != slot.work_hint:
                slot.work_hint = work
                self._write_hint(slot.key, work, engine.get("state"))
            self._on_change()

    def has_work(self, slot: EngineSlot) -> bool:
        """The account has open work: its engine's last reported phase, or before any report the
        persisted hint. A crashed or restarting engine keeps its work (P18)."""
        if slot.state == "stopped":
            return False
        if works(slot.engine):
            return True
        return slot.state != "running" and slot.engine is None and slot.work_hint

    def work_open(self) -> bool:
        return any(self.has_work(slot) for slot in self.slots() if slot.state != "stopped")

    def _hint_path(self, key: str) -> Path:
        return account_directory(self.state_root, key) / HINT_FILE

    def _read_hint(self, key: str) -> bool:
        try:
            return json.loads(self._hint_path(key).read_text()).get("work_open") is True
        except (OSError, ValueError, AttributeError):
            return False

    def _write_hint(self, key: str, work_open: bool, phase: str | None) -> None:
        """Persist whether the account has open work, for the next supervisor (atomic, 0600)."""
        path = self._hint_path(key)
        temporary = path.with_name(f".{HINT_FILE}.{os.getpid()}.{threading.get_ident()}.tmp")
        data = json.dumps({"work_open": work_open, "phase": phase, "updated_at": now_iso()}).encode()
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(descriptor, data)
            finally:
                os.close(descriptor)
            os.replace(temporary, path)
        except OSError:
            LOGGER.warning("could not persist the account work hint", exc_info=True,
                           extra={"event": "tradingd.engine.hint_failed", "params": {"trading_account_key": key}})


def _key() -> str:
    return "tradingd-" + secrets.token_hex(12)


def _engine_position(client: TradingClient, key: str) -> dict[str, Any]:
    """The engine's state object and event sequence (``engine.get``, protocol 1.9): cheap whatever
    the account's instance history. An engine of the previous release still running after a drain
    that timed out (adopted by this supervisor) does not know ``engine.get``; its snapshot carries
    the same two fields."""
    try:
        return client.request("engine.get", trading_account_key=key, timeout=5)
    except ProtocolError as error:
        if error.code != "unknown_request":
            raise
    return client.request("state.snapshot", trading_account_key=key, timeout=5)
