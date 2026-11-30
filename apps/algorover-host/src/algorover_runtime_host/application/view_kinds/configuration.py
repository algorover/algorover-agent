"""The configuration review card (ADR 0022): one strategy's saved panel, editable fields apart from locked ones.

Everything comes from the Live workspace owner (``workspace.configuration.get``/``save``); the card
never sends a whole configuration. The estimate is the sizing formula of the backtest core
(capital × leverage × order fraction, capped by the exposure limits) on the configured starting
capital, before the strategy's own size multiplier. The difference is against the newest saved
run of the same configuration. A backtest started here follows the Dashboard's sequence
(workspace digest → resolve → start) and is then followed by its job.
"""

from __future__ import annotations

import re

from algorover_runtime_host.application.views import Applied, ViewContext
from algorover_core.contracts.errors import ContractError, ViewParameterError
from algorover_core.contracts.runtime_manifest import RuntimeProfile

from .backtest import TERMINAL, project_job
from .common import (
    ViewOwners,
    display_names,
    due,
    failure_code,
    idempotency_key,
    is_number,
    items,
    mapping,
    number,
    numbers,
    output_of,
    require_params,
    require_slug,
    require_version,
    strategy_directory,
    text,
)

PERIOD_DAYS = (30, 90, 365)
EDITABLE = ("starting_balance", "leverage", "maker_fee_bps", "taker_fee_bps", "max_equivalent_leverage")
LOCKED = ("order_fraction", "max_total_exposure_fraction")
WORKSPACE_REFRESH_SECONDS = 5.0
JOB_REFRESH_SECONDS = 1.5
RUNS_SCANNED = 100
_CONFIGURATION_NAME = re.compile(r"[a-z][a-z0-9_-]{0,79}")


class ConfigurationView:
    """Params: ``strategy_slug``, ``strategy_version`` and optionally ``configuration`` (default ``default``)."""

    name = "configuration"

    def __init__(self, owners: ViewOwners) -> None:
        self._owners = owners

    def initial_state(self, params: dict[str, object], context: ViewContext) -> dict[str, object]:
        require_params(params, {"strategy_slug", "strategy_version"}, {"configuration"})
        configuration = params.get("configuration", "default")
        if not isinstance(configuration, str) or _CONFIGURATION_NAME.fullmatch(configuration) is None:
            raise ViewParameterError("configuration", "configuration is a saved configuration name such as default",
                                     unknown=[configuration])
        slug = require_slug(params["strategy_slug"])
        return {
            "strategy": {"slug": slug, "version": require_version(params["strategy_version"]),
                         "directory": strategy_directory(slug)},
            "configuration": configuration, "workspace": None, "unavailable": None, "last_run": None,
            "runs_checked": False, "backtest": None, "action_error": None, "saved_revision": None,
            "refreshed_at": None,
        }

    def status(self, state: dict[str, object], pending: bool) -> str:
        if pending:
            return "working"
        if state.get("unavailable"):
            return "unavailable"
        workspace = state.get("workspace") or {}
        return "stale" if workspace.get("stale") else "ready"

    def refresh(self, state: dict[str, object], context: ViewContext) -> dict[str, object] | None:
        backtest = state.get("backtest")
        running = isinstance(backtest, dict) and (backtest.get("job") is None or backtest["job"]["state"] not in TERMINAL)
        if not due(state, context.now, JOB_REFRESH_SECONDS if running else WORKSPACE_REFRESH_SECONDS):
            return None
        state = {**state, "refreshed_at": context.now}
        if running:
            outcome = self._owners.run(context.profile, "job.status.get", {"job_ref": backtest["job_ref"]})
            output = output_of(outcome)
            if output is not None:
                job = project_job(output)
                state["backtest"] = {**backtest, "job": job, "metrics": _job_metrics(output)}
                if job["state"] in TERMINAL:
                    state["runs_checked"] = False  # the finished run is the newest to compare with
        directory, configuration = state["strategy"]["directory"], state["configuration"]
        outcome = self._owners.run(context.profile, "workspace.configuration.get",
                                   {"strategy": directory, "configuration": configuration, "locale": "en"})
        output = output_of(outcome)
        if output is None:
            return {**state, "unavailable": {"code": failure_code(outcome)}}
        state["workspace"] = project_workspace(output)
        installed = text(mapping(mapping(output.get("workspace")).get("strategy")).get("version"), 64)
        if installed is not None and installed != state["strategy"]["version"]:
            # The directory holds another version: its panel under this version's name would mislead,
            # and a backtest from here would be refused. The owner's own code for "not this slug@version".
            return {**state, "unavailable": {"code": "strategy_identity_changed", "installed_version": installed}}
        state["unavailable"] = None
        if not state.get("runs_checked"):
            state["last_run"] = self._last_run(context.profile, directory, configuration)
            state["runs_checked"] = True
        return state

    def apply(self, state: dict[str, object], action: str, payload: dict[str, object], context: ViewContext) -> Applied:
        workspace = state.get("workspace")
        if not isinstance(workspace, dict) or state.get("unavailable"):
            raise ContractError("view_action_invalid", "the configuration is not available")
        profile, strategy, configuration = context.profile, state["strategy"], state["configuration"]
        if action == "save":
            if not workspace["editable"]:
                raise ContractError("view_action_invalid", "this configuration is edited in the Dashboard")
            arguments = save_arguments(workspace, strategy["directory"], configuration, payload)
            return Applied({**state, "action_error": None},
                           effect=lambda: {"action": "save", "outcome": self._owners.run(profile, "workspace.configuration.save", arguments)})
        if action == "backtest":
            period_days = payload.get("period_days")
            if set(payload) != {"period_days"} or period_days not in PERIOD_DAYS or isinstance(period_days, bool):
                raise ContractError("view_action_invalid", "a backtest needs a period of 30, 90 or 365 days")
            if workspace["stale"]:
                raise ContractError("view_action_invalid", "a stale configuration cannot be backtested")
            key = idempotency_key(context.action_id, "backtest")
            return Applied({**state, "action_error": None},
                           effect=lambda: {"action": "backtest", "period_days": period_days,
                                           "outcome": self._start_backtest(profile, strategy, configuration, period_days, key)})
        raise ContractError("view_action_invalid", "action is not available for a configuration")

    def settle(self, state: dict[str, object], result: object, context: ViewContext) -> dict[str, object]:
        result = mapping(result)
        outcome = mapping(result.get("outcome"))
        state = {**state, "refreshed_at": None}  # read the owner again on the next look
        if result.get("action") == "save":
            output = output_of(outcome)
            if output is None:
                return {**state, "action_error": {"action": "save", "code": failure_code(outcome)}}
            return {**state, "workspace": project_workspace(output), "saved_revision": number(output.get("workspace_revision"))}
        if outcome.get("status") == "accepted" and isinstance(outcome.get("job_ref"), str):
            return {**state, "backtest": {"job_ref": outcome["job_ref"], "period_days": result.get("period_days"), "job": None, "metrics": {}}}
        return {**state, "action_error": {"action": str(result.get("action") or "backtest"), "code": failure_code(outcome)}}

    def interrupted(self, state: dict[str, object]) -> dict[str, object]:
        return {**state, "action_error": {"action": "interrupted", "code": "interrupted"}}

    def summary(self, view_id: str, state: dict[str, object], status: str) -> str:
        """What the model needs after the user changed something here: the saved values or the started job."""
        strategy, workspace = state["strategy"], state.get("workspace") or {}
        name = f"{strategy['slug']}@{strategy['version']} configuration {state['configuration']}"
        lines = []
        if state.get("saved_revision") is not None:
            settings = workspace.get("settings") or {}
            values = ", ".join(f"{key} {settings[key]}" for key in EDITABLE if settings.get(key) is not None)
            lines.append(f"AlgoRover {name} saved as revision {state['saved_revision']}: {values}.")
        backtest = state.get("backtest")
        if isinstance(backtest, dict):
            job = backtest.get("job") or {}
            lines.append(f"Backtest {backtest['job_ref']} ({backtest.get('period_days')} days) of {name}: {job.get('state', 'queued')}.")
        return " ".join(lines)

    def describe(self, state: dict[str, object], status: str) -> str:
        """What the model reads when it shows the card: why nothing can be shown and what works instead."""
        if status != "unavailable":
            return self.summary("", state, status)
        strategy, unavailable = state["strategy"], mapping(state.get("unavailable"))
        name, code = f"{strategy['slug']}@{strategy['version']}", unavailable.get("code")
        if code == "strategy_not_installed":
            return (f"AlgoRover configuration of {name} is unavailable: strategy_not_installed. The strategy is not installed "
                    "here, so it has no saved configuration; do not show this card again for it. Its rules, published "
                    "validation and risks are read with catalog.strategy.inspect (this slug and version). Configuring or "
                    "backtesting it needs this exact version installed first, with the user's consent.")
        if code == "strategy_identity_changed" and unavailable.get("installed_version"):
            return (f"AlgoRover configuration of {name} is unavailable: the installed version is "
                    f"{unavailable['installed_version']}. Show the card with strategy_version {unavailable['installed_version']}, "
                    f"or update the strategy to {strategy['version']} first, with the user's consent.")
        return f"AlgoRover configuration of {name} is unavailable: {code}."

    def task_step(self, state: dict[str, object]) -> list[dict[str, object]]:
        if state.get("unavailable") or not isinstance(state.get("workspace"), dict):
            return []  # nothing was read (not installed, another version): not a step of the task
        workspace = state.get("workspace") or {}
        identity = {"slug": state["strategy"]["slug"], "version": state["strategy"]["version"]}
        # Saved in this card: the revision its save returned is the one the panel shows; otherwise only viewed.
        saved = isinstance(state.get("saved_revision"), int) and state.get("saved_revision") == workspace.get("revision")
        steps = [{"type": "configuration" if saved else "configuration_viewed", **identity, "configuration": state["configuration"],
                  "revision": workspace.get("revision")}]
        backtest = state.get("backtest") or {}
        if backtest.get("job_ref"):
            steps.append({"type": "backtest", **identity, "job_ref": backtest["job_ref"]})
        return steps

    def _start_backtest(self, profile: RuntimeProfile, strategy: dict[str, object], configuration: str,
                        period_days: int, key: str) -> dict[str, object]:
        """The Dashboard's sequence: the digest of this period, the resolved identity, then the job."""
        got = self._owners.run(profile, "workspace.configuration.get", {
            "strategy": strategy["directory"], "configuration": configuration, "locale": "en", "period_days": period_days})
        output = output_of(got)
        if output is None:
            return got
        active = mapping(mapping(output.get("workspace")).get("active_configuration"))
        overrides = {"workspace": {
            "configuration": configuration, "revision": active.get("revision"),
            "base_config_sha256": active.get("base_config_sha256"), "workspace_digest": output.get("workspace_digest"),
            "period_days": period_days}}
        identity = {"strategy_slug": strategy["slug"], "strategy_version": strategy["version"], "preset": configuration,
                    "overrides": overrides}
        resolved = self._owners.run(profile, "strategy.configuration.resolve", identity)
        resolution = output_of(resolved)
        if resolution is None:
            return resolved
        return self._owners.run(profile, "backtest.run.start", {
            **identity, "package_digest": resolution.get("package_digest"),
            "config_schema_digest": resolution.get("config_schema_digest"), "idempotency_key": key})

    def _last_run(self, profile: RuntimeProfile, directory: str, configuration: str) -> dict[str, object] | None:
        """The newest saved run of this configuration (a run without one ran its preset of the same name)."""
        output = output_of(self._owners.run(profile, "backtest.result.browse", {"limit": RUNS_SCANNED}))
        for run in items((output or {}).get("runs"), RUNS_SCANNED):
            strategy = mapping(run.get("strategy"))
            named = mapping(run.get("configuration")).get("name") or strategy.get("preset")
            if strategy.get("name") == directory and named == configuration:
                return project_run_settings(run)
        return None


def _job_metrics(output: dict[str, object]) -> dict[str, object]:
    return numbers(mapping(mapping(output.get("result")).get("metrics")),
                   ("return_pct", "annualized_return_pct", "max_drawdown_pct", "sharpe"))


def project_workspace(output: dict[str, object]) -> dict[str, object]:
    """``workspace.configuration.*``: the selected target's one leg, its settings, limits and locked sizing."""
    workspace = mapping(output.get("workspace"))
    active = mapping(workspace.get("active_configuration"))
    targets = items(active.get("targets"), 16)
    target = next((item for item in targets if item.get("id") == active.get("selected_target_id")), targets[0] if targets else {})
    legs = items(target.get("legs"), 4)
    leg = legs[0] if legs else {}
    leg_id = leg.get("id")
    settings = mapping(active.get("settings"))
    constraints = mapping(leg.get("constraints"))
    sizing = mapping(active.get("sizing"))

    def per_leg(field: str) -> object:
        return mapping(settings.get(field)).get(leg_id)

    values = {"starting_balance": number(per_leg("starting_balances")), "leverage": number(per_leg("leverages")),
              "maker_fee_bps": number(per_leg("maker_fee_bps")), "taker_fee_bps": number(per_leg("taker_fee_bps"))}
    defaults = mapping(leg.get("defaults"))
    if sizing:
        values.update(numbers(settings, ("max_equivalent_leverage", *LOCKED)))
    projected = {
        "display_name": text(mapping(workspace.get("strategy")).get("display_name"), 200),
        "display_names": display_names(mapping(workspace.get("strategy")).get("display_names")),
        "name": text(active.get("name"), 80),
        "source": text(active.get("source"), 32),
        "revision": int(active.get("revision")) if is_number(active.get("revision")) else 0,
        "stale": bool(active.get("stale")),
        "conflicts": [text(item.get("field"), 64) for item in items(active.get("conflicts"), 8) if text(item.get("field"), 64)],
        "configurations": [text(item.get("name"), 80) for item in items(workspace.get("configurations"), 20) if text(item.get("name"), 80)],
        "targets": [{"id": text(item.get("id"), 64), "label": text(item.get("label"), 80)} for item in targets],
        "target": {
            "id": text(target.get("id"), 64), "label": text(target.get("label"), 80), "venue": text(leg.get("venue"), 32),
            "markets": [{"instrument_id": text(market.get("instrument_id"), 96), "bar_type": text(market.get("bar_type"), 128)}
                        for market in items(leg.get("markets"), 64)],
            "base_currency": text(leg.get("base_currency"), 16), "account_type": text(leg.get("account_type"), 32),
            "oms_type": text(leg.get("oms_type"), 32),
        },
        "leg_id": text(leg_id, 64),
        # One leg on one venue is all a card edits; anything else is the Dashboard's.
        "editable": len(legs) == 1 and not active.get("stale"),
        "settings": values,
        "defaults": {"maker_fee_bps": number(defaults.get("maker_fee_bps")), "taker_fee_bps": number(defaults.get("taker_fee_bps"))},
        "constraints": {
            "starting_balance": numbers(mapping(constraints.get("starting_balance")), ("minimum", "maximum")),
            "leverage_options": [value for value in constraints.get("leverage_options") or [] if is_number(value)][:32],
            "fee_bps": numbers(mapping(constraints.get("fee_bps")), ("minimum", "maximum")),
            "max_equivalent_leverage": numbers(mapping(mapping(sizing.get("constraints")).get("max_equivalent_leverage")),
                                               ("minimum_exclusive", "maximum")),
        },
        "sizing_managed": bool(sizing),
        "digest": text(output.get("workspace_digest"), 64),
    }
    projected["estimate"] = estimate(values) if sizing else None
    return projected


def estimate(values: dict[str, object]) -> dict[str, object] | None:
    """The backtest core's capital-fraction sizing on the configured capital (``order_sizing.py``).

    ``max_notional`` follows the runtime's hard gate (``ExposureGuard``): equity × max equivalent
    leverage, here on the configured starting capital. ``max_total_exposure_fraction`` is a
    compatibility field the gate does not enforce, so it does not lower the cap (EP-608)."""
    capital, leverage, fraction = (values.get(key) for key in ("starting_balance", "leverage", "order_fraction"))
    if not all(is_number(value) for value in (capital, leverage, fraction)):
        return None
    equivalent = values.get("max_equivalent_leverage")
    return {"order_notional": capital * leverage * fraction,
            "max_notional": capital * equivalent if is_number(equivalent) else None}


def project_run_settings(run: dict[str, object]) -> dict[str, object]:
    """The panel values a saved run actually used, for the difference with the configuration now."""
    venues = items(run.get("venues"), 1)
    venue = venues[0] if venues else {}
    parameters = mapping(mapping(run.get("strategy")).get("parameters"))
    period = mapping(run.get("period"))
    configuration = mapping(run.get("configuration"))
    return {
        "run_ref": text(run.get("run_id"), 128),
        "revision": number(configuration.get("revision")),
        "period": {"start": text(period.get("start"), 40), "end": text(period.get("end"), 40)},
        "settings": {
            "starting_balance": number(venue.get("starting_balance")),
            "leverage": number(venue.get("default_leverage")) if venue.get("default_leverage") is not None else number(parameters.get("leverage")),
            "maker_fee_bps": number(venue.get("maker_fee_bps")),
            "taker_fee_bps": number(venue.get("taker_fee_bps")),
            "max_equivalent_leverage": number(parameters.get("max_equivalent_leverage")),
        },
        "metrics": numbers(mapping(run.get("metrics")), ("return_pct", "annualized_return_pct", "max_drawdown_pct", "sharpe")),
    }


def save_arguments(workspace: dict[str, object], directory: str, configuration: str, payload: dict[str, object]) -> dict[str, object]:
    """``workspace.configuration.save`` of the current values with the user's changes, checked against the panel's limits.

    The exchange stays: another exchange is another leg with its own defaults, which the Dashboard edits.
    """
    if not payload or set(payload) - set(EDITABLE):
        raise ContractError("view_action_invalid", "only the panel's editable fields can be saved")
    values = dict(workspace["settings"])
    limits = workspace["constraints"]
    for field in EDITABLE:
        if field not in payload:
            continue
        value = payload[field]
        if field in {"maker_fee_bps", "taker_fee_bps"}:
            fee = limits["fee_bps"]
            if value is not None and not (is_number(value) and fee.get("minimum", 0) <= value <= fee.get("maximum", 10_000)):
                raise ContractError("view_action_invalid", "fee is outside its range")
        elif field == "starting_balance":
            balance = limits["starting_balance"]
            if not is_number(value) or not balance.get("minimum", 1) <= value <= balance.get("maximum", 1e12):
                raise ContractError("view_action_invalid", "starting balance is outside its range")
        elif field == "leverage":
            # Without managed sizing the package's leverage applies (the panel does not offer it).
            if not workspace["sizing_managed"] or not is_number(value) or value not in limits["leverage_options"]:
                raise ContractError("view_action_invalid", "leverage is not offered")
        else:
            cap = limits["max_equivalent_leverage"]
            if not workspace["sizing_managed"] or not is_number(value) or not (
                    cap.get("minimum_exclusive", 0) < value <= cap.get("maximum", 125)):
                raise ContractError("view_action_invalid", "maximum equivalent leverage is outside its range")
        values[field] = value
    leg = workspace["leg_id"]
    settings: dict[str, object] = {
        "starting_balances": {leg: values["starting_balance"]},
        "leverages": {leg: values["leverage"]},
        "maker_fee_bps": {leg: values.get("maker_fee_bps")},
        "taker_fee_bps": {leg: values.get("taker_fee_bps")},
    }
    if workspace["sizing_managed"]:
        settings.update({key: values[key] for key in ("max_equivalent_leverage", *LOCKED) if key in values})
    arguments: dict[str, object] = {"strategy": directory, "configuration": configuration, "target_id": workspace["target"]["id"],
                                    "settings": settings, "locale": "en"}
    if workspace["revision"] == 0:
        # The package's own configuration: saving creates the user's record of the same name.
        arguments.update({"expected_revision": None, "base_configuration": workspace["name"] or configuration})
    else:
        arguments["expected_revision"] = workspace["revision"]
    return arguments
