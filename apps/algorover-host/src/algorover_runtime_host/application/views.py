"""Host-owned state of in-chat views (ADR 0020, ADR 0022, ADR 0023).

A card opens a view, then only reads it and asks for named actions; every value
it shows comes from here. A view kind decides its own state machine; this module
owns identity, revisions, de-duplication, the thread a view belongs to, the
two-phase run of a slow action outside the lock, and the refresh of a kind that
projects owner state (a backtest job, a running instance) when a card reads it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import logging
import math
import re
import secrets
from threading import RLock
import time
from typing import Callable, Mapping, Protocol

from algorover_runtime_host.application.presentation_store import VIEWS, PresentationStore
from algorover_core.contracts.errors import ContractError
from algorover_runtime_host.contracts.meta_tools import ViewActInput
from algorover_core.contracts.runtime_manifest import RuntimeProfile
from algorover_core.contracts.schema_validation import validate_instance

LOGGER = logging.getLogger(__name__)

_RECENT_ACTIONS = 32
_MAX_FORKS = 8
# A slow action that has not settled after this long was interrupted (Host restart or a hung owner).
_PENDING_STALE_SECONDS = 300.0
_THREAD_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


def thread_id_from_meta(meta: object) -> str | None:
    """Codex sends ``_meta.threadId`` on every tool call; other hosts send nothing."""
    if not isinstance(meta, dict):
        return None
    value = meta.get("threadId")
    return value if isinstance(value, str) and _THREAD_ID.fullmatch(value) else None


@dataclass(frozen=True)
class ViewContext:
    profile: RuntimeProfile
    now: float
    # The user action being applied: an owner write it causes takes its idempotency key from it.
    action_id: str | None = None


@dataclass(frozen=True)
class Applied:
    """A kind's answer to an action: the next state, and optionally slow work to run unlocked."""

    state: dict[str, object]
    effect: Callable[[], object] | None = None


class ViewKind(Protocol):
    """One kind of in-chat view.

    A kind that projects owner state also defines ``refresh(state, context) -> state | None``:
    the ViewService calls it outside its lock when the view opens and when a card reads it, and
    stores the answer when it differs. Returning None (or the same state) means nothing changed;
    each kind decides how often its owners are asked.
    """

    name: str

    def initial_state(self, params: dict[str, object], context: ViewContext) -> dict[str, object]: ...

    def status(self, state: dict[str, object], pending: bool) -> str: ...

    def apply(self, state: dict[str, object], action: str, payload: dict[str, object], context: ViewContext) -> Applied: ...

    def settle(self, state: dict[str, object], result: object, context: ViewContext) -> dict[str, object]: ...

    def interrupted(self, state: dict[str, object]) -> dict[str, object]: ...

    def summary(self, view_id: str, state: dict[str, object], status: str) -> str: ...


class ViewService:
    def __init__(
        self,
        stores: Mapping[RuntimeProfile, PresentationStore],
        kinds: Mapping[str, ViewKind],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._stores = dict(stores)
        self._kinds = dict(kinds)
        self._clock = clock
        self._lock = RLock()
        self._recover()

    def open(self, profile: RuntimeProfile, kind: str, params: dict[str, object], thread_id: str | None) -> dict[str, object]:
        handler = self._kind(kind)
        context = self._context(profile)
        state = handler.initial_state(params, context)
        # A projecting kind reads its owners first, so the model's text already says what the card shows.
        state = self._refreshed(handler, state, context) or state
        with self._lock:
            record = self._new_record(profile, kind, state, thread_id)
            self._save(profile, record)
            output = self._output(record, access="owner")
            # Which card opened and whether its owners answered: a card opened for something it cannot
            # show (a configuration of a strategy that is not installed) is found here by kind and code.
            unavailable = state.get("unavailable")
            code = unavailable.get("code") if isinstance(unavailable, dict) else None
            LOGGER.info("view opened", extra={
                "event": "host.view.opened", "view_kind": kind, "profile": profile.value, "result": output["status"],
                "code": code if isinstance(code, str) and _CODE.fullmatch(code) else None,
                "params": {"view_kind": kind, "profile": profile.value}})
        self._observe_view(profile, thread_id, record)
        return output

    def open_task(self, profile: RuntimeProfile, thread_id: str | None) -> dict[str, object]:
        """This conversation's task card (ADR 0023): the one record its steps write to.

        The task is named by the thread (``task_view_id``), the same id ``task_event`` writes to,
        so a card shown before the first step and the steps recorded after it are one task. A host
        that does not identify the conversation gets a task of its own that no step reaches.
        """
        handler = self._kind("task")
        view_id = task_view_id(profile, thread_id) if thread_id is not None else None
        if view_id is not None:
            with self._lock:
                known = self._load(profile, view_id) is not None
            if known:
                return self.get(profile, view_id, "task", thread_id)
        context = self._context(profile)
        state = handler.initial_state({}, context)
        state = self._refreshed(handler, state, context) or state
        with self._lock:
            record = self._load(profile, view_id) if view_id is not None else None
            if record is None:
                record = self._new_record(profile, "task", state, thread_id, view_id=view_id)
                self._save(profile, record)
                LOGGER.info("view opened", extra={"event": "host.view.opened", "view_kind": "task", "profile": profile.value})
            return self._output(record, access="owner")

    def get(self, profile: RuntimeProfile, view_id: str, kind: str, thread_id: str | None) -> dict[str, object]:
        handler = self._kind(kind)
        with self._lock:
            record, access = self._resolve(profile, view_id, kind, thread_id)
            if record["pending"] is not None or not hasattr(handler, "refresh"):
                return self._output(record, access=access)
        record = self._refresh_stored(profile, handler, record, self._context(profile))
        if record is None:
            self._missing()
        return self._output(record, access=access)

    def _refresh_stored(self, profile: RuntimeProfile, handler: ViewKind, record: dict[str, object],
                        context: ViewContext) -> dict[str, object] | None:
        """The stored view after asking its owners again; None when it is gone meanwhile.

        Owners answer outside the lock (a trading snapshot may take seconds); a change made
        meanwhile wins and this answer is dropped.
        """
        target_id, revision, state = str(record["view_id"]), record["revision"], dict(record["state"])
        fresh = self._refreshed(handler, state, context)
        with self._lock:
            record = self._load(profile, target_id)
            if record is None:
                return None
            if fresh is not None and record["revision"] == revision and record["pending"] is None:
                record["state"] = fresh
                self._advance(record, None, self._clock())
                self._save(profile, record)
            return record

    def task_event(self, profile: RuntimeProfile, thread_id: str | None, event: dict[str, object]) -> None:
        """Record one step of the user's task in this conversation (ADR 0023); never fails the caller.

        A conversation has one task view, named by the thread, so the same thread always finds it.
        Hosts that do not identify the conversation have no task.
        """
        handler = self._kinds.get("task")
        if thread_id is None or handler is None:
            return
        view_id = task_view_id(profile, thread_id)
        try:
            with self._lock:
                record = self._load(profile, view_id)
                context = self._context(profile)
                if record is None:
                    record = self._new_record(profile, "task", handler.initial_state({}, context), thread_id, view_id=view_id)
                state = handler.record(dict(record["state"]), event, context)
                if state == record["state"]:
                    return
                record["state"] = state
                self._advance(record, None, context.now)
                self._save(profile, record)
        except Exception:  # noqa: BLE001 -- the task is a view of the work, never a gate on it
            LOGGER.exception("task step not recorded", extra={
                "event": "host.view.task_event_failed", "task_event": event.get("type"), "diagnostic_id": f"diag_{secrets.token_hex(16)}"})

    def task_event_matching(self, profile: RuntimeProfile, event: dict[str, object]) -> None:
        """A Dashboard step joins every recent task that follows the same strategy or reference (ADR 0023)."""
        handler = self._kinds.get("task")
        store = self._stores.get(profile)
        matches = getattr(handler, "matches", None)
        if handler is None or store is None or matches is None:
            return
        try:
            with self._lock:
                context = self._context(profile)
                for view_id, raw in store.records(VIEWS):
                    record = _valid_record(raw, view_id)
                    if record is None or record["kind"] != "task" or not matches(record["state"], event, context):
                        continue
                    state = handler.record(dict(record["state"]), event, context)
                    if state != record["state"]:
                        record["state"] = state
                        self._advance(record, None, context.now)
                        self._save(profile, record)
        except Exception:  # noqa: BLE001 -- the task is a view of the work, never a gate on it
            LOGGER.exception("task step not recorded", extra={
                "event": "host.view.task_event_failed", "task_event": event.get("type"), "diagnostic_id": f"diag_{secrets.token_hex(16)}"})

    def describe(self, output: dict[str, object]) -> str:
        """What the model reads when a card is shown: the kind's facts, else its summary, else the status."""
        handler = self._kind(str(output["kind"]))
        describe = getattr(handler, "describe", None)
        text = describe(output["state"], output["status"]) if describe is not None else output["model_summary"]
        return (text or f"AlgoRover {output['kind']} view: {output['status']}.")[:2048]

    def _refreshed(self, handler: ViewKind, state: dict[str, object], context: ViewContext) -> dict[str, object] | None:
        refresh = getattr(handler, "refresh", None)
        if refresh is None:
            return None
        try:
            fresh = refresh(dict(state), context)
        except ContractError:
            raise
        except Exception:  # noqa: BLE001 -- a kind's owner failure shape is its own; this is the backstop
            LOGGER.exception("view refresh failed", extra={
                "event": "host.view.refresh_failed", "view_kind": handler.name, "diagnostic_id": f"diag_{secrets.token_hex(16)}"})
            return None
        return fresh if isinstance(fresh, dict) and fresh != state else None

    def _observe_view(self, profile: RuntimeProfile, thread_id: str | None, record: dict[str, object]) -> None:
        """A card opened in a conversation is a step of its task (a backtest, a configuration, a run)."""
        kind = record["kind"]
        handler = self._kinds.get(kind)
        step = getattr(handler, "task_step", None)
        if kind == "task" or step is None:
            return
        events = step(record["state"])
        for event in events if isinstance(events, list) else [events] if events is not None else []:
            self.task_event(profile, thread_id, {**event, "view_id": record["view_id"]})

    def act(self, profile: RuntimeProfile, request: ViewActInput, thread_id: str | None) -> dict[str, object]:
        handler = self._kind(request.kind)
        context = ViewContext(profile, self._clock(), request.action_id)
        with self._lock:
            record, access = self._resolve(profile, request.view_id, request.kind, thread_id)
            if request.action_id in record["recent_actions"]:
                return self._output(record, access=access)
            if request.action == "fork":
                if access != "read_only":
                    return self._output(record, access=access)
                if record["kind"] == "task":
                    # Every conversation has its own task (named by its thread); a copy would not be it.
                    raise ContractError("view_action_invalid", "a task stays with its conversation")
                fork = self._new_record(profile, record["kind"], dict(record["state"]), thread_id)
                forks = dict(record["forks"])
                forks[thread_id] = fork["view_id"]
                record["forks"] = dict(list(forks.items())[-_MAX_FORKS:])
                record["recent_actions"] = [*record["recent_actions"], request.action_id][-_RECENT_ACTIONS:]
                self._save(profile, fork)
                self._save(profile, record)
                LOGGER.info("view forked", extra={"event": "host.view.forked", "view_kind": record["kind"], "profile": profile.value})
                return self._output(fork, access="owner")
            if access == "read_only" or request.expected_revision != record["revision"]:
                self._reject(record, request, "read_only" if access == "read_only" else "revision_conflict")
                return self._output(record, access=access, conflict=True)
            if record["pending"] is not None and request.action != "restart":
                self._reject(record, request, "pending")
                return self._output(record, access=access, conflict=True)
            applied = handler.apply(dict(record["state"]), request.action, request.payload, context)
            record["state"] = applied.state
            record["pending"] = None
            if applied.effect is not None:
                record["pending"] = {"action_id": request.action_id, "action": request.action, "started_at": context.now}
            self._advance(record, request.action_id, context.now)
            self._save(profile, record)
            if applied.effect is None:
                output = self._output(record, access=access)
            else:
                output = None
                pending_revision = record["revision"]
                # The record this thread acts on: a forked thread's card still sends the original id.
                target_id = str(record["view_id"])
        if output is not None:
            self._observe_view(profile, thread_id, record)
            return output
        # The slow part (an owner call) runs without the lock; reads meanwhile see "pending".
        try:
            result = applied.effect()
        except Exception:  # noqa: BLE001 -- the kind's effect owns its failure shape; this is the backstop
            diagnostic_id = f"diag_{secrets.token_hex(16)}"
            LOGGER.exception("view action failed", extra={
                "event": "host.view.effect_failed", "view_kind": request.kind, "action": request.action,
                "diagnostic_id": diagnostic_id})
            result = None
        with self._lock:
            record = self._load(profile, target_id)
            settled = self._context(profile)
            superseded = record is not None and (record["pending"] is None or record["pending"].get("action_id") != request.action_id)
            if record is None:
                self._missing()
            if not superseded:
                record["state"] = handler.settle(dict(record["state"]), result, settled)
                record["pending"] = None
                self._advance(record, None, settled.now)
                self._save(profile, record)
                if record["revision"] != pending_revision + 1:
                    LOGGER.warning("view settled after a concurrent change", extra={"event": "host.view.settle_race", "view_kind": request.kind})
                output = self._output(record, access=access)
        if superseded:
            # Restarted meanwhile: the late result belongs to answers that no longer exist.
            return self.get(profile, target_id, request.kind, thread_id)
        self._observe_view(profile, thread_id, record)
        return output

    def _resolve(self, profile: RuntimeProfile, view_id: str, kind: str, thread_id: str | None) -> tuple[dict[str, object], str]:
        record = self._load(profile, view_id)
        if record is None or record["kind"] != kind:
            self._missing()
        owner = record["thread_id"]
        if owner is None or thread_id is None or owner == thread_id:
            return self._fresh(profile, record), "owner"
        fork_id = record["forks"].get(thread_id)
        if isinstance(fork_id, str):
            fork = self._load(profile, fork_id)
            if fork is not None and fork["kind"] == kind:
                return self._fresh(profile, fork), "owner"
        return self._fresh(profile, record), "read_only"

    def _fresh(self, profile: RuntimeProfile, record: dict[str, object]) -> dict[str, object]:
        """Settle a slow action that never came back, so a card never waits forever."""
        pending = record["pending"]
        if pending is not None and self._clock() - float(pending.get("started_at", 0)) > _PENDING_STALE_SECONDS:
            record["state"] = self._kind(record["kind"]).interrupted(dict(record["state"]))
            record["pending"] = None
            self._advance(record, None, self._clock())
            self._save(profile, record)
        return record

    def _recover(self) -> None:
        """Host start: a slow action that was running when the Host stopped did not finish."""
        for profile, store in self._stores.items():
            for view_id, raw in store.records(VIEWS):
                record = _valid_record(raw, view_id)
                if record is None or record["pending"] is None or record["kind"] not in self._kinds:
                    continue
                record["state"] = self._kinds[record["kind"]].interrupted(dict(record["state"]))
                record["pending"] = None
                self._advance(record, None, self._clock())
                try:
                    self._save(profile, record)
                except ContractError:
                    continue  # logged by _save; the next read settles it as stale instead
                LOGGER.info("view recovered", extra={"event": "host.view.recovered", "view_kind": record["kind"], "profile": profile.value})

    def _new_record(self, profile: RuntimeProfile, kind: str, state: dict[str, object], thread_id: str | None,
                    *, view_id: str | None = None) -> dict[str, object]:
        now = self._clock()
        return {
            "view_id": view_id or f"view_{secrets.token_hex(16)}",
            "kind": kind,
            "profile": profile.value,
            "revision": 0,
            "thread_id": thread_id,
            "forks": {},
            "state": state,
            "pending": None,
            "recent_actions": [],
            "created_at": _iso(now),
            "updated_at": _iso(now),
        }

    def _advance(self, record: dict[str, object], action_id: str | None, now: float) -> None:
        record["revision"] = int(record["revision"]) + 1
        record["updated_at"] = _iso(now)
        if action_id is not None:
            record["recent_actions"] = [*record["recent_actions"], action_id][-_RECENT_ACTIONS:]

    def _output(self, record: dict[str, object], *, access: str, conflict: bool = False) -> dict[str, object]:
        handler = self._kind(record["kind"])
        status = handler.status(record["state"], record["pending"] is not None)
        return {
            "view_id": record["view_id"],
            "kind": record["kind"],
            "revision": record["revision"],
            "status": status,
            "access": access,
            "conflict": conflict,
            "state": record["state"],
            "model_summary": handler.summary(record["view_id"], record["state"], status)[:2048],
        }

    def _reject(self, record: dict[str, object], request: ViewActInput, reason: str) -> None:
        LOGGER.info("view action not applied", extra={
            "event": "host.view.action_rejected", "view_kind": record["kind"], "action": request.action,
            "reason": reason, "diagnostic_id": f"diag_{secrets.token_hex(16)}"})

    def _load(self, profile: RuntimeProfile, view_id: str) -> dict[str, object] | None:
        store = self._stores.get(profile)
        return None if store is None else _valid_record(store.read(VIEWS, view_id), view_id)

    def _save(self, profile: RuntimeProfile, record: dict[str, object]) -> None:
        store = self._stores.get(profile)
        if store is None:
            raise ContractError("view_unavailable", "views are unavailable for this profile")
        try:
            store.write(VIEWS, str(record["view_id"]), record)
        except OSError as error:
            diagnostic_id = f"diag_{secrets.token_hex(16)}"
            LOGGER.exception("view state was not written", extra={
                "event": "host.view.write_failed", "view_kind": record.get("kind"), "diagnostic_id": diagnostic_id})
            raise ContractError("view_store_unavailable", "view state could not be saved") from error

    def _kind(self, kind: str) -> ViewKind:
        handler = self._kinds.get(kind)
        if handler is None:
            raise ContractError("view_unavailable", "view kind is unavailable")
        return handler

    def _context(self, profile: RuntimeProfile) -> ViewContext:
        return ViewContext(profile, self._clock())

    @staticmethod
    def _missing():
        raise ContractError("view_unavailable", "view is unavailable")


def task_view_id(profile: RuntimeProfile, thread_id: str) -> str:
    """The task view of one conversation: derived, so every step of the thread finds the same one."""
    digest = hashlib.sha256(f"algorover-task-v1\0{profile.value}\0{thread_id}".encode("utf-8")).hexdigest()
    return f"view_{digest[:32]}"


def _valid_record(raw: dict[str, object] | None, view_id: str) -> dict[str, object] | None:
    """A stored record with the expected shape, or None (an older or damaged file reads as absent)."""
    if not isinstance(raw, dict) or raw.get("view_id") != view_id:
        return None
    if not isinstance(raw.get("kind"), str) or type(raw.get("revision")) is not int or not isinstance(raw.get("state"), dict):
        return None
    if not isinstance(raw.get("forks"), dict) or not isinstance(raw.get("recent_actions"), list):
        return None
    if raw.get("pending") is not None and not isinstance(raw.get("pending"), dict):
        return None
    if raw.get("thread_id") is not None and not isinstance(raw.get("thread_id"), str):
        return None
    return dict(raw)


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# --- onboarding ------------------------------------------------------------------------------

QUESTION_KEYS = (
    "profit_style",
    "holding_period",
    "pain_point",
    "max_drawdown_pct",
    "trading_mode",
    "allocation_band",
    "universe",
)
REVIEW_STEP = len(QUESTION_KEYS)
QUESTIONNAIRE_VERSION = "2.0"
# The card shows the three recommendations in this order; "the first one" means the leftmost.
DISPLAY_ORDER = ("safer", "best_fit", "more_aggressive")
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.+-]{1,64})?")
_RECOMMENDATION_ID = re.compile(r"rec_[0-9a-f]{64}")
_CODE = re.compile(r"[a-z0-9_]{1,64}")

Recommender = Callable[[RuntimeProfile, dict[str, object]], dict[str, object]]
BehaviorRecorder = Callable[[RuntimeProfile, str, dict[str, object]], None]


class OnboardingView:
    """The seven-question onboarding and its owner-computed recommendation."""

    name = "onboarding"

    def __init__(
        self,
        recommend_input_schema: dict[str, object],
        recommender: Recommender,
        behavior: BehaviorRecorder | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._answer_schemas, self._locales = _questionnaire(recommend_input_schema, QUESTIONNAIRE_VERSION)
        self._recommender = recommender
        self._behavior = behavior
        self._clock = clock

    def initial_state(self, params: dict[str, object], context: ViewContext) -> dict[str, object]:
        if set(params) - {"locale"} or params.get("locale") not in self._locales:
            raise ContractError("invalid_view", "onboarding needs a supported locale")
        return {
            "questionnaire_version": QUESTIONNAIRE_VERSION,
            "locale": params["locale"],
            "profile": context.profile.value,
            "step": 0,
            "answers": {},
            "recommendation": None,
            "dashboard_opened": [],
        }

    def status(self, state: dict[str, object], pending: bool) -> str:
        recommendation = state.get("recommendation")
        if pending:
            return "recommending"
        if isinstance(recommendation, dict):
            return "recommended" if recommendation.get("status") == "ok" else "failed"
        return "review" if state.get("step") == REVIEW_STEP else "answering"

    def apply(self, state: dict[str, object], action: str, payload: dict[str, object], context: ViewContext) -> Applied:
        answers = dict(state["answers"])
        recommended = self.status(state, False) == "recommended"
        if action == "restart":
            _require_payload(payload, set())
            return Applied({**state, "step": 0, "answers": {}, "recommendation": None, "dashboard_opened": []})
        if action == "dashboard_opened":
            _require_payload(payload, {"slug", "version"})
            recommendation = state.get("recommendation") or {}
            cards = recommendation.get("cards") if recommended else None
            if not any(card["slug"] == payload["slug"] and card["version"] == payload["version"] for card in cards or ()):
                raise ContractError("view_action_invalid", "only a recommended strategy can be opened")
            opened = [item for item in state["dashboard_opened"] if (item["slug"], item["version"]) != (payload["slug"], payload["version"])]
            opened.append({"slug": payload["slug"], "version": payload["version"], "at": _iso(context.now)})
            return Applied({**state, "dashboard_opened": opened[-len(DISPLAY_ORDER):]})
        if recommended:
            raise ContractError("view_action_invalid", "restart the questionnaire to change a recommendation")
        cleared = {**state, "recommendation": None}
        if action == "answer":
            _require_payload(payload, {"key", "value"})
            key = payload["key"]
            if key not in self._answer_schemas:
                raise ContractError("view_action_invalid", "unknown questionnaire field")
            try:
                validate_instance(payload["value"], self._answer_schemas[key])
            except ContractError as error:
                raise ContractError("view_action_invalid", "answer is outside the questionnaire") from error
            answers[key] = payload["value"]
            return Applied({**cleared, "answers": answers, "step": min(QUESTION_KEYS.index(key) + 1, REVIEW_STEP)})
        if action == "back":
            _require_payload(payload, set())
            return Applied({**cleared, "step": max(int(state["step"]) - 1, 0)})
        if action == "review":
            _require_payload(payload, set())
            self._require_complete(answers)
            return Applied({**cleared, "step": REVIEW_STEP})
        if action == "recommend":
            _require_payload(payload, set())
            self._require_complete(answers)
            arguments = {"questionnaire_version": state["questionnaire_version"], **answers, "locale": state["locale"]}
            profile = context.profile
            started = self._clock()

            def run() -> object:
                outcome = self._recommender(profile, arguments)
                return {"outcome": outcome, "duration_ms": int((self._clock() - started) * 1000)}

            return Applied({**cleared, "step": REVIEW_STEP}, effect=run)
        raise ContractError("view_action_invalid", "action is not available for onboarding")

    def settle(self, state: dict[str, object], result: object, context: ViewContext) -> dict[str, object]:
        outcome = result.get("outcome") if isinstance(result, dict) else None
        recommendation = _recommendation(outcome)
        settled = {**state, "recommendation": recommendation}
        if self._behavior is not None:
            payload: dict[str, object] = {
                "questionnaire_version": state["questionnaire_version"],
                "success": recommendation["status"] == "ok",
                "source": "chat",
            }
            if isinstance(result, dict) and isinstance(result.get("duration_ms"), int):
                payload["duration_ms"] = result["duration_ms"]
            if recommendation["status"] == "ok":
                payload["recommendation_id"] = recommendation["recommendation_id"]
                payload["card_count"] = len(recommendation["cards"])
            else:
                payload["error_code"] = str(recommendation["code"]).upper()
            self._behavior(context.profile, "recommendation_completed", payload)
        return settled

    def interrupted(self, state: dict[str, object]) -> dict[str, object]:
        return {**state, "recommendation": {"status": "failed", "code": "interrupted", "retry_safe": True}}

    def task_step(self, state: dict[str, object]) -> dict[str, object] | None:
        """The conversation's task learns the three recommendations and which one the user opened."""
        if self.status(state, False) != "recommended":
            return None
        cards = [{key: card[key] for key in ("role", "slug", "version", "content_sha256")} for card in state["recommendation"]["cards"]]
        opened = [{"slug": item["slug"], "version": item["version"]} for item in state["dashboard_opened"]]
        return {"type": "recommended", "cards": cards, "opened": opened}

    def summary(self, view_id: str, state: dict[str, object], status: str) -> str:
        """What the model needs, and nothing while the user is still answering (ADR 0020).

        The host shows this text to the user as an attachment of their next message, so it is
        short, in the questionnaire's language, and free of internal identifiers.
        """
        if status != "recommended":
            return ""
        words = _SUMMARY_WORDS.get(str(state["locale"]), _SUMMARY_WORDS["en"])
        ordered = sorted(state["recommendation"]["cards"], key=lambda card: DISPLAY_ORDER.index(card["role"]))
        shown = words["separator"].join(
            f"{index}. {words[card['role']]} {card['slug']}@{card['version']}" for index, card in enumerate(ordered, 1))
        text = words["recommended"].format(cards=shown)
        opened = [f"{item['slug']}@{item['version']}" for item in state["dashboard_opened"]]
        if opened:
            text += words["opened"].format(strategies=", ".join(opened))
        return text

    @staticmethod
    def _require_complete(answers: dict[str, object]) -> None:
        if any(key not in answers for key in QUESTION_KEYS):
            raise ContractError("view_action_invalid", "all seven preferences must be answered")


def _require_payload(payload: dict[str, object], keys: set[str]) -> None:
    if set(payload) != keys or any(not isinstance(payload[key], (str, int, float)) or isinstance(payload[key], bool) for key in keys):
        raise ContractError("view_action_invalid", "action payload is invalid")


def _questionnaire(schema: dict[str, object], version: str) -> tuple[dict[str, dict[str, object]], tuple[str, ...]]:
    """Per-answer schemas of one questionnaire version, taken from the Server's recommend input contract."""
    branches = [schema]
    while branches:
        branch = branches.pop(0)
        for nested in ("anyOf", "oneOf"):
            if isinstance(branch.get(nested), list):
                branches.extend(item for item in branch[nested] if isinstance(item, dict))
        properties = branch.get("properties")
        if isinstance(properties, dict) and properties.get("questionnaire_version", {}).get("const") == version:
            if any(key not in properties for key in QUESTION_KEYS) or "locale" not in properties:
                break
            locales = tuple(properties["locale"].get("enum") or ())
            return {key: properties[key] for key in QUESTION_KEYS}, locales
    raise ValueError(f"recommend input contract has no complete questionnaire {version}")


# The card's own role names, so the attachment the user sees matches the card.
_SUMMARY_WORDS = {
    "en": {"recommended": "AlgoRover recommendation (card, left to right): {cards}.", "opened": " Opened in Dashboard: {strategies}.",
           "separator": "; ", "safer": "Relatively steadier", "best_fit": "Best fit", "more_aggressive": "More aggressive"},
    "zh-CN": {"recommended": "AlgoRover 推荐结果（卡片从左到右）：{cards}。", "opened": "已在 Dashboard 打开：{strategies}。",
              "separator": "；", "safer": "相对更稳", "best_fit": "最适合", "more_aggressive": "相对更进取"},
    "zh-TW": {"recommended": "AlgoRover 推薦結果（卡片由左至右）：{cards}。", "opened": "已在 Dashboard 開啟：{strategies}。",
              "separator": "；", "safer": "相對較穩", "best_fit": "最適合", "more_aggressive": "相對較積極"},
    "ko": {"recommended": "AlgoRover 추천 결과(카드 왼쪽부터): {cards}.", "opened": " Dashboard에서 열람: {strategies}.",
           "separator": "; ", "safer": "상대적으로 안정적", "best_fit": "가장 적합", "more_aggressive": "더 공격적"},
}
_CARD_TEXT = {"name": 200, "summary": 1000, "risk_level": 32}


def _recommendation(outcome: object) -> dict[str, object]:
    """The part of the owner's answer the card renders, or the failure code to show."""
    if not isinstance(outcome, dict) or outcome.get("status") != "completed":
        failure = outcome.get("failure") if isinstance(outcome, dict) else None
        code = failure.get("code") if isinstance(failure, dict) else None
        return {
            "status": "failed",
            "code": code if isinstance(code, str) and _CODE.fullmatch(code) else "recommendation_unavailable",
            "retry_safe": bool(outcome.get("retry_safe")) if isinstance(outcome, dict) else True,
        }
    output = outcome.get("output")
    cards = output.get("cards") if isinstance(output, dict) else None
    recommendation_id = output.get("recommendation_id") if isinstance(output, dict) else None
    projected = [_card(card) for card in cards] if isinstance(cards, list) else []
    if (
        not isinstance(recommendation_id, str) or _RECOMMENDATION_ID.fullmatch(recommendation_id) is None
        or len(projected) != len(DISPLAY_ORDER) or None in projected
        or {card["role"] for card in projected} != set(DISPLAY_ORDER)
    ):
        return {"status": "failed", "code": "recommendation_invalid", "retry_safe": True}
    fallbacks = output.get("fallbacks") if isinstance(output.get("fallbacks"), list) else []
    return {
        "status": "ok",
        "recommendation_id": recommendation_id,
        "cards": projected,
        "fallbacks": [item for item in fallbacks if isinstance(item, str) and _CODE.fullmatch(item.lower())][:8],
    }


_EVIDENCE_NUMBERS = ("median_holding_minutes", "trades_per_30d", "max_consecutive_losses", "worst_trade_pct", "closed_positions")
_PROFILE_NUMBERS = ("capacity_usd", "required_leverage")
_PROFILE_TEXT = ("capacity_as_of", "benchmark_directionality")


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _card(card: object) -> dict[str, object] | None:
    """What the shared recommendation card shows (ADR 0021): the core plus the detailed evidence
    and profile Dashboard shows, each field checked and bounded; anything else stays with the owner."""
    if not isinstance(card, dict):
        return None
    evidence = card.get("evidence") if isinstance(card.get("evidence"), dict) else {}
    numbers = {key: evidence.get(key) for key in ("return_pct", "max_drawdown_pct", "sharpe")}
    if (
        card.get("role") not in DISPLAY_ORDER
        or not isinstance(card.get("slug"), str) or _SLUG.fullmatch(card["slug"]) is None
        or not isinstance(card.get("version"), str) or _VERSION.fullmatch(card["version"]) is None
        or not isinstance(card.get("content_sha256"), str) or re.fullmatch(r"[0-9a-f]{64}", card["content_sha256"]) is None
        or not _number(card.get("match_score"))
        or any(not _number(value) for value in numbers.values())
        or any(not isinstance(card.get(key), str) for key in _CARD_TEXT)
    ):
        return None
    lists = {key: [item for item in card.get(key) or [] if isinstance(item, str)][:8] for key in ("matched_reasons", "tradeoffs", "warnings")}
    details = {key: evidence[key] for key in _EVIDENCE_NUMBERS if _number(evidence.get(key))}
    if _number(evidence.get("annualized_return_pct")):
        details["annualized_return_pct"] = evidence["annualized_return_pct"]
    details.update({key: evidence[key][:32] for key in ("benchmark_start", "benchmark_end") if isinstance(evidence.get(key), str)})
    profile = card.get("strategy_profile") if isinstance(card.get("strategy_profile"), dict) else {}
    strategy_profile: dict[str, object] = {key: profile[key] for key in _PROFILE_NUMBERS if _number(profile.get(key))}
    strategy_profile.update({key: profile[key][:32] for key in _PROFILE_TEXT if isinstance(profile.get(key), str)})
    assets = [item[:32] for item in profile.get("assets") or [] if isinstance(item, str)][:16]
    if assets:
        strategy_profile["assets"] = assets
    projected = {
        "role": card["role"],
        "slug": card["slug"],
        "version": card["version"],
        "content_sha256": card["content_sha256"],
        **{key: card[key][:limit] for key, limit in _CARD_TEXT.items()},
        "match_score": card["match_score"],
        **{key: [item[:128] for item in values] for key, values in lists.items()},
        "evidence": {**numbers, **details},
    }
    if strategy_profile:
        projected["strategy_profile"] = strategy_profile
    return projected
