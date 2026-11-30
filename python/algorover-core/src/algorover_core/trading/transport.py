"""Local transport for the trading protocol (decision D7, docs/architecture/design/05 section 4).

Built on ``multiprocessing.connection``: a Unix socket on macOS and Linux, a named pipe
on Windows, and ``127.0.0.1`` TCP on Linux when ``socket(AF_UNIX)`` returns EPERM.
Length-prefixed frames and an HMAC challenge with the shared auth token run before any
byte of protocol traffic. Each connection starts with ``hello``/``welcome``;
a request connection then carries one request at a time, and a subscription
connection carries one ``subscribe`` followed by a stream of events.

The server authenticates on the connection's own thread, never in the accept loop:
the challenge and the ``hello`` must complete within ``HELLO_TIMEOUT_SECONDS`` or the
connection is dropped, so a silent or stalled client cannot block other clients.

Every client-side failure says whether the request reached the service
(``parameters.delivery``): ``not_sent`` (nothing was sent, no effect) or ``sent``
(the request was sent and no reply arrived; a command's outcome is unknown).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import itertools
import logging
from multiprocessing.connection import (
    AuthenticationError, Client, Connection, Listener, answer_challenge, deliver_challenge,
)
import os
from pathlib import Path
import re
import socket
import stat
from threading import BoundedSemaphore, Event, Lock, Thread, Timer
import time
from typing import Any, Callable, Protocol

from algorover_core.trading import protocol
from algorover_core.trading.endpoints import publish_tcp_port, read_tcp_port, remove_tcp_port
from algorover_core.trading.protocol import ProtocolError

LOGGER = logging.getLogger("algorover.trading.transport")
_PREPARE_DETAIL_LIMIT = 300
# A strategy slug or version written into the prepare refusal line. Anything else is left out.
_IDENTITY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,99}")
HELLO_TIMEOUT_SECONDS = 5.0
POLL_SECONDS = 0.5
# Request connections one client keeps: a slow request (a deployment being prepared) holds
# one of them while the others keep answering the page.
POOL_SIZE = 4
# Connections the listener queues until the accept loop takes them. ``Listener`` defaults to 1: a
# client opening several connections at once (one per trading account it reads) then has some
# refused on macOS, where a full queue refuses instead of waiting.
LISTEN_BACKLOG = 64
NOT_SENT = {"delivery": "not_sent"}
SENT = {"delivery": "sent"}


@dataclass(eq=False)
class Session:
    """What the server knows about one authenticated connection."""

    client: str
    environment: str
    major: int
    minor: int
    runtime_id: str
    read_only: bool
    closed: Event = field(default_factory=Event)


class Handler(Protocol):
    def welcome(self, session: Session) -> dict[str, Any]: ...

    def handle_request(self, session: Session, message: dict[str, Any]) -> dict[str, Any]: ...

    def handle_subscribe(self, session: Session, message: dict[str, Any],
                         send: Callable[[dict[str, Any]], None]) -> None: ...


class TransportServer:
    """Accept authenticated connections and dispatch them to ``handler``."""

    def __init__(self, address: str, family: str, authkey: bytes, handler: Handler, *,
                 environment: str, max_connections: int = 64) -> None:
        self.address = address
        self.family = family
        self._authkey = authkey
        self._handler = handler
        self._environment = environment
        self._max_connections = max_connections
        self._listener: Listener | None = None
        self._bound: str | tuple[str, int] | None = None
        self._closing = Event()
        self._connections: set[Connection] = set()
        self._sessions: set[Session] = set()
        self._lock = Lock()
        self._accept_thread: Thread | None = None

    def start(self) -> None:
        if self.family == "AF_UNIX":
            path = Path(self.address)
            # The caller holds the service lock, so an existing socket file is stale.
            if path.exists() or path.is_symlink():
                if path.is_symlink() or not stat.S_ISSOCK(path.lstat().st_mode):
                    raise PermissionError(f"refusing to replace non-socket {path}")
                path.unlink()
            # No authkey here: Listener.accept() would run the challenge on the accept thread,
            # where one silent client blocks every other one. _serve authenticates instead.
            self._listener = Listener(self.address, family=self.family, backlog=LISTEN_BACKLOG, authkey=None)
            os.chmod(self.address, 0o600)
            self._bound = self.address
        elif self.family == "AF_INET":
            path = Path(self.address)
            if path.is_symlink():
                raise PermissionError(f"refusing symlinked tcp port file {path}")
            if path.exists():
                if not path.is_file():
                    raise PermissionError(f"refusing to replace non-file {path}")
                path.unlink()
            self._listener = Listener(("127.0.0.1", 0), family="AF_INET", backlog=LISTEN_BACKLOG, authkey=None)
            bound = self._listener.address
            if not (isinstance(bound, tuple) and bound[0] == "127.0.0.1"):
                self._listener.close()
                self._listener = None
                raise OSError(f"tcp listener bound {bound}, expected 127.0.0.1")
            try:
                publish_tcp_port(path, int(bound[1]))
            except BaseException:
                self._listener.close()
                self._listener = None
                raise
            self._bound = ("127.0.0.1", int(bound[1]))
        else:
            self._listener = Listener(self.address, family=self.family, authkey=None)
            self._bound = self.address
        self._accept_thread = Thread(target=self._accept_loop, name="algorover-trading-accept", daemon=True)
        self._accept_thread.start()

    def close(self) -> None:
        first = not self._closing.is_set()
        self._closing.set()
        if first and self.family == "AF_INET":
            remove_tcp_port(Path(self.address))
        with self._lock:
            connections = list(self._connections)
            sessions = list(self._sessions)
        for session in sessions:
            session.closed.set()
        for connection in connections:
            try:
                connection.close()
            except OSError:
                pass
        if self._accept_thread is not None and self._accept_thread.is_alive():
            # Closing a listener does not wake a thread blocked in accept() on every
            # platform; connect once so the accept loop observes ``_closing``.
            try:
                if self._bound is not None:
                    Client(self._bound, family=self.family, authkey=self._authkey).close()
            except (OSError, EOFError, AuthenticationError):
                pass
            self._accept_thread.join(timeout=2)
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass

    def _accept_loop(self) -> None:
        assert self._listener is not None
        while not self._closing.is_set():
            try:
                connection = self._listener.accept()
            except (OSError, EOFError):
                if self._closing.is_set():
                    return
                continue
            if self._closing.is_set():
                connection.close()
                return
            with self._lock:
                if len(self._connections) >= self._max_connections:
                    connection.close()
                    continue
                self._connections.add(connection)
            Thread(target=self._serve, args=(connection,), name="algorover-trading-conn", daemon=True).start()

    def _serve(self, connection: Connection) -> None:
        session: Session | None = None
        try:
            deadline = time.monotonic() + HELLO_TIMEOUT_SECONDS
            watchdog = _Watchdog(connection, HELLO_TIMEOUT_SECONDS) if os.name != "nt" else None
            try:
                if self._authenticate(connection, deadline):
                    session = self._handshake(connection, deadline)
            finally:
                if watchdog is not None:
                    watchdog.cancel()
            if session is None:
                return
            with self._lock:
                self._sessions.add(session)
            while not self._closing.is_set():
                if not connection.poll(POLL_SECONDS):
                    continue
                message = protocol.decode(connection.recv_bytes(protocol.MAX_MESSAGE_BYTES))
                if message.get("type") == "subscribe":
                    self._subscribe(connection, session, message)
                    return
                connection.send_bytes(protocol.encode(self._dispatch(session, message)))
        except (EOFError, OSError, ProtocolError):
            pass
        except Exception:  # noqa: BLE001 - never lose a connection failure silently
            LOGGER.exception("trading connection failed", extra={"event": "trading.connection.failed"})
        finally:
            if session is not None:
                session.closed.set()
                with self._lock:
                    self._sessions.discard(session)
            with self._lock:
                self._connections.discard(connection)
            try:
                connection.close()
            except OSError:
                pass

    def _authenticate(self, connection: Connection, deadline: float) -> bool:
        """The HMAC challenge in both directions (what ``Listener.accept`` does), bounded by ``deadline``."""
        bounded = _DeadlineConnection(connection, deadline)
        try:
            deliver_challenge(bounded, self._authkey)
            answer_challenge(bounded, self._authkey)
            return True
        except AuthenticationError:
            LOGGER.warning("rejected an unauthenticated trading connection",
                           extra={"event": "trading.connection.unauthenticated"})
        except TimeoutError:
            LOGGER.warning("a trading connection did not authenticate in time",
                           extra={"event": "trading.connection.handshake_timeout"})
        return False

    def _handshake(self, connection: Connection, deadline: float) -> Session | None:
        if not connection.poll(max(0.0, deadline - time.monotonic())):
            return None
        try:
            hello = protocol.validate(protocol.decode(connection.recv_bytes(protocol.MAX_MESSAGE_BYTES)))
            if hello["type"] != "hello":
                raise ProtocolError("protocol_invalid_message", "expected hello")
            if hello["environment"] != self._environment:
                raise ProtocolError("environment_mismatch", f"service environment is {self._environment}")
        except ProtocolError as error:
            connection.send_bytes(protocol.encode(protocol.refused(error.code, error.detail)))
            return None
        session = Session(
            client=hello["client"], environment=hello["environment"], major=hello["major"], minor=hello["minor"],
            runtime_id=hello["runtime_id"], read_only=hello["major"] != protocol.PROTOCOL_MAJOR,
        )
        connection.send_bytes(protocol.encode(self._handler.welcome(session)))
        return session

    def _dispatch(self, session: Session, message: dict[str, Any]) -> dict[str, Any]:
        request_id = message.get("id") if isinstance(message.get("id"), str) else "invalid"
        try:
            protocol.validate(message)
            if message["type"] != "request":
                raise ProtocolError("protocol_invalid_message", "expected request")
            if session.read_only and message["name"] not in protocol.READ_ONLY_ALLOWED:
                raise ProtocolError("read_only_connection", "protocol major version differs")
            return protocol.response_ok(request_id, self._handler.handle_request(session, message))
        except ProtocolError as error:
            if message.get("name") == "instance.prepare":
                _log_prepare_refusal(request_id, error, message.get("arguments"))
            return protocol.response_error(request_id, error)
        except Exception:  # noqa: BLE001 - one failed request must not end the connection
            LOGGER.exception("trading request failed", extra={"event": "trading.request.failed"})
            return protocol.response_error(request_id, ProtocolError("internal_error"))

    def _subscribe(self, connection: Connection, session: Session, message: dict[str, Any]) -> None:
        protocol.validate(message)
        send_lock = Lock()

        def send(value: dict[str, Any]) -> None:
            try:
                with send_lock:
                    connection.send_bytes(protocol.encode(value))
            except OSError:
                session.closed.set()  # the subscriber is gone
                raise

        def run() -> None:
            try:
                self._handler.handle_subscribe(session, message, send)
            except (OSError, EOFError, ProtocolError):
                pass
            except Exception:  # noqa: BLE001 - never lose a subscription failure silently
                LOGGER.exception("trading subscription failed", extra={"event": "trading.subscription.failed"})
            finally:
                session.closed.set()

        worker = Thread(target=run, name="algorover-trading-subscription", daemon=True)
        worker.start()
        # A subscriber sends nothing after ``subscribe``: anything readable means it closed the connection.
        while not session.closed.is_set() and not self._closing.is_set():
            try:
                if connection.poll(POLL_SECONDS):
                    break
            except (OSError, EOFError):
                break
        session.closed.set()
        worker.join(POLL_SECONDS * 4)


def _log_prepare_refusal(request_id: str, error: ProtocolError, arguments: Any = None) -> None:
    """Record a refused ``instance.prepare`` where failure diagnostics can read it.

    A prepare refusal does not fail the engine or create an instance, so it is absent
    from those subjects. The engine log line is an ERROR with the protocol code and, when
    the request named one, the strategy it was preparing; the venue, mode and capability
    of the refusal stay in its parameters.
    """
    detail = " ".join(error.detail.split())[:_PREPARE_DETAIL_LIMIT]
    strategy = _prepare_strategy(arguments)
    params: dict[str, Any] = {"code": error.code, "detail": detail}
    if strategy:
        params["strategy"] = strategy
    for key in ("venue", "mode", "capability"):
        value = error.parameters.get(key)
        if isinstance(value, str) and value:
            params[key] = value
    LOGGER.error(
        "trading.instance.prepare_failed code=%s request_id=%s" + (" strategy=%s" if strategy else ""),
        error.code,
        request_id,
        *((strategy,) if strategy else ()),
        extra={
            "event": "trading.instance.prepare_failed",
            "request_id": request_id,
            "params": params,
        },
    )


def _prepare_strategy(arguments: Any) -> str:
    """``slug@version`` from prepare arguments, or empty when the request did not carry a usable one."""
    if not isinstance(arguments, dict):
        return ""
    slug = arguments.get("strategy_slug")
    version = arguments.get("strategy_version")
    if not isinstance(slug, str) or not _IDENTITY.fullmatch(slug):
        return ""
    if isinstance(version, str) and _IDENTITY.fullmatch(version):
        return f"{slug}@{version}"
    return slug


class _DeadlineConnection:
    """The connection as the HMAC challenge sees it: every read waits at most until ``deadline``."""

    def __init__(self, connection: Connection, deadline: float) -> None:
        self._connection = connection
        self._deadline = deadline

    def send_bytes(self, data: bytes) -> None:
        self._connection.send_bytes(data)

    def recv_bytes(self, maxlength: int | None = None) -> bytes:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0 or not self._connection.poll(remaining):
            raise TimeoutError("trading connection handshake deadline passed")
        return self._connection.recv_bytes(maxlength)


class _Watchdog:
    """Shut a connection's socket down if the handshake is still running at the deadline (POSIX).

    ``poll`` only bounds the wait for a frame to start: a client that sends part of a
    frame and stops leaves ``recv_bytes`` blocked. Shutting the socket down (through a
    duplicate descriptor, so the connection's own one stays valid) wakes it with EOF.
    """

    def __init__(self, connection: Connection, seconds: float) -> None:
        self._lock = Lock()
        self._done = False
        self._socket = socket.socket(fileno=os.dup(connection.fileno()))
        self._timer = Timer(seconds, self._expire)
        self._timer.daemon = True
        self._timer.start()

    def _expire(self) -> None:
        with self._lock:
            if self._done:
                return
            self._done = True
            try:
                self._socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self._socket.close()

    def cancel(self) -> None:
        self._timer.cancel()
        with self._lock:
            if not self._done:
                self._done = True
                self._socket.close()


def _close(connection: Connection) -> None:
    try:
        connection.close()
    except OSError:
        pass


def _dial_address(address: str, family: str) -> str | tuple[str, int]:
    """Resolve a TCP port file on every connect so a restarted service is not a stale port."""
    if family != "AF_INET":
        return address
    return ("127.0.0.1", read_tcp_port(Path(address)))


def open_connection(address: str, family: str, authkey: bytes, timeout: float) -> Connection:
    """``multiprocessing.connection.Client`` with a bound on the authentication handshake.

    ``Client`` has no timeout: against a frozen peer (SIGSTOP, suspended machine) the
    HMAC challenge blocks forever. The connect runs on a helper thread; on timeout the
    caller gets ``TimeoutError`` and the helper closes the connection if it ever completes.
    """
    result: dict[str, Any] = {}
    done = Event()

    def connect() -> None:
        try:
            result["connection"] = Client(_dial_address(address, family), family=family, authkey=authkey)
        except BaseException as error:  # noqa: BLE001 - re-raised on the caller's thread
            result["error"] = error
        finally:
            done.set()
            if result.get("abandoned") and "connection" in result:
                result["connection"].close()

    Thread(target=connect, name="algorover-trading-connect", daemon=True).start()
    if not done.wait(timeout):
        result["abandoned"] = True
        if done.is_set() and "connection" in result:  # finished between wait and flag
            result["connection"].close()
        raise TimeoutError("trading endpoint did not complete the handshake")
    if "error" in result:
        raise result["error"]
    return result["connection"]


class TradingClient:
    """Blocking client for request/response traffic; safe to share between threads.

    Requests run concurrently on up to ``pool_size`` connections. Waiting for a free one is
    bounded by the request's timeout; the reply then has the whole timeout again.
    """

    def __init__(self, address: str, family: str, authkey: bytes, *, environment: str,
                 client_name: str, runtime_id: str, pool_size: int = POOL_SIZE) -> None:
        self.address = address
        self.family = family
        self._authkey = authkey
        self._hello = protocol.hello(environment=environment, client=client_name, runtime_id=runtime_id)
        self._idle: list[Connection] = []
        self._slots = BoundedSemaphore(pool_size)
        self.welcome: dict[str, Any] | None = None
        self._lock = Lock()  # guards _idle
        self._ids = itertools.count(1)

    def _connect(self) -> Connection:
        """A new authenticated connection; every failure is ``not_sent`` (no request went out)."""
        try:
            connection = open_connection(self.address, self.family, self._authkey, HELLO_TIMEOUT_SECONDS)
        except AuthenticationError as error:
            raise ProtocolError("trading_service_unavailable", "authentication failed", NOT_SENT) from error
        except TimeoutError as error:
            raise ProtocolError("trading_service_unavailable", "handshake timed out", NOT_SENT) from error
        except (OSError, EOFError) as error:
            raise ProtocolError("trading_service_unavailable", "service is not reachable", NOT_SENT) from error
        try:
            connection.send_bytes(protocol.encode(self._hello))
            if not connection.poll(HELLO_TIMEOUT_SECONDS):
                raise ProtocolError("trading_service_unavailable", "no welcome", NOT_SENT)
            reply = protocol.decode(connection.recv_bytes(protocol.MAX_MESSAGE_BYTES))
        except (OSError, EOFError) as error:
            connection.close()
            raise ProtocolError("trading_service_unavailable", "handshake interrupted", NOT_SENT) from error
        except ProtocolError as error:
            connection.close()
            raise ProtocolError(error.code, error.detail, {**error.parameters, **NOT_SENT}) from error
        if reply.get("type") == "refused":
            connection.close()
            code = reply.get("code") if reply.get("code") in protocol.ERRORS else "trading_service_unavailable"
            raise ProtocolError(code, str(reply.get("detail", ""))[:200], NOT_SENT)
        if reply.get("type") != "welcome":
            connection.close()
            raise ProtocolError("protocol_invalid_message", "expected welcome", NOT_SENT)
        self.welcome = reply
        return connection

    def request(self, name: str, *, trading_account_key: str | None = None,
                arguments: dict[str, Any] | None = None, idempotency_key: str | None = None,
                timeout: float = 10.0) -> dict[str, Any]:
        """Send one request. Failures carry ``parameters.delivery`` (module docstring); after
        ``sent`` a command is confirmed by retrying it with the same idempotency key."""
        request_id = f"r{next(self._ids)}"
        data = protocol.encode(protocol.request(request_id, name, trading_account_key=trading_account_key,
                                                arguments=arguments, idempotency_key=idempotency_key))
        if not self._slots.acquire(timeout=timeout):
            # Nothing was sent: every connection is busy with slower requests.
            raise ProtocolError("trading_service_busy", "every request connection is in use", NOT_SENT)
        try:
            connection = self._send(data)
            try:
                if not connection.poll(timeout):
                    raise TimeoutError
                reply = protocol.decode(connection.recv_bytes(protocol.MAX_MESSAGE_BYTES))
            except (OSError, EOFError, TimeoutError, ProtocolError) as error:
                # The connection may still deliver a stale reply later; never reuse it.
                _close(connection)
                raise ProtocolError("trading_service_unavailable", type(error).__name__, SENT) from error
            if reply.get("type") != "response" or reply.get("id") != request_id:
                _close(connection)
                raise ProtocolError("protocol_invalid_message", "unexpected response", SENT)
            with self._lock:
                self._idle.append(connection)
        finally:
            self._slots.release()
        if reply.get("ok"):
            return reply["result"]
        error = reply.get("error") or {}
        code = error.get("code") if error.get("code") in protocol.ERRORS else "internal_error"
        raise ProtocolError(code, str(error.get("detail", ""))[:500], error.get("parameters") or {})

    def _send(self, data: bytes) -> Connection:
        """The connection ``data`` was written to. A pooled connection the service has closed
        (readable while idle, or the write fails) is replaced by a new one once; failures
        here are ``not_sent``."""
        with self._lock:
            connection = self._idle.pop() if self._idle else None
        if connection is not None:
            try:
                # An idle request connection has nothing to read unless the peer closed it.
                if not connection.poll(0):
                    connection.send_bytes(data)
                    return connection
            except (OSError, EOFError):
                pass
            _close(connection)
        connection = self._connect()
        try:
            connection.send_bytes(data)
        except OSError as error:
            _close(connection)
            raise ProtocolError("trading_service_unavailable", type(error).__name__, NOT_SENT) from error
        return connection

    def close(self) -> None:
        """Close the idle connections; the client reconnects on its next request."""
        with self._lock:
            idle, self._idle = self._idle, []
        for connection in idle:
            _close(connection)

    def subscribe(self, accounts: dict[str, int], on_message: Callable[[dict[str, Any]], None],
                  stop: Event) -> None:
        """Stream events on a dedicated connection until ``stop`` is set or the service
        closes the connection. Raises ``trading_service_unavailable`` (``not_sent``) if it cannot connect."""
        connection = self._connect()
        try:
            connection.send_bytes(protocol.encode(protocol.subscribe("s1", accounts)))
            while not stop.is_set():
                if not connection.poll(POLL_SECONDS):
                    continue
                on_message(protocol.decode(connection.recv_bytes(protocol.MAX_MESSAGE_BYTES)))
        except (OSError, EOFError):
            return
        finally:
            connection.close()
