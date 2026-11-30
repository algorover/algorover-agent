"""Transport-independent Runtime Host application service."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import logging
import re
import secrets
import sys
import threading
from threading import Lock
import time
from typing import Callable, Mapping, Protocol
import uuid

from algorover_core.contracts.errors import ContractError, ViewParameterError
from algorover_core.contracts.schema_validation import ensure_supported_schema, validate_instance
from algorover_runtime_host.contracts.operation import (
    EffectCertainty,
    EffectClass,
    ApprovalClass,
    IdempotencyMode,
    OperationDescriptor,
    OperationRegistry,
    OperationFailure,
    RecoveryDirective,
    RuntimeProfile,
    first_operation_registry,
)
from algorover_core.contracts.canonical import json_value
from algorover_core.trading.quantity_units import quantity_text, valid_unit
from algorover_runtime_host.contracts.meta_tools import (
    ResultStateInput,
    ToolExecutionCall,
    ViewActInput,
    ViewGetInput,
    ViewOpenInput,
    ViewPresentInput,
)
from algorover_runtime_host.application.execution_context import current_request_id, execution_request
from algorover_runtime_host.application.presentation_store import CONFIRMATIONS, MemoryPresentationStore, PresentationStore
from algorover_runtime_host.application.views import OnboardingView, ViewService
from algorover_runtime_host.application.view_kinds import ViewOwners, presented_kinds, task_events
from algorover_runtime_host.application.view_kinds.common import output_of, version_run

LOGGER = logging.getLogger(__name__)


class TypedOperationBinding(Protocol):
    """Decode exact arguments before invoking an application owner."""

    def invoke(self, arguments: object) -> object: ...


@dataclass(frozen=True)
class BindingResult:
    status: str
    effect: EffectCertainty
    retry_safe: bool
    output: object | None
    job_ref: str | None

    def __post_init__(self) -> None:
        if self.status == "accepted":
            if self.effect is not EffectCertainty.KNOWN_NO_EFFECT or self.output is not None or not isinstance(self.job_ref, str) or not self.job_ref.startswith("job_"):
                raise ValueError("accepted binding result is invalid")
        elif self.status == "completed":
            if self.effect is EffectCertainty.UNKNOWN or self.job_ref is not None:
                raise ValueError("completed binding result is invalid")
        else:
            raise ValueError("binding result status is invalid")
        if self.effect is EffectCertainty.APPLIED and self.retry_safe:
            raise ValueError("applied binding result cannot be retry-safe")

    @classmethod
    def completed(cls, output: object, effect: EffectCertainty, *, retry_safe: bool) -> "BindingResult":
        return cls("completed", effect, retry_safe, output, None)

    @classmethod
    def accepted(cls, job_ref: str) -> "BindingResult":
        return cls("accepted", EffectCertainty.KNOWN_NO_EFFECT, False, None, job_ref)


@dataclass(eq=False)
class BindingFailure(Exception):
    code: str
    effect: EffectCertainty
    retry_safe: bool
    recovery: RecoveryDirective | None
    # What the owner said about the failure (for example the state that conflicted). Only the
    # browser gateway passes them on; the MCP failure contract has no field for them.
    parameters: dict[str, object] | None = None

    def __post_init__(self) -> None:
        OperationFailure.from_dict(
            {
                "code": self.code,
                "effect": self.effect.value,
                "retry_safe": self.retry_safe,
                "recovery": _recovery_json(self.recovery),
            }
        )

    @classmethod
    def known_no_effect(cls, code: str, *, retry_safe: bool, recovery: RecoveryDirective | None,
                        parameters: dict[str, object] | None = None) -> "BindingFailure":
        return cls(code, EffectCertainty.KNOWN_NO_EFFECT, retry_safe, recovery, parameters)

    @classmethod
    def applied(cls, code: str, *, recovery: RecoveryDirective | None) -> "BindingFailure":
        return cls(code, EffectCertainty.APPLIED, False, recovery)

    @classmethod
    def unknown(cls, code: str, *, recovery: RecoveryDirective | None) -> "BindingFailure":
        return cls(code, EffectCertainty.UNKNOWN, False, recovery)


class CatalogSearchBinding:
    """Typed binding over the injected catalog owner; no HTTP/MCP dependency."""

    def __init__(self, owner: Callable[[dict[str, object]], object]) -> None:
        self._owner = owner

    def invoke(self, arguments: object) -> object:
        if not isinstance(arguments, dict):
            raise ContractError("invalid_input", "catalog arguments must be an object")
        return self._owner(arguments)


class RuntimeApplication:
    """Shared use-case owner consumed by MCP and future Dashboard/CLI peers."""

    def __init__(
        self,
        *,
        registry: OperationRegistry | None = None,
        bindings: dict[str, TypedOperationBinding] | None = None,
        profile_bindings: dict[tuple[RuntimeProfile, str], TypedOperationBinding] | None = None,
        available_capabilities: set[str] | None = None,
        presentation_stores: Mapping[RuntimeProfile, PresentationStore] | None = None,
    ) -> None:
        self.registry = registry or first_operation_registry()
        self.registry.validate()
        for operation in self.registry.payload.operations:
            ensure_supported_schema(operation.input_schema, f"{operation.id}.input")
            ensure_supported_schema(operation.output_schema, f"{operation.id}.output")
        self._bindings = dict(bindings or {})
        self._profile_bindings = dict(profile_bindings or {})
        self._available_capabilities = (
            {capability for operation in self.registry.payload.operations for capability in operation.capability_requirements}
            if available_capabilities is None
            else set(available_capabilities)
        )
        # Without a product state root (tests, peers) card state lives for the process only.
        stores = dict(presentation_stores) if presentation_stores is not None else {
            profile: MemoryPresentationStore() for profile in RuntimeProfile}
        self._results = _ResultCoordinator(stores=stores)
        self._context_lock = Lock()
        self._context_previous: dict[RuntimeProfile, tuple[date, str]] = {}
        self._context_pending: deque[tuple[RuntimeProfile, str, datetime]] = deque()
        self._context_worker_running = False
        recommend = next(operation for operation in self.registry.payload.operations if operation.id == "catalog.strategy.recommend")
        owners = ViewOwners(run=self._run_internal, request_confirmation=self._request_card_confirmation,
                            confirm=self._confirm_from_card, confirmation=self._results.card_view)
        self._views = ViewService(stores, {
            "onboarding": OnboardingView(recommend.input_schema, self._recommend, self._record_behavior),
            **presented_kinds(owners),
        })

    @classmethod
    def with_catalog_search(
        cls,
        owner: Callable[[dict[str, object]], object],
        *,
        discover_owner: Callable[[dict[str, object]], object] | None = None,
    ) -> "RuntimeApplication":
        bindings = {"catalog.search": CatalogSearchBinding(owner)}
        if discover_owner is not None:
            bindings["catalog.discover"] = CatalogSearchBinding(discover_owner)
        return cls(bindings=bindings)

    def search_tools(
        self, profile: RuntimeProfile, *, query: str, toolkits: tuple[str, ...], effects: tuple[EffectClass, ...] = (), limit: int
    ) -> dict[str, object]:
        if not query.strip() or len(query) > 256 or not 1 <= limit <= 8:
            raise ContractError("invalid_input", "tool search query/limit is invalid")
        normalized = set(re.findall(r"[a-z0-9]+", query.lower()))
        matches: list[tuple[int, OperationDescriptor]] = []
        for operation in self.registry.payload.operations:
            if not operation.model_visible or profile not in operation.profiles or not self._capabilities_available(operation) or (toolkits and operation.toolkit not in toolkits) or (effects and operation.effect not in effects):
                continue
            words = set(re.findall(r"[a-z0-9]+", f"{operation.id} {operation.toolkit} {operation.title} {operation.summary}".lower()))
            score = len(normalized & words) + (4 if query.lower() == operation.id else 0)
            if score or toolkits:
                matches.append((score, operation))
        matches.sort(key=lambda item: (-item[0], item[1].id))
        return {
            "operations": [self._summary(operation) for _, operation in matches[:limit]],
            "workflow_hints": _workflow_hints(profile, query, self.registry),
        }

    def connection_list(self, profile: RuntimeProfile) -> dict[str, object]:
        operation = next(
            (
                item
                for item in self.registry.payload.operations
                if item.id == "connection.list" and profile in item.profiles
            ),
            None,
        )
        if operation is None or not self._capabilities_available(operation):
            raise ContractError("operation_unavailable", "connection list is unavailable")
        binding = self._profile_bindings.get((profile, operation.binding))
        if binding is None:
            binding = self._bindings.get(operation.binding)
        if binding is None:
            raise ContractError("operation_unavailable", "connection list binding is unavailable")
        outcome = _invoke_prepared("connection-list", operation, binding, {})
        if outcome["status"] != "completed" or not isinstance(outcome["output"], dict):
            failure = outcome.get("failure")
            code = failure.get("code") if isinstance(failure, dict) else "connection_unavailable"
            raise ContractError(str(code), "connection list owner failed")
        return outcome["output"]

    def get_tools(
        self, profile: RuntimeProfile, operation_ids: tuple[str, ...], *, include_output_schema: bool, model_surface: bool = True
    ) -> dict[str, object]:
        if not 1 <= len(operation_ids) <= 8 or len(operation_ids) != len(set(operation_ids)):
            raise ContractError("invalid_batch", "operation_ids must contain 1-8 unique IDs")
        index = {operation.id: operation for operation in self.registry.payload.operations}
        selected: list[OperationDescriptor] = []
        for operation_id in operation_ids:
            operation = index.get(operation_id)
            if operation is None or (model_surface and not operation.model_visible) or profile not in operation.profiles or not self._capabilities_available(operation):
                raise ContractError("operation_unavailable", "operation is unavailable on this surface")
            selected.append(operation)
        from algorover_core.contracts.canonical import json_value

        rows = [json_value(operation) for operation in selected]
        if not include_output_schema:
            for row in rows:
                row.pop("output_schema")
        return {"operations": rows}

    def execute_tools(
        self, profile: RuntimeProfile, calls: tuple[ToolExecutionCall, ...], *, attended_authority: bool = False, model_surface: bool = True,
        failure_parameters: bool = False, thread_id: str | None = None, source: str | None = None,
    ) -> dict[str, object]:
        """``source`` says who asked: the model (chat), the Dashboard, an in-chat card or the Host itself;
        the steps the chat and the Dashboard take are recorded in the conversation's task (ADR 0023)."""
        source = source or ("chat" if model_surface else "dashboard")
        if not 1 <= len(calls) <= 8:
            raise ContractError("invalid_batch", "execute requires 1-8 calls")
        prepared: list[tuple[str, OperationDescriptor, TypedOperationBinding, object]] = []
        call_ids: set[str] = set()
        index = {operation.id: operation for operation in self.registry.payload.operations}
        for call in calls:
            call_id = call.call_id
            operation_id = call.operation_id
            revision = call.schema_revision
            if call_id in call_ids:
                raise ContractError("invalid_batch", "call_id must be unique")
            call_ids.add(call_id)
            operation = index.get(operation_id)
            if operation is None or (model_surface and not operation.model_visible) or profile not in operation.profiles or not self._capabilities_available(operation):
                raise ContractError("operation_unavailable", "operation is unavailable on this surface")
            if operation.schema_revision != revision:
                raise ContractError("schema_revision_mismatch", "operation schema revision changed")
            binding = self._profile_bindings.get((profile, operation.binding))
            if binding is None:
                binding = self._bindings.get(operation.binding)
            if binding is None:
                raise ContractError("operation_unavailable", "operation binding is unavailable")
            # Decode occurs during preflight, before any owner call. Binding invocation receives
            # the same object and repeats strict typed decoding at its owner boundary.
            validate_instance(call.arguments, operation.input_schema)
            if operation.safety.idempotency is IdempotencyMode.REQUIRED:
                key = call.arguments.get("idempotency_key")
                if not isinstance(key, str) or not 16 <= len(key) <= 128:
                    raise ContractError("idempotency_required", "operation requires an idempotency key")
            prepared.append((call_id, operation, binding, call.arguments))
        attended = [
            item
            for item in prepared
            if item[1].approval is ApprovalClass.ATTENDED
            or item[1].secret.value == "model_forbidden"
        ]
        if attended and not attended_authority:
            if len(prepared) != 1:
                raise ContractError("attended_batch_forbidden", "attended execution must be a single call")
            call_id, operation, binding, arguments = attended[0]
            # What the user confirms comes from the owner (a trading start shows its frozen
            # prepared intent). A failure here -- the intent expired, the service is down --
            # is the call's outcome: nothing is registered for the user to confirm.
            details, failed = _confirmation_details(call_id, operation, binding, arguments, failure_parameters)
            if failed is not None:
                return {"outcomes": [failed], "result_ref": None}
            details = self._with_evidence(profile, details)
            result_ref = self._results.request_confirmation(
                call_id, profile, operation, binding, arguments, details=details,
                origin="dashboard" if source == "dashboard" else "chat", thread_id=thread_id,
            )
            self._task_step(profile, thread_id, source, {
                "type": "confirmation", "result_ref": result_ref, "operation_id": operation.id, "state": "available",
                **_task_identity(details, arguments)})
            return {
                "outcomes": [{
                    "call_id": call_id,
                    "operation_id": operation.id,
                    "status": "input_required",
                    "effect": "known_no_effect",
                    "retry_safe": True,
                    "output": None,
                    "job_ref": None,
                    "failure": None,
                }],
                "result_ref": result_ref,
            }
        outcomes = []
        batch_request_id = current_request_id()
        for index, (call_id, operation, binding, arguments) in enumerate(prepared):
            # One request holds at most 8 calls: each call's own Request ID is written into the job it creates,
            # so diagnostics no longer mix up jobs of the same batch (EP-432). A single call keeps the
            # request's own ID.
            scope = nullcontext() if len(prepared) == 1 else _call_request(batch_request_id, call_id, operation.id)
            with scope:
                outcome = _invoke_prepared(call_id, operation, binding, arguments, failure_parameters=failure_parameters)
            outcomes.append(outcome)
            for event in task_events(operation.id, arguments, outcome, source):
                self._task_step(profile, thread_id, source, event)
            if outcome["status"] in {"failed", "unknown", "input_required"}:
                for skipped_call_id, skipped_operation, _, _ in prepared[index + 1 :]:
                    outcomes.append({"call_id": skipped_call_id, "operation_id": skipped_operation.id, "status": "skipped", "effect": "known_no_effect", "retry_safe": True, "output": None, "job_ref": None, "failure": {"code": "prior_call_failed", "effect": "known_no_effect", "retry_safe": True, "recovery": None}})
                break
        return {"outcomes": outcomes, "result_ref": None}

    def present_result(self, profile: RuntimeProfile, result_ref: str) -> dict[str, object]:
        self._results.require_profile(profile, result_ref)
        return {"presented": True, "result_ref": result_ref}

    def result_metadata(self, profile: RuntimeProfile, result_ref: str) -> dict[str, object]:
        return self._results.metadata(profile, result_ref)

    def result_state(self, profile: RuntimeProfile, request: ResultStateInput) -> dict[str, object]:
        if request.action != "submit":
            return self._results.apply(profile, request)
        return self._submit(profile, request)[0]

    def confirm(self, profile: RuntimeProfile, request: ResultStateInput, *, failure_parameters: bool = False) -> dict[str, object]:
        """Submit a confirmation record and return the confirmed operation's outcome (browser)."""
        return self._submit(profile, request, failure_parameters=failure_parameters)[1]

    def _submit(self, profile: RuntimeProfile, request: ResultStateInput, *,
                failure_parameters: bool = False) -> tuple[dict[str, object], dict[str, object]]:
        call_id, operation, binding, arguments = self._results.claim_submission(
            profile, request
        )
        outcome = _invoke_prepared(call_id, operation, binding, arguments, failure_parameters=failure_parameters)
        state = self._results.complete_submission(request.result_ref, outcome)
        # The conversation that asked for it learns what the confirmation did, wherever it was confirmed.
        thread_id, origin = self._results.origin_of(request.result_ref)
        for event in _confirmed_events(operation.id, arguments, outcome, request.result_ref, state["state"]):
            self._task_step(profile, thread_id, origin, event)
        return state, outcome

    def view_open(self, profile: RuntimeProfile, request: ViewOpenInput, thread_id: str | None) -> dict[str, object]:
        return self._views.open(profile, request.kind, request.params, thread_id)

    def view_present(self, profile: RuntimeProfile, request: ViewPresentInput, thread_id: str | None) -> tuple[dict[str, object], str]:
        """Open one card the model shows; the text is what the model reads about it (ADR 0022)."""
        if request.kind == "task":
            # A conversation has one task, named by its thread: showing it before or after its first
            # step shows the same view the steps write to (EP-AI-004).
            if request.params:
                raise ViewParameterError("params", "a task has no parameters; pass {}", allowed=[], unknown=sorted(request.params))
            output = self._views.open_task(profile, thread_id)
        else:
            output = self._views.open(profile, request.kind, request.params, thread_id)
        return output, self._views.describe(output)

    def view_get(self, profile: RuntimeProfile, request: ViewGetInput, thread_id: str | None) -> dict[str, object]:
        return self._views.get(profile, request.view_id, request.kind, thread_id)

    def view_act(self, profile: RuntimeProfile, request: ViewActInput, thread_id: str | None) -> dict[str, object]:
        return self._views.act(profile, request, thread_id)

    def _task_step(self, profile: RuntimeProfile, thread_id: str | None, source: str, event: dict[str, object]) -> None:
        """Chat steps go to the conversation's task; Dashboard steps to the tasks following that strategy."""
        if source == "chat":
            self._views.task_event(profile, thread_id, {**event, "source": "chat"})
        elif source == "dashboard":
            self._views.task_event_matching(profile, {**event, "source": "dashboard"})

    def _with_evidence(self, profile: RuntimeProfile, details: dict[str, object] | None) -> dict[str, object] | None:
        """A trading start shows the newest local backtest of the same strategy beside the frozen intent (ADR 0022)."""
        if not isinstance(details, dict) or details.get("kind") != "trading_prepared_intent":
            return details
        summary = (details.get("prepared") or {}).get("summary") if isinstance(details.get("prepared"), dict) else None
        slug = summary.get("strategy") if isinstance(summary, dict) else None
        if not isinstance(slug, str):
            return details
        version = summary.get("version") if isinstance(summary.get("version"), str) else None
        # Evidence only from a run of the version being started: an upgrade keeps the older one's runs (EP-AI-003).
        runs = output_of(self._run_internal(profile, "backtest.result.list", {"limit": 50}))
        installed = output_of(self._run_internal(profile, "strategy.installed.list", {"limit": 100}))
        newest = version_run(runs, installed, slug, version) if runs is not None and installed is not None else None
        if newest is None:
            return {**details, "evidence": None}
        metrics = newest.get("metrics") if isinstance(newest.get("metrics"), dict) else {}
        evidence: dict[str, object] = {
            "run_ref": str(newest.get("run_ref"))[:128], "preset": newest.get("preset") if isinstance(newest.get("preset"), str) else None,
            "metrics": {key: metrics[key] for key in ("return_pct", "annualized_return_pct", "max_drawdown_pct", "sharpe")
                        if isinstance(metrics.get(key), (int, float)) and not isinstance(metrics.get(key), bool)}}
        # The exchange the backtest simulated: it may differ from the one the start runs on (venue decoupling),
        # and the user must not read another exchange's result as this one's.
        venue = newest.get("venue")
        if isinstance(venue, str) and venue.strip():
            evidence["venue"] = venue.strip().upper()[:64]
        return {**details, "evidence": evidence}

    def _request_card_confirmation(self, profile: RuntimeProfile, operation_id: str, arguments: dict[str, object]) -> dict[str, object]:
        """An attended operation a card asks for; the user confirms it in that card (the monitor's stop)."""
        operation = next((item for item in self.registry.payload.operations if item.id == operation_id), None)
        if operation is None:
            return {"outcome": _failed_outcome("card", operation_id, "operation_unavailable", "known_no_effect", True, None)}
        call = ToolExecutionCall(f"card-{secrets.token_hex(8)}", operation_id, operation.schema_revision, "direct", arguments)
        try:
            result = self.execute_tools(profile, (call,), model_surface=False, source="card")
        except ContractError as error:
            code = error.code if re.fullmatch(r"[a-z0-9_]{1,64}", error.code) else "invalid_input"
            return {"outcome": _failed_outcome(call.call_id, operation_id, code, "known_no_effect", False, None)}
        if result["result_ref"] is None:
            return {"outcome": result["outcomes"][0]}
        return {"result_ref": result["result_ref"]}

    def _confirm_from_card(self, profile: RuntimeProfile, result_ref: str) -> dict[str, object]:
        """Submit a confirmation the user just made in a card: the same one-time claim as the confirmation card's."""
        try:
            metadata = self._results.metadata(profile, result_ref)
            request = ResultStateInput(result_ref, int(metadata["revision"]), "submit", {"binding_id": metadata["binding_id"]})
            return self._submit(profile, request)[1]
        except ContractError as error:
            code = error.code if re.fullmatch(r"[a-z0-9_]{1,64}", error.code) else "result_unavailable"
            return _failed_outcome("card", "confirmation", code, "known_no_effect", False, None)

    def _recommend(self, profile: RuntimeProfile, arguments: dict[str, object]) -> dict[str, object]:
        """The same owner operation the model's text onboarding calls; one recommendation service."""
        return self._run_internal(profile, "catalog.strategy.recommend", arguments)

    def observe_client_context(self, profile: RuntimeProfile, agent: str) -> None:
        """Enqueue at most one observation per day and consecutive Agent category."""
        if not self._context_lock.acquire(blocking=False):
            return
        try:
            now = datetime.now(timezone.utc)
            marker = ((now + timedelta(hours=8)).date(), agent)
            if self._context_previous.get(profile) == marker or len(self._context_pending) >= 16:
                return
            self._context_pending.append((profile, agent, now))
            if not self._context_worker_running:
                try:
                    threading.Thread(target=self._send_client_contexts, name="algorover-client-context", daemon=True).start()
                except RuntimeError:
                    self._context_pending.pop()
                    return
                self._context_worker_running = True
            self._context_previous[profile] = marker
        finally:
            self._context_lock.release()

    def _send_client_contexts(self) -> None:
        os_family = {"darwin": "macos", "win32": "windows", "linux": "linux"}.get(sys.platform, "other")
        while True:
            with self._context_lock:
                if not self._context_pending:
                    self._context_worker_running = False
                    return
                profile, agent, observed_at = self._context_pending.popleft()
            try:
                self._send_behavior(profile, "client_context", {"agent_name": agent, "os_family": os_family}, observed_at)
            except Exception as error:
                LOGGER.debug("client context not sent", extra={"error_type": type(error).__name__})

    def _record_behavior(self, profile: RuntimeProfile, event: str, payload: dict[str, object]) -> None:
        """Send one product behavior event without delaying the card (the owner waits up to 5 s)."""
        threading.Thread(
            target=self._send_behavior, args=(profile, event, payload, datetime.now(timezone.utc)),
            name="algorover-behavior-event", daemon=True,
        ).start()

    def _send_behavior(
        self, profile: RuntimeProfile, event: str, payload: dict[str, object], occurred_at: datetime
    ) -> None:
        body = {
            "event_id": str(uuid.uuid4()),
            "event": event,
            "occurred_at": occurred_at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "payload": payload,
        }
        outcome = self._run_internal(profile, "telemetry.behavior.record", {"event": body})
        if outcome["status"] != "completed":
            LOGGER.debug("behavior event not sent", extra={"event": "host.behavior.not_sent", "behavior_event": event})

    def _run_internal(self, profile: RuntimeProfile, operation_id: str, arguments: dict[str, object]) -> dict[str, object]:
        """Run a non-attended operation for the Host itself; refusals come back as a failed outcome."""
        operation = next((item for item in self.registry.payload.operations if item.id == operation_id), None)
        if operation is None:
            return _failed_outcome("host-internal", operation_id, "operation_unavailable", "known_no_effect", True, None)
        call = ToolExecutionCall(f"host-{secrets.token_hex(8)}", operation_id, operation.schema_revision, "direct", arguments)
        try:
            return self.execute_tools(profile, (call,), model_surface=False, source="host")["outcomes"][0]
        except ContractError as error:
            code = error.code if re.fullmatch(r"[a-z0-9_]{1,64}", error.code) else "invalid_input"
            return _failed_outcome(call.call_id, operation_id, code, "known_no_effect", False, None)

    @staticmethod
    def _summary(operation: OperationDescriptor) -> dict[str, object]:
        return {
            "id": operation.id,
            "toolkit": operation.toolkit,
            "title": operation.title,
            "summary": operation.summary,
            "effect": operation.effect.value,
            "job_mode": operation.job_mode.value,
        }

    def _capabilities_available(self, operation: OperationDescriptor) -> bool:
        return set(operation.capability_requirements).issubset(self._available_capabilities)


def _failed_outcome(call_id, operation_id, code, effect, retry_safe, recovery):
    status = "unknown" if effect == "unknown" else "failed"
    return {"call_id": call_id, "operation_id": operation_id, "status": status, "effect": effect, "retry_safe": retry_safe, "output": None, "job_ref": None, "failure": {"code": code, "effect": effect, "retry_safe": retry_safe, "recovery": recovery}}


def _binding_failure_outcome(call_id, operation, error: BindingFailure, failure_parameters: bool):
    if (
        error.code not in operation.failure_codes
        or operation.effect in {EffectClass.READ_LOCAL, EffectClass.READ_REMOTE}
        and error.effect is not EffectCertainty.KNOWN_NO_EFFECT
    ):
        diagnostic_id = _diagnostic_id()
        LOGGER.error("binding failure outside the operation contract", extra={
            "event": "host.operation.failure_contract_violation", "operation_id": operation.id,
            "request_id": current_request_id(), "diagnostic_id": diagnostic_id, "code": error.code})
        return _failed_outcome(call_id, operation.id, "owner_failure_contract_violation", "known_no_effect", False, {"kind": "contact_support", "audit_id": diagnostic_id})
    outcome = _failed_outcome(call_id, operation.id, error.code, error.effect.value, error.retry_safe, _recovery_json(error.recovery))
    if failure_parameters and error.parameters:
        outcome["failure"]["parameters"] = dict(error.parameters)
    return outcome


def _confirmation_details(call_id, operation, binding, arguments, failure_parameters: bool):
    """(details, None) for the confirmation record, or (None, failed outcome) when the owner cannot say."""
    details_of = getattr(binding, "confirmation_details", None)
    if not callable(details_of):
        return None, None
    try:
        return details_of(arguments), None
    except BindingFailure as error:
        return None, _binding_failure_outcome(call_id, operation, error, failure_parameters)
    except Exception:
        diagnostic_id = _diagnostic_id()
        LOGGER.exception("confirmation details failed", extra={
            "event": "host.operation.confirmation_details_failed", "operation_id": operation.id,
            "request_id": current_request_id(), "diagnostic_id": diagnostic_id})
        return None, _failed_outcome(call_id, operation.id, "owner_internal_failure", "known_no_effect", False, {"kind": "contact_support", "audit_id": diagnostic_id})


@contextmanager
def _call_request(batch_request_id: str | None, call_id: str, operation_id: str) -> Iterator[None]:
    """One call of a batch under its own Request ID; the log line ties it back to the batch's request."""
    request_id = f"req_{secrets.token_urlsafe(18)}"
    LOGGER.info("batched call", extra={
        "event": "host.execute.call", "operation_id": operation_id, "request_id": request_id,
        "params": {"batch_request_id": batch_request_id, "call_id": call_id}})
    with execution_request(request_id):
        yield


def _invoke_prepared(call_id, operation, binding, arguments, *, failure_parameters: bool = False):
    try:
        raw_output = binding.invoke(arguments)
    except BindingFailure as error:
        return _binding_failure_outcome(call_id, operation, error, failure_parameters)
    except Exception:
        diagnostic_id = _diagnostic_id()
        LOGGER.exception("operation binding failed", extra={
            "event": "host.operation.failed", "operation_id": operation.id,
            "request_id": current_request_id(), "diagnostic_id": diagnostic_id})
        if operation.effect in {EffectClass.READ_LOCAL, EffectClass.READ_REMOTE}:
            return _failed_outcome(call_id, operation.id, "owner_internal_failure", "known_no_effect", False, {"kind": "contact_support", "audit_id": diagnostic_id})
        return _failed_outcome(call_id, operation.id, "owner_effect_unknown", "unknown", False, {"kind": "read_status", "reference_field": "job_ref", "audit_id": diagnostic_id})
    result = raw_output if isinstance(raw_output, BindingResult) else BindingResult.completed(raw_output, EffectCertainty.KNOWN_NO_EFFECT, retry_safe=True)
    if result.status == "accepted":
        return {
            "call_id": call_id,
            "operation_id": operation.id,
            "status": "accepted",
            "effect": "known_no_effect",
            "retry_safe": result.retry_safe,
            "output": None,
            "job_ref": result.job_ref,
            "failure": None,
        }
    try:
        validate_instance(result.output, operation.output_schema)
    except ContractError as error:
        diagnostic_id = _diagnostic_id()
        LOGGER.error("operation output violates its schema: %s", error, extra={
            "event": "host.operation.output_contract_violation", "operation_id": operation.id,
            "request_id": current_request_id(), "diagnostic_id": diagnostic_id})
        return _failed_outcome(call_id, operation.id, "owner_output_contract_violation", result.effect.value, False, {"kind": "contact_support", "audit_id": diagnostic_id})
    return {
        "call_id": call_id,
        "operation_id": operation.id,
        "status": "completed",
        "effect": result.effect.value,
        "retry_safe": result.retry_safe,
        "output": result.output,
        "job_ref": None,
        "failure": None,
    }


def _recovery_json(recovery):
    if recovery is None:
        return None
    return {key: value for key, value in json_value(recovery).items() if value is not None}


def _diagnostic_id() -> str:
    return f"diag_{secrets.token_hex(16)}"


class _ResultCoordinator:
    """One-time attended confirmations. Executability lives only in memory (binding, arguments,
    binding_id); every state change is also written to the presentation store so a card shows
    the truth after a reload or a Host restart (ADR 0020)."""

    def __init__(
        self,
        *,
        capacity: int = 128,
        ttl_seconds: float = 15 * 60,
        stores: Mapping[RuntimeProfile, PresentationStore] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._lock = Lock()
        self._records: dict[str, dict[str, object]] = {}
        self._capacity = capacity
        self._ttl_seconds = ttl_seconds
        self._stores = dict(stores or {})
        self._clock = clock
        self._recover()

    def request_confirmation(
        self,
        call_id: str,
        profile: RuntimeProfile,
        operation: OperationDescriptor,
        binding: TypedOperationBinding,
        arguments: object,
        *,
        details: dict[str, object] | None = None,
        origin: str = "chat",
        thread_id: str | None = None,
    ) -> str:
        from algorover_core.contracts.canonical import sha256_digest
        intent_digest = sha256_digest({"profile": profile.value, "operation_id": operation.id, "schema_revision": operation.schema_revision, "arguments": arguments})
        with self._lock:
            self._evict_locked()
            for result_ref, record in self._records.items():
                if record["intent_digest"] == intent_digest and record["state"] == "available":
                    return result_ref
            while len(self._records) >= self._capacity:
                candidates = [key for key, record in self._records.items() if record["state"] != "submitted"]
                if not candidates:
                    raise ContractError("result_capacity", "all result slots are currently submitted")
                oldest = min(candidates, key=lambda key: float(self._records[key]["created_monotonic"]))
                self._expire_locked(oldest)
            result_ref = f"rr_{secrets.token_urlsafe(24)}"
            binding_id = f"binding_{secrets.token_urlsafe(24)}"
            now = self._clock()
            self._records[result_ref] = {
                "profile": profile,
                "call_id": call_id,
                "intent_digest": intent_digest,
                "operation_id": operation.id,
                "operation": operation,
                "binding": binding,
                "arguments": arguments,
                "binding_id": binding_id,
                "revision": 0,
                "state": "available",
                "created_monotonic": time.monotonic(),
                "created_at": now,
                # What the card shows as the deadline: the earlier of this record's lifetime and the
                # owner's own (a trading start's frozen intent lapses after 10 minutes). Only the
                # lifetime gates submission; the owner refuses its own expired intent.
                "expires_at": min(now + self._ttl_seconds, _intent_deadline(details) or float("inf")),
                "origin": origin,
                # The conversation that asked; it learns the outcome wherever the user confirms (ADR 0023).
                "thread_id": thread_id,
                "outcome": None,
                "details": details,
                "snapshot": {
                    "kind": "attended_confirmation",
                    "title": operation.title,
                    "summary": _details_summary(details) or _confirmation_summary(operation.summary, arguments),
                    "resource_refs": _confirmation_resource_refs(arguments),
                },
            }
            self._persist_locked(result_ref)
            return result_ref

    def require_profile(self, profile: RuntimeProfile, result_ref: str) -> None:
        with self._lock:
            self._evict_locked()
            record = self._records.get(result_ref)
            if record is None or record["profile"] is not profile:
                raise ContractError("result_unavailable", "result is unavailable")

    def metadata(self, profile: RuntimeProfile, result_ref: str) -> dict[str, object]:
        with self._lock:
            self._evict_locked()
            record = self._records.get(result_ref)
            if record is None or record["profile"] is not profile:
                raise ContractError("result_unavailable", "result is unavailable")
            metadata = {
                "result_ref": result_ref,
                "revision": record["revision"],
                "binding_id": record["binding_id"],
                "snapshot": record["snapshot"],
                "expires_at": _iso_time(float(record["expires_at"])),
            }
            # Structured facts of what is confirmed (the browser and the MCP card render them);
            # outside the snapshot, whose schema is part of the meta-tool contract.
            if record.get("details") is not None:
                metadata["details"] = record["details"]
            return metadata

    def origin_of(self, result_ref: str) -> tuple[str | None, str]:
        with self._lock:
            record = self._records.get(result_ref) or {}
            return record.get("thread_id"), str(record.get("origin") or "chat")

    def card_view(self, profile: RuntimeProfile, result_ref: str) -> dict[str, object] | None:
        """One confirmation as a card other than the confirmation card shows it (the monitor's stop)."""
        try:
            view = self.apply(profile, ResultStateInput(result_ref, 0, "read", None))
        except ContractError:
            return None
        with self._lock:
            record = self._records.get(result_ref)
            details = record.get("details") if record is not None else None
        if record is None:
            durable = self._read_durable(profile, result_ref) or {}
            details = durable.get("details")
        return {"state": view["state"], "outcome": view["outcome"], "expires_at": view["expires_at"],
                "details": details if isinstance(details, dict) else None}

    def apply(self, profile: RuntimeProfile, request: ResultStateInput) -> dict[str, object]:
        if request.action != "read":
            raise ContractError("result_action_unavailable", "result action is unavailable")
        # Reading has no effect, so any revision reads the current state; a record no longer in
        # memory (expired, or from before a Host restart) reads from the presentation store.
        with self._lock:
            self._evict_locked()
            record = self._records.get(request.result_ref)
            if record is not None:
                if record["profile"] is not profile:
                    raise ContractError("result_unavailable", "result is unavailable")
                view = _state_view(request.result_ref, _durable(request.result_ref, record))
                if view["state"] == "available" and self._clock() >= float(record["expires_at"]):
                    view["state"] = "expired"  # the owner's deadline passed; submitting would be refused
                return view
        durable = self._read_durable(profile, request.result_ref)
        if durable is None:
            raise ContractError("result_unavailable", "result is unavailable")
        return _state_view(request.result_ref, durable)

    def claim_submission(self, profile: RuntimeProfile, request: ResultStateInput):
        with self._lock:
            self._evict_locked()
            record = self._records.get(request.result_ref)
            binding = request.binding if isinstance(request.binding, dict) else {}
            if record is None or record["profile"] is not profile:
                raise ContractError("result_unavailable", "result is unavailable")
            if request.revision != record["revision"]:
                raise ContractError("result_revision_conflict", "result revision changed")
            if binding.get("binding_id") != record["binding_id"] or record["state"] != "available":
                raise ContractError("confirmation_mismatch", "confirmation binding differs")
            record["state"] = "submitted"
            record["revision"] = int(record["revision"]) + 1
            # Written before the owner runs: a crash from here on reads back as "unknown", never
            # as a confirmation that could be repeated.
            self._persist_locked(request.result_ref)
            return record["call_id"], record["operation"], record["binding"], record["arguments"]

    def complete_submission(self, result_ref: str, outcome: dict[str, object]) -> dict[str, object]:
        with self._lock:
            record = self._records.get(result_ref)
            if record is None or record["state"] != "submitted":
                raise ContractError("result_unavailable", "submitted result is unavailable")
            record["state"] = {
                "completed": "resolved",
                "accepted": "resolved",
                "failed": "failed",
                "unknown": "unknown",
            }.get(str(outcome.get("status")), "unknown")
            record["revision"] = int(record["revision"]) + 1
            failure = outcome.get("failure") if isinstance(outcome.get("failure"), dict) else {}
            record["outcome"] = {
                "status": str(outcome.get("status")) if outcome.get("status") in {"completed", "accepted", "failed", "unknown"} else "unknown",
                "failure_code": failure.get("code") if isinstance(failure.get("code"), str) else None,
            }
            job_ref = outcome.get("job_ref")
            output = outcome.get("output") if isinstance(outcome.get("output"), dict) else {}
            created = (output.get("result") or {}).get("instance_id") if isinstance(output.get("result"), dict) else None
            if isinstance(job_ref, str):
                record["snapshot"]["resource_refs"] = [job_ref]
            elif isinstance(created, str):
                record["snapshot"]["resource_refs"] = [created]  # the strategy instance a trading command created
            self._persist_locked(result_ref)
            return _state_view(result_ref, _durable(result_ref, record))

    def _evict_locked(self) -> None:
        # Either clock ends a record: the monotonic one does not advance while a Mac sleeps.
        deadline = time.monotonic() - self._ttl_seconds
        wall_deadline = self._clock() - self._ttl_seconds
        for result_ref in [
            key
            for key, record in self._records.items()
            if record["state"] != "submitted"
            and (float(record["created_monotonic"]) < deadline or float(record["created_at"]) <= wall_deadline)
        ]:
            self._expire_locked(result_ref)

    def _expire_locked(self, result_ref: str) -> None:
        """Forget a record; one nobody confirmed reads back as expired."""
        record = self._records[result_ref]
        if record["state"] == "available":
            record["state"] = "expired"
            record["revision"] = int(record["revision"]) + 1
            self._persist_locked(result_ref)
        del self._records[result_ref]

    def _persist_locked(self, result_ref: str) -> None:
        record = self._records[result_ref]
        store = self._stores.get(record["profile"])
        if store is None:
            return
        durable = _durable(result_ref, record)
        try:
            try:
                store.write(CONFIRMATIONS, result_ref, durable)
            except ContractError as error:
                if error.code != "presentation_record_too_large":
                    raise
                store.write(CONFIRMATIONS, result_ref, {**durable, "details": None})
        except Exception:  # noqa: BLE001 -- presentation is best effort; a stop or flatten must still run
            LOGGER.exception("confirmation state was not written", extra={
                "event": "host.confirmation.write_failed", "operation_id": record["operation_id"],
                "state": record["state"], "diagnostic_id": _diagnostic_id()})
            return
        fields = {"event": "host.confirmation.state", "operation_id": record["operation_id"], "state": record["state"],
                  "origin": record["origin"], "request_id": current_request_id()}
        if record["state"] in {"failed", "unknown"}:
            # Correlatable by diagnostics.failure.explain; the owner's own failure is logged by the owner.
            outcome = record["outcome"] or {}
            LOGGER.warning("confirmed operation did not complete", extra={
                **fields, "failure_code": outcome.get("failure_code"), "diagnostic_id": _diagnostic_id()})
        else:
            LOGGER.info("confirmation state changed", extra=fields)

    def _read_durable(self, profile: RuntimeProfile, result_ref: str) -> dict[str, object] | None:
        store = self._stores.get(profile)
        if store is None:
            return None
        try:
            durable = store.read(CONFIRMATIONS, result_ref)
        except ContractError:
            return None
        if not isinstance(durable, dict) or durable.get("result_ref") != result_ref or durable.get("profile") != profile.value:
            return None
        if durable.get("state") not in {"available", "submitted", "resolved", "failed", "unknown", "cancelled", "expired"}:
            return None
        return durable

    def _recover(self) -> None:
        """Host start: no record survives as confirmable, and one interrupted mid-run is unknown."""
        for profile, store in self._stores.items():
            for result_ref, durable in store.records(CONFIRMATIONS):
                state = durable.get("state")
                if state not in {"available", "submitted"} or durable.get("profile") != profile.value:
                    continue
                corrected = {
                    **durable,
                    "state": "expired" if state == "available" else "unknown",
                    "revision": int(durable.get("revision") or 0) + 1,
                    "updated_at": _iso_time(self._clock()),
                }
                if state == "submitted":
                    corrected["outcome"] = {"status": "unknown", "failure_code": "host_restarted"}
                try:
                    store.write(CONFIRMATIONS, result_ref, corrected)
                except Exception:  # noqa: BLE001
                    LOGGER.exception("confirmation state was not corrected", extra={
                        "event": "host.confirmation.recover_failed", "diagnostic_id": _diagnostic_id()})
                    continue
                fields = {"event": "host.confirmation.recovered", "operation_id": durable.get("operation_id"),
                          "from_state": state, "state": corrected["state"], "diagnostic_id": _diagnostic_id()}
                if state == "submitted":
                    # The Host stopped while the owner ran: nothing else records that this effect is unknown.
                    LOGGER.error("confirmed operation was interrupted by a Host stop; its effect is unknown", extra=fields)
                else:
                    LOGGER.info("unconfirmed confirmation expired at Host start", extra=fields)


def _durable(result_ref: str, record: dict[str, object]) -> dict[str, object]:
    """What a card may know about a confirmation: never the binding, its identity or the arguments."""
    return {
        "result_ref": result_ref,
        "profile": record["profile"].value,
        "operation_id": record["operation_id"],
        "origin": record["origin"],
        "state": record["state"],
        "revision": record["revision"],
        "snapshot": record["snapshot"],
        "details": record["details"],
        "outcome": record["outcome"],
        "created_at": _iso_time(float(record["created_at"])),
        "expires_at": _iso_time(float(record["expires_at"])),
        "updated_at": _iso_time(time.time()),
    }


def _state_view(result_ref: str, durable: dict[str, object]) -> dict[str, object]:
    snapshot = durable.get("snapshot")
    outcome = durable.get("outcome")
    return {
        "result_ref": result_ref,
        "revision": int(durable.get("revision") or 0),
        "state": durable["state"],
        "snapshot": snapshot if isinstance(snapshot, dict) else None,
        "outcome": outcome if isinstance(outcome, dict) else None,
        "expires_at": durable.get("expires_at") if isinstance(durable.get("expires_at"), str) else None,
    }


def _task_identity(details: object, arguments: object) -> dict[str, object]:
    """What a confirmation is about, for the conversation's task: the strategy started, or the instance stopped."""
    arguments = arguments if isinstance(arguments, dict) else {}
    identity = {key: arguments[key] for key in ("instance_id", "prepared_ref", "mode") if isinstance(arguments.get(key), str)}
    if isinstance(arguments.get("venue"), str):
        identity["venue"] = arguments["venue"].upper()
    prepared = details.get("prepared") if isinstance(details, dict) and isinstance(details.get("prepared"), dict) else {}
    summary = prepared.get("summary") if isinstance(prepared.get("summary"), dict) else {}
    if isinstance(summary.get("strategy"), str):
        identity.update({"slug": summary["strategy"], "version": summary.get("version")})
    return identity


def _confirmed_events(operation_id: str, arguments: object, outcome: dict[str, object], result_ref: str, state: str) -> list[dict[str, object]]:
    events: list[dict[str, object]] = [{"type": "confirmation", "result_ref": result_ref, "operation_id": operation_id, "state": state,
                                        **_task_identity(None, arguments)}]
    output = outcome.get("output") if isinstance(outcome.get("output"), dict) else {}
    result = output.get("result") if isinstance(output.get("result"), dict) else {}
    arguments = arguments if isinstance(arguments, dict) else {}
    if operation_id == "trading.instance.start" and state == "resolved" and isinstance(result.get("instance_id"), str):
        events.append({"type": "deployed", "instance_id": result["instance_id"], "prepared_ref": arguments.get("prepared_ref"),
                       "venue": str(arguments.get("venue", "")).upper(), "mode": arguments.get("mode")})
    if operation_id == "trading.instance.stop" and state == "resolved":
        events.append({"type": "stopped", "instance_id": arguments.get("instance_id")})
    return events


def _intent_deadline(details: object) -> float | None:
    """The owner's own confirmation deadline (a trading start's prepared intent), if it states one."""
    if not isinstance(details, dict):
        return None
    prepared = details.get("prepared")
    value = prepared.get("expires_at") if isinstance(prepared, dict) else None
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.timestamp() if parsed.tzinfo is not None else None


def _iso_time(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _confirmation_summary(summary: str, arguments: object) -> str:
    if not isinstance(arguments, dict):
        return summary
    safe = {
        key: value
        for key, value in arguments.items()
        if not any(marker in key.lower() for marker in ("secret", "password", "token", "api_key", "idempotency"))
    }
    details = json.dumps(safe, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"{summary}\n\nExact intent: {details}"[:2048]


_LEVERAGE_CONTROL = {
    "set_and_verify": "set and verified at connect",
    "set_unverified": "set at connect, not confirmed by the venue",
    "venue_account": "follows the exchange account setting",
    "cash": "cash spot account, no borrowing",
}
_NOTICES = {
    "leverage_venue_account": "leverage follows the exchange account setting; the platform cannot set or verify it",
    "leverage_unverified": "leverage is set at connect but the venue does not confirm it",
    "cash_account_order_multiplier": "a cash spot account cannot borrow, so leverage is 1x; the order multiplier "
                                     "only scales order size, and an order larger than the free balance is "
                                     "rejected by the exchange",
    "position_mode_unverified": "the platform cannot read whether this account is one-way or hedge; a mismatch is rejected by the exchange when an order is sent",
    "order_lookup_unverified": "order lookup on this venue is unverified; if an order's status cannot be confirmed, the market stays reduce-only and the order is never resent",
}


def _review_summary(details: dict[str, object]) -> str:
    """A stop, halt or flatten review in English: what the model reads and the card's fallback text."""
    operation = details.get("operation")
    policy = details.get("stop_policy")
    action = {"stop": "Stop the strategy, closing its positions at market" if policy == "flatten"
              else "Stop the strategy, keeping its positions and their protective orders",
              "halt": "Halt the strategy: cancel its opening orders, keep positions and protective orders",
              "flatten": "Close this instrument's position at market and cancel its orders"}.get(str(operation), str(operation))
    instance = details.get("instance") if isinstance(details.get("instance"), dict) else {}
    if operation == "stop" and policy != "flatten" and instance.get("actual_reason") == "close_pending":
        # The strategy already stopped; the exchange holds its close orders until the market opens.
        action = "Cancel the close orders the exchange is holding for the stopped strategy and keep its positions"
    subject = instance.get("display_name") or instance.get("instance_id") or details.get("instrument_id") or ""
    lines = [f"{action}: {subject} on {details.get('venue')} {details.get('mode')}."]
    positions = [item for item in details.get("positions") or [] if isinstance(item, dict)]
    orders = [item for item in details.get("open_orders") or [] if isinstance(item, dict)]
    # When part of the read failed, an empty list can only mean unknown, not that the exchange really has no positions or open orders.
    missing = "none" if details.get("complete") is True else "unknown"
    lines.append("Positions: " + ("; ".join(f"{item.get('instrument_id')} {item.get('side')} {quantity_text(item.get('quantity'), valid_unit(item.get('quantity_unit')))}" for item in positions) or missing))
    lines.append(f"Open orders: {len(orders) if orders or details.get('complete') is True else 'unknown'}")
    if details.get("complete") is not True:
        lines.append("Some of the account could not be read just now; check the Dashboard before confirming.")
    return "\n".join(lines)[:2048]


def _configuration_words(summary: dict[str, object]) -> str:
    """The saved configuration a start runs, with its base preset when that is another name; else the preset it runs."""
    preset = summary.get("preset")
    configuration = summary.get("configuration") if isinstance(summary.get("configuration"), dict) else {}
    name = configuration.get("name")
    if not name:
        return f", preset {preset}" if preset else ""
    revision = configuration.get("revision")
    words = f", configuration {name}" + (f" r{revision}" if isinstance(revision, int) and revision > 0 else "")
    return words + (f" (base preset {preset})" if preset and preset != name else "")


def _details_summary(details: object) -> str | None:
    """The frozen prepared intent (or a stop review) in English: what the model reads and the MCP card's fallback text."""
    if isinstance(details, dict) and details.get("kind") == "trading_stop_review":
        return _review_summary(details)
    if not isinstance(details, dict) or details.get("kind") != "trading_prepared_intent":
        return None
    prepared = details.get("prepared") if isinstance(details.get("prepared"), dict) else {}
    summary = prepared.get("summary") if isinstance(prepared.get("summary"), dict) else {}
    plan = prepared.get("plan") if isinstance(prepared.get("plan"), dict) else {}
    mode = str(prepared.get("mode") or summary.get("mode") or "")
    lines = [f"Start the prepared deployment {prepared.get('prepared_ref')} on {prepared.get('venue') or summary.get('venue')} "
             f"{'Live (real funds)' if mode == 'live' else mode.capitalize()}."]
    strategy = str(summary.get("display_name") or "") or " ".join(
        str(summary[name]) for name in ("strategy", "version") if summary.get(name))
    if strategy:
        lines.append(f"Strategy: {strategy}" + _configuration_words(summary))
    account = summary.get("dydx_account")
    if isinstance(account, dict) and account.get("wallet_address") is not None and account.get("subaccount") is not None:
        # The MCP text confirmation also shows the same frozen account as the Dashboard.
        lines.append(f"Wallet: {account['wallet_address']}; subaccount: {account['subaccount']}")
        if account.get("signer_address") is not None:
            # The delegated signing wallet may differ; the user should confirm both public addresses.
            lines.append(f"Signer: {account['signer_address']}")
    instruments = [item for item in plan.get("instruments") or [] if isinstance(item, dict)]
    if instruments:
        names = [str(item.get("instrument_id")) for item in instruments]
        bar_types = [str(bar) for item in instruments for bar in item.get("bar_types") or []]
        # Account-side leverage is controlled by the exchange; the configured value must not pass for a known actual leverage.
        leverage = [f"{item.get('instrument_id')} exchange account setting (platform cannot set or verify)"
                    if item.get("leverage_control") == "venue_account" else
                    f"{item.get('instrument_id')} "
                    f"{'exchange setting' if item.get('leverage') is None else str(item.get('leverage')) + 'x'} "
                    f"({_LEVERAGE_CONTROL.get(str(item.get('leverage_control')), item.get('leverage_control'))})"
                    for item in instruments]
    else:
        names = [str(item) for item in summary.get("instruments") or []]
        bar_types = [str(bar) for bar in summary.get("bar_types") or []]
        leverage = [] if summary.get("leverage") is None else [f"{summary.get('leverage')}x"]
    if names:
        lines.append("Instruments: " + ", ".join(names))
    multi_market = plan.get("multi_market") if isinstance(plan.get("multi_market"), dict) else {}
    signal = [str(item) for item in multi_market.get("signal_instruments") or []]
    if signal:
        lines.append("Signal only (read, never traded): " + ", ".join(signal))
    if multi_market.get("opening_requires") == "all_markets":
        lines.append("Opening rule: no new position on any market while one of them is restricted")
    if bar_types:
        lines.append("Bar types: " + ", ".join(bar_types))
    if leverage:
        lines.append("Leverage: " + "; ".join(leverage))
    # These values come only from the frozen plan; per-order risk or leverage is not derived from other ratios.
    multiplier = summary.get("order_multiplier")
    if isinstance(multiplier, (int, float)) and not isinstance(multiplier, bool) and multiplier > 0:
        lines.append(f"Order multiplier: {multiplier:g}x")
    order_fraction = plan.get("order_fraction")
    if isinstance(order_fraction, (int, float)) and not isinstance(order_fraction, bool):
        lines.append(f"Order capital fraction: {order_fraction * 100:g}%")
    equivalent = plan.get("max_equivalent_leverage")
    if isinstance(equivalent, (int, float)) and not isinstance(equivalent, bool):
        lines.append(f"Max equivalent leverage: {equivalent:g}x")
    exposure = plan.get("max_total_exposure_fraction", summary.get("max_total_exposure_fraction"))
    if isinstance(exposure, (int, float)) and not isinstance(exposure, bool):
        lines.append(f"Max total exposure: {exposure * 100:g}%")
    for label, value in (("Starting capital", plan.get("starting_capital_policy")),
                         ("Resume after restart", plan.get("resume", summary.get("resume"))),
                         ("Confirm before", prepared.get("expires_at"))):
        if value is not None:
            lines.append(f"{label}: {value}")
    for notice in plan.get("notices") or []:
        if isinstance(notice, dict):
            parameters = notice.get("parameters") if isinstance(notice.get("parameters"), dict) else {}
            venue = f" ({parameters['venue']})" if parameters.get("venue") else ""
            lines.append(f"Notice: {_NOTICES.get(str(notice.get('code')), notice.get('code'))}{venue}")
    return "\n".join(lines)[:2048]


def _confirmation_resource_refs(arguments: object) -> list[str]:
    if not isinstance(arguments, dict):
        return []
    return [
        value
        for key, value in arguments.items()
        if key.endswith("_ref") and isinstance(value, str) and len(value) <= 256
    ][:16]


def _workflow_hints(
    profile: RuntimeProfile,
    query: str,
    registry: OperationRegistry,
) -> list[dict[str, object]]:
    words = set(re.findall(r"[a-z0-9]+", query.lower()))
    definitions = [
        (
            "workflow.strategy-to-backtest",
            "Choose, install and backtest a strategy",
            {"strategy", "choose", "recommend", "backtest", "research"},
            ["catalog.strategy.recommend", "catalog.strategy.inspect", "strategy.install", "strategy.configuration.resolve", "backtest.run.start", "job.status.get", "backtest.result.get"],
            ["Keep the exact strategy version and package/configuration digests.", "Poll the durable job instead of repeating start."],
        ),
        (
            "workflow.trading",
            "Deploy a strategy to demo or live and operate it",
            {"demo", "simulate", "testnet", "live", "trade", "trading", "production", "real", "deploy", "stop", "position", "positions"},
            ["trading.instance.prepare", "trading.instance.start", "trading.state.get", "trading.events.list",
             "trading.instance.stop", "trading.exposure.flatten", "trading.service.status"],
            ["Prepare, then start the exact prepared_ref after the attended confirmation; demo and live are separate trading accounts.",
             "Commands return when the trading service recorded them; read trading.state.get for what happened at the exchange.",
             "Use the actions listed in each state object; never repeat a command with a new idempotency key after an unknown outcome."],
        ),
        (
            "workflow.custom-strategy",
            "Change a strategy's parameters, markets, logic or code",
            {"modify", "change", "edit", "tweak", "adjust", "parameter", "parameters", "param", "custom", "diy",
             "logic", "code", "indicator", "variant", "fork", "override"},
            ["custom_strategy.list", "custom_strategy.create", "custom_strategy.draft.read", "custom_strategy.draft.write",
             "custom_strategy.revision.commit", "custom_strategy.get", "workspace.configuration.get", "workspace.configuration.save"],
            ["Panel fields (exchange, starting balance, fees, leverage, max equivalent leverage) change with workspace.configuration.save on the strategy itself; order fraction and max total exposure are locked to the strategy version; anything else becomes a custom strategy.",
             "Ask before creating a custom strategy from an original; later changes to a custom strategy save its next revision without asking.",
             "When commit answers problems, fix the named file and line in the draft and commit again; backtest and deploy the revision slug custom-<id>-r<N> it returns.",
             "Name custom strategies as '<source name> · <label>' with the revision, never by slug; never guess the target of a deploy or stop."],
        ),
        (
            "workflow.failure-diagnosis",
            "Find out why something failed",
            {"error", "errors", "failure", "failed", "fail", "diagnose", "diagnosis", "troubleshoot", "why", "log", "logs"},
            ["diagnostics.failure.list", "diagnostics.failure.explain", "job.status.get"],
            ["Diagnostics are read-only; do not retry, cancel, close or repair without an explicit user request.", "When effect is unknown, check exchange orders and positions before any new action."],
        ),
    ]
    available = {operation.id for operation in registry.payload.operations if profile in operation.profiles}
    hints = []
    for hint_id, title, triggers, operation_ids, pitfalls in definitions:
        if not words.intersection(triggers):
            continue
        if hint_id == "workflow.trading" and "trading.instance.start" not in available:
            continue
        if hint_id == "workflow.failure-diagnosis" and "diagnostics.failure.explain" not in available:
            continue
        if hint_id == "workflow.custom-strategy" and "custom_strategy.create" not in available:
            continue
        selected = [operation_id for operation_id in operation_ids if operation_id in available]
        if not selected:
            continue
        hints.append({
            "id": hint_id,
            "title": title,
            "operation_ids": selected[:8],
            "steps": [f"Use {operation_id}." for operation_id in selected[:8]],
            "pitfalls": pitfalls,
        })
    return hints[:3]
