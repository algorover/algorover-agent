"""The account center network proxy switch (``network.proxy.get`` / ``network.proxy.set``).

Off by default. Turning it on asks the Server first (``GET /api/account/network-proxy``); the
Server may refuse one account (operators set ``users.network_proxy = 'denied'``) or everyone
(no proxy configured), and a proxy that does not answer is not turned on. The last answer is kept
with the switch (``platform.network_proxy``) and asked again when the page reads it and before backtests and strategy starts, so a refusal
applies from the next start; running strategies keep their connections until restarted.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import socket
import ssl
import time
from typing import Any
from urllib.parse import unquote, urlsplit

from algorover_core.runtime_operations import OwnerFailure

from algorover.platform.network_proxy import read_settings, usable_proxy_url, write_settings
from algorover.services.identity import IdentityService


LOGGER = logging.getLogger(__name__)
SERVER_PATH = "/api/account/network-proxy"
# Asked inline before a backtest or a strategy start; an unanswered check keeps the last answer.
START_CHECK_TIMEOUT_SECONDS = 3
# Asked inline when the user turns the switch on. Any exchange host does: this tests the proxy, not the venue.
# The gateway has been seen closing a TLS handshake or a tunnel now and then (QA 2026-11-03), so one
# refusal does not keep the switch off: the probe is repeated before the user is told to try later.
PROBE_TIMEOUT_SECONDS = 5
PROBE_ATTEMPTS = 3
PROBE_RETRY_PAUSE_SECONDS = 0.5
PROBE_TARGET = "fapi.binance.com:443"
# The hop that failed, in the order the probe takes them. The page words its message by the stage.
PROBE_STAGES = ("tcp_connect", "tls_handshake", "connect_request", "connect_refused")


class NetworkProxyService:
    def __init__(self, identity: IdentityService) -> None:
        self.identity = identity

    def get(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """The switch and the Server's answer. ``only_if_enabled`` (the Host before a strategy
        start) skips the Server while the switch is off."""
        self.identity.require_account()
        if arguments.get("only_if_enabled") is True:
            refresh_if_enabled()
        else:
            try:
                refresh()
            except OwnerFailure:
                pass  # the page shows the last answer and when it was checked
        return _view(read_settings())

    def set(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self.identity.require_account()
        if arguments.get("enabled") is True:
            settings = refresh()
            if not settings["allowed"]:
                raise OwnerFailure("network_proxy_not_allowed")
            probe = probe_proxy(settings["proxy_url"])
            if not probe.ok:
                raise OwnerFailure("network_proxy_unreachable", retry_safe=True, parameters=probe.parameters())
            return _view(write_settings({"enabled": True}))
        return _view(write_settings({"enabled": False}))


def refresh(*, timeout: int = 10) -> dict[str, Any]:
    """Ask the Server whether this account may use the company proxy and keep the answer."""
    from algorover.identity import facade
    from algorover.identity.errors import AuthError

    try:
        answer, _ = facade.authenticated_request(SERVER_PATH, timeout=timeout)
    except AuthError as error:
        LOGGER.warning("network proxy check failed", extra={"event": "network_proxy.check_failed",
                                                             "params": {"code": error.code}})
        raise OwnerFailure("network_proxy_unavailable", retry_safe=True) from error
    proxy_url = answer.get("proxy_url")
    allowed = answer.get("allowed") is True and isinstance(proxy_url, str) and usable_proxy_url(proxy_url)
    return write_settings({"allowed": allowed, "proxy_url": proxy_url if allowed else None,
                           "exit_ips": answer.get("exit_ips") if allowed else [],
                           "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})


@dataclass(frozen=True)
class ProxyProbe:
    """One probe's outcome: whether the proxy accepted a tunnel, else the stage that failed.

    ``stage`` is one of ``PROBE_STAGES``; ``error`` the exception type (never its text: the URL
    may carry credentials); ``status`` the proxy's answer to CONNECT when it gave one; ``elapsed_ms``
    the failed attempt's duration; ``attempts`` how many were made.
    """

    ok: bool
    attempts: int
    elapsed_ms: int
    stage: str | None = None
    error: str | None = None
    status: int | None = None

    def parameters(self) -> dict[str, Any]:
        """What the failure tells the page (``network_proxy_unreachable`` parameters)."""
        values: dict[str, Any] = {"attempts": self.attempts, "elapsed_ms": self.elapsed_ms}
        if self.stage:
            values["stage"] = self.stage
        if self.error:
            values["error"] = self.error
        if self.status is not None:
            values["status"] = self.status
        return values


class _ProbeFailure(Exception):
    def __init__(self, stage: str, error: BaseException | None = None, status: int | None = None) -> None:
        super().__init__(stage)
        self.stage, self.error, self.status = stage, error, status


def probe_proxy(proxy_url: str, timeout: float = PROBE_TIMEOUT_SECONDS, attempts: int = PROBE_ATTEMPTS,
                pause: float = PROBE_RETRY_PAUSE_SECONDS) -> ProxyProbe:
    """Whether the proxy accepts a tunnel over the protocol its URL names (TLS for ``https``).

    Only the hop to the proxy is tried, with the standard library because the Host does not load
    Nautilus. A URL whose scheme disagrees with the port fails here instead of at the next strategy
    start. Each failed attempt is logged with its stage and error type (the URL may carry
    credentials, so never its text); the last attempt's failure is returned.
    """
    attempts = max(1, attempts)
    last: ProxyProbe | None = None
    for attempt in range(1, attempts + 1):
        started = time.monotonic()
        try:
            _probe_once(proxy_url, timeout)
        except _ProbeFailure as failure:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            last = ProxyProbe(False, attempt, elapsed_ms, failure.stage,
                              type(failure.error).__name__ if failure.error is not None else None, failure.status)
            LOGGER.warning("network proxy probe failed", extra={
                "event": "network_proxy.probe_failed",
                "params": {"attempt": attempt, "attempts": attempts, "stage": failure.stage,
                           "error": last.error, "status": failure.status, "elapsed_ms": elapsed_ms}})
            if attempt < attempts and pause > 0:
                time.sleep(pause)
            continue
        return ProxyProbe(True, attempt, int((time.monotonic() - started) * 1000))
    assert last is not None
    return last


def _probe_once(proxy_url: str, timeout: float) -> None:
    parts = urlsplit(proxy_url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    request = f"CONNECT {PROBE_TARGET} HTTP/1.1\r\nHost: {PROBE_TARGET}\r\n"
    if parts.username is not None:
        secret = base64.b64encode(f"{unquote(parts.username)}:{unquote(parts.password or '')}".encode()).decode()
        request += f"Proxy-Authorization: Basic {secret}\r\n"
    try:
        connection = socket.create_connection((parts.hostname, port), timeout=timeout)
    except OSError as error:  # DNS, refused, unreachable, timed out
        raise _ProbeFailure("tcp_connect", error) from error
    with connection:
        if parts.scheme == "https":
            try:
                stream = ssl.create_default_context().wrap_socket(connection, server_hostname=parts.hostname)
            except OSError as error:  # ssl.SSLError (a handshake the proxy closed, a bad certificate) or a timeout
                raise _ProbeFailure("tls_handshake", error) from error
        else:
            stream = connection
        with stream:
            try:
                stream.sendall(f"{request}\r\n".encode())
                answer = stream.recv(64).split()
            except OSError as error:  # reset, closed or timed out while waiting for the CONNECT answer
                raise _ProbeFailure("connect_request", error) from error
    if answer[:1] not in ([b"HTTP/1.1"], [b"HTTP/1.0"]):
        # No HTTP status at all: the connection was closed (EOF) or the port speaks another protocol.
        raise _ProbeFailure("connect_request")
    status = int(answer[1]) if len(answer) > 1 and answer[1].isdigit() else None
    if status != 200:
        raise _ProbeFailure("connect_refused", status=status)


def proxy_reachable(proxy_url: str, timeout: float = PROBE_TIMEOUT_SECONDS) -> bool:
    """``probe_proxy`` as a yes/no."""
    return probe_proxy(proxy_url, timeout=timeout).ok


def refresh_if_enabled() -> None:
    """Before a backtest or strategy start: renew the Server's answer while the switch is on.
    A failed check keeps the last answer (the start itself needs the Server anyway)."""
    if not read_settings()["enabled"]:
        return
    try:
        refresh(timeout=START_CHECK_TIMEOUT_SECONDS)
    except OwnerFailure:
        pass


def _view(settings: dict[str, Any]) -> dict[str, Any]:
    """What the page shows: never the proxy URL itself (it may carry credentials), only its host."""
    proxy_url = settings["proxy_url"]
    parts = urlsplit(proxy_url) if proxy_url else None
    host = f"{parts.hostname}:{parts.port}" if parts and parts.port else (parts.hostname if parts else None)
    return {"enabled": settings["enabled"], "allowed": settings["allowed"],
            "active": bool(settings["enabled"] and settings["allowed"] and proxy_url),
            "proxy_host": host, "exit_ips": settings["exit_ips"], "checked_at": settings["checked_at"]}
