"""Stable Live authentication failures shared across Identity capabilities."""

from __future__ import annotations

from typing import Any


class AuthError(RuntimeError):
    def __init__(
        self,
        code: str,
        *,
        interval: int | None = None,
        status: int | None = None,
        stage: str | None = None,
        diagnostics: dict[str, int | str] | None = None,
        failure: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.interval = interval
        self.status = status
        self.stage = stage
        self.diagnostics = diagnostics or {}
        self.failure = failure
        self.request_id = request_id or (
            failure.get("request_id")
            if isinstance(failure, dict) and isinstance(failure.get("request_id"), str)
            else None
        )


# No answer, a rate limit or a server outage: the same request may succeed shortly. A 5xx
# that names a decision (Google sign-in is off, the server is too old) is final.
_TRANSIENT_CODES = frozenset({"AUTH_SERVICE_UNAVAILABLE", "RATE_LIMITED"})
_FINAL_SERVER_CODES = frozenset({"GOOGLE_NOT_CONFIGURED", "SERVER_UPDATE_REQUIRED"})


def is_transient(error: AuthError) -> bool:
    if error.code in _TRANSIENT_CODES:
        return True
    return error.status is not None and error.status >= 500 and error.code not in _FINAL_SERVER_CODES


def failure_fields(error: AuthError) -> dict[str, Any]:
    """What failed and how in a Marketplace identity call: never tokens or response bodies.

    ``cause`` names the transport failure behind ``AUTH_SERVICE_UNAVAILABLE`` (timeout, TLS,
    reset); ``server_request_id`` is the Marketplace's own request id when it answered.
    """
    cause = error.__cause__
    reason = getattr(cause, "reason", None)
    return {
        "code": error.code,
        "http_status": error.status,
        "server_request_id": error.request_id,
        "stage": error.stage,
        "cause": type(reason if isinstance(reason, BaseException) else cause).__name__ if cause else None,
    }


def failure_summary(error: AuthError) -> str:
    """``failure_fields`` as ``key=value`` text: the Host log line prints the message, not params."""
    return " ".join(f"{key}={value}" for key, value in failure_fields(error).items() if value is not None)


def log_extra(event: str, error: AuthError, *, result: str, **params: object) -> dict[str, Any]:
    """Structured ``extra`` for a failed identity call, under the current request's id."""
    from algorover_core.failures import current_request_id  # lazy: keeps CLI imports light

    return {"event": event, "result": result, "code": error.code, "request_id": current_request_id(),
            "params": {**params, **failure_fields(error)}}
