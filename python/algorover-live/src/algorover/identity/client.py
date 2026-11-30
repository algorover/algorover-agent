"""Bounded, redirect-safe HTTP transport for Marketplace Identity."""

from __future__ import annotations

from http.client import HTTPException
import json
import re
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request

from algorover.identity.errors import AuthError


UrlOpen = Callable[..., Any]


def _is_failure_envelope(value: object) -> bool:
    # Keep CLI/help import dependency-free; shared core is loaded only on an
    # HTTP error path that actually carries the V2 contract.
    from algorover_core.failures import is_failure_envelope

    return is_failure_envelope(value)


def request(
    origin: str,
    path: str,
    *,
    urlopen: UrlOpen,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    token: str | None = None,
    idempotency_key: str | None = None,
    timeout: int = 20,
    max_response_bytes: int = 1024 * 1024,
    max_error_bytes: int = 16 * 1024,
) -> tuple[dict[str, Any], dict[str, str]]:
    headers = {"Accept": "application/json", "User-Agent": "AlgoRover CLI/1.0"}
    data = None
    if payload is not None:
        data = json.dumps(payload, separators=(",", ":")).encode()
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    try:
        request_value = Request(
            f"{origin}{path}",
            data=data,
            method=method,
            headers=headers,
        )
        with urlopen(request_value, timeout=timeout) as response:
            raw = response.read(max_response_bytes + 1)
            if len(raw) > max_response_bytes:
                raise AuthError("PROTOCOL_ERROR")
            try:
                parsed = json.loads(raw) if raw else {}
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise AuthError("PROTOCOL_ERROR") from exc
            if not isinstance(parsed, dict):
                raise AuthError("PROTOCOL_ERROR")
            return parsed, {
                key.lower(): value for key, value in response.headers.items()
            }
    except HTTPError as exc:
        try:
            raw = exc.read(max_error_bytes + 1)
            error = json.loads(raw) if len(raw) <= max_error_bytes and raw else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            error = {}
        failure = error.get("failure") if isinstance(error, dict) else None
        if not _is_failure_envelope(failure):
            failure = None
        envelope = error.get("error") if isinstance(error, dict) else None
        if isinstance(envelope, dict):
            code = envelope.get("code", f"HTTP_{exc.code}")
            interval = envelope.get("interval")
        elif isinstance(envelope, str) and re.fullmatch(
            r"[A-Za-z][A-Za-z0-9_]{0,63}",
            envelope,
        ):
            code = envelope
            interval = None
        else:
            code = (
                error.get("code", f"HTTP_{exc.code}")
                if isinstance(error, dict)
                else f"HTTP_{exc.code}"
            )
            interval = error.get("interval") if isinstance(error, dict) else None
        failure_code = failure.get("code") if isinstance(failure, dict) else None
        raise AuthError(
            failure_code if isinstance(failure_code, str) else str(code),
            interval=interval if isinstance(interval, int) else None,
            status=exc.code,
            failure=failure,
            request_id=exc.headers.get("X-AlgoRover-Request-Id"),
        ) from exc
    # No HTTP response: connect, TLS handshake or read failed (an SSLError or a cut-off
    # body is an OSError/HTTPException, not a URLError, once the response has started).
    except (URLError, OSError, HTTPException) as exc:
        raise AuthError("AUTH_SERVICE_UNAVAILABLE") from exc
