"""Trading service supervisor: the protocol endpoint the Host connects to (05 section 4.7).

Service requests are answered here; account requests are forwarded to the account's
engine; subscriptions relay each engine's event stream and add service events. The
supervisor never reads or writes an engine journal.
"""

from __future__ import annotations

import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable

from algorover.platform.memory import available_memory_bytes, memory_low
from algorover_core.trading import protocol
from algorover_core.trading.accounts import (
    AccountIdentity, service_directory, trading_account_key, upgrade_hold_path,
)
from algorover_core.trading.endpoints import (
    engine_address, ensure_auth_token, ensure_private_directory, read_auth_token, supervisor_address, transport_family,
)
from algorover_core.trading.locks import FileLock
from algorover_core.trading.protocol import ProtocolError
from algorover_core.trading.states import ENGINE_STATES, action, now_iso, state_object
from algorover_core.trading.transport import Session, TradingClient, TransportServer

from algorover.tradingd.power.inhibitor import INACTIVE, PowerState, SleepInhibitor, create_inhibitor
from algorover.tradingd.power.suspend_detector import SuspendDetector
from algorover.tradingd.settings import Settings
from algorover.tradingd.supervisor import EngineManager, EngineSlot, _key

LOGGER = logging.getLogger("algorover.tradingd")
MONITOR_SECONDS = 0.5
MAX_INSTANCES_PER_ACCOUNT = 1
# How often this computer's free memory is read for the low-memory warning (ADR 0032).
MEMORY_SAMPLE_SECONDS = 30.0
# Files of the node permit of earlier releases (one trading account at a time); nothing reads them.
_RETIRED_FILES = ("node-permit.lock", "node-permit.holder", "node-permit.wanted")
# How long an account request waits for a starting or restarting engine: below the Host's
# command timeout (15 s), so a request that was never forwarded is answered as not sent
# instead of timing out on the Host as "sent, outcome unknown".
ENGINE_WAIT_SECONDS = 10.0
_EMPTY_PAGE = {"items": [], "has_more": False, "offset": 0}


class TradingService:
    def __init__(self, state_root: Path, environment: str, runtime_id: str, *,
                 manager: EngineManager | None = None, inhibitor: SleepInhibitor | None = None,
                 detector_clocks: Any = None,
                 memory_reader: Callable[[], int | None] = available_memory_bytes) -> None:
        self.state_root = state_root
        self.environment = environment
        self.runtime_id = runtime_id
        self.settings = Settings(state_root)
        self.manager = manager or EngineManager(state_root, environment, runtime_id)
        self.manager._on_change = self._changed
        self.inhibitor = inhibitor or create_inhibitor()
        self.power: PowerState = INACTIVE
        # This computer's free memory as last sampled; ``low`` only asks clients to warn (nothing is refused).
        self.memory: dict[str, Any] = {"available_bytes": None, "low": False}
        self._memory_reader = memory_reader
        self._memory_sampled_at = float("-inf")
        self.detector = SuspendDetector(self._resumed_from_suspend, clocks=detector_clocks)
        self.state = "starting"
        self.degraded_reasons: list[dict[str, Any]] = []
        self._stop = threading.Event()
        self._listeners: set[Callable[[dict[str, Any]], None]] = set()
        self._listeners_lock = threading.Lock()
        self._power_lock = threading.Lock()
        self.server: TransportServer | None = None
        self.lock = FileLock(service_directory(state_root) / "supervisor.lock")

    def run(self) -> int:
        """Serve until drained. Exit code 0 also when another supervisor already runs (11 section 1.2)."""
        if not self.lock.acquire():
            LOGGER.info("trading service already running")
            return 0
        try:
            ensure_auth_token(self.state_root)
            for name in _RETIRED_FILES:
                try:
                    (service_directory(self.state_root) / name).unlink(missing_ok=True)
                except OSError:
                    pass  # still held by an engine of the previous release that outlived its drain
            address = supervisor_address(self.environment, self.state_root)
            if transport_family() == "AF_UNIX":
                ensure_private_directory(Path(address).parent)
            self.server = TransportServer(address, transport_family(), read_auth_token(self.state_root),
                                          SupervisorHandler(self), environment=self.environment)
            self.server.start()
            self.manager.start_all()
            self.detector.start()
            self._set_state("running")
            while not self._stop.is_set():
                self.manager.monitor_once()
                self._update_power()
                self._update_memory()
                self._stop.wait(MONITOR_SECONDS)
            return 0
        finally:
            self.detector.stop()
            with self._power_lock:
                self.inhibitor.release()
            if self.server is not None:
                self.server.close()
            self.lock.release()

    def drain(self, *, hold: str | None = None) -> None:
        """``service.drain``: every engine drains (desired states kept), then the supervisor exits."""
        if hold == "upgrade":
            path = upgrade_hold_path(self.state_root)
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.write_text(now_iso())
        self._set_state("stopping")
        self.manager.drain()
        self._stop.set()

    def resume_after_upgrade(self) -> None:
        upgrade_hold_path(self.state_root).unlink(missing_ok=True)

    def _set_state(self, state: str, reasons: list[dict[str, Any]] | None = None) -> None:
        reasons = reasons or []
        if (state, reasons) != (self.state, self.degraded_reasons):
            self.state, self.degraded_reasons = state, reasons
            self._broadcast("service.state_changed", self.status())

    def _degraded_reasons(self) -> list[dict[str, Any]]:
        reasons: list[dict[str, Any]] = []
        if self.power.inhibit in {"partial", "unavailable"}:
            reasons.append({"code": f"sleep_prevention_{self.power.inhibit}"})
        reasons.extend({"code": f"engine_{slot.state}", "trading_account_key": slot.key}
                       for slot in self.manager.slots() if slot.state in {"crash_loop", "unresponsive"})
        return reasons

    def _changed(self) -> None:
        if self.state in {"running", "degraded"}:
            reasons = self._degraded_reasons()
            self._set_state("degraded" if reasons else "running", reasons)
        self._broadcast("service.engine_changed", {"engines": self.engines_view()})

    def _update_power(self) -> None:
        with self._power_lock:
            wanted = self.settings.get()["prevent_sleep"] and self.manager.work_open()
            if wanted:
                state = self.inhibitor.acquire("AlgoRover trading is running")
                state = self.inhibitor.state() if state.inhibit in {"active", "partial"} else state
            else:
                state = self.inhibitor.release() if self.power.inhibit != "inactive" else INACTIVE
            if state != self.power:
                self.power = state
                self._broadcast("service.power_changed", state.to_dict())
                self._changed()

    def _update_memory(self) -> None:
        now = time.monotonic()
        if now - self._memory_sampled_at < MEMORY_SAMPLE_SECONDS:
            return
        self._memory_sampled_at = now
        available = self._memory_reader()
        low = memory_low(available, bool(self.memory["low"]))
        changed = low != self.memory["low"]
        self.memory = {"available_bytes": available, "low": low}
        if changed:
            LOGGER.warning("free memory is low" if low else "free memory recovered",
                           extra={"event": "tradingd.memory.low" if low else "tradingd.memory.recovered",
                                  "params": {"available_bytes": available}})
        if changed or low:  # while low, every sample goes out so the warning shows the current figure
            self._broadcast("service.memory_changed", dict(self.memory))

    def _resumed_from_suspend(self, gap: float) -> None:
        LOGGER.warning("resumed from suspend", extra={"event": "tradingd.power.resumed", "params": {"seconds": round(gap)}})
        for slot in self.manager.slots():
            if slot.state == "running":
                try:
                    self.manager.client(slot).request("power.resumed", idempotency_key=_key(), timeout=10)
                except ProtocolError:
                    pass

    def add_listener(self, listener: Callable[[dict[str, Any]], None]) -> None:
        with self._listeners_lock:
            self._listeners.add(listener)

    def remove_listener(self, listener: Callable[[dict[str, Any]], None]) -> None:
        with self._listeners_lock:
            self._listeners.discard(listener)

    def _broadcast(self, event_type: str, payload: dict[str, Any]) -> None:
        message = protocol.service_event(event_type, now_iso(), payload)
        with self._listeners_lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(message)
            except Exception:  # noqa: BLE001 - a broken subscriber must not affect others
                self.remove_listener(listener)

    def engines_view(self) -> list[dict[str, Any]]:
        views = []
        for slot in self.manager.slots():
            actions = []
            if slot.state == "crash_loop":
                actions = [action("restart_engine", "trading.engine.restart", {"trading_account_key": slot.key},
                                  requires_confirmation=True),
                           action("view_diagnostics", "diagnostics.failure.list")]
            elif slot.state == "unresponsive":
                # A frozen engine is never killed by the supervisor (its orders may be in
                # flight); restarting the service stops it by its command line (11 section 1.3).
                actions = [action("restart_trading_service", "trading.service.restart", requires_confirmation=True),
                           action("view_diagnostics", "diagnostics.failure.list")]
            views.append({"trading_account_key": slot.key, "account_ref": slot.identity.account_ref,
                          "venue": slot.identity.venue, "mode": slot.identity.mode, "process": slot.state,
                          "engine": slot.engine, "actions": actions})
        return views

    def status(self) -> dict[str, Any]:
        return {"state": self.state, "degraded_reasons": [dict(reason) for reason in self.degraded_reasons],
                "environment": self.environment, "runtime_id": self.runtime_id,
                "power": self.power.to_dict(), "settings": self.settings.get(), "memory": dict(self.memory),
                "upgrade_pending": upgrade_hold_path(self.state_root).exists(), "work_open": self.manager.work_open(),
                "engines": self.engines_view()}


class SupervisorHandler:
    def __init__(self, service: TradingService) -> None:
        self.service = service

    def welcome(self, session: Session) -> dict[str, Any]:
        return protocol.welcome(
            environment=self.service.environment, runtime_id=self.service.runtime_id, read_only=session.read_only,
            capabilities={"max_instances_per_account": MAX_INSTANCES_PER_ACCOUNT},
            service={"state": self.service.state})

    def handle_request(self, session: Session, message: dict[str, Any]) -> dict[str, Any]:
        service = self.service
        name, arguments = message["name"], message["arguments"]
        if name == "service.status":
            return service.status()
        if name == "settings.get":
            return service.settings.get()
        if name == "settings.set":
            values = service.settings.update(arguments)
            service._update_power()
            return values
        if name == "service.drain":
            hold = arguments.get("hold")
            if hold not in (None, "upgrade"):
                raise ProtocolError("arguments_invalid", "hold must be 'upgrade' when given")
            threading.Thread(target=service.drain, kwargs={"hold": hold}, name="tradingd-drain", daemon=True).start()
            return {"draining": True}
        if name == "service.resume_after_upgrade":
            service.resume_after_upgrade()
            return {"resumed": True}
        if name == "engine.restart":
            service.manager.restart(message["trading_account_key"])
            return {"restarting": True}
        if name == "power.resumed":
            raise ProtocolError("unknown_request", name)  # supervisor -> engine only
        return self._forward_account_request(message)

    def _forward_account_request(self, message: dict[str, Any]) -> dict[str, Any]:
        manager = self.service.manager
        key, name, arguments = message["trading_account_key"], message["name"], message["arguments"]
        slot = manager.slot(key)
        if slot is None:
            if name == "instance.prepare":
                slot = self._create_account(key, arguments)
                manager.wait_running(slot)
            else:
                return _absent_account(key, name)
        if name == "logs.tail" and slot.state != "running":
            return manager.logs_tail(key, arguments)
        if slot.state in {"starting", "backoff"}:
            manager.wait_running(slot, timeout=ENGINE_WAIT_SECONDS)
        return manager.forward(key, name, arguments, message["idempotency_key"])

    def _create_account(self, key: str, arguments: dict[str, Any]) -> EngineSlot:
        """First use of a trading account (05 section 4.7): the key must match its identity."""
        try:
            identity = AccountIdentity(self.service.environment, str(arguments.get("account_ref", "")),
                                       str(arguments.get("venue", "")).upper(), str(arguments.get("mode", "")))
            derived = trading_account_key(identity.environment, identity.account_ref, identity.venue, identity.mode)
        except ValueError as error:
            raise ProtocolError("arguments_invalid", str(error)) from error
        if derived != key:
            raise ProtocolError("arguments_invalid", "trading_account_key does not match account_ref, venue and mode")
        return self.service.manager.ensure(identity)

    def handle_subscribe(self, session: Session, message: dict[str, Any],
                         send: Callable[[dict[str, Any]], None]) -> None:
        """Relay each requested account's event stream and push service events (05 section 4.3)."""
        service = self.service
        service.add_listener(send)
        relays = [threading.Thread(target=self._relay, args=(session, key, int(since), send),
                                   name=f"tradingd-relay-{key[:10]}", daemon=True)
                  for key, since in message["accounts"].items()]
        for relay in relays:
            relay.start()
        try:
            send(protocol.service_event("service.state_changed", now_iso(), service.status()))
            session.closed.wait()
        finally:
            service.remove_listener(send)

    def _relay(self, session: Session, key: str, since: int, send: Callable[[dict[str, Any]], None]) -> None:
        service = self.service
        position = {"seq": since}

        def forward(message: dict[str, Any]) -> None:
            if message.get("type") == "event":
                position["seq"] = max(position["seq"], int(message["seq"]))
            elif message.get("type") == "resync" and isinstance(message.get("last_seq"), int):
                position["seq"] = message["last_seq"]  # the engine's journal restarted or was pruned
            send(message)

        while not session.closed.is_set() and not service._stop.is_set():
            slot = service.manager.slot(key)
            if slot is None or slot.state != "running":
                session.closed.wait(1.0)
                continue
            client = TradingClient(engine_address(service.environment, key, service.state_root), transport_family(),
                                   read_auth_token(service.state_root), environment=service.environment,
                                   client_name="tradingd-relay", runtime_id=service.runtime_id)
            try:
                client.subscribe({key: position["seq"]}, forward, session.closed)
            except ProtocolError:
                pass
            except OSError:
                return  # the Host connection is gone
            finally:
                client.close()
            session.closed.wait(1.0)


def _absent_account(key: str, name: str) -> dict[str, Any]:
    """Answers for a trading account that has never been used (no engine, no journal)."""
    if name == "state.snapshot":
        return {"trading_account_key": key, "engine": state_object("standby", ENGINE_STATES), "instances": [],
                "exposures": [], "open_intents": [], "seq": 0}
    if name == "engine.get":
        return {"engine": state_object("standby", ENGINE_STATES), "seq": 0}
    if name in {"orders.list", "fills.list", "positions.list"}:
        return dict(_EMPTY_PAGE)
    if name == "events.list":
        return {"resync": False, "events": [], "last_seq": 0, "has_more": False}
    if name == "command.get":
        raise ProtocolError("command_not_found")
    if name == "prepared.get":
        raise ProtocolError("prepared_intent_not_found", "this trading account has prepared nothing")
    raise ProtocolError("instance_not_found", "this trading account has no instances")
