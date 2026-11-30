"""The running strategy card (ADR 0022): a snapshot of one instance, and its stop review.

A snapshot, not a stream (Codex has no picture-in-picture): the card reads it again while the
instance runs. It shows what the Dashboard's trading page shows for the instance -- state, profit
and loss, positions, open orders, recent events -- and the newest local backtest of the same
strategy as a reference, never as a computed drift (live and backtest returns are not comparable
one to one).

Stopping is the attended ``trading.instance.stop``: the card asks for the confirmation, shows the
owner's stop review (what stop keeps and cancels, the instance's positions and orders), and the
user's click submits it. The confirmation is the same record the model's own request would make.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, localcontext

from algorover_runtime_host.application.views import Applied, ViewContext
from algorover_core.contracts.errors import ContractError
from algorover_core.trading.quantity_units import base_quantity_text, valid_unit
from algorover_core.contracts.runtime_manifest import RuntimeProfile

from .common import (
    ViewOwners,
    code,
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
    require_choice,
    require_params,
    require_pattern,
    text,
    version_run,
)

VENUE = re.compile(r"[A-Z][A-Z0-9_]{1,31}")
INSTANCE_ID = re.compile(r"si_[A-Za-z0-9_-]{6,128}")
MODES = ("demo", "live")
OPEN_ORDER_STATES = frozenset({"new", "submitting", "accepted", "partially_filled", "unresolved"})
EVENT_FIELDS = ("state", "desired", "instrument_id", "side", "quantity", "price", "realized_pnl", "currency", "code", "risk_mode")
REFRESH_SECONDS = 4.0
ROWS = 20
# Markets of one instance a card names. A strategy on one venue may trade a basket (ten coins
# today); the list is whole up to this many, never the first few.
MARKETS = 32
EVENTS = 8
DECIMAL_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")


def market_number(value: object) -> str | int | float | None:
    """Keep Decimal strings from the account market data as they are; reject non-finite values and exponents beyond the display range."""
    if is_number(value):
        return value
    if not isinstance(value, str) or len(value) > 128 or not DECIMAL_TEXT.fullmatch(value):
        return None
    try:
        parsed = Decimal(value)
        if parsed.is_finite() and abs(parsed.as_tuple().exponent) <= 128:
            return value
    except (InvalidOperation, ValueError):
        pass
    return None


def amount_text(value: object) -> str:
    """For the model to read: the raw Decimal text is not passed through float formatting."""
    if isinstance(value, str):
        return value
    return f"{value:.2f}" if is_number(value) else "unknown"


class MonitorView:
    """Params: ``venue``, ``mode`` (demo or live) and ``instance_id`` of one strategy instance."""

    name = "monitor"

    def __init__(self, owners: ViewOwners) -> None:
        self._owners = owners

    def initial_state(self, params: dict[str, object], context: ViewContext) -> dict[str, object]:
        require_params(params, {"venue", "mode", "instance_id"})
        return {
            "venue": require_pattern(params["venue"], VENUE, "venue"), "mode": require_choice(params["mode"], MODES, "mode"),
            "instance_id": require_pattern(params["instance_id"], INSTANCE_ID, "instance_id"),
            "instance": None, "unavailable": None, "market": None,
            "orders": None if params.get("venue") == "DYDX" and params.get("mode") == "demo" else [],
            "events": [], "engine": None,
            "baseline": None, "baseline_checked": False, "stop": None, "refreshed_at": None,
        }

    def status(self, state: dict[str, object], pending: bool) -> str:
        if pending:
            return "working"
        if state.get("unavailable"):
            return "unavailable"
        instance = state.get("instance") or {}
        actual = instance.get("actual_state")
        if actual == "failed" or instance.get("risk_mode") == "halted":
            return "attention"
        if actual in {"stopping", "flattening"}:
            return "stopping"
        return "stopped" if actual == "stopped" else "active"

    def refresh(self, state: dict[str, object], context: ViewContext) -> dict[str, object] | None:
        if not due(state, context.now, REFRESH_SECONDS):
            return None
        profile = context.profile
        account = {"venue": state["venue"], "mode": state["mode"]}
        state = {**state, "refreshed_at": context.now}
        got = self._owners.run(profile, "trading.instance.get", {**account, "instance_id": state["instance_id"]})
        output = output_of(got)
        if output is None:
            return {**state, "unavailable": {"code": failure_code(got)}}
        state["instance"] = project_instance(output)
        state["unavailable"] = None
        market = output_of(self._owners.run(profile, "trading.market.get", account))
        units = mapping((market or {}).get("quantity_units"))
        if market is not None:
            state["market"] = project_market(market, state["instance_id"], dydx_demo=state["venue"] == "DYDX" and state["mode"] == "demo")
        elif state["venue"] == "DYDX" and state["mode"] == "demo":
            # When the read fails, do not keep the previous positions, so stale data does not pass for the current state.
            state["market"] = None
        snapshot = output_of(self._owners.run(profile, "trading.state.get", account))
        dydx_demo = state["venue"] == "DYDX" and state["mode"] == "demo"
        if snapshot is not None:
            state["engine"] = code(mapping(snapshot.get("engine")).get("state"))
            if dydx_demo and not isinstance(snapshot.get("open_intents"), list):
                state["orders"] = None
            else:
                state["orders"] = [project_order(item, dydx_demo=dydx_demo, units=units) for item in items(snapshot.get("open_intents"), 200)
                                   if item.get("instance_id") == state["instance_id"] and item.get("state") in OPEN_ORDER_STATES][:ROWS]
            if is_number(snapshot.get("seq")):
                events = output_of(self._owners.run(profile, "trading.events.list", {
                    **account, "before_seq": int(snapshot["seq"]) + 1, "limit": 100}))
                state["events"] = [project_event(item, units) for item in items((events or {}).get("events"), 100)
                                   if item.get("subject") == state["instance_id"]][-EVENTS:]
        elif dydx_demo:
            # When the state query fails, do not treat the old local open-order list as the latest result.
            state["orders"] = None
        if not state.get("baseline_checked"):
            state["baseline"] = self._baseline(profile, state["instance"]["strategy"])
            state["baseline_checked"] = True
        stop = state.get("stop")
        if isinstance(stop, dict):
            confirmation = self._owners.confirmation(profile, stop["result_ref"])
            if confirmation is not None:
                state["stop"] = {**stop, "state": confirmation["state"], "outcome": confirmation.get("outcome"),
                                 "expires_at": confirmation.get("expires_at")}
        return state

    def apply(self, state: dict[str, object], action: str, payload: dict[str, object], context: ViewContext) -> Applied:
        profile = context.profile
        if action == "stop_request":
            policy = payload.get("policy")
            if set(payload) != {"policy"} or policy not in {"keep", "flatten"}:
                raise ContractError("view_action_invalid", "a stop keeps or closes the positions")
            if not self._can_stop(state, policy):
                raise ContractError("view_action_invalid", "the instance cannot be stopped this way now")
            arguments = {"venue": state["venue"], "mode": state["mode"], "instance_id": state["instance_id"],
                         "stop_policy": policy, "idempotency_key": idempotency_key(context.action_id, "stop")}
            return Applied({**state, "stop": None},
                           effect=lambda: {"action": "stop_request", "policy": policy,
                                           "answer": self._owners.request_confirmation(profile, "trading.instance.stop", arguments)})
        if action == "stop_confirm":
            stop = state.get("stop")
            if payload or not isinstance(stop, dict) or stop.get("state") != "available":
                raise ContractError("view_action_invalid", "there is no stop to confirm")
            result_ref = stop["result_ref"]
            return Applied(state, effect=lambda: {"action": "stop_confirm", "outcome": self._owners.confirm(profile, result_ref)})
        if action == "stop_cancel":
            if payload:
                raise ContractError("view_action_invalid", "action payload is invalid")
            # The confirmation expires on its own; nothing ran.
            return Applied({**state, "stop": None})
        raise ContractError("view_action_invalid", "action is not available for a running strategy")

    def settle(self, state: dict[str, object], result: object, context: ViewContext) -> dict[str, object]:
        result = mapping(result)
        state = {**state, "refreshed_at": None}
        if result.get("action") == "stop_request":
            answer = mapping(result.get("answer"))
            result_ref = answer.get("result_ref")
            if not isinstance(result_ref, str):
                return {**state, "stop": {"policy": result.get("policy"), "result_ref": None, "state": "failed",
                                          "error": failure_code(mapping(answer.get("outcome"))), "details": None}}
            confirmation = self._owners.confirmation(context.profile, result_ref) or {}
            return {**state, "stop": {"policy": result.get("policy"), "result_ref": result_ref,
                                      "state": confirmation.get("state", "available"), "expires_at": confirmation.get("expires_at"),
                                      "details": confirmation.get("details"), "outcome": None, "confirmed_here": False}}
        stop = mapping(state.get("stop"))
        outcome = mapping(result.get("outcome"))
        confirmation = self._owners.confirmation(context.profile, stop.get("result_ref", "")) if stop.get("result_ref") else None
        return {**state, "stop": {**stop, "confirmed_here": True,
                                  "state": (confirmation or {}).get("state") or ("resolved" if outcome.get("status") == "completed" else "failed"),
                                  "outcome": (confirmation or {}).get("outcome") or {"status": outcome.get("status"), "failure_code": failure_code(outcome, None)}}}

    def interrupted(self, state: dict[str, object]) -> dict[str, object]:
        stop = state.get("stop")
        return {**state, "stop": {**stop, "state": "unknown"} if isinstance(stop, dict) else None}

    def summary(self, view_id: str, state: dict[str, object], status: str) -> str:
        """Only a stop the user confirmed in this card is news for the model."""
        stop = state.get("stop")
        if not isinstance(stop, dict) or not stop.get("confirmed_here"):
            return ""
        outcome = mapping(stop.get("outcome"))
        policy = "closing its positions" if stop.get("policy") == "flatten" else "keeping its positions"
        failure = f" ({outcome['failure_code']})" if outcome.get("failure_code") else ""
        return (f"AlgoRover stop of instance {state['instance_id']} ({state['venue']} {state['mode']}, {policy}) "
                f"confirmed in the card: {stop.get('state')}{failure}. Read trading.instance.get for what happened at the exchange.")

    def describe(self, state: dict[str, object], status: str) -> str:
        """What the model reads when it shows the card: the snapshot's facts."""
        if status == "unavailable":
            return f"AlgoRover instance {state['instance_id']} is unavailable: {(state.get('unavailable') or {}).get('code')}."
        instance = state.get("instance") or {}
        market = state.get("market") or {}
        unknown = (state.get("venue") == "DYDX" and state.get("mode") == "demo"
                   and (not market or market.get("stale") is not False or market.get("reconcile_healthy") is not True))
        unrealized = ("unknown" if unknown else
                      ", ".join(f"{amount_text(row['amount'])} {row['currency']}" for row in market.get("unrealized", [])) or "none")
        realized = ", ".join(f"{amount_text(row['amount'])} {row['currency']}" for row in market.get("realized", [])) or "none"
        position_summary = "positions unknown" if unknown else f"{len(market.get('positions', []))} positions"
        order_summary = ("open orders unknown" if state.get("orders") is None
                         else f"{len(state.get('orders') or [])} open orders")
        restricted = instance.get("risk_restrictions") or []
        markets = instance.get("instruments") or []
        # Named only when part of the strategy's markets is restricted; otherwise risk_mode says it all.
        scoped = (" (" + ", ".join(f"{row['scope']} {row['mode']}" for row in restricted) + ")"
                  if restricted and len(restricted) < len(markets) else "")
        return (f"AlgoRover instance {state['instance_id']} ({instance.get('display_name')}, {state['venue']} {state['mode']}): "
                f"{instance.get('actual_state')}, risk {instance.get('risk_mode')}{scoped}; "
                f"{f'{len(markets)} markets, ' if len(markets) > 1 else ''}{position_summary}, "
                f"{order_summary}; unrealized {unrealized}; realized {realized}. "
                "The card shows the snapshot; stopping is confirmed by the user in the card.")

    def task_step(self, state: dict[str, object]) -> dict[str, object] | None:
        instance = state.get("instance") or {}
        strategy = instance.get("strategy") or {}
        return {"type": "instance", "instance_id": state["instance_id"], "venue": state["venue"], "mode": state["mode"],
                "slug": strategy.get("slug"), "version": strategy.get("version")}

    @staticmethod
    def _can_stop(state: dict[str, object], policy: str) -> bool:
        instance = state.get("instance") or {}
        for action in instance.get("actions") or []:
            if action.get("operation") == "trading.instance.stop" and not action.get("blocked") \
                    and (action.get("stop_policy") or "keep") == policy:
                return True
        return False

    def _baseline(self, profile: RuntimeProfile, strategy: dict[str, object]) -> dict[str, object] | None:
        """The newest local backtest of the instance's strategy version, as a reference (EP-AI-003)."""
        slug = strategy.get("slug")
        if not isinstance(slug, str):
            return None
        runs = output_of(self._owners.run(profile, "backtest.result.list", {"limit": 50}))
        installed = output_of(self._owners.run(profile, "strategy.installed.list", {"limit": 100}))
        version = strategy.get("version") if isinstance(strategy.get("version"), str) else None
        run = version_run(runs, installed, slug, version) if runs is not None and installed is not None else None
        if run is None:
            return None
        return {"run_ref": text(run.get("run_ref"), 128), "preset": text(run.get("preset"), 128),
                "metrics": numbers(mapping(run.get("metrics")), ("return_pct", "annualized_return_pct", "max_drawdown_pct", "sharpe"))}


def project_instance(output: dict[str, object]) -> dict[str, object]:
    instance = mapping(output.get("instance"))
    summary = mapping(output.get("spec_summary"))
    actual = mapping(instance.get("actual"))
    desired = mapping(instance.get("desired"))
    risk = mapping(instance.get("risk"))
    strategy = mapping(instance.get("strategy"))
    segments = items(output.get("segments"), 50)
    current = next((item for item in segments if item.get("ended_at") is None), segments[0] if segments else {})
    return {
        "strategy": {"slug": text(strategy.get("slug"), 80), "version": text(strategy.get("version"), 64)},
        "display_name": text(summary.get("display_name"), 200) or text(strategy.get("slug"), 80),
        "display_names": display_names(summary.get("display_names")),
        "preset": text(instance.get("preset"), 128),
        "instruments": list(dict.fromkeys(
            text(item, 96) for item in instance.get("instruments") or [] if isinstance(item, str)))[:MARKETS],
        "actual_state": code(actual.get("state")),
        "reason": code(mapping(actual.get("reason")).get("code")),
        "since": text(actual.get("since"), 40),
        "desired_state": code(desired.get("state")),
        "stop_policy": code(desired.get("stop_policy")),
        "risk_mode": code(risk.get("mode")),
        "risk_reasons": [code(item.get("code")) for item in items(risk.get("reasons"), 8) if code(item.get("code"))],
        # Which markets are restricted: one stale market of a basket restricts that market, and the card
        # must not read as if the whole strategy were reduce-only (risk_mode is the highest of all).
        "risk_restrictions": [{"scope": text(item.get("scope"), 96), "mode": code(item.get("mode"))}
                              for item in items(risk.get("restrictions"), MARKETS)
                              if text(item.get("scope"), 96) not in {"", "*"} and code(item.get("mode"))],
        "actions": [{"action": code(item.get("action")), "operation": text(item.get("operation"), 64),
                     "stop_policy": code(mapping(item.get("arguments")).get("stop_policy")),
                     "danger": bool(item.get("danger")), "blocked": bool(item.get("blocked"))}
                    for item in items(actual.get("actions"), 8)],
        "started_at": text(current.get("started_at"), 40),
        "starting_equity": number(current.get("starting_equity")),
        "leverage": number(summary.get("leverage")),
        "max_total_exposure_fraction": number(summary.get("max_total_exposure_fraction")),
    }


def project_market(market: dict[str, object], instance_id: str, *, dydx_demo: bool = False) -> dict[str, object]:
    positions = [item for item in items(market.get("positions"), 200) if item.get("instance_id") == instance_id][:ROWS]
    account = mapping(market.get("account"))
    reconcile = mapping(market.get("reconcile"))
    unverified = (dydx_demo and (account.get("stale") is not False or reconcile.get("healthy") is not True
                                 or reconcile.get("stale") is not False or not isinstance(market.get("positions"), list)
                                 or bool(market.get("readonly"))))
    if unverified:
        # A read-only account snapshot does not prove position ownership; do not project stale rows as the current strategy's positions.
        positions = []
    unrealized: dict[str, list[str | int | float]] = {}
    project_number = market_number if dydx_demo else number
    # What a quantity counts per instrument (coins, contracts of so many coins, shares); the card labels with it.
    units = mapping(market.get("quantity_units"))
    for item in positions:
        pnl = project_number(item.get("unrealized_pnl"))
        if pnl is not None and isinstance(item.get("currency"), str):
            unrealized.setdefault(item["currency"], []).append(pnl)
    totals: list[dict[str, object]] = []
    for currency, values in sorted(unrealized.items()):
        if any(isinstance(value, str) for value in values):
            # Quantity and exponent are both bounded; sum in decimal so the precision returned by the exchange is not lost.
            with localcontext() as context:
                context.prec = 512
                amount = str(sum((Decimal(str(value)) for value in values), Decimal(0)))
        else:
            amount = sum(float(value) for value in values)
        totals.append({"currency": currency[:16], "amount": amount})
    return {
        "node_running": bool(market.get("node_running")),
        "updated_at": text(market.get("updated_at"), 40),
        "stale": bool(account.get("stale")) or unverified,
        "positions": [{"instrument_id": text(item.get("instrument_id"), 96), "side": code(str(item.get("side") or "").lower()),
                       "quantity": project_number(item.get("quantity")), "avg_px_open": project_number(item.get("avg_px_open")),
                       "mark_price": project_number(item.get("mark_price")), "unrealized_pnl": project_number(item.get("unrealized_pnl")),
                       "currency": text(item.get("currency"), 16),
                       "quantity_unit": valid_unit(units.get(item.get("instrument_id")))} for item in positions],
        "unrealized": totals,
        "realized": [{"currency": text(item.get("currency"), 16), "amount": project_number(item.get("amount"))}
                     for item in items(market.get("realized_pnl"), 50)
                     if item.get("instance_id") == instance_id and project_number(item.get("amount")) is not None][:8],
        "reconcile_healthy": reconcile.get("healthy") if isinstance(reconcile.get("healthy"), bool) else None,
    }


def project_order(item: dict[str, object], *, dydx_demo: bool = False, units: dict[str, object] | None = None) -> dict[str, object]:
    project_number = market_number if dydx_demo else number
    return {"instrument_id": text(item.get("instrument_id"), 96), "side": code(str(item.get("side") or "").lower()),
            "order_type": code(str(item.get("order_type") or "").lower()), "quantity": project_number(item.get("quantity")),
            "price": project_number(item.get("price")), "state": code(item.get("state")), "reduce_only": bool(item.get("reduce_only")),
            "origin": code(item.get("origin")),
            "quantity_unit": valid_unit((units or {}).get(item.get("instrument_id")))}


def project_event(item: dict[str, object], units: dict[str, object] | None = None) -> dict[str, object]:
    payload = mapping(item.get("payload"))
    facts = {}
    for key in EVENT_FIELDS:
        value = payload.get(key)
        if is_number(value) or isinstance(value, bool):
            facts[key] = value
        elif isinstance(value, str):
            facts[key] = value[:64]
        elif isinstance(value, dict) and isinstance(value.get("state"), str):
            facts[key] = value["state"][:32]
    reason = mapping(payload.get("reason"))
    if code(reason.get("code")):
        facts["code"] = reason["code"]
    # The card prints an event's facts side by side, so a quantity is given in coins with the coin's name
    # ("51.475 ETH") when the unit allows it; a bare contract count next to the market name reads as coins.
    coins = base_quantity_text(payload.get("quantity"), valid_unit((units or {}).get(payload.get("instrument_id"))))
    if coins is not None and "quantity" in facts:
        facts["quantity"] = coins[:64]
    return {"seq": number(item.get("seq")), "ts": text(item.get("ts"), 40), "type": text(item.get("type"), 48), "facts": facts}
