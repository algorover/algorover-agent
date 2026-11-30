"""The failure diagnosis card (ADR 0022): what happened, what it affected, what to do next.

It projects the read-only diagnostics owner (``diagnostics.failure.list`` / ``.explain``) and never
retries, cancels or repairs anything; the next steps are the owner's words. Without a reference it
lists the recent failures and the user picks one.
"""

from __future__ import annotations

from algorover_runtime_host.application.views import Applied, ViewContext
from algorover_core.contracts.errors import ContractError, ViewParameterError

from .common import ViewOwners, code, failure_code, items, mapping, output_of, require_params, text

LIST_HOURS = 72
LIST_LIMIT = 10
_REFERENCE_LIMIT = 256


def _reference(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= _REFERENCE_LIMIT or not value.isprintable():
        raise ViewParameterError("reference", "reference is a job_ref, run_ref, instance_id or diagnostic id of at most 256 characters",
                                 unknown=[value])
    return value


def project_subject(subject: dict[str, object]) -> dict[str, object]:
    return {key: text(subject.get(key), 256 if key == "headline" else 128)
            for key in ("reference", "source", "kind", "state", "occurred_at", "code", "phase", "effect", "strategy", "job_ref", "venue", "mode")}


def project_explanation(output: dict[str, object]) -> dict[str, object]:
    failure = mapping(output.get("failure"))
    recovery = mapping(failure.get("recovery"))
    return {
        "subject": project_subject(mapping(output.get("subject"))),
        "failure": {"code": code(failure.get("code")), "category": text(failure.get("category"), 64),
                    "effect": text(failure.get("effect"), 32), "retry_safe": failure.get("retry_safe") is True,
                    "recovery": code(recovery.get("kind")), "diagnostic_id": text(failure.get("diagnostic_id"), 64)},
        "effect_guidance": text(output.get("effect_guidance"), 512),
        "matches": [{"title": text(match.get("title"), 160), "category": text(match.get("category"), 64),
                     "confidence": code(match.get("confidence")), "cause": text(match.get("cause"), 600),
                     "actions": [text(action, 300) for action in match.get("actions") or [] if text(action, 300)][:5],
                     "verify": text(match.get("verify"), 300)} for match in items(output.get("matches"), 3)],
        "gaps": [code(gap) for gap in output.get("gaps") or [] if code(gap)][:8],
        "evidence_count": len(items(mapping(output.get("evidence")).get("log_events"), 40)),
    }


class IncidentView:
    """Params: ``reference`` (a job, run, request, diagnostic or trading reference) or nothing (recent failures)."""

    name = "incident"

    def __init__(self, owners: ViewOwners) -> None:
        self._owners = owners

    def initial_state(self, params: dict[str, object], context: ViewContext) -> dict[str, object]:
        require_params(params, set(), {"reference"})
        reference = _reference(params["reference"]) if "reference" in params else None
        return {"reference": reference, "failures": None, "explanation": None, "unavailable": None, "refreshed_at": None}

    def status(self, state: dict[str, object], pending: bool) -> str:
        if pending:
            return "working"
        return "unavailable" if state.get("unavailable") else "ready"

    def refresh(self, state: dict[str, object], context: ViewContext) -> dict[str, object] | None:
        if state.get("unavailable") or state.get("refreshed_at") is not None:
            return None  # read once; the user asks again with "check again"
        return self._read(state, context)

    def apply(self, state: dict[str, object], action: str, payload: dict[str, object], context: ViewContext) -> Applied:
        if action == "select":
            if set(payload) != {"reference"}:
                raise ContractError("view_action_invalid", "select one failure")
            reference = _reference(payload["reference"])
            if not any(item.get("reference") == reference for item in state.get("failures") or []):
                raise ContractError("view_action_invalid", "only a listed failure can be selected")
            selected = {**state, "reference": reference, "explanation": None}
            return Applied(selected, effect=lambda: self._read(selected, context))
        if action == "refresh":
            if payload:
                raise ContractError("view_action_invalid", "action payload is invalid")
            return Applied(state, effect=lambda: self._read({**state, "unavailable": None}, context))
        raise ContractError("view_action_invalid", "action is not available for a diagnosis")

    def settle(self, state: dict[str, object], result: object, context: ViewContext) -> dict[str, object]:
        return result if isinstance(result, dict) else {**state, "unavailable": {"code": "owner_unavailable"}}

    def interrupted(self, state: dict[str, object]) -> dict[str, object]:
        return state

    def summary(self, view_id: str, state: dict[str, object], status: str) -> str:
        return ""

    def describe(self, state: dict[str, object], status: str) -> str:
        explanation = state.get("explanation")
        if status == "unavailable":
            return f"AlgoRover diagnosis is unavailable: {(state.get('unavailable') or {}).get('code')}."
        if not isinstance(explanation, dict):
            count = len(state.get("failures") or [])
            return f"AlgoRover recent failures: {count} in the last {LIST_HOURS} hours; the user picks one in the card."
        subject, failure = explanation["subject"], explanation["failure"]
        top = explanation["matches"][0] if explanation["matches"] else {}
        return (f"AlgoRover diagnosis of {subject.get('reference')}: {subject.get('headline') or failure.get('code')}. "
                f"Effect: {failure.get('effect')}. {explanation.get('effect_guidance') or ''} "
                f"Likely cause: {top.get('cause') or 'unclassified'}. Diagnostics are read-only; act only on the user's request.")

    def _read(self, state: dict[str, object], context: ViewContext) -> dict[str, object]:
        state = {**state, "refreshed_at": context.now}
        if state.get("reference") is None:
            outcome = self._owners.run(context.profile, "diagnostics.failure.list", {"since_hours": LIST_HOURS, "limit": LIST_LIMIT})
            output = output_of(outcome)
            if output is None:
                return {**state, "unavailable": {"code": failure_code(outcome)}}
            return {**state, "failures": [project_subject(item) for item in items(output.get("failures"), LIST_LIMIT)],
                    "truncated": bool(output.get("truncated")), "unavailable": None}
        outcome = self._owners.run(context.profile, "diagnostics.failure.explain", {"reference": state["reference"]})
        output = output_of(outcome)
        if output is None:
            return {**state, "unavailable": {"code": failure_code(outcome)}}
        return {**state, "explanation": project_explanation(output), "unavailable": None}
