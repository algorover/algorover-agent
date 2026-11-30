"""Loopback-only HTTP lifecycle for the local MCP adapter."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import secrets
from datetime import datetime, timezone
from threading import BoundedSemaphore, Lock, Thread
from typing import Callable

from .adapter import McpAdapter
from algorover_runtime_host.application.peer_http import RuntimePeerHttpAdapter
from algorover_runtime_host.application.execution_context import execution_request
from algorover_runtime_host.application.failures import attach_http_failure


MAX_REQUEST_BYTES = 256 * 1024


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, address, handler) -> None:
        self._slots = BoundedSemaphore(32)
        self._count_lock = Lock()
        self.active_request_count = 0
        self.max_active_request_count = 0
        super().__init__(address, handler)

    def get_request(self):
        request, address = super().get_request()
        request.settimeout(5)
        return request, address

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            request.close()
            return
        with self._count_lock:
            self.active_request_count += 1
            self.max_active_request_count = max(self.max_active_request_count, self.active_request_count)
        try:
            super().process_request(request, client_address)
        except Exception:
            with self._count_lock:
                self.active_request_count -= 1
            self._slots.release()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._count_lock:
                self.active_request_count -= 1
            self._slots.release()


class RuntimeMcpServer:
    def __init__(
        self,
        adapter: McpAdapter,
        *,
        peer_adapter: RuntimePeerHttpAdapter | None = None,
        port: int = 0,
        on_stop: Callable[[], None] | None = None,
        diagnostics: Callable[[], dict[str, object]] | None = None,
        require_runtime_identity: bool = False,
        maintenance: Callable[[str], dict[str, object]] | None = None,
    ) -> None:
        if not 0 <= port <= 65535:
            raise ValueError("MCP server port is invalid")
        self._adapter = adapter
        self._maintenance = maintenance
        self._peer_adapter = peer_adapter
        self._port = port
        self._on_stop = on_stop
        self._diagnostics = diagnostics
        self._require_runtime_identity = require_runtime_identity
        self._started_at: str | None = None
        self._server: ThreadingHTTPServer | None = None
        self._thread: Thread | None = None

    @property
    def url(self) -> str:
        if self._server is None:
            raise RuntimeError("MCP server is not running")
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    @property
    def max_active_request_count(self) -> int:
        return int(getattr(self._server, "max_active_request_count", 0))

    def start(self) -> None:
        if self._server is not None:
            raise RuntimeError("MCP server is already running")
        adapter = self._adapter
        peer_adapter = self._peer_adapter
        on_stop = self._on_stop
        maintenance = self._maintenance
        diagnostics = self._diagnostics
        require_runtime_identity = self._require_runtime_identity
        started_at = datetime.now(timezone.utc).isoformat()

        class Handler(BaseHTTPRequestHandler):
            server_version = "AlgoRoverRuntime/0.1"

            def log_message(self, format: str, *args: object) -> None:
                # Production logging is injected later and must never include authorization.
                return

            def do_GET(self) -> None:  # noqa: N802
                self._unsupported_mcp_method()

            def do_DELETE(self) -> None:  # noqa: N802
                self._unsupported_mcp_method()

            def _unsupported_mcp_method(self) -> None:
                self._send(405 if adapter.route_exists(self.path) else 501, None)

            def do_POST(self) -> None:  # noqa: N802
                self._algorover_request_id = f"req_{secrets.token_urlsafe(18)}"
                with execution_request(self._algorover_request_id):
                    self._handle_post()

            def _handle_post(self) -> None:
                self.connection.settimeout(5)
                expected_host = f"127.0.0.1:{self.server.server_address[1]}"
                if self.headers.get("Host") != expected_host:
                    self._send(403, {"error": "invalid_host"})
                    return
                if self.path.startswith("/mcp/") and require_runtime_identity and self.headers.get("X-AlgoRover-Runtime-ID") != adapter.runtime_id:
                    self._send(409, {"error": "runtime_identity_mismatch"})
                    return
                if self.path in {"/host/status", "/host/stop", "/host/quiesce", "/host/resume"}:
                    if not adapter.authorize_control(self.headers.get("Authorization")):
                        self._send(401, {"error": "unauthorized"})
                        return
                    if self.path == "/host/status":
                        self._send(200, {"runtime_id": adapter.runtime_id, "registry_digest": adapter.registry_digest, "pid": os.getpid(), "started_at": started_at, "products": {} if diagnostics is None else diagnostics()})
                        return
                    try:
                        length = int(self.headers.get("Content-Length", ""))
                        value = json.loads(self.rfile.read(length)) if 0 < length <= 4096 else None
                    except (ValueError, json.JSONDecodeError):
                        value = None
                    if value != {"runtime_id": adapter.runtime_id} or on_stop is None:
                        self._send(409, {"error": "runtime_mismatch"})
                        return
                    if self.path in {"/host/quiesce", "/host/resume"}:
                        if maintenance is None:
                            self._send(409, {"error": "maintenance_unavailable"})
                        else:
                            self._send(200, maintenance(self.path.rsplit("/", 1)[-1]))
                        return
                    self._send(202, {"stopping": True, "runtime_id": adapter.runtime_id})
                    Thread(target=on_stop, name="algorover-host-control-stop", daemon=True).start()
                    return
                is_peer = peer_adapter is not None and peer_adapter.route_exists(self.path)
                if not adapter.route_exists(self.path) and not is_peer:
                    self._send(404, {"error": "not_found"})
                    return
                authorization = self.headers.get("Authorization")
                if not (
                    peer_adapter.authorize(self.path, authorization)
                    if is_peer
                    else adapter.authorize(self.path, authorization)
                ):
                    self._send(401, {"error": "unauthorized"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", ""))
                except ValueError:
                    length = -1
                if length <= 0 or length > MAX_REQUEST_BYTES:
                    self._send(413, {"error": "invalid_body_size"})
                    return
                try:
                    request = json.loads(
                        self.rfile.read(length),
                        parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)),
                    )
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                    self._send(400, {"error": "invalid_json"})
                    return
                if is_peer:
                    response = peer_adapter.handle(
                        self.path,
                        request,
                        request_id=self._algorover_request_id,
                    )
                else:
                    response = adapter.handle(
                        route=self.path,
                        authorization=authorization,
                        request=request,
                        protocol_version=self.headers.get("MCP-Protocol-Version"),
                        session_id=self.headers.get("Mcp-Session-Id"),
                    )
                    self._send(response.status, response.body, session_id=response.session_id)
                    return
                self._send(response.status, response.body)

            def _send(
                self, status: int, value: dict[str, object] | None, *, session_id: str | None = None
            ) -> None:
                request_id = getattr(self, "_algorover_request_id", f"req_{secrets.token_urlsafe(18)}")
                if value is not None and status >= 400:
                    value = attach_http_failure(value, request_id=request_id, status=status)
                if value is None:
                    self.send_response(status)
                    self.send_header("X-AlgoRover-Request-Id", request_id)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = json.dumps(
                    value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                ).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-AlgoRover-Request-Id", request_id)
                if session_id is not None:
                    self.send_header("Mcp-Session-Id", session_id)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = BoundedThreadingHTTPServer(("127.0.0.1", self._port), Handler)
        self._started_at = started_at
        self._thread = Thread(
            target=self._server.serve_forever,
            name="algorover-runtime-mcp",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        server, thread = self._server, self._thread
        self._server = None
        self._thread = None
        self._started_at = None
        if server is None:
            return
        server.shutdown()
        server.server_close()
        if thread is not None:
            thread.join(timeout=2)

    def __enter__(self) -> "RuntimeMcpServer":
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()
