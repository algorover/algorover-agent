"""Marketplace HTTP transport: signed-in and guest requests, retries of a request that got no answer, and the failure a refusal becomes."""

from __future__ import annotations

from http.client import HTTPException
import json
import logging
import random
import re
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from algorover.identity import facade as auth
from algorover.platform.config import marketplace_origin
from algorover.packages import repository


LOGGER = logging.getLogger("algorover.marketplace_client")


MAX_ERROR_BYTES = 16 * 1024


MAX_RETRY_AFTER = 2_678_400


_RETRYABLE_MARKETPLACE_CODES = {
    "CATALOG_COVERAGE_INSUFFICIENT", "RATE_LIMITED", "SERVICE_UNAVAILABLE", "AUTH_SERVICE_UNAVAILABLE",
}


_STRUCTURED_MARKETPLACE_CODES = {
    "INVALID_ARGUMENT", "INVALID_REQUEST", "AUTH_REQUIRED", "INVALID_TOKEN",
    "INSUFFICIENT_SCOPE", "ENTITLEMENT_REQUIRED", "REDEEM_CODE_INVALID", "REDEEM_CODE_ALREADY_USED",
    "REDEEM_CODE_DISABLED", "REDEEM_STRATEGY_UNAVAILABLE", "REDEEM_STRATEGY_REQUIRED",
    "REDEEM_STRATEGY_NOT_ELIGIBLE", "REDEEM_CODE_UPGRADE_REQUIRED", *_RETRYABLE_MARKETPLACE_CODES,
}


def _structured_marketplace_code(value: object, status: int) -> str:
    if isinstance(value, str) and value in _STRUCTURED_MARKETPLACE_CODES:
        return value
    return "SERVICE_UNAVAILABLE" if status >= 500 else "INVALID_REQUEST"


def _failure_v2(payload: object) -> dict[str, Any] | None:
    failure = payload.get("failure") if isinstance(payload, dict) else None
    if failure is None:
        return None
    # Keep CLI/help import dependency-free; shared core is loaded only when a
    # structured remote failure must be validated.
    from algorover_core.failures import is_failure_envelope

    return failure if is_failure_envelope(failure) else None


class MarketplaceRequestError(RuntimeError):
    """A controlled remote error exposed only by opted-in Marketplace calls."""

    def __init__(self, code: str, status: int | None, retryable: bool, *,
                 retry_after: int | None = None, limiting_scopes: list[str] | None = None,
                 quotas: dict[str, dict[str, dict[str, Any]]] | None = None,
                 failure: dict[str, Any] | None = None,
                 request_id: str | None = None):
        super().__init__("This version is no longer available; refresh the catalog and select the current version."
                         if code == "VERSION_UNAVAILABLE" else code)
        self.code = code
        self.status = status
        self.retryable = retryable
        self.retry_after = retry_after
        self.limiting_scopes = list(limiting_scopes or [])
        self.quotas = dict(quotas or {})
        self.failure = failure
        self.request_id = request_id or (
            failure.get("request_id")
            if isinstance(failure, dict) and isinstance(failure.get("request_id"), str)
            else None
        )

    def public_details(self) -> dict[str, Any]:
        details: dict[str, Any] = {"retryable": self.retryable}
        if self.retry_after is not None:
            details["retry_after"] = self.retry_after
        if self.limiting_scopes:
            details["limiting_scopes"] = self.limiting_scopes
        if self.quotas:
            details["quotas"] = self.quotas
        if self.request_id is not None:
            details["request_id"] = self.request_id
        if self.failure is not None:
            details["failure"] = self.failure
        return details


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


_SAFE_OPENER = build_opener(_NoRedirect)


def urlopen(request: Request, *, timeout: int):  # test seam; never forwards Bearer credentials to redirects
    return _SAFE_OPENER.open(request, timeout=timeout)


_TRANSPORT_RETRY_DELAY_SECONDS = (0.2, 0.5)


def _no_response(error: MarketplaceRequestError) -> bool:
    """The request got no HTTP response (connect, TLS handshake or read failed)."""
    return error.status is None and error.code in {"SERVICE_UNAVAILABLE", "AUTH_SERVICE_UNAVAILABLE"}


def _transport_cause(error: BaseException) -> str:
    cause: BaseException = error
    while cause.__cause__ is not None:
        cause = cause.__cause__
    return f"{type(cause).__name__}: {cause}"[:300]


def _read_catalog(path: str, attempts: int, read: Callable[[], bytes]) -> bytes:
    """``read`` once more after a failure without any response; a GET is safe to send again."""
    for attempt in range(1, attempts + 1):
        try:
            return read()
        except MarketplaceRequestError as error:
            if not _no_response(error):
                raise
            # host.log prints only the message and a few named fields, so the cause goes in the message.
            LOGGER.warning("marketplace catalog request got no response (%s, attempt %d of %d): %s",
                           path, attempt, attempts, _transport_cause(error),
                           extra={"event": "marketplace.catalog.no_response", "code": error.code})
            if attempt >= attempts:
                raise
            time.sleep(random.uniform(*_TRANSPORT_RETRY_DELAY_SECONDS))
    raise AssertionError("unreachable")


def _request(path: str, query: dict[str, str] | None = None, *, method: str = "GET",
             payload: dict[str, Any] | None = None, structured_errors: bool = False,
             timeout: int = 60, idempotency_key: str | None = None) -> bytes:
    request_path = path
    if query:
        request_path = f"{path}?{urlencode({key: value for key, value in query.items() if value})}"
    try:
        replay = {} if idempotency_key is None else {"idempotency_key": idempotency_key}
        response, _ = auth.authenticated_request(request_path, method=method, payload=payload, timeout=timeout, **replay)
        return json.dumps(response).encode("utf-8")
    except auth.AuthError as exc:
        if exc.status == 404 and re.fullmatch(r"/api/live/strategies/[^/]+/[^/]+", path):
            raise MarketplaceRequestError("VERSION_UNAVAILABLE", 404, False) from exc
        if structured_errors:
            retry = exc.failure.get("retry") if isinstance(exc.failure, dict) else None
            raise MarketplaceRequestError(
                exc.code,
                exc.status,
                retry.get("advised") is True if isinstance(retry, dict) else exc.code in _RETRYABLE_MARKETPLACE_CODES,
                failure=exc.failure,
                request_id=exc.request_id,
            ) from exc
        raise RuntimeError(f"Marketplace request failed ({exc.code}).") from exc


def _guest_request(
        path: str, query: dict[str, str] | None = None, *, method: str = "GET",
        payload: dict[str, Any] | None = None, structured_errors: bool = False,
        timeout: float = 60) -> bytes:
    request_path = path
    if query:
        request_path = f"{path}?{urlencode({key: value for key, value in query.items() if value})}"
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json", "User-Agent": "AlgoRover Marketplace/1.0"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = Request(
        f"{marketplace_origin()}{request_path}",
        data=body,
        method=method,
        headers=headers,
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            return response.read(repository.MAX_ARCHIVE_BYTES + 1)
    except HTTPError as exc:
        if exc.code == 404 and re.fullmatch(r"/api/live/guest/strategies/[^/]+/[^/]+", path):
            exc.close()
            raise MarketplaceRequestError("VERSION_UNAVAILABLE", 404, False) from exc
        body = exc.read(MAX_ERROR_BYTES + 1)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as parse_error:
            raise RuntimeError("Marketplace request failed.") from parse_error
        code = payload.get("error", {}).get("code") if isinstance(payload.get("error"), dict) else payload.get("error")
        if structured_errors:
            error = payload.get("error", {}) if isinstance(payload.get("error"), dict) else {}
            failure = _failure_v2(payload)
            failure_code = failure.get("code") if isinstance(failure, dict) else None
            structured_code = (
                failure_code
                if isinstance(failure_code, str)
                else _structured_marketplace_code(code, exc.code)
            )
            retry = failure.get("retry") if isinstance(failure, dict) else None
            raise MarketplaceRequestError(
                structured_code,
                exc.code,
                retry.get("advised") is True if isinstance(retry, dict) else structured_code in _RETRYABLE_MARKETPLACE_CODES,
                retry_after=_retry_after(exc.headers),
                limiting_scopes=error.get("limiting_scopes") if isinstance(error.get("limiting_scopes"), list) else None,
                quotas=error.get("quotas") if isinstance(error.get("quotas"), dict) else None,
                failure=failure,
                request_id=exc.headers.get("X-AlgoRover-Request-Id"),
            ) from exc
        raise RuntimeError(f"Marketplace request failed ({code or exc.code}).") from exc
    # No HTTP response: connect, TLS handshake or read failed (a read timeout, SSLError or
    # cut-off body is an OSError/HTTPException, not a URLError).
    except (URLError, OSError, HTTPException) as exc:
        if structured_errors:
            raise MarketplaceRequestError("SERVICE_UNAVAILABLE", None, True) from exc
        raise RuntimeError("Marketplace request failed (SERVICE_UNAVAILABLE).") from exc


def _retry_after(headers: Any) -> int | None:
    raw = headers.get("Retry-After") if headers is not None else None
    try:
        value = int(raw or "")
    except (TypeError, ValueError):
        return None
    return value if 1 <= value <= MAX_RETRY_AFTER else None


def _current_user() -> tuple[str, str]:
    current = auth.status()
    user = current.get("user")
    if not current.get("authenticated") or not isinstance(user, dict) or not isinstance(user.get("id"), (str, int)):
        raise auth.AuthError("AUTH_REQUIRED")
    return str(user["id"]), auth.access_token()


def _json_object(payload: bytes) -> dict[str, Any]:
    try:
        value = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Marketplace returned an invalid response.") from exc
    if not isinstance(value, dict):
        raise RuntimeError("Marketplace returned an invalid response.")
    return value
