"""The conversation's task (ADR 0023): from the user's needs to a running strategy, one record per thread.

The task is not a second copy of the work. It records only what the conversation chose -- the
recommendation, the strategy in focus, the references its steps returned (a job, a configuration
revision, a prepared intent, an instance) -- and asks the owners for the rest each time it is
read: whether the strategy is installed, its newest backtest, whether the user is signed in, the
instance's state. A backtest or a deployment made in the Dashboard for the same strategy is
therefore part of the task as well, and the Dashboard's steps on the strategy in focus are added
to its timeline.
"""

from __future__ import annotations

from datetime import datetime
import json
import re

from algorover_runtime_host.application.views import Applied, ViewContext
from algorover_core.contracts.errors import ContractError

from .common import (
    ViewOwners,
    code,
    display_names,
    due,
    failure_code,
    iso,
    items,
    mapping,
    numbers,
    output_of,
    require_params,
    text,
    version_run,
)

STAGES = ("needs", "recommend", "backtest", "configure", "account", "confirm", "run")
TIMELINE = 30
HISTORY = 5
# Strategies a task names at once (the focus, three recommended, the history): their display names are read together.
NAMED = 12
NAME_LIMIT = 80
REFRESH_SECONDS = 10.0
DASHBOARD_JOIN_SECONDS = 7 * 86_400
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.+-]{1,64})?")
_SHA = re.compile(r"[0-9a-f]{64}")
_REFS = {
    "job_ref": re.compile(r"job_[A-Za-z0-9_-]{16,128}"), "run_ref": re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}"),
    "prepared_ref": re.compile(r"pi_[A-Za-z0-9_-]{8,128}"), "instance_id": re.compile(r"si_[A-Za-z0-9_-]{6,128}"),
    "result_ref": re.compile(r"rr_[A-Za-z0-9_-]{16,128}"), "view_id": re.compile(r"view_[0-9a-f]{32}"),
    "venue": re.compile(r"[A-Z][A-Z0-9_]{1,31}"), "mode": re.compile(r"demo|live"),
    "configuration": re.compile(r"[a-z][a-z0-9_-]{0,79}"), "source": re.compile(r"chat|dashboard"),
    "operation_id": re.compile(r"[a-z][a-z0-9_.]{0,127}"), "state": re.compile(r"[a-z_]{1,32}"),
}
# A card only looked at is a "viewed" step: "configuration" is a saved revision and "backtest" a started
# job, never a configuration or a result the user merely opened (NR-D02).
# A backtest card is never a start: the start was recorded when it ran (EP-AI-002), so a card on a job
# or run the timeline already names adds nothing. Opening one of the recommended strategies is its own
# step, not a second "recommended".
EVENT_TYPES = frozenset({"recommended", "recommendation_opened", "installed", "backtest", "backtest_viewed", "configuration",
                         "configuration_viewed", "prepared", "confirmation", "deployed", "instance", "stopped"})


def strategy_of(event: dict[str, object]) -> dict[str, object] | None:
    slug, version = event.get("slug"), event.get("version")
    if not isinstance(slug, str) or _SLUG.fullmatch(slug) is None or len(slug) > 80:
        return None
    if version is not None and (not isinstance(version, str) or _VERSION.fullmatch(version) is None):
        version = None
    return {"slug": slug, "version": version}


def clean_event(event: dict[str, object], now: float) -> dict[str, object] | None:
    """Only known kinds of steps, with checked references; a timeline entry never carries free text."""
    kind = event.get("type")
    if kind not in EVENT_TYPES:
        return None
    entry: dict[str, object] = {"type": kind, "at": iso(now)}
    for key, pattern in _REFS.items():
        value = event.get(key)
        if isinstance(value, str) and pattern.fullmatch(value):
            entry[key] = value
    if isinstance(event.get("revision"), int) and not isinstance(event.get("revision"), bool):
        entry["revision"] = event["revision"]
    strategy = strategy_of(event)
    if strategy is not None:
        entry.update({key: value for key, value in strategy.items() if value is not None})
    return entry


class TaskView:
    """No params: a conversation's task is found by its thread (``ViewService.task_event``)."""

    name = "task"

    def __init__(self, owners: ViewOwners) -> None:
        self._owners = owners

    def initial_state(self, params: dict[str, object], context: ViewContext) -> dict[str, object]:
        require_params(params, set())
        return {"profile": context.profile.value, "recommendation": None, "strategy": None, "history": [],
                "steps": {}, "timeline": [], "projection": None, "stages": [], "updated_at": iso(context.now),
                "refreshed_at": None}

    def record(self, state: dict[str, object], event: dict[str, object], context: ViewContext) -> dict[str, object]:
        """Add one step; a step on another strategy moves the focus to it."""
        entry = clean_event(event, context.now)
        if entry is None:
            return state
        original = state
        state = {**state, "steps": dict(state["steps"])}
        if entry["type"] == "recommended":
            cards = [card for card in (clean_card(card) for card in event.get("cards") or [] if isinstance(card, dict)) if card][:3]
            if not cards:
                return original
            recommended = mapping(state.get("recommendation")).get("cards") != cards
            if recommended:
                state["recommendation"] = {"cards": cards, "at": entry["at"]}
            # The strategy the user opened in the Dashboard from the cards is the one the task follows.
            opened = [item for item in (strategy_of(item) for item in event.get("opened") or [] if isinstance(item, dict)) if item]
            chosen = bool(opened) and _identity(opened[-1]) != _identity(state.get("strategy"))
            if chosen:
                state = self._focus(state, {**opened[-1], **_sha_of(cards, opened[-1])})
            if recommended:
                return self._stamp(state, entry, context)
            if chosen:
                identity = {key: value for key, value in opened[-1].items() if value is not None}
                return self._stamp(state, {**entry, "type": "recommendation_opened", **identity}, context)
            return original
        strategy = strategy_of(entry)
        if strategy is not None:
            current = state.get("strategy")
            same = current is not None and current["slug"] == strategy["slug"] and strategy["version"] in {None, current.get("version")}
            if not same:
                if strategy["version"] is None and current is not None:
                    return state  # a step naming only a slug (a configuration) cannot move the focus
                if current is not None and current["slug"] == strategy["slug"] and current.get("version") is None:
                    state = {**state, "strategy": strategy}  # the focus becomes exact; its steps stay
                else:
                    # With no strategy yet, a saved configuration names the one the task follows (EP-AI-004).
                    state = self._focus(state, strategy)
        elif state.get("strategy") is None and entry["type"] not in {"confirmation", "deployed", "stopped", "instance"}:
            return state
        steps = state["steps"]
        kind = entry["type"]
        refs = {key: value for key, value in entry.items() if key not in {"type", "slug", "version"}}
        if _repeats(state.get("timeline", []), entry):
            return original  # the same card seen again (opened, acted on, settled) is not a new step
        if kind == "backtest_viewed" and _names_backtest(state.get("timeline", []), entry):
            return original  # the card on a job or run already in the timeline (started, or seen) is not a step
        if kind in {"backtest", "backtest_viewed"}:
            known = [item for item in steps.get("backtests", []) if item.get("job_ref") != refs.get("job_ref") or not refs.get("job_ref")]
            steps["backtests"] = ([refs] + known)[:HISTORY]
        elif kind in {"deployed", "instance"}:
            steps["instance"] = refs
        elif kind == "stopped":
            steps["instance"] = {**mapping(steps.get("instance")), "stopped_at": entry["at"]}
        elif kind == "configuration_viewed":
            steps["configuration"] = refs  # its revision is still what the stage reads: saved earlier or not
        else:
            steps[kind] = refs
        return self._stamp(state, entry, context)

    def matches(self, state: dict[str, object], event: dict[str, object], context: ViewContext) -> bool:
        """Whether a Dashboard step belongs to this task: same strategy, or a reference this task holds."""
        if not _recent(state, context.now):
            return False
        strategy, identity = state.get("strategy"), strategy_of(event)
        if identity is not None and isinstance(strategy, dict) and identity["slug"] == strategy["slug"] \
                and identity["version"] in {None, strategy.get("version")}:
            return True
        steps = mapping(state.get("steps"))
        if event.get("prepared_ref") and mapping(steps.get("prepared")).get("prepared_ref") == event["prepared_ref"]:
            return True
        return bool(event.get("instance_id")) and mapping(steps.get("instance")).get("instance_id") == event["instance_id"]

    def status(self, state: dict[str, object], pending: bool) -> str:
        return "working" if pending else "ready"

    def refresh(self, state: dict[str, object], context: ViewContext) -> dict[str, object] | None:
        if not due(state, context.now, REFRESH_SECONDS):
            return None
        projection: dict[str, object] = {}
        strategy = state.get("strategy")
        identity = output_of(self._read(context, "identity.status.get", {}))
        projection["signed_in"] = bool(identity.get("authenticated")) if identity is not None else None
        if isinstance(strategy, dict):
            installed = output_of(self._read(context, "strategy.installed.list", {"limit": 100}))
            if installed is not None:
                projection["installed"] = any(item.get("slug") == strategy["slug"] and
                                              (strategy.get("version") is None or item.get("version") == strategy["version"])
                                              for item in items(installed.get("strategies"), 100))
            runs = output_of(self._read(context, "backtest.result.list", {"limit": 50}))
            if runs is not None and installed is not None:
                # Only a run of this very version counts; none shown says "no local backtest of this version".
                newest = version_run(runs, installed, strategy["slug"], strategy.get("version"))
                projection["latest_run"] = None if newest is None else latest_run(newest)
        slugs = _named_slugs(state)
        if slugs:
            # The card names strategies as the Dashboard does; one not installed keeps its slug.
            named = output_of(self._read(context, "strategy.display.names", {"slugs": slugs}))
            if named is None:
                projection["names"] = mapping(mapping(state.get("projection")).get("names"))  # a passing read failure
            else:
                names = {slug: {locale: name[:NAME_LIMIT] for locale, name in display_names(value).items()}
                         for slug, value in mapping(named.get("names")).items() if slug in slugs}
                projection["names"] = {slug: value for slug, value in names.items() if value}
        instance = mapping(state["steps"].get("instance"))
        if instance.get("instance_id") and instance.get("venue") and instance.get("mode"):
            outcome = self._read(context, "trading.instance.get", {
                "venue": instance["venue"], "mode": instance["mode"], "instance_id": instance["instance_id"]})
            view = mapping(mapping(output_of(outcome)).get("instance"))
            projection["instance"] = {"actual_state": code(mapping(view.get("actual")).get("state")),
                                      "risk_mode": code(mapping(view.get("risk")).get("mode"))} if view else {
                "unavailable": failure_code(outcome)}
        projection["read_at"] = iso(context.now)
        state = {**state, "projection": projection, "refreshed_at": context.now, "timeline": upgraded_timeline(state.get("timeline"))}
        return {**state, "stages": stages(state)}

    def _read(self, context: ViewContext, operation_id: str, arguments: dict[str, object]) -> object:
        return self._owners.run(context.profile, operation_id, arguments)

    def apply(self, state: dict[str, object], action: str, payload: dict[str, object], context: ViewContext) -> Applied:
        if action == "refresh" and not payload:
            return Applied({**state, "refreshed_at": None})
        raise ContractError("view_action_invalid", "action is not available for a task")

    def settle(self, state: dict[str, object], result: object, context: ViewContext) -> dict[str, object]:
        return state

    def interrupted(self, state: dict[str, object]) -> dict[str, object]:
        return state

    def summary(self, view_id: str, state: dict[str, object], status: str) -> str:
        return ""

    def describe(self, state: dict[str, object], status: str) -> str:
        """The task as the model continues it: the focus, each stage, and the references it can act on."""
        strategy = state.get("strategy")
        if not isinstance(strategy, dict):
            return ("AlgoRover task of this conversation: no strategy chosen yet. Start from the user's needs "
                    "(onboarding or a search).")
        parts = [f"AlgoRover task of this conversation: strategy {strategy['slug']}@{strategy.get('version') or '?'}."]
        parts.append("Stages: " + ", ".join(f"{item['stage']} {item['status']}" for item in state.get("stages") or []) + ".")
        steps = state["steps"]
        refs = []
        backtests = steps.get("backtests") or []
        if backtests and backtests[0].get("job_ref"):
            refs.append(f"backtest {backtests[0]['job_ref']}")
        configuration = mapping(steps.get("configuration"))
        if configuration.get("configuration"):
            refs.append(f"configuration {configuration['configuration']} revision {configuration.get('revision')}")
        for key, label, field in (("prepared", "prepared intent", "prepared_ref"), ("instance", "instance", "instance_id")):
            value = mapping(steps.get(key)).get(field)
            if value:
                refs.append(f"{label} {value}" + (f" ({steps[key].get('venue')} {steps[key].get('mode')})" if steps[key].get("venue") else ""))
        if refs:
            parts.append("References: " + ", ".join(refs) + ".")
        return " ".join(parts)

    @staticmethod
    def _focus(state: dict[str, object], strategy: dict[str, object]) -> dict[str, object]:
        """Move the task to another strategy; the earlier one is kept in its history."""
        current = state.get("strategy")
        history = list(state.get("history") or [])
        if isinstance(current, dict):
            history = [current, *[item for item in history if _identity(item) != _identity(current)]][:HISTORY]
        return {**state, "strategy": strategy, "history": history, "steps": {}, "refreshed_at": None}

    @staticmethod
    def _stamp(state: dict[str, object], entry: dict[str, object], context: ViewContext) -> dict[str, object]:
        timeline = [*state.get("timeline", []), entry][-TIMELINE:]
        state = {**state, "timeline": timeline, "updated_at": entry["at"]}
        return {**state, "stages": stages(state)}


def _repeats(timeline: object, entry: dict[str, object]) -> bool:
    """Whether the newest timeline entry of this type already says exactly this (its time aside)."""
    previous = next((item for item in reversed(timeline if isinstance(timeline, list) else [])
                     if isinstance(item, dict) and item.get("type") == entry["type"]), None)
    return previous is not None and {key: value for key, value in previous.items() if key != "at"} \
        == {key: value for key, value in entry.items() if key != "at"}


def _names_backtest(timeline: object, entry: dict[str, object]) -> bool:
    """Whether a backtest entry already names this job or run."""
    references = [(key, entry[key]) for key in ("job_ref", "run_ref") if entry.get(key)]
    return any(isinstance(item, dict) and item.get("type") in {"backtest", "backtest_viewed"}
               and any(item.get(key) == value for key, value in references)
               for item in (timeline if isinstance(timeline, list) else []))


def upgraded_timeline(timeline: object) -> list[object]:
    """Entries recorded before the timeline told a look from an action.

    NR-D02: an opened configuration card was "configuration"; revision 0 was never saved.
    EP-AI-002: the backtest card on a job repeated its "backtest"; only the first one started it.
    """
    upgraded: list[object] = []
    started: set[object] = set()
    for item in timeline if isinstance(timeline, list) else []:
        if isinstance(item, dict) and item.get("type") == "backtest" and item.get("job_ref"):
            if item["job_ref"] in started:
                continue
            started.add(item["job_ref"])
        if isinstance(item, dict) and item.get("type") == "configuration" and item.get("revision") == 0:
            item = {**item, "type": "configuration_viewed"}
        upgraded.append(item)
    return upgraded


def _recent(state: dict[str, object], now: float) -> bool:
    """Dashboard steps join tasks of the last week only; an old conversation is not reopened by them."""
    from datetime import datetime

    try:
        updated = datetime.fromisoformat(str(state.get("updated_at")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return False
    return now - updated <= DASHBOARD_JOIN_SECONDS


def latest_run(run: dict[str, object]) -> dict[str, object]:
    """The strategy's newest local backtest as the task shows it: its window and when it finished
    travel with the numbers, so a 90-day result is never read as the latest 30-day one."""
    period = mapping(run.get("period"))
    start, end = text(period.get("start"), 64), text(period.get("end"), 64)
    return {
        "run_ref": text(run.get("run_ref"), 128), "preset": text(run.get("preset"), 128),
        "metrics": numbers(mapping(run.get("metrics")), ("return_pct", "annualized_return_pct", "max_drawdown_pct", "sharpe")),
        "period": {"start": start, "end": end} if start and end else None,
        "period_days": _days_between(start, end),
        "completed_at": text(run.get("completed_at"), 64) or None,
    }


def _days_between(start: str | None, end: str | None) -> int | None:
    try:
        days = (datetime.fromisoformat(str(end).replace("Z", "+00:00"))
                - datetime.fromisoformat(str(start).replace("Z", "+00:00"))).total_seconds() / 86_400
    except (TypeError, ValueError):
        return None
    return round(days) if days > 0 else None


def clean_card(card: dict[str, object]) -> dict[str, object] | None:
    strategy = strategy_of(card)
    role = card.get("role")
    if strategy is None or strategy["version"] is None or role not in {"safer", "best_fit", "more_aggressive"}:
        return None
    sha = card.get("content_sha256")
    return {"role": role, **strategy, "content_sha256": sha if isinstance(sha, str) and _SHA.fullmatch(sha) else None}


def _named_slugs(state: dict[str, object]) -> list[str]:
    """The strategies the card shows by name: the focus, the recommended ones, earlier focuses and opened recommendations."""
    found = [mapping(state.get("strategy")).get("slug")]
    found += [card.get("slug") for card in items(mapping(state.get("recommendation")).get("cards"), 3)]
    found += [item.get("slug") for item in items(state.get("history"), HISTORY)]
    found += [entry.get("slug") for entry in reversed(items(state.get("timeline"), 500)) if entry.get("type") == "recommendation_opened"]
    return list(dict.fromkeys(slug for slug in found if isinstance(slug, str) and len(slug) <= 80 and _SLUG.fullmatch(slug)))[:NAMED]


def _identity(strategy: object) -> tuple[object, object] | None:
    return (strategy.get("slug"), strategy.get("version")) if isinstance(strategy, dict) else None


def _sha_of(cards: list[dict[str, object]], strategy: dict[str, object]) -> dict[str, object]:
    match = next((card for card in cards if card["slug"] == strategy["slug"] and card["version"] == strategy["version"]), None)
    return {"content_sha256": match["content_sha256"]} if match and match.get("content_sha256") else {}


def stages(state: dict[str, object]) -> list[dict[str, str]]:
    """Each stage done or not, from the recorded steps and what the owners said; the first open one is current."""
    steps = mapping(state.get("steps"))
    projection = mapping(state.get("projection"))
    chosen = state.get("strategy") is not None
    instance = mapping(steps.get("instance"))
    actual = mapping(projection.get("instance")).get("actual_state")
    done = {
        "needs": state.get("recommendation") is not None or chosen,
        "recommend": chosen,
        "backtest": bool(steps.get("backtests")) or projection.get("latest_run") is not None,
        "configure": isinstance(mapping(steps.get("configuration")).get("revision"), int)
        and mapping(steps.get("configuration"))["revision"] > 0,
        "account": projection.get("signed_in") is True,
        # An instance exists only after a confirmed start, wherever it was confirmed.
        "confirm": bool(instance.get("instance_id")) or (bool(steps.get("prepared"))
                                                         and mapping(steps.get("confirmation")).get("state") == "resolved"),
        "run": bool(instance.get("instance_id")) and not instance.get("stopped_at") and actual in {None, "pending", "starting", "running"},
    }
    rows, current = [], False
    for stage in STAGES:
        if done[stage]:
            rows.append({"stage": stage, "status": "done"})
        elif not current:
            rows.append({"stage": stage, "status": "current"})
            current = True
        else:
            rows.append({"stage": stage, "status": "todo"})
    return rows


def task_events(operation_id: str, arguments: object, outcome: dict[str, object], source: str) -> list[dict[str, object]]:
    """The task steps one operation's outcome makes (``RuntimeApplication`` reports them)."""
    arguments = mapping(arguments)
    status = outcome.get("status")
    output = mapping(outcome.get("output"))
    common = {"source": source}
    if operation_id == "strategy.install" and status in {"accepted", "completed"}:
        return [{**common, "type": "installed", "slug": arguments.get("strategy_slug"), "version": arguments.get("strategy_version"),
                 "job_ref": outcome.get("job_ref")}]
    if operation_id == "custom_strategy.revision.commit" and status == "completed" and output.get("committed") is True:
        # The saved revision is an installed version of its own (custom-<id>-rN @ 0.0.N); creating the
        # custom strategy has no version yet, so the first commit is the step that picks it.
        revision = mapping(output.get("revision"))
        return [{**common, "type": "installed", "slug": revision.get("slug"), "version": revision.get("version")}]
    if operation_id == "backtest.run.start" and status == "accepted":
        return [{**common, "type": "backtest", "slug": arguments.get("strategy_slug"), "version": arguments.get("strategy_version"),
                 "job_ref": outcome.get("job_ref")}]
    if operation_id == "workspace.configuration.save" and status == "completed":
        strategy = arguments.get("strategy")
        return [{**common, "type": "configuration", "slug": strategy.replace("_", "-") if isinstance(strategy, str) else None,
                 "configuration": arguments.get("configuration"), "revision": output.get("workspace_revision")}]
    if operation_id == "trading.instance.prepare" and status == "completed":
        result = mapping(output.get("result"))
        return [{**common, "type": "prepared", "slug": arguments.get("strategy_slug"), "version": arguments.get("strategy_version"),
                 "venue": str(arguments.get("venue", "")).upper(), "mode": arguments.get("mode"), "prepared_ref": result.get("prepared_ref")}]
    return []
