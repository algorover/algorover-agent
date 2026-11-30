"""The backtest card (ADR 0022): one job from queued to its result, updated in place.

The view follows the durable job (``job.status.get``) while it runs and then reads the saved run
(``backtest.result.view``, the Dashboard's own read) once. It keeps the run's honest header (window,
starting capital, fee assumptions) and a downsampled equity curve; the full report stays in the
Dashboard.
"""

from __future__ import annotations

import re

from algorover_runtime_host.application.views import Applied, ViewContext
from algorover_core.contracts.errors import ContractError, ViewParameterError

from .common import (
    ViewOwners,
    code,
    display_names,
    downsample,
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
    require_pattern,
    signed_round,
    text,
)

JOB_REF = re.compile(r"job_[A-Za-z0-9_-]{16,128}")
RUN_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
JOB_STATES = ("queued", "running", "cancelling", "completed", "failed", "cancelled", "unknown")
TERMINAL = frozenset({"completed", "failed", "cancelled", "unknown"})
METRICS = ("return_pct", "annualized_return_pct", "realized_pnl", "max_drawdown_pct", "sharpe", "sortino",
           "profit_factor", "win_rate", "positions", "orders")
EQUITY_POINTS = 96
# A running job is read at most this often, however often cards poll.
REFRESH_SECONDS = 1.5


def project_job(output: dict[str, object]) -> dict[str, object]:
    """``job.status.get``: state, progress and the failure's code; nothing else of the envelope."""
    state = output.get("state") if output.get("state") in JOB_STATES else "unknown"
    progress = mapping(output.get("progress"))
    completed, total = number(progress.get("completed_units")), number(progress.get("total_units"))
    parameters = {key: value for key, value in mapping(progress.get("parameters")).items()
                  if isinstance(key, str) and len(key) <= 32 and (is_number(value) or isinstance(value, str))}
    failure = mapping(output.get("failure"))
    result = mapping(output.get("result"))
    return {
        "state": state,
        "progress": {
            "completed_units": int(completed) if completed is not None else 0,
            "total_units": max(int(total), 1) if total is not None else 1,
            "stage": code(progress.get("stage")),
            "parameters": {key: value[:64] if isinstance(value, str) else value for key, value in list(parameters.items())[:8]},
        },
        "failure": None if not failure else {
            "code": code(failure.get("code")) or "backtest_failed",
            "category": text(failure.get("category"), 64),
            "effect": text(failure.get("effect"), 32),
            "retry_safe": bool(mapping(failure.get("retry")).get("safe")),
            "diagnostic_id": text(failure.get("diagnostic_id"), 64),
            "venue": text(mapping(failure.get("parameters")).get("venue"), 32),
        },
        "run_ref": text(result.get("run_id"), 128),
    }


def project_run(run: dict[str, object]) -> dict[str, object]:
    """A saved run as the card shows it."""
    strategy = mapping(run.get("strategy"))
    venues = items(run.get("venues"), 4)
    venue = venues[0] if venues else {}
    # One entry per instrument: a run lists a market once per bar type, and a basket has many markets.
    markets = list(dict.fromkeys(text(item.get("instrument_id"), 96) for item in items(run.get("markets"), 128)))[:32]
    configuration = mapping(run.get("configuration"))
    period = mapping(run.get("period"))
    series = [(str(point["timestamp"])[:32], float(point["equity"])) for point in items(run.get("timeseries"), 1_000_000)
              if isinstance(point.get("timestamp"), str) and is_number(point.get("equity"))]
    drawdowns = [float(point["drawdown_pct"]) for point in items(run.get("timeseries"), 1_000_000) if is_number(point.get("drawdown_pct"))]
    instrument = markets[0] if markets and markets[0] else None
    return {
        # The conversation card projects only fees and stable assumption codes; the full market snapshot stays in the local report.
        "instrument_fees": [
            {"instrument_id": text(fee.get("instrument_id"), 96),
             "maker_fee_bps": number(fee.get("maker_fee_bps")), "taker_fee_bps": number(fee.get("taker_fee_bps")),
             "maker_source": code(fee.get("maker_source")), "taker_source": code(fee.get("taker_source"))}
            for fee in items(run.get("instrument_fees"), 64)
        ],
        "assumptions": [value for value in run.get("assumptions", [])
                        if value in ("funding_excluded", "existing_margin_model", "gateway_public_instrument_rate", "fixed_backtest_fee")]
                        if isinstance(run.get("assumptions"), list) else [],
        "run_ref": text(run.get("run_id"), 128),
        "strategy": text(strategy.get("name"), 128) or text(run.get("strategy"), 128),
        # The title: the name people read (a custom revision's source name, label and rN); the
        # directory name above stays the identifier and the fallback.
        "display_names": display_names(run.get("strategy_display_names")),
        "preset": text(strategy.get("preset"), 128) or text(run.get("preset"), 128),
        "configuration": {"name": text(configuration.get("name"), 80), "revision": number(configuration.get("revision"))}
        if configuration.get("name") else None,
        "period": {"start": text(period.get("start"), 40), "end": text(period.get("end"), 40)} if period else None,
        "markets": [market for market in markets if market],
        "venue": text(run.get("venue"), 32)
        or (instrument.rsplit(".", 1)[-1][:32] if instrument and "." in instrument else None),
        "starting_balance": number(venue.get("starting_balance")),
        "base_currency": text(venue.get("base_currency"), 16),
        "fees": {"maker_bps": number(venue.get("maker_fee_bps")), "taker_bps": number(venue.get("taker_fee_bps"))}
        if venue else None,
        "leverage": number(venue.get("default_leverage")),
        "metrics": numbers(mapping(run.get("metrics")), METRICS),
        "equity": [[time, signed_round(value)] for time, value in downsample(series, EQUITY_POINTS)],
        "max_drawdown_point": min(drawdowns) if drawdowns else None,
    }


def _needs_owner(state: dict[str, object]) -> bool:
    """A job still running, or a finished run whose result was not read yet (or failed to read)."""
    if state.get("unavailable"):
        return False
    job = state.get("job")
    if state.get("job_ref") and (job is None or job["state"] not in TERMINAL):
        return True
    return bool(state.get("run_ref")) and state.get("result") is None and (job is None or job["state"] == "completed")


class BacktestView:
    """Params: exactly one of ``job_ref`` (a started backtest) or ``run_ref`` (a saved run)."""

    name = "backtest"

    def __init__(self, owners: ViewOwners) -> None:
        self._owners = owners

    def initial_state(self, params: dict[str, object], context: ViewContext) -> dict[str, object]:
        if "job_ref" in params:
            require_params(params, {"job_ref"})
            job_ref, run_ref = require_pattern(params["job_ref"], JOB_REF, "job_ref"), None
        elif "run_ref" not in params:
            raise ViewParameterError("params", "a backtest card needs job_ref (a started backtest) or run_ref (a saved run)",
                                     allowed=["job_ref", "run_ref"], unknown=sorted(params))
        else:
            require_params(params, {"run_ref"})
            job_ref, run_ref = None, require_pattern(params["run_ref"], RUN_REF, "run_ref")
        return {"profile": context.profile.value, "job_ref": job_ref, "run_ref": run_ref, "job": None, "result": None,
                "unavailable": None, "result_error": None, "cancel_error": None, "refreshed_at": None}

    def status(self, state: dict[str, object], pending: bool) -> str:
        if pending:
            return "cancelling"
        if state.get("unavailable"):
            return "unavailable"
        job = state.get("job")
        if isinstance(job, dict):
            return str(job["state"])
        return "completed" if state.get("result") else "queued"

    def refresh(self, state: dict[str, object], context: ViewContext) -> dict[str, object] | None:
        if not _needs_owner(state) or not due(state, context.now, REFRESH_SECONDS):
            return None
        job = state.get("job")
        state = {**state, "refreshed_at": context.now}
        if state.get("job_ref") and (job is None or job["state"] not in TERMINAL):
            outcome = self._owners.run(context.profile, "job.status.get", {"job_ref": state["job_ref"]})
            output = output_of(outcome)
            if output is None:
                if job is None:
                    return {**state, "unavailable": {"code": failure_code(outcome)}}
                return state  # a passing read failure: keep the last known progress
            job = project_job(output)
            state = {**state, "job": job, "run_ref": job["run_ref"] or state.get("run_ref")}
        if state.get("run_ref") and state.get("result") is None and (job is None or job["state"] == "completed"):
            outcome = self._owners.run(context.profile, "backtest.result.view", {"run_ref": state["run_ref"]})
            run = mapping(output_of(outcome) or {}).get("run")
            if isinstance(run, dict):
                state = {**state, "result": project_run(run), "result_error": None}
            elif job is None:
                state = {**state, "unavailable": {"code": failure_code(outcome)}}
            else:
                state = {**state, "result_error": failure_code(outcome)}
        return state

    def apply(self, state: dict[str, object], action: str, payload: dict[str, object], context: ViewContext) -> Applied:
        if action != "cancel" or payload:
            raise ContractError("view_action_invalid", "action is not available for a backtest")
        job = state.get("job")
        if not state.get("job_ref") or not isinstance(job, dict) or job["state"] not in {"queued", "running"}:
            raise ContractError("view_action_invalid", "only a running backtest can be cancelled")
        profile, job_ref = context.profile, state["job_ref"]
        key = idempotency_key(context.action_id, "cancel")
        return Applied({**state, "cancel_error": None},
                       effect=lambda: self._owners.run(profile, "job.cancel", {"job_ref": job_ref, "idempotency_key": key}))

    def settle(self, state: dict[str, object], result: object, context: ViewContext) -> dict[str, object]:
        output = output_of(result) if isinstance(result, dict) else None
        if output is None:
            return {**state, "cancel_error": failure_code(result) if isinstance(result, dict) else "owner_unavailable"}
        return {**state, "job": project_job(output), "refreshed_at": context.now}

    def interrupted(self, state: dict[str, object]) -> dict[str, object]:
        return {**state, "cancel_error": "interrupted"}

    def summary(self, view_id: str, state: dict[str, object], status: str) -> str:
        """English facts for the model once the run settles; nothing while it runs."""
        result = state.get("result")
        if status == "completed" and isinstance(result, dict):
            metrics = result["metrics"]
            facts = [f"{label} {metrics[key]:.2f}{unit}" for key, label, unit in (
                ("return_pct", "return", "%"), ("annualized_return_pct", "annualized", "%"),
                ("max_drawdown_pct", "max drawdown", "%"), ("sharpe", "Sharpe", "")) if key in metrics]
            period = result.get("period") or {}
            window = f" from {period.get('start', '?')[:10]} to {period.get('end', '?')[:10]}" if period else ""
            name = mapping(result.get("display_names")).get("en")
            subject = f"{name} ({result.get('strategy')})" if name else result.get("strategy")
            return (f"AlgoRover backtest {result.get('run_ref')} of {subject} completed{window}: "
                    f"{', '.join(facts) or 'no metrics'}. Historical simulation; not a forecast.")
        job = state.get("job")
        if status in {"failed", "unknown"} and isinstance(job, dict):
            failure = job.get("failure") or {}
            return f"AlgoRover backtest {state.get('job_ref')} {status}: {failure.get('code') or 'no failure code'}."
        if status == "cancelled":
            return f"AlgoRover backtest {state.get('job_ref')} was cancelled."
        return ""

    def task_step(self, state: dict[str, object]) -> dict[str, object] | None:
        result = state.get("result") or {}
        # The card only looks: a job it follows was recorded as started when it ran (EP-AI-002).
        return {"type": "backtest_viewed", "job_ref": state.get("job_ref"), "run_ref": state.get("run_ref"),
                "strategy_directory": result.get("strategy")}
