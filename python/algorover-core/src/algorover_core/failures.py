"""Shared-safe Failure Envelope V2 structure and request correlation."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from collections.abc import Iterator
import secrets
from typing import Any


FAILURE_SCHEMA = "algorover-failure-v2"
_REQUEST_ID: ContextVar[str | None] = ContextVar("algorover_failure_request_id", default=None)


@contextmanager
def failure_request(request_id: str) -> Iterator[None]:
    token = _REQUEST_ID.set(request_id)
    try:
        yield
    finally:
        _REQUEST_ID.reset(token)


def current_request_id() -> str | None:
    return _REQUEST_ID.get()


def new_request_id() -> str:
    return f"req_{secrets.token_urlsafe(18)}"


def new_diagnostic_id() -> str:
    return f"diag_{secrets.token_hex(16)}"


def failure_envelope(
    code: str,
    *,
    owner: str,
    phase: str,
    effect: str,
    retry_safe: bool,
    retry_advised: bool | None = None,
    recovery: dict[str, Any] | None = None,
    request_id: str | None = None,
    diagnostic_id: str | None = None,
    category: str | None = None,
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    resolved_category = category or _category(code, effect)
    resolved_request_id = request_id or current_request_id() or new_request_id()
    if diagnostic_id is None and resolved_category in {"internal", "outcome_unknown"}:
        diagnostic_id = new_diagnostic_id()
    advised = retry_safe and resolved_category in {"rate_limited", "unavailable", "timeout"}
    if retry_advised is not None:
        advised = retry_advised
    if effect in {"applied", "unknown"}:
        retry_safe = False
        advised = False
    if recovery is None:
        recovery = _default_recovery(resolved_category)
    return {
        "schema": FAILURE_SCHEMA,
        "code": code,
        "owner": owner,
        "category": resolved_category,
        "phase": phase,
        "effect": effect,
        "retry": {"safe": retry_safe, "advised": advised, "automatic": False},
        "recovery": recovery,
        "request_id": resolved_request_id,
        "diagnostic_id": diagnostic_id,
        "parameters": dict(parameters or {}),
    }


def is_failure_envelope(value: object) -> bool:
    if not isinstance(value, dict) or value.get("schema") != FAILURE_SCHEMA:
        return False
    required = {
        "schema", "code", "owner", "category", "phase", "effect", "retry",
        "recovery", "request_id", "diagnostic_id", "parameters",
    }
    retry = value.get("retry")
    recovery = value.get("recovery")
    diagnostic_id = value.get("diagnostic_id")
    parameters = value.get("parameters")
    retry_keys_valid = isinstance(retry, dict) and (
        set(retry) >= {"safe", "advised", "automatic"}
        and set(retry) <= {"safe", "advised", "automatic", "after_seconds"}
    )
    return (
        set(value) == required
        and all(
            isinstance(value.get(key), str) and bool(value.get(key))
            for key in ("code", "owner", "category", "phase", "request_id")
        )
        and value.get("effect") in {"known_no_effect", "applied", "unknown", "not_applicable"}
        and retry_keys_valid
        and all(isinstance(retry.get(key), bool) for key in ("safe", "advised", "automatic"))
        and ("after_seconds" not in retry or type(retry["after_seconds"]) is int and retry["after_seconds"] > 0)
        and not (retry.get("advised") and not retry.get("safe"))
        and not (retry.get("automatic") and not (retry.get("safe") and retry.get("advised")))
        and not (
            value.get("effect") in {"applied", "unknown"}
            and (retry.get("safe") or retry.get("advised"))
        )
        and (
            recovery is None
            or isinstance(recovery, dict)
            and isinstance(recovery.get("kind"), str)
            and bool(recovery.get("kind"))
        )
        and (diagnostic_id is None or isinstance(diagnostic_id, str) and bool(diagnostic_id))
        and isinstance(parameters, dict)
    )


def _category(code: str, effect: str) -> str:
    code = code.lower()
    if effect == "unknown" or "unknown" in code:
        return "outcome_unknown"
    if code in {"owner_internal_failure", "owner_failure_contract_violation", "owner_output_contract_violation"}:
        return "internal"
    if "unavailable" in code or "temporarily" in code or "restarted" in code:
        return "unavailable"
    if "rate_limit" in code or "quota" in code:
        return "rate_limited"
    if "timeout" in code:
        return "timeout"
    if code in {"auth_required", "invalid_token", "unauthorized"}:
        return "unauthenticated"
    if "not_found" in code:
        return "not_found"
    if "identity_changed" in code or "corrupt" in code or "mismatch" in code:
        return "integrity"
    if "conflict" in code or "active" in code or "reconciliation_required" in code:
        return "conflict"
    if code.startswith("invalid_") or code.endswith("_invalid"):
        return "invalid_argument"
    return "conflict"


def _default_recovery(category: str) -> dict[str, str] | None:
    return {
        "invalid_argument": {"kind": "correct_input"},
        "unauthenticated": {"kind": "reauthenticate"},
        "forbidden": {"kind": "request_access"},
        "not_found": {"kind": "refresh"},
        "conflict": {"kind": "refresh"},
        "integrity": {"kind": "refresh"},
        "rate_limited": {"kind": "retry_later"},
        "unavailable": {"kind": "retry_later"},
        "timeout": {"kind": "read_status"},
        "internal": {"kind": "contact_support"},
        "outcome_unknown": {"kind": "read_status"},
    }.get(category)
