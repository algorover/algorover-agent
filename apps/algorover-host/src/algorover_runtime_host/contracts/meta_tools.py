"""Authoritative DTOs for the six model-visible MCP meta tools and App-only state."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import json
import re

from algorover_core.contracts.errors import ContractError, require_bool, require_exact_keys, require_int, require_list, require_mapping, require_string
from .operation import EffectCertainty, EffectClass, ExecutionOutcomeStatus, OperationDescriptor, OperationFailure


class PresentationRequest(StrEnum):
    NEVER = "never"
    IF_REQUIRED = "if_required"
    REQUESTED = "requested"


@dataclass(frozen=True)
class ConnectionListInput:
    @classmethod
    def from_dict(cls, value: object) -> "ConnectionListInput":
        require_exact_keys(value, required=set(), context="connection_list")
        return cls()


@dataclass(frozen=True)
class ToolSearchInput:
    query: str
    toolkits: tuple[str, ...]
    effects: tuple[EffectClass, ...]
    limit: int

    @classmethod
    def from_dict(cls, value: object) -> "ToolSearchInput":
        mapping = require_exact_keys(value, required={"query"}, optional={"toolkits", "effects", "limit"}, context="tool_search")
        try:
            result = cls(
                require_string(mapping["query"], "query"),
                tuple(require_string(item, "toolkit") for item in require_list(mapping.get("toolkits", []), "toolkits")),
                tuple(EffectClass(require_string(item, "effect")) for item in require_list(mapping.get("effects", []), "effects")),
                require_int(mapping.get("limit", 8), "limit", minimum=1),
            )
        except ValueError as error:
            raise ContractError("invalid_enum", "effect filter is invalid") from error
        if len(result.query) > 256 or result.limit > 8 or len(result.toolkits) > 7 or len(result.effects) > 7 or len(set(result.toolkits)) != len(result.toolkits) or len(set(result.effects)) != len(result.effects):
            raise ContractError("invalid_input", "tool search bounds are invalid")
        return result


@dataclass(frozen=True)
class ToolGetInput:
    operation_ids: tuple[str, ...]
    include_output_schema: bool

    @classmethod
    def from_dict(cls, value: object) -> "ToolGetInput":
        mapping = require_exact_keys(value, required={"operation_ids"}, optional={"include_output_schema"}, context="tool_get")
        ids = tuple(require_string(item, "operation_id") for item in require_list(mapping["operation_ids"], "operation_ids"))
        include = mapping.get("include_output_schema", True)
        if type(include) is not bool or not 1 <= len(ids) <= 8 or len(ids) != len(set(ids)):
            raise ContractError("invalid_batch", "tool_get requires 1-8 unique IDs")
        return cls(ids, include)


@dataclass(frozen=True)
class ToolExecutionCall:
    call_id: str
    operation_id: str
    schema_revision: str
    authority: str
    arguments: dict[str, object]

    @classmethod
    def from_dict(cls, value: object) -> "ToolExecutionCall":
        mapping = require_exact_keys(value, required={"call_id", "operation_id", "schema_revision", "authority", "arguments"}, context="execute call")
        result = cls(require_string(mapping["call_id"], "call_id"), require_string(mapping["operation_id"], "operation_id"), require_string(mapping["schema_revision"], "schema_revision"), require_string(mapping["authority"], "authority"), require_mapping(mapping["arguments"], "arguments"))
        digest_hex = result.schema_revision.removeprefix("sha256:")
        if result.authority != "direct" or not 1 <= len(result.call_id) <= 128 or not 1 <= len(result.operation_id) <= 128 or not result.schema_revision.startswith("sha256:") or len(digest_hex) != 64 or any(character not in "0123456789abcdef" for character in digest_hex):
            raise ContractError("invalid_authority", "only direct authority is model-visible")
        return result


@dataclass(frozen=True)
class ToolExecuteInput:
    calls: tuple[ToolExecutionCall, ...]
    presentation: PresentationRequest

    @classmethod
    def from_dict(cls, value: object) -> "ToolExecuteInput":
        mapping = require_exact_keys(value, required={"calls", "presentation"}, context="tool_execute")
        calls = tuple(ToolExecutionCall.from_dict(item) for item in require_list(mapping["calls"], "calls"))
        try:
            presentation = PresentationRequest(require_string(mapping["presentation"], "presentation"))
        except ValueError as error:
            raise ContractError("invalid_enum", "presentation is invalid") from error
        if not 1 <= len(calls) <= 8 or len({call.call_id for call in calls}) != len(calls):
            raise ContractError("invalid_batch", "execute requires 1-8 unique call IDs")
        return cls(calls, presentation)


@dataclass(frozen=True)
class ResultPresentInput:
    result_ref: str

    @classmethod
    def from_dict(cls, value: object) -> "ResultPresentInput":
        mapping = require_exact_keys(value, required={"result_ref"}, context="result_present")
        result_ref = require_string(mapping["result_ref"], "result_ref")
        if not _valid_ref(result_ref, "rr_"):
            raise ContractError("invalid_result_ref", "result_ref is invalid")
        return cls(result_ref)


@dataclass(frozen=True)
class ResultStateInput:
    result_ref: str
    revision: int
    action: str
    binding: object | None

    @classmethod
    def from_dict(cls, value: object) -> "ResultStateInput":
        mapping = require_exact_keys(value, required={"result_ref", "revision", "action", "binding"}, context="result_state")
        action = require_string(mapping["action"], "action")
        binding = mapping["binding"]
        if action in {"read", "cancel", "claim", "ack"}:
            if binding is not None:
                raise ContractError("invalid_result_state", "action does not accept binding")
        elif action == "submit":
            raw = require_exact_keys(binding, required={"binding_id"}, context="submit binding")
            binding = {"binding_id": require_string(raw["binding_id"], "binding_id")}
            if len(binding["binding_id"]) > 256:
                raise ContractError("invalid_result_state", "binding_id exceeds bounds")
        elif action == "edit":
            raw = require_exact_keys(binding, required={"text"}, context="edit binding")
            text = require_string(raw["text"], "text")
            if len(text) > 2000:
                raise ContractError("invalid_result_state", "edit text exceeds bounds")
            binding = {"text": text}
        result = cls(require_string(mapping["result_ref"], "result_ref"), require_int(mapping["revision"], "revision"), action, binding)
        if not _valid_ref(result.result_ref, "rr_") or result.action not in {"read", "submit", "cancel", "edit", "claim", "ack"}:
            raise ContractError("invalid_result_state", "App-only result action is invalid")
        return result


# App-only in-chat view state (ADR 0020). The Host owns every value; a card only asks.
# The model shows these kinds with algorover_view_present (ADR 0022, ADR 0023); onboarding opens
# through the plugin's own tool.
PRESENTED_VIEW_KINDS = ("backtest", "configuration", "monitor", "incident", "task", "leaderboard", "installed", "glossary")
VIEW_KINDS = ("onboarding", *PRESENTED_VIEW_KINDS)
VIEW_ACTIONS = (
    "answer", "back", "review", "restart", "recommend", "dashboard_opened", "fork",
    "refresh", "cancel", "save", "backtest", "stop_request", "stop_confirm", "stop_cancel", "select", "page",
)
VIEW_STATUSES = (
    "answering", "review", "recommending", "recommended", "failed",
    "ready", "working", "unavailable", "stale",
    "queued", "running", "cancelling", "completed", "cancelled", "unknown",
    "active", "stopping", "stopped", "attention",
)
VIEW_ACCESS = ("owner", "read_only")
RESULT_OUTCOME_STATUSES = ("completed", "accepted", "failed", "unknown")
_VIEW_ID = re.compile(r"view_[0-9a-f]{32}")
_ACTION_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")
_FAILURE_CODE = re.compile(r"[a-z0-9_]{1,64}")
MAX_VIEW_PARAMS_BYTES = 1024
MAX_VIEW_PAYLOAD_BYTES = 4096


def _view_kind(value: object) -> str:
    kind = require_string(value, "kind")
    if kind not in VIEW_KINDS:
        raise ContractError("invalid_view", "view kind is unknown")
    return kind


def _view_id(value: object) -> str:
    view_id = require_string(value, "view_id")
    if _VIEW_ID.fullmatch(view_id) is None:
        raise ContractError("invalid_view", "view_id is invalid")
    return view_id


def _bounded_object(value: object, name: str, limit: int) -> dict[str, object]:
    mapping = require_mapping(value, name)
    if len(json.dumps(mapping, ensure_ascii=False, separators=(",", ":"))) > limit:
        raise ContractError("invalid_view", f"{name} exceeds bounds")
    return dict(mapping)


@dataclass(frozen=True)
class ViewOpenInput:
    kind: str
    params: dict[str, object]

    @classmethod
    def from_dict(cls, value: object) -> "ViewOpenInput":
        mapping = require_exact_keys(value, required={"kind", "params"}, context="view_open")
        return cls(_view_kind(mapping["kind"]), _bounded_object(mapping["params"], "params", MAX_VIEW_PARAMS_BYTES))


@dataclass(frozen=True)
class ViewPresentInput:
    """What the model asks to show: one card kind and the owner references it projects."""

    kind: str
    params: dict[str, object]

    @classmethod
    def from_dict(cls, value: object) -> "ViewPresentInput":
        mapping = require_exact_keys(value, required={"kind", "params"}, context="view_present")
        kind = _view_kind(mapping["kind"])
        if kind not in PRESENTED_VIEW_KINDS:
            raise ContractError("invalid_view", "this view kind is not presented by the model")
        return cls(kind, _bounded_object(mapping["params"], "params", MAX_VIEW_PARAMS_BYTES))


@dataclass(frozen=True)
class ViewGetInput:
    view_id: str
    kind: str

    @classmethod
    def from_dict(cls, value: object) -> "ViewGetInput":
        mapping = require_exact_keys(value, required={"view_id", "kind"}, context="view_get")
        return cls(_view_id(mapping["view_id"]), _view_kind(mapping["kind"]))


@dataclass(frozen=True)
class ViewActInput:
    view_id: str
    kind: str
    expected_revision: int
    action_id: str
    action: str
    payload: dict[str, object]

    @classmethod
    def from_dict(cls, value: object) -> "ViewActInput":
        mapping = require_exact_keys(
            value,
            required={"view_id", "kind", "expected_revision", "action_id", "action", "payload"},
            context="view_act",
        )
        action_id = require_string(mapping["action_id"], "action_id")
        action = require_string(mapping["action"], "action")
        if _ACTION_ID.fullmatch(action_id) is None or action not in VIEW_ACTIONS:
            raise ContractError("invalid_view", "view action is invalid")
        return cls(
            _view_id(mapping["view_id"]),
            _view_kind(mapping["kind"]),
            require_int(mapping["expected_revision"], "expected_revision"),
            action_id,
            action,
            _bounded_object(mapping["payload"], "payload", MAX_VIEW_PAYLOAD_BYTES),
        )


@dataclass(frozen=True)
class ViewOutput:
    view_id: str
    kind: str
    revision: int
    status: str
    access: str
    conflict: bool
    state: dict[str, object]
    model_summary: str

    @classmethod
    def from_dict(cls, value: object) -> "ViewOutput":
        mapping = require_exact_keys(
            value,
            required={"view_id", "kind", "revision", "status", "access", "conflict", "state", "model_summary"},
            context="view output",
        )
        result = cls(
            _view_id(mapping["view_id"]),
            _view_kind(mapping["kind"]),
            require_int(mapping["revision"], "revision"),
            require_string(mapping["status"], "status"),
            require_string(mapping["access"], "access"),
            require_bool(mapping["conflict"], "conflict"),
            dict(require_mapping(mapping["state"], "state")),
            mapping["model_summary"],
        )
        # Empty when the model needs nothing (the user is still answering).
        if not isinstance(result.model_summary, str) or result.status not in VIEW_STATUSES or result.access not in VIEW_ACCESS or len(result.model_summary) > 2048:
            raise ContractError("invalid_output", "view output is invalid")
        return result


@dataclass(frozen=True)
class ResultPresentOutput:
    presented: bool
    result_ref: str

    @classmethod
    def from_dict(cls, value: object) -> "ResultPresentOutput":
        mapping = require_exact_keys(value, required={"presented", "result_ref"}, context="result present output")
        result = cls(require_bool(mapping["presented"], "presented"), require_string(mapping["result_ref"], "result_ref"))
        if not _valid_ref(result.result_ref, "rr_"):
            raise ContractError("invalid_output", "result present output is invalid")
        return result


@dataclass(frozen=True)
class ConnectionRef:
    connection_ref: str
    toolkit: str
    label: str
    state: str

    @classmethod
    def from_dict(cls, value: object) -> "ConnectionRef":
        mapping = require_exact_keys(value, required={"connection_ref", "toolkit", "label", "state"}, context="connection")
        result = cls(*(require_string(mapping[key], key) for key in ("connection_ref", "toolkit", "label", "state")))
        if not _valid_ref(result.connection_ref, "conn_") or result.state not in {"ready", "attention", "unavailable"}:
            raise ContractError("invalid_connection", "connection reference is invalid")
        return result


@dataclass(frozen=True)
class ConnectionListOutput:
    connections: tuple[ConnectionRef, ...]

    @classmethod
    def from_dict(cls, value: object) -> "ConnectionListOutput":
        mapping = require_exact_keys(value, required={"connections"}, context="connection output")
        rows = tuple(ConnectionRef.from_dict(item) for item in require_list(mapping["connections"], "connections"))
        if len(rows) > 128:
            raise ContractError("invalid_output", "connection output exceeds bounds")
        return cls(rows)


@dataclass(frozen=True)
class ToolSearchOperation:
    id: str
    toolkit: str
    title: str
    summary: str
    effect: EffectClass
    job_mode: str

    @classmethod
    def from_dict(cls, value: object) -> "ToolSearchOperation":
        mapping = require_exact_keys(value, required={"id", "toolkit", "title", "summary", "effect", "job_mode"}, context="search operation")
        try:
            result = cls(require_string(mapping["id"], "id"), require_string(mapping["toolkit"], "toolkit"), require_string(mapping["title"], "title"), require_string(mapping["summary"], "summary"), EffectClass(require_string(mapping["effect"], "effect")), require_string(mapping["job_mode"], "job_mode"))
        except ValueError as error:
            raise ContractError("invalid_enum", "search operation effect is invalid") from error
        if result.job_mode not in {"inline", "async", "persistent"}:
            raise ContractError("invalid_enum", "search operation job mode is invalid")
        return result


@dataclass(frozen=True)
class WorkflowHint:
    id: str
    title: str
    operation_ids: tuple[str, ...]
    steps: tuple[str, ...]
    pitfalls: tuple[str, ...]

    @classmethod
    def from_dict(cls, value: object) -> "WorkflowHint":
        mapping = require_exact_keys(value, required={"id", "title", "operation_ids", "steps", "pitfalls"}, context="workflow hint")
        result = cls(require_string(mapping["id"], "id"), require_string(mapping["title"], "title"), tuple(require_string(item, "operation_id") for item in require_list(mapping["operation_ids"], "operation_ids")), tuple(require_string(item, "step") for item in require_list(mapping["steps"], "steps")), tuple(require_string(item, "pitfall") for item in require_list(mapping["pitfalls"], "pitfalls")))
        if not 1 <= len(result.operation_ids) <= 8 or len(set(result.operation_ids)) != len(result.operation_ids) or not 1 <= len(result.steps) <= 8 or len(result.pitfalls) > 8:
            raise ContractError("invalid_output", "workflow hint exceeds bounds")
        return result


@dataclass(frozen=True)
class ToolSearchOutput:
    operations: tuple[ToolSearchOperation, ...]
    workflow_hints: tuple[WorkflowHint, ...]

    @classmethod
    def from_dict(cls, value: object) -> "ToolSearchOutput":
        mapping = require_exact_keys(value, required={"operations", "workflow_hints"}, context="tool search output")
        result = cls(tuple(ToolSearchOperation.from_dict(item) for item in require_list(mapping["operations"], "operations")), tuple(WorkflowHint.from_dict(item) for item in require_list(mapping["workflow_hints"], "workflow_hints")))
        if len(result.operations) > 8 or len(result.workflow_hints) > 3:
            raise ContractError("invalid_output", "search output exceeds bounds")
        return result


@dataclass(frozen=True)
class ToolGetOutput:
    operations: tuple[object, ...]

    @classmethod
    def from_dict(cls, value: object, *, include_output_schema: bool = True) -> "ToolGetOutput":
        mapping = require_exact_keys(value, required={"operations"}, context="tool get output")
        raw_rows = require_list(mapping["operations"], "operations")
        if include_output_schema:
            rows = tuple(OperationDescriptor.from_dict(item) for item in raw_rows)
        else:
            required = {"id", "toolkit", "title", "summary", "schema_revision", "profiles", "effect", "approval", "secret", "job_mode", "capability_requirements", "input_schema", "model_visible", "binding", "failure_codes", "safety"}
            rows = tuple(require_exact_keys(item, required=required, context="operation without output schema") for item in raw_rows)
        if not 1 <= len(rows) <= 8:
            raise ContractError("invalid_output", "get output requires 1-8 operations")
        return cls(rows)


@dataclass(frozen=True)
class ExecutionOutcome:
    call_id: str
    operation_id: str
    status: ExecutionOutcomeStatus
    effect: EffectCertainty
    retry_safe: bool
    output: object | None
    job_ref: str | None
    failure: OperationFailure | None

    @classmethod
    def from_dict(cls, value: object) -> "ExecutionOutcome":
        mapping = require_exact_keys(value, required={"call_id", "operation_id", "status", "effect", "retry_safe", "output", "job_ref", "failure"}, context="execution outcome")
        try:
            result = cls(require_string(mapping["call_id"], "call_id"), require_string(mapping["operation_id"], "operation_id"), ExecutionOutcomeStatus(require_string(mapping["status"], "status")), EffectCertainty(require_string(mapping["effect"], "effect")), require_bool(mapping["retry_safe"], "retry_safe"), mapping["output"], None if mapping["job_ref"] is None else require_string(mapping["job_ref"], "job_ref"), None if mapping["failure"] is None else OperationFailure.from_dict(mapping["failure"]))
        except ValueError as error:
            raise ContractError("invalid_enum", "outcome enum is invalid") from error
        if not 1 <= len(result.call_id) <= 128 or not 1 <= len(result.operation_id) <= 128:
            raise ContractError("invalid_outcome", "outcome identity exceeds bounds")
        if result.job_ref is not None and not _valid_ref(result.job_ref, "job_"):
            raise ContractError("invalid_outcome", "job_ref is invalid")
        _validate_outcome(result.status, result.effect, result.retry_safe, result.output, result.job_ref, result.failure)
        return result


@dataclass(frozen=True)
class ToolExecuteOutput:
    outcomes: tuple[ExecutionOutcome, ...]
    result_ref: str | None

    @classmethod
    def from_dict(cls, value: object) -> "ToolExecuteOutput":
        mapping = require_exact_keys(value, required={"outcomes", "result_ref"}, context="execute output")
        outcomes = tuple(ExecutionOutcome.from_dict(item) for item in require_list(mapping["outcomes"], "outcomes"))
        result_ref = None if mapping["result_ref"] is None else require_string(mapping["result_ref"], "result_ref")
        if not 1 <= len(outcomes) <= 8 or (result_ref is not None and not _valid_ref(result_ref, "rr_")):
            raise ContractError("invalid_output", "execute output is invalid")
        return cls(outcomes, result_ref)


@dataclass(frozen=True)
class ResultStateOutput:
    result_ref: str
    revision: int
    state: str
    snapshot: dict[str, object] | None
    outcome: dict[str, object] | None = None
    expires_at: str | None = None

    @classmethod
    def from_dict(cls, value: object) -> "ResultStateOutput":
        mapping = require_exact_keys(value, required={"result_ref", "revision", "state", "snapshot", "outcome", "expires_at"}, context="result state output")
        outcome = None
        if mapping["outcome"] is not None:
            raw_outcome = require_exact_keys(mapping["outcome"], required={"status", "failure_code"}, context="result outcome")
            outcome = {"status": require_string(raw_outcome["status"], "status"), "failure_code": optional_failure_code(raw_outcome["failure_code"])}
            if outcome["status"] not in RESULT_OUTCOME_STATUSES:
                raise ContractError("invalid_output", "result outcome is invalid")
        expires_at = None if mapping["expires_at"] is None else require_string(mapping["expires_at"], "expires_at")
        snapshot = None
        if mapping["snapshot"] is not None:
            raw = require_exact_keys(mapping["snapshot"], required={"kind", "title", "summary", "resource_refs"}, context="result snapshot")
            snapshot = {"kind": require_string(raw["kind"], "kind"), "title": require_string(raw["title"], "title"), "summary": require_string(raw["summary"], "summary"), "resource_refs": [require_string(item, "resource_ref") for item in require_list(raw["resource_refs"], "resource_refs")]}
            if len(snapshot["title"]) > 128 or len(snapshot["summary"]) > 2048 or len(snapshot["resource_refs"]) > 16:
                raise ContractError("invalid_output", "result snapshot exceeds bounds")
        result = cls(require_string(mapping["result_ref"], "result_ref"), require_int(mapping["revision"], "revision"), require_string(mapping["state"], "state"), snapshot, outcome, expires_at)
        if not _valid_ref(result.result_ref, "rr_") or result.state not in {"available", "submitted", "resolved", "failed", "unknown", "cancelled", "expired"}:
            raise ContractError("invalid_output", "result state output is invalid")
        return result


def optional_failure_code(value: object) -> str | None:
    if value is None:
        return None
    code = require_string(value, "failure_code")
    if _FAILURE_CODE.fullmatch(code) is None:
        raise ContractError("invalid_output", "failure code is invalid")
    return code


def meta_tool_schemas() -> dict[str, object]:
    from .operation import operation_descriptor_schema
    descriptor = operation_descriptor_schema()
    descriptor_without_output = {
        **descriptor,
        "properties": {key: value for key, value in descriptor["properties"].items() if key != "output_schema"},
        "required": [key for key in descriptor["required"] if key != "output_schema"],
    }
    digest = {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"}
    connection = _strict({"connection_ref": {"type": "string", "pattern": "^conn_[A-Za-z0-9_-]{16,128}$"}, "toolkit": {"type": "string"}, "label": {"type": "string"}, "state": {"enum": ["ready", "attention", "unavailable"]}})
    search_operation = _strict({"id": {"type": "string"}, "toolkit": {"type": "string"}, "title": {"type": "string"}, "summary": {"type": "string"}, "effect": {"enum": [value.value for value in EffectClass]}, "job_mode": {"enum": ["inline", "async", "persistent"]}})
    workflow = _strict({"id": {"type": "string"}, "title": {"type": "string"}, "operation_ids": {"type": "array", "minItems": 1, "maxItems": 8, "uniqueItems": True, "items": {"type": "string"}}, "steps": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"type": "string"}}, "pitfalls": {"type": "array", "maxItems": 8, "items": {"type": "string"}}})
    snapshot = _strict({"kind": {"type": "string"}, "title": {"type": "string", "maxLength": 128}, "summary": {"type": "string", "maxLength": 2048}, "resource_refs": {"type": "array", "maxItems": 16, "items": {"type": "string"}}})
    result_outcome = _strict({"status": {"enum": list(RESULT_OUTCOME_STATUSES)}, "failure_code": {"anyOf": [{"type": "null"}, {"type": "string", "pattern": "^[a-z0-9_]{1,64}$"}]}})
    result_state = _strict({"result_ref": {"type": "string", "pattern": "^rr_[A-Za-z0-9_-]{16,128}$"}, "revision": {"type": "integer", "minimum": 0}, "state": {"enum": ["available", "submitted", "resolved", "failed", "unknown", "cancelled", "expired"]}, "snapshot": {"anyOf": [{"type": "null"}, snapshot]}, "outcome": {"anyOf": [{"type": "null"}, result_outcome]}, "expires_at": {"type": ["string", "null"]}})
    view_ref = {"type": "string", "pattern": "^view_[0-9a-f]{32}$"}
    view_kind = {"enum": list(VIEW_KINDS)}
    view_output = _strict({"view_id": view_ref, "kind": view_kind, "revision": {"type": "integer", "minimum": 0}, "status": {"enum": list(VIEW_STATUSES)}, "access": {"enum": list(VIEW_ACCESS)}, "conflict": {"type": "boolean"}, "state": {"type": "object"}, "model_summary": {"type": "string", "maxLength": 2048}})
    recovery = {"oneOf": [{"type": "null"}, *[_strict({"kind": {"const": kind}}) for kind in ("correct_input", "confirm_exact_intent", "reconnect")], _strict({"kind": {"const": "read_status"}, "reference_field": {"type": "string"}}), _strict({"kind": {"const": "retry_later"}, "minimum_delay_seconds": {"type": "integer", "minimum": 0}, "max_attempts": {"type": "integer", "minimum": 1}}), _strict({"kind": {"const": "contact_support"}, "audit_id": {"type": "string"}})]}
    failure = _strict({"code": {"type": "string", "pattern": "^[a-z0-9_]{1,64}$"}, "effect": {"enum": ["known_no_effect", "applied", "unknown"]}, "retry_safe": {"type": "boolean"}, "recovery": recovery})
    def bound_failure(effect: str, retry: bool) -> dict[str, object]:
        return _strict({**failure["properties"], "effect": {"const": effect}, "retry_safe": {"const": retry}})
    outcome_base = {"call_id": {"type": "string", "minLength": 1, "maxLength": 128}, "operation_id": {"type": "string", "minLength": 1, "maxLength": 128}}
    outcome = {"oneOf": [
        _strict({**outcome_base, "status": {"const": "completed"}, "effect": {"enum": ["known_no_effect", "applied"]}, "retry_safe": {"type": "boolean"}, "output": {}, "job_ref": {"type": "null"}, "failure": {"type": "null"}}),
        _strict({**outcome_base, "status": {"const": "accepted"}, "effect": {"const": "known_no_effect"}, "retry_safe": {"type": "boolean"}, "output": {"type": "null"}, "job_ref": {"type": "string", "pattern": "^job_[A-Za-z0-9_-]{16,128}$"}, "failure": {"type": "null"}}),
        _strict({**outcome_base, "status": {"const": "input_required"}, "effect": {"const": "known_no_effect"}, "retry_safe": {"type": "boolean"}, "output": {"type": "null"}, "job_ref": {"type": "null"}, "failure": {"type": "null"}}),
        *[_strict({**outcome_base, "status": {"const": "failed"}, "effect": {"const": effect}, "retry_safe": {"const": retry}, "output": {"type": "null"}, "job_ref": {"type": "null"}, "failure": bound_failure(effect, retry)}) for effect, retry in (("known_no_effect", True), ("known_no_effect", False), ("applied", False))],
        _strict({**outcome_base, "status": {"const": "unknown"}, "effect": {"const": "unknown"}, "retry_safe": {"const": False}, "output": {"type": "null"}, "job_ref": {"type": "null"}, "failure": bound_failure("unknown", False)}),
        *[_strict({**outcome_base, "status": {"const": "skipped"}, "effect": {"const": "known_no_effect"}, "retry_safe": {"const": retry}, "output": {"type": "null"}, "job_ref": {"type": "null"}, "failure": bound_failure("known_no_effect", retry)}) for retry in (True, False)],
    ]}
    state_base = {"result_ref": {"type": "string", "pattern": "^rr_[A-Za-z0-9_-]{16,128}$"}, "revision": {"type": "integer", "minimum": 0}}
    result_state_input = {"oneOf": [
        *[_strict({**state_base, "action": {"const": action}, "binding": {"type": "null"}}) for action in ("read", "cancel", "claim", "ack")],
        _strict({**state_base, "action": {"const": "submit"}, "binding": _strict({"binding_id": {"type": "string", "minLength": 1, "maxLength": 256}})}),
        _strict({**state_base, "action": {"const": "edit"}, "binding": _strict({"text": {"type": "string", "minLength": 1, "maxLength": 2000}})}),
    ]}
    return {
        "algorover_connection_list": {"input": _strict({}), "output": _strict({"connections": {"type": "array", "maxItems": 128, "items": connection}})},
        "algorover_tool_search": {"input": {"type": "object", "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 256}, "toolkits": {"type": "array", "maxItems": 7, "uniqueItems": True, "items": {"type": "string"}}, "effects": {"type": "array", "maxItems": 7, "uniqueItems": True, "items": {"enum": [value.value for value in EffectClass]}}, "limit": {"type": "integer", "minimum": 1, "maximum": 8}}, "required": ["query"], "additionalProperties": False}, "output": _strict({"operations": {"type": "array", "maxItems": 8, "items": search_operation}, "workflow_hints": {"type": "array", "maxItems": 3, "items": workflow}})},
        "algorover_tool_get": {"input": {"type": "object", "properties": {"operation_ids": {"type": "array", "minItems": 1, "maxItems": 8, "uniqueItems": True, "items": {"type": "string"}}, "include_output_schema": {"type": "boolean"}}, "required": ["operation_ids"], "additionalProperties": False}, "output": _strict({"operations": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"oneOf": [descriptor, descriptor_without_output]}}})},
        "algorover_tool_execute": {"input": _strict({"calls": {"type": "array", "minItems": 1, "maxItems": 8, "items": _strict({"call_id": {"type": "string", "minLength": 1, "maxLength": 128}, "operation_id": {"type": "string", "minLength": 1, "maxLength": 128}, "schema_revision": digest, "authority": {"const": "direct"}, "arguments": {"type": "object"}})}, "presentation": {"enum": [value.value for value in PresentationRequest]}}), "output": _strict({"outcomes": {"type": "array", "minItems": 1, "maxItems": 8, "items": outcome}, "result_ref": {"type": ["string", "null"], "pattern": "^rr_[A-Za-z0-9_-]{16,128}$"}})},
        "algorover_result_present": {"input": _strict({"result_ref": {"type": "string", "pattern": "^rr_[A-Za-z0-9_-]{16,128}$"}}), "output": _strict({"presented": {"type": "boolean"}, "result_ref": {"type": "string", "pattern": "^rr_[A-Za-z0-9_-]{16,128}$"}})},
        "algorover_result_state": {"input": result_state_input, "output": result_state},
        "algorover_view_present": {"input": _strict({"kind": {"enum": list(PRESENTED_VIEW_KINDS)}, "params": {"type": "object"}}), "output": view_output},
        "algorover_view_open": {"input": _strict({"kind": view_kind, "params": {"type": "object"}}), "output": view_output},
        "algorover_view_get": {"input": _strict({"view_id": view_ref, "kind": view_kind}), "output": view_output},
        "algorover_view_act": {"input": _strict({"view_id": view_ref, "kind": view_kind, "expected_revision": {"type": "integer", "minimum": 0}, "action_id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{8,64}$"}, "action": {"enum": list(VIEW_ACTIONS)}, "payload": {"type": "object"}}), "output": view_output},
    }


def _strict(properties: dict[str, object]) -> dict[str, object]:
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def _valid_ref(value: str, prefix: str) -> bool:
    suffix = value.removeprefix(prefix)
    return value.startswith(prefix) and 16 <= len(suffix) <= 128 and all(character.isascii() and (character.isalnum() or character in "_-") for character in suffix)


def _validate_outcome(status, effect, retry_safe, output, job_ref, failure) -> None:
    if status is ExecutionOutcomeStatus.COMPLETED:
        valid = effect in {EffectCertainty.KNOWN_NO_EFFECT, EffectCertainty.APPLIED} and failure is None and job_ref is None
    elif status is ExecutionOutcomeStatus.ACCEPTED:
        valid = effect is EffectCertainty.KNOWN_NO_EFFECT and failure is None and output is None and job_ref is not None
    elif status is ExecutionOutcomeStatus.INPUT_REQUIRED:
        valid = effect is EffectCertainty.KNOWN_NO_EFFECT and failure is None and output is None and job_ref is None
    elif status is ExecutionOutcomeStatus.SKIPPED:
        valid = effect is EffectCertainty.KNOWN_NO_EFFECT and failure is not None and output is None and job_ref is None
    elif status is ExecutionOutcomeStatus.UNKNOWN:
        valid = effect is EffectCertainty.UNKNOWN and not retry_safe and failure is not None and output is None and job_ref is None
    else:
        valid = effect in {EffectCertainty.KNOWN_NO_EFFECT, EffectCertainty.APPLIED} and failure is not None and output is None and job_ref is None
    if failure is not None and (failure.effect is not effect or failure.retry_safe != retry_safe):
        valid = False
    if not valid:
        raise ContractError("invalid_outcome", "execution outcome state is contradictory")
