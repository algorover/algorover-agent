"""Additive public Failure Envelope V2 projection for Runtime HTTP peers."""

from __future__ import annotations

import secrets
from typing import Any


FAILURE_SCHEMA = "algorover-failure-v2"


def diagnostic_id() -> str:
    return f"diag_{secrets.token_hex(16)}"


def failure_envelope(
    code: str,
    *,
    request_id: str,
    phase: str,
    effect: str = "known_no_effect",
    retry_safe: bool = False,
    recovery: dict[str, Any] | None = None,
) -> dict[str, Any]:
    category = _category(code, effect)
    audit_id = recovery.get("audit_id") if isinstance(recovery, dict) else None
    opaque = audit_id if isinstance(audit_id, str) and audit_id.startswith("diag_") else None
    if opaque is None and category in {"internal", "outcome_unknown"}:
        opaque = diagnostic_id()
    retry_advised = retry_safe and category in {"rate_limited", "unavailable", "timeout"}
    recovery_value = None if recovery is None else {
        key: value for key, value in recovery.items() if key != "audit_id"
    }
    if recovery_value == {}:
        recovery_value = None
    if recovery_value is None:
        recovery_value = _default_recovery(category)
    return {
        "schema": FAILURE_SCHEMA,
        "code": code,
        "owner": "runtime-host",
        "category": category,
        "phase": phase,
        "effect": effect,
        "retry": {
            "safe": retry_safe,
            "advised": retry_advised,
            "automatic": False,
        },
        "recovery": recovery_value,
        "request_id": request_id,
        "diagnostic_id": opaque,
        "parameters": {},
    }


def attach_http_failure(
    body: dict[str, object],
    *,
    request_id: str,
    status: int,
) -> dict[str, object]:
    if "failure" in body:
        return body
    legacy = body.get("error")
    if isinstance(legacy, dict):
        code = legacy.get("code")
    else:
        code = legacy
    stable_code = code if isinstance(code, str) and code else _status_code(status)
    return {
        **body,
        "failure": failure_envelope(
            stable_code,
            request_id=request_id,
            phase="http_request",
        ),
    }


def attach_outcome_failure(output: object, *, request_id: str) -> object:
    if not isinstance(output, dict):
        return output
    outcomes = output.get("outcomes")
    if not isinstance(outcomes, list):
        return output
    projected: list[object] = []
    changed = False
    for raw in outcomes:
        if not isinstance(raw, dict) or not isinstance(raw.get("failure"), dict):
            projected.append(raw)
            continue
        row = dict(raw)
        failure = raw["failure"]
        code = failure.get("code")
        effect = failure.get("effect")
        retry_safe = failure.get("retry_safe")
        recovery = failure.get("recovery")
        row["failure_v2"] = failure_envelope(
            code if isinstance(code, str) else "owner_failure_contract_violation",
            request_id=request_id,
            phase="operation_execute",
            effect=effect if isinstance(effect, str) else "known_no_effect",
            retry_safe=retry_safe is True,
            recovery=recovery if isinstance(recovery, dict) else None,
        )
        projected.append(row)
        changed = True
    return {**output, "outcomes": projected} if changed else output


def _category(code: str, effect: str) -> str:
    if effect == "unknown" or code.endswith("_unknown") or "effect_unknown" in code:
        return "outcome_unknown"
    if code in {"owner_internal_failure", "owner_failure_contract_violation", "owner_output_contract_violation"}:
        return "internal"
    if "rate_limit" in code or "quota" in code:
        return "rate_limited"
    if "timeout" in code:
        return "timeout"
    if code in {"unauthorized", "auth_required", "invalid_token"}:
        return "unauthenticated"
    if "not_found" in code:
        return "not_found"
    if "conflict" in code or "active" in code or "reconciliation_required" in code:
        return "conflict"
    if "identity_changed" in code or "corrupt" in code or "mismatch" in code:
        return "integrity"
    if "unavailable" in code or "temporarily" in code or "terminated" in code:
        return "unavailable"
    if code.startswith("invalid_") or code.endswith("_invalid") or code in {"invalid_body_size"}:
        return "invalid_argument"
    return "conflict"


def _default_recovery(category: str) -> dict[str, str] | None:
    return {
        "invalid_argument": {"kind": "correct_input"},
        "unauthenticated": {"kind": "reauthenticate"},
        "not_found": {"kind": "refresh"},
        "rate_limited": {"kind": "retry_later"},
        "unavailable": {"kind": "retry_later"},
        "timeout": {"kind": "read_status"},
        "internal": {"kind": "contact_support"},
        "outcome_unknown": {"kind": "read_status"},
    }.get(category)


def _status_code(status: int) -> str:
    return {
        400: "invalid_request",
        401: "unauthorized",
        403: "forbidden",
        404: "not_found",
        409: "conflict",
        413: "invalid_body_size",
        429: "rate_limited",
        503: "service_unavailable",
        504: "timeout",
    }.get(status, "owner_internal_failure")
