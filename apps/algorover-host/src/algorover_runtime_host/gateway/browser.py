"""Loopback HTTP gateway for one product's browser front end (docs/architecture/design/10, D22/D23).

* ``GET /``, ``/assets/*`` -- the built single-page front end (public; code only). The
  static root is the build output's parent (``ui_assets``): ``/`` is ``app/index.html`` and
  ``/assets/<path>`` is ``<path>`` (the build uses base ``/assets/app/``);
* ``POST /app/api/session`` -- the page token (CSRF token) of this gateway, to any page of this
  origin: the address typed, bookmarked or given by the assistant opens the page in any
  browser. A page that is opening (``open``) also gets the page last requested by
  ``dashboard.open`` (``next``), so a strategy link still opens its strategy when the link
  reached the browser without its page part;
* ``POST /app/api/operations/<operation_id>`` -- run one operation of this product;
* ``POST /app/api/confirmations/<result_ref>`` -- confirm an operation that needs it;
* ``GET /app/api/events?csrf=<token>&cursor=<key>:<seq>,...`` -- trading events (server-sent events).

Every ``/app/api`` request must come from this origin (``Host``/``Origin``); everything except
the token request carries the page token (the ``X-AlgoRover-CSRF`` header, or ``csrf`` for the
event stream, which cannot send headers). Other web sites can neither send the origin nor read
the token. There is no browser sign-in: whoever reaches this loopback port can use the page
(ADR 0015); the AlgoRover account is signed in on the Host.

On the user's VPS the page arrives through an SSH tunnel whose port on the user's computer may
differ from this one (ADR 0031), so there ``Host`` may name any port of ``127.0.0.1``. ``Origin``
must still be the origin of that same ``Host``: a browser takes ``Host`` from the address it
opened, so another web site (its own name, or another loopback port) still matches neither.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import secrets
import select
from threading import BoundedSemaphore, Event, Lock, Thread
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from algorover_runtime_host.application.execution_context import execution_request
from algorover_runtime_host.application.service import BindingFailure
from algorover_core.contracts.errors import ContractError
from algorover_runtime_host.contracts.meta_tools import ResultStateInput, ToolExecutionCall
from algorover_core.contracts.runtime_manifest import RuntimeProfile

from .events import TradingEvents

LOGGER = logging.getLogger("algorover_runtime_host.gateway")

# How long the page ``dashboard.open`` asked for waits for a page that opens without one.
REQUESTED_PAGE_SECONDS = 600.0
MAX_BODY_BYTES = 256 * 1024
MAX_STREAMS = 8
_OPERATION = re.compile(r"^/app/api/operations/([a-z][a-z0-9_.]{0,127})$")
_CONFIRMATION = re.compile(r"^/app/api/confirmations/(rr_[A-Za-z0-9_-]{8,128})$")
_CURSOR = re.compile(r"^(ta_[0-9a-f]{32}):([0-9]{1,18})$")
_LOOPBACK_HOST = re.compile(r"^127\.0\.0\.1:[1-9][0-9]{0,4}$")
_CSP = ("default-src 'self'; connect-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; frame-ancestors 'none'; base-uri 'none'")


class BrowserGateway:
    def __init__(self, profile: RuntimeProfile, application: Any, *, port: int, static_root: Path | None,
                 account_ref: Callable[[], str] | None = None, events: TradingEvents | None = None,
                 tunnelled: Callable[[], bool] = lambda: False) -> None:
        self.profile = profile
        self.application = application
        self.port = port
        # True on the user's VPS: the browser reaches this port through a tunnel from another
        # machine, where the port it opened may be a different one. Asked for each request, since
        # the placement can be recorded after this Host started (composition.RuntimePlacement).
        self.tunnelled = tunnelled
        self.static_root = static_root
        # The page token of this Host run: a restarted Host has a new one, which the page takes
        # up after its first refused request.
        self.csrf = secrets.token_urlsafe(32)
        self.account_ref = account_ref
        self.events = events
        self._server: ThreadingHTTPServer | None = None
        self._thread: Thread | None = None
        self._streams = BoundedSemaphore(MAX_STREAMS)
        self._closing = Event()
        # The page ``dashboard.open`` asked for, until a page opening takes it (once, within
        # ``REQUESTED_PAGE_SECONDS``).
        self._requested_page: tuple[str, float] | None = None
        self._requested_lock = Lock()

    @property
    def url(self) -> str:
        if self._server is None:
            raise RuntimeError("browser gateway is not running")
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def open_url(self, fragment: str = "") -> str:
        """The URL of this front end; ``fragment`` is the page it opens."""
        page = fragment.lstrip("#")
        if page:
            # A later call without a page (the assistant reopening) keeps it for the page that opens.
            with self._requested_lock:
                self._requested_page = (page, time.monotonic() + REQUESTED_PAGE_SECONDS)
        return f"{self.url}/#{page}" if page else f"{self.url}/"

    def take_requested_page(self) -> str | None:
        """The page last asked for by ``dashboard.open``, once, within ``REQUESTED_PAGE_SECONDS``."""
        with self._requested_lock:
            requested, self._requested_page = self._requested_page, None
        return requested[0] if requested and requested[1] > time.monotonic() else None

    def start(self) -> None:
        gateway = self

        class Handler(_Handler):
            owner = gateway

        server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        server.daemon_threads = True
        self._server = server
        self._thread = Thread(target=server.serve_forever, name=f"algorover-browser-{self.profile.value}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._closing.set()
        server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)


class _Handler(BaseHTTPRequestHandler):
    owner: BrowserGateway
    server_version = "AlgoRoverHost/2"

    def log_message(self, format: str, *args: object) -> None:
        return

    # -- routing ---------------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        self.request_id = f"req_{secrets.token_urlsafe(18)}"
        with execution_request(self.request_id):
            path = urlsplit(self.path).path
            if not self._same_host():
                return self._json(403, {"error": {"code": "invalid_host"}})
            if path in {"/", "/index.html"}:
                return self._static("app/index.html")
            if path.startswith("/assets/"):
                return self._static(path.removeprefix("/assets/"))
            if path == "/app/api/events":
                return self._events()
            if path == "/app/api/health":  # liveness only: no token, no data
                return self._json(200, {"ok": True})
            return self._json(404, {"error": {"code": "not_found"}})

    def do_POST(self) -> None:  # noqa: N802
        self.request_id = f"req_{secrets.token_urlsafe(18)}"
        with execution_request(self.request_id):
            path = urlsplit(self.path).path
            if not self._same_host() or not self._same_origin(required=True):
                return self._json(403, {"error": {"code": "invalid_origin"}})
            body = self._body()
            if body is None:
                return self._json(400, {"error": {"code": "invalid_json"}})
            if path == "/app/api/session":
                return self._session(body)
            if not self._page_token(self.headers.get("X-AlgoRover-CSRF")):
                return self._json(401, {"error": {"code": "session_required"}})
            match = _OPERATION.fullmatch(path)
            if match:
                return self._operation(match.group(1), body)
            match = _CONFIRMATION.fullmatch(path)
            if match:
                return self._confirm(match.group(1), body)
            return self._json(404, {"error": {"code": "not_found"}})

    # -- API -------------------------------------------------------------------------

    def _session(self, body: dict[str, Any]) -> None:
        """The page token, to a same-origin request only (checked in ``do_POST``): another web
        site can neither send this origin nor read the answer."""
        if not set(body) <= {"open"} or not isinstance(body.get("open", False), bool):
            return self._json(400, {"error": {"code": "invalid_request"}})
        return self._json(200, {"csrf": self.owner.csrf, "profile": self.owner.profile.value,
                                **self._requested_page(body)})

    def _operation(self, operation_id: str, arguments: dict[str, Any]) -> None:
        application = self.owner.application
        profile = self.owner.profile
        try:
            descriptor = application.get_tools(profile, (operation_id,), include_output_schema=False,
                                               model_surface=False)["operations"][0]
            call = ToolExecutionCall(f"browser_{secrets.token_urlsafe(12)}", operation_id,
                                     str(descriptor["schema_revision"]), "direct", arguments)
            value = application.execute_tools(profile, (call,), attended_authority=False, model_surface=False,
                                               failure_parameters=True)
        except ContractError as error:
            return self._rejected(400, operation_id, error)
        outcome = value["outcomes"][0]
        if outcome["status"] == "input_required" and value.get("result_ref"):
            metadata = application.result_metadata(profile, value["result_ref"])
            return self._json(200, {"status": "confirmation_required", "confirmation": metadata})
        self._json(200, outcome)

    def _confirm(self, result_ref: str, body: dict[str, Any]) -> None:
        try:
            request = ResultStateInput.from_dict({"result_ref": result_ref, "revision": body.get("revision"),
                                                  "action": "submit", "binding": {"binding_id": body.get("binding_id")}})
            outcome = self.owner.application.confirm(self.owner.profile, request, failure_parameters=True)
        except ContractError as error:
            return self._rejected(409, "confirmation", error)
        self._json(200, outcome)

    def _rejected(self, status: int, operation_id: str, error: ContractError) -> None:
        """A request the Host refused before any work: log why (field paths, never values)
        under a diagnostic reference the page shows next to the code."""
        diagnostic_id = f"diag_{secrets.token_hex(16)}"
        LOGGER.warning("browser request rejected: %s", error, extra={
            "event": "host.gateway.request_rejected", "operation_id": operation_id, "code": error.code,
            "diagnostic_id": diagnostic_id})
        self._json(status, {"error": {"code": error.code, "diagnostic_id": diagnostic_id}})

    def _events(self) -> None:
        owner = self.owner
        query = parse_qs(urlsplit(self.path).query)
        # The token keeps other web sites (an embedded frame sends no Origin) from holding the
        # stream slots.
        if not self._page_token(query.get("csrf", [None])[0]) or not self._same_origin(required=False):
            return self._json(401, {"error": {"code": "session_required"}})
        if owner.events is None or owner.account_ref is None:
            return self._json(404, {"error": {"code": "not_found"}})
        cursor: dict[str, int] = {}
        for item in (query.get("cursor", [""])[0] or "").split(","):
            match = _CURSOR.fullmatch(item)
            if match:
                cursor[match.group(1)] = int(match.group(2))
        try:
            account = owner.account_ref()
        except BindingFailure as error:
            return self._json(401, {"error": {"code": error.code}})
        if not owner._streams.acquire(blocking=False):
            return self._json(429, {"error": {"code": "too_many_event_streams"}})
        try:
            self.connection.settimeout(None)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            closed = Event()

            def watch() -> None:
                # An EventSource sends nothing after its request: the socket turning readable
                # means the browser closed it (left the page), so the stream ends now instead
                # of at the next failed heartbeat, and its slot is free for the next page.
                while not closed.is_set() and not owner._closing.is_set():
                    try:
                        readable, _, _ = select.select([self.connection], [], [], 1.0)
                    except (OSError, ValueError):
                        break
                    if readable:
                        break
                closed.set()

            Thread(target=watch, name="algorover-events-watch", daemon=True).start()

            def emit(kind: str, value: dict[str, Any] | None) -> bool:
                frame = ": heartbeat\n\n" if kind == "heartbeat" else \
                    f"event: {kind}\ndata: {json.dumps(value or {}, separators=(',', ':'))}\n\n"
                try:
                    self.wfile.write(frame.encode("utf-8"))
                    self.wfile.flush()
                    return True
                except OSError:
                    return False

            def still_signed_in() -> bool:
                try:
                    return owner.account_ref() == account
                except BindingFailure:
                    return False

            try:
                owner.events.stream(account, cursor, emit, still_signed_in, closed)
            finally:
                closed.set()
        finally:
            owner._streams.release()

    # -- helpers ---------------------------------------------------------------------

    def _same_host(self) -> bool:
        host = self.headers.get("Host")
        if self.owner.tunnelled():
            return isinstance(host, str) and _LOOPBACK_HOST.fullmatch(host) is not None
        return host == f"127.0.0.1:{self.server.server_address[1]}"

    def _same_origin(self, *, required: bool) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return not required
        # The origin of the address the browser opened, which ``_same_host`` restricts.
        return self._same_host() and origin == f"http://{self.headers.get('Host')}"

    def _page_token(self, value: str | None) -> bool:
        return isinstance(value, str) and secrets.compare_digest(value.encode(), self.owner.csrf.encode())

    def _requested_page(self, body: dict[str, Any]) -> dict[str, Any]:
        """``next`` for a page that is opening; a resume after a refused request takes nothing."""
        return {"next": self.owner.take_requested_page()} if body.get("open") else {}

    def _body(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if not 0 < length <= MAX_BODY_BYTES:
            return None
        try:
            value = json.loads(self.rfile.read(length),
                               parse_constant=lambda item: (_ for _ in ()).throw(ValueError(item)))
        except (UnicodeDecodeError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def _static(self, relative: str) -> None:
        root = self.owner.static_root
        if root is None:
            return self._json(404, {"error": {"code": "front_end_unavailable"}})
        base = root.resolve()
        path = (base / relative).resolve()
        if not path.is_relative_to(base) or not _filesystem(path).is_file():
            return self._json(404, {"error": {"code": "not_found"}})
        body = _filesystem(path).read_bytes()
        self.send_response(200)
        content_type, _ = mimetypes.guess_type(path.name)
        self.send_header("Content-Type", "text/html; charset=utf-8" if path.name == "index.html"
                         else content_type or "application/octet-stream")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if path.name == "index.html":
            self.send_header("Cache-Control", "no-store")
            self.send_header("Cross-Origin-Opener-Policy", "same-origin-allow-popups")
            self.send_header("Content-Security-Policy", _CSP)
        else:
            immutable = re.search(r"-[A-Za-z0-9_-]{8,}\.", path.name) is not None
            self.send_header("Cache-Control", "public, max-age=31536000, immutable" if immutable else "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, value: dict[str, Any]) -> None:
        body = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-AlgoRover-Request-Id", self.request_id)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _filesystem(path: Path) -> Path:
    """Windows extended-length form for deep Runtime install paths."""
    if os.name == "nt" and len(str(path)) >= 248 and not str(path).startswith("\\\\?\\"):
        return Path("\\\\?\\" + str(path))
    return path
