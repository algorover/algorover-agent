"""Trading events for one browser connection (docs/architecture/design/10 section 7, D23).

Each SSE connection subscribes to the trading service for the accounts in its cursor.
Only accounts of the signed-in user are relayed; service events are reduced to that
user's engines. A slow client gets ``resync`` and is disconnected (the page reloads its
snapshot); an unavailable trading service is reported and retried every 5 seconds.
"""

from __future__ import annotations

from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Thread
import time
from typing import Any, Callable

from algorover_core.trading.accounts import read_account_identity
from algorover_core.trading.endpoints import read_auth_token, supervisor_address, transport_family
from algorover_core.trading.protocol import ProtocolError
from algorover_core.trading.transport import TradingClient

HEARTBEAT_SECONDS = 15.0
# How often the relay loop notices ``closed`` (the browser went away) between events.
WAKE_SECONDS = 1.0
RETRY_SECONDS = 5.0
QUEUE_LIMIT = 1024

Emit = Callable[[str, dict[str, Any] | None], bool]


class TradingEvents:
    def __init__(self, state_root: Path, environment: str, runtime_id: str, *,
                 heartbeat: float = HEARTBEAT_SECONDS, retry: float = RETRY_SECONDS) -> None:
        self.state_root = state_root
        self.environment = environment
        self.runtime_id = runtime_id
        self.heartbeat = heartbeat
        self.retry = retry

    def owned(self, account_ref: str, cursor: dict[str, int]) -> dict[str, int]:
        """The part of ``cursor`` whose trading accounts belong to ``account_ref``."""
        owned = {}
        for key, seq in cursor.items():
            try:
                identity = read_account_identity(self.state_root, key)
            except (OSError, ValueError, KeyError):
                continue
            if identity.account_ref == account_ref and identity.environment == self.environment:
                owned[key] = seq
        return owned

    def stream(self, account_ref: str, cursor: dict[str, int], emit: Emit, still_signed_in: Callable[[], bool],
               closed: Event) -> None:
        """Relay events until the client goes away, signs out, or falls behind."""
        queue: Queue[tuple[str, dict[str, Any] | None]] = Queue(QUEUE_LIMIT)
        position = dict(self.owned(account_ref, cursor))
        stop = Event()
        overflow = Event()

        def deliver(kind: str, value: dict[str, Any] | None) -> None:
            try:
                queue.put_nowait((kind, value))
            except Full:
                overflow.set()
                stop.set()

        def relay(message: dict[str, Any]) -> None:
            kind = message.get("type")
            if kind == "event" and message.get("trading_account_key") in position:
                position[message["trading_account_key"]] = max(position[message["trading_account_key"]],
                                                               int(message["seq"]))
                deliver("trading.event", message)
            elif kind == "resync" and message.get("trading_account_key") in position:
                if isinstance(message.get("last_seq"), int):
                    position[message["trading_account_key"]] = message["last_seq"]
                deliver("trading.resync", message)
            elif kind == "service_event":
                payload = dict(message.get("payload") or {})
                if isinstance(payload.get("engines"), list):
                    payload["engines"] = [engine for engine in payload["engines"]
                                          if isinstance(engine, dict) and engine.get("account_ref") == account_ref]
                deliver("trading.service", {**message, "payload": payload})

        def subscribe() -> None:
            while not stop.is_set():
                client = None
                try:
                    client = TradingClient(supervisor_address(self.environment, self.state_root), transport_family(),
                                           read_auth_token(self.state_root), environment=self.environment,
                                           client_name="host-browser", runtime_id=self.runtime_id)
                    client.subscribe(dict(position), relay, stop)
                except (ProtocolError, OSError):
                    pass
                finally:
                    if client is not None:
                        client.close()
                if not stop.is_set():
                    deliver("trading.service_unavailable", None)
                    stop.wait(self.retry)

        worker = Thread(target=subscribe, name="algorover-browser-events", daemon=True)
        worker.start()
        last_sent = time.monotonic()
        try:
            while not closed.is_set():
                if overflow.is_set():
                    emit("trading.resync", {"reason": "client_too_slow"})
                    return
                try:
                    kind, value = queue.get(timeout=min(WAKE_SECONDS, self.heartbeat))
                except Empty:
                    if time.monotonic() - last_sent < self.heartbeat:
                        continue
                    if not emit("heartbeat", None) or not still_signed_in():
                        return
                    last_sent = time.monotonic()
                    continue
                if not emit(kind, value):
                    return
                last_sent = time.monotonic()
        finally:
            stop.set()
