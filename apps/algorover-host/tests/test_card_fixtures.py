"""The Host outputs the in-chat card tests answer with (ADR 0021).

The cards' fake host replays these files, so they must be exactly what the Host returns. This
test produces them through the real MCP adapter and fails when a file differs; regenerate with
``ALGOROVER_UPDATE_CARD_FIXTURES=1``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import unittest

from algorover_runtime_host.application.presentation_store import VIEWS, MemoryPresentationStore
from algorover_runtime_host.application.service import BindingFailure, BindingResult, RuntimeApplication
from algorover_runtime_host.contracts.operation import EffectCertainty, first_operation_registry
from algorover_core.contracts.runtime_manifest import RuntimeProfile
from algorover_runtime_host.mcp import McpAdapter, ProfileTokens
from algorover_runtime_host.presentation import CONFIRMATION_RESOURCE, AppResource, content_addressed_uri
from test_presentation_state import ANSWERS, recommendation_output
from test_view_kinds import EVENTS, EXPLAIN, INSTANCE, JOB, MARKET, SNAPSHOT, Owner, instance_output, job, run, workspace

FIXTURES = Path(__file__).resolve().parents[2] / "mcp-app" / "tests" / "fixtures" / "host"
LIVE = RuntimeProfile.LIVE
NOW = 1_800_000_000.0
OPERATIONS = {operation.id: operation for operation in first_operation_registry().payload.operations}
PREPARED = {
    "prepared_ref": "pi_abcdefghijklmnopqrst", "mode": "live", "venue": "BINANCE", "expires_at": "2027-01-15T08:10:00Z",
    "risk_digest": "sha256:" + "c" * 64, "consumed_by": None,
    "summary": {"display_name": "Netting DCA 1.2.0", "strategy": "netting-dca", "version": "1.2.0", "preset": "default"},
    "plan": {
        "instruments": [{"instrument_id": "BTCUSDT-PERP.BINANCE", "bar_types": ["BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"],
                         "leverage": 3, "leverage_control": "set_and_verify"}],
        "max_total_exposure_fraction": 0.5, "starting_capital_policy": "exchange_account_total_at_start_v1",
        "notices": [{"code": "position_mode_unverified", "parameters": {"venue": "BINANCE"}}],
    },
}


class _Recommend:
    def __init__(self) -> None:
        self.failure: str | None = None

    def invoke(self, arguments):
        if self.failure:
            raise BindingFailure.known_no_effect(self.failure, retry_safe=True, recovery=None)
        return recommendation_output()


class _Behavior:
    def invoke(self, arguments):
        return {"accepted": True}


class _Start:
    def __init__(self) -> None:
        self.failure: str | None = None

    def confirmation_details(self, arguments):
        return {"kind": "trading_prepared_intent", "prepared": PREPARED}

    def invoke(self, arguments):
        if self.failure:
            raise BindingFailure.known_no_effect(self.failure, retry_safe=False, recovery=None)
        return BindingResult.completed({"command": {"state": "applied"}, "result": {"instance_id": "si_abcdefghijklmnopqrst"}},
                                       EffectCertainty.APPLIED, retry_safe=False)


def _owners() -> dict[str, Owner]:
    """The owners the presented cards read (ADR 0022, ADR 0023), answering in order."""
    stop = Owner({"command": {"state": "accepted"}, "result": {}}, effect=EffectCertainty.APPLIED)
    stop.details = {"kind": "trading_stop_review", "operation": "stop", "stop_policy": "keep", "venue": "BINANCE", "mode": "demo",
                    "instance": {"instance_id": INSTANCE, "display_name": "Trend Alpha 1.2.0", "strategy": {"slug": "trend-alpha", "version": "1.2.0"},
                                 "actual_state": "running"},
                    "instrument_id": None,
                    "positions": [{"instrument_id": "BTCUSDT-PERP.BINANCE", "side": "LONG", "quantity": 0.01, "avg_px_open": 60000,
                                   "mark_price": 61000, "unrealized_pnl": 10.0, "currency": "USDT"}],
                    "open_orders": [{"instrument_id": "BTCUSDT-PERP.BINANCE", "side": "SELL", "order_type": "LIMIT", "quantity": 0.01,
                                     "price": 65000, "reduce_only": True, "state": "accepted"}],
                    "prices_known": True, "complete": True, "read_at": "2026-10-15T01:00:00Z"}
    failure = {"code": "market_data_network_unreachable", "category": "network", "effect": "known_no_effect",
               "retry": {"safe": True}, "diagnostic_id": "diag_1", "parameters": {"venue": "BINANCE"}}
    explain = EXPLAIN
    browse = {"runs": [{"run_id": "20261001-000000-000001", "strategy": {"name": "trend_alpha", "preset": "default",
                                                                         "parameters": {"max_equivalent_leverage": 2.0}},
                        "configuration": {"name": "default", "revision": 1}, "period": {"start": "2026-07-01", "end": "2026-09-29"},
                        "venues": [{"starting_balance": 5_000, "default_leverage": 3, "maker_fee_bps": 2, "taker_fee_bps": 5}],
                        "metrics": {"return_pct": 3.0, "max_drawdown_pct": 4.0, "sharpe": 0.9}}]}
    return {
        "job.status.get": Owner(job("running"), job("completed", completed=3, stage="writing_report",
                                                        result={"run_id": "20261012-091414-932407", "metrics": {}}),
                                job("failed", failure=failure), job("running")),
        "job.cancel": Owner(job("cancelled"), effect=EffectCertainty.APPLIED),
        "backtest.result.view": Owner(run(points=240)),
        "backtest.result.list": Owner({"runs": [{"run_ref": "20261012-091414-932407", "strategy": "trend_alpha", "preset": "default",
                                                  "mode": "backtest", "metrics": {"return_pct": 12.5, "max_drawdown_pct": 7.3, "sharpe": 1.4},
                                                  "period": {"start": "2026-09-12T00:00:00+00:00", "end": "2026-10-12T00:00:00+00:00"},
                                                  "completed_at": "2026-10-12T09:16:02Z", "package_digest": "sha256:" + "1" * 64}]}),
        "backtest.result.browse": Owner(browse),
        "workspace.configuration.get": _Workspace(workspace()),
        "workspace.configuration.save": Owner(workspace(3, balance=20_000, leverage=5), effect=EffectCertainty.APPLIED),
        "strategy.configuration.resolve": Owner({"strategy_slug": "trend-alpha", "strategy_version": "1.2.0", "package_digest": "sha256:" + "1" * 64,
                                                 "config_schema_digest": "sha256:" + "2" * 64, "resolved_configuration": {}}),
        "backtest.run.start": Owner(BindingResult.accepted(JOB)),
        "trading.instance.get": Owner(instance_output()),
        "trading.market.get": Owner(MARKET),
        "trading.state.get": Owner(SNAPSHOT),
        "trading.events.list": Owner(EVENTS),
        "trading.instance.stop": stop,
        "diagnostics.failure.list": Owner({"schema": "algorover-failure-diagnostics-v1", "since": "2026-10-12T00:00:00Z", "truncated": False,
                                           "failures": [explain["subject"]]}),
        "diagnostics.failure.explain": Owner(explain),
        "catalog.strategy.browse": _Browse(),
        "catalog.strategy.access": Owner({"items": [{"slug": "strategy-0", "mode": "redeem_code", "entitled": False},
                                                    {"slug": "strategy-1", "mode": "redeem_code", "entitled": True}]}),
        "strategy.installed.view": Owner({"strategies": [{"name": "trend_alpha", "display_name": "Trend Alpha", "source": "marketplace",
                                                          "presets": ["default"], "summary": "A bounded trend strategy.", "risk_profile": "balanced",
                                                          "marketplace": {"source": "algorover-marketplace", "slug": "trend-alpha", "version": "1.2.0",
                                                                          "content_sha256": "a" * 64}}]}),
        "identity.status.get": Owner({"authenticated": True, "account_ref": "acct"}),
        "strategy.installed.list": Owner({"strategies": [{"slug": "trend-alpha", "version": "1.2.0", "presets": ["default"],
                                                          "package_digest": "sha256:" + "1" * 64}]}),
    }


class _Workspace(Owner):
    """The saved panel of the one installed strategy; any other strategy is not installed."""

    def invoke(self, arguments):
        if arguments["strategy"] != "trend_alpha":
            raise BindingFailure.known_no_effect("strategy_not_installed", retry_safe=False, recovery=None)
        return super().invoke(arguments)


class _Browse:
    """Catalog pages filtered by access mode as the Server does: strategy-0 and strategy-1 need a redeem code."""

    def invoke(self, arguments):
        catalog = [{"slug": f"strategy-{index}", "version": "1.0.0", "content_sha256": "c" * 64, "name": f"Strategy {index}",
                    "summary": "A bounded strategy.", "risk_profile": "balanced", "return_pct": 20 - index,
                    "max_drawdown_pct": 5 + index, "sharpe": 1.5 - index / 10, "deployable_venues": ["BINANCE"],
                    "access_mode": "redeem_code" if index < 2 else "open"} for index in range(12)]
        access = arguments.get("access", "all")
        matched = [item for item in catalog if access == "all" or item["access_mode"] == access]
        start = (arguments["page"] - 1) * arguments["page_size"]
        return BindingResult.completed({"strategies": matched[start:start + arguments["page_size"]], "total": len(matched)},
                                       EffectCertainty.KNOWN_NO_EFFECT, retry_safe=True)

    def confirmation_details(self, arguments):
        return None


class _Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> float:
        return self.now


class CardFixtureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.recommend, self.start = _Recommend(), _Start()
        bindings = {(LIVE, OPERATIONS["catalog.strategy.recommend"].binding): self.recommend,
                    (LIVE, OPERATIONS["telemetry.behavior.record"].binding): _Behavior(),
                    (LIVE, OPERATIONS["trading.instance.start"].binding): self.start,
                    **{(LIVE, OPERATIONS[name].binding): owner for name, owner in _owners().items()}}
        self.store = MemoryPresentationStore()
        self.application = RuntimeApplication(registry=first_operation_registry(), profile_bindings=bindings,
                                              presentation_stores={LIVE: self.store})
        self.clock = _Clock()
        self.application._results._clock = lambda: NOW
        self.application._views._clock = self.clock
        self.tokens = ProfileTokens("l" * 64)
        runtime_id = "sha256:" + "4" * 64
        self.adapter = McpAdapter(self.application, self.tokens, runtime_id=runtime_id,
                                  app_resources=(AppResource(content_addressed_uri(CONFIRMATION_RESOURCE, runtime_id), "confirm", "<p></p>"),))
        self.ids: dict[str, str] = {}

    def call(self, name: str, arguments: dict, thread: str | None = "thread-a") -> dict:
        params = {"name": name, "arguments": arguments, **({"_meta": {"threadId": thread}} if thread else {})}
        body = self.adapter.handle(route="/mcp/live", authorization=f"Bearer {self.tokens.live}",
                                   request={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
                                   protocol_version="2025-06-18").body
        self.assertIn("result", body, body)
        return body["result"]

    def act(self, view: dict, action: str, payload: dict | None = None, thread: str | None = "thread-a") -> dict:
        return self.call("algorover_view_act", {"view_id": view["view_id"], "kind": "onboarding", "expected_revision": view["revision"],
                                                "action_id": f"act_{action}_{view['revision']:04d}", "action": action, "payload": payload or {}}, thread)

    def stable(self, value):
        """Replace the Host's random identifiers by fixed ones, in order of first appearance."""
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
        import re
        for pattern, prefix, width in ((r"view_[0-9a-f]{32}", "view_", 32), (r"rr_[A-Za-z0-9_-]{32}", "rr_", 32),
                                       (r"binding_[A-Za-z0-9_-]{32}", "binding_", 32)):
            for found in re.findall(pattern, text):
                if found not in self.ids:
                    self.ids[found] = prefix + str(sum(key.startswith(prefix) for key in self.ids.values()) + 1).rjust(width, "0")
                text = text.replace(found, self.ids[found])
        return json.loads(text)

    def produce(self) -> dict[str, dict]:
        fixtures: dict[str, dict] = {}
        opened = self.call("algorover_view_open", {"kind": "onboarding", "params": {"locale": "zh-CN"}})
        view = opened["structuredContent"]
        fixtures["view-answering-0"] = opened
        answered = view
        for key, value in list(ANSWERS.items())[:3]:
            result = self.act(answered, "answer", {"key": key, "value": value})
            answered = result["structuredContent"]
        fixtures["view-answering-3"] = result
        for key, value in list(ANSWERS.items())[3:]:
            result = self.act(answered, "answer", {"key": key, "value": value})
            answered = result["structuredContent"]
        fixtures["view-review"] = result
        record = self.store.read(VIEWS, answered["view_id"])
        self.store.write(VIEWS, answered["view_id"], {**record, "pending": {"action_id": "act_running_0001", "action": "recommend", "started_at": NOW}})
        fixtures["view-recommending"] = self.call("algorover_view_get", {"view_id": answered["view_id"], "kind": "onboarding"})
        self.store.write(VIEWS, answered["view_id"], record)
        recommended = self.act(answered, "recommend")
        fixtures["view-recommended"] = recommended
        opened_dashboard = self.act(recommended["structuredContent"], "dashboard_opened", {"slug": "trend-alpha", "version": "1.2.0"})
        fixtures["view-recommended-opened"] = opened_dashboard
        fixtures["view-restarted"] = self.act(opened_dashboard["structuredContent"], "restart")
        fixtures["view-read-only"] = self.call("algorover_view_get", {"view_id": answered["view_id"], "kind": "onboarding"}, thread="thread-b")
        fixtures["view-forked"] = self.act(fixtures["view-read-only"]["structuredContent"], "fork", thread="thread-b")
        self.recommend.failure = "rate_limited"
        other = self.call("algorover_view_open", {"kind": "onboarding", "params": {"locale": "zh-CN"}}, thread="thread-c")["structuredContent"]
        for key, value in ANSWERS.items():
            other = self.act(other, "answer", {"key": key, "value": value}, thread="thread-c")["structuredContent"]
        fixtures["view-failed"] = self.act(other, "recommend", thread="thread-c")

        start = OPERATIONS["trading.instance.start"]
        executed = self.call("algorover_tool_execute", {"calls": [{
            "call_id": "start", "operation_id": start.id, "schema_revision": start.schema_revision, "authority": "direct",
            "arguments": {"venue": "BINANCE", "mode": "live", "prepared_ref": "pi_abcdefghijklmnopqrst", "idempotency_key": "start-key-0000000001"},
        }], "presentation": "if_required"}, thread=None)
        result_ref = executed["structuredContent"]["result_ref"]
        presented = self.call("algorover_result_present", {"result_ref": result_ref}, thread=None)
        fixtures["confirmation-presented"] = presented
        read = lambda: self.call("algorover_result_state", {"result_ref": result_ref, "revision": 0, "action": "read", "binding": None}, thread=None)
        fixtures["confirmation-available"] = read()
        binding_id = presented["_meta"]["algorover/confirmation"]["binding_id"]
        fixtures["confirmation-resolved"] = self.call("algorover_result_state", {
            "result_ref": result_ref, "revision": 0, "action": "submit", "binding": {"binding_id": binding_id}}, thread=None)
        self.start.failure = "instance_state_conflict"
        executed = self.call("algorover_tool_execute", {"calls": [{
            "call_id": "start-2", "operation_id": start.id, "schema_revision": start.schema_revision, "authority": "direct",
            "arguments": {"venue": "BINANCE", "mode": "live", "prepared_ref": "pi_abcdefghijklmnopqrst", "idempotency_key": "start-key-0000000002"},
        }], "presentation": "if_required"}, thread=None)
        second = executed["structuredContent"]["result_ref"]
        second_binding = self.call("algorover_result_present", {"result_ref": second}, thread=None)["_meta"]["algorover/confirmation"]["binding_id"]
        fixtures["confirmation-failed"] = self.call("algorover_result_state", {
            "result_ref": second, "revision": 0, "action": "submit", "binding": {"binding_id": second_binding}}, thread=None)
        fixtures.update(self.presented())
        return {name: self.stable(value) for name, value in fixtures.items()}

    def present(self, kind: str, params: dict, thread: str | None = "thread-p") -> dict:
        return self.call("algorover_view_present", {"kind": kind, "params": params}, thread)

    def get(self, view: dict, thread: str | None = "thread-p") -> dict:
        return self.call("algorover_view_get", {"view_id": view["view_id"], "kind": view["kind"]}, thread)

    def act_on(self, view: dict, action: str, payload: dict | None = None, thread: str | None = "thread-p") -> dict:
        return self.call("algorover_view_act", {"view_id": view["view_id"], "kind": view["kind"], "expected_revision": view["revision"],
                                                "action_id": f"act_{action}_{view['revision']:04d}", "action": action, "payload": payload or {}}, thread)

    def presented(self) -> dict[str, dict]:
        """Every card kind the model shows, in the states its scenarios replay (ADR 0022, ADR 0023)."""
        fixtures: dict[str, dict] = {}
        later = lambda: setattr(self.clock, "now", self.clock.now + 30)
        backtest = self.present("backtest", {"job_ref": JOB})
        fixtures["present-backtest-running"] = backtest
        later()
        fixtures["view-backtest-completed"] = self.get(backtest["structuredContent"])
        fixtures["present-backtest-failed"] = self.present("backtest", {"job_ref": JOB})
        running = self.present("backtest", {"job_ref": JOB})["structuredContent"]
        fixtures["view-backtest-cancelled"] = self.act_on(running, "cancel")
        configuration = self.present("configuration", {"strategy_slug": "trend-alpha", "strategy_version": "1.2.0"})
        fixtures["present-configuration"] = configuration
        saved = self.act_on(configuration["structuredContent"], "save", {"starting_balance": 20_000, "leverage": 5})
        fixtures["view-configuration-saved"] = saved
        fixtures["view-configuration-backtest"] = self.act_on(saved["structuredContent"], "backtest", {"period_days": 90})
        monitor = self.present("monitor", {"venue": "BINANCE", "mode": "demo", "instance_id": INSTANCE})
        fixtures["present-monitor"] = monitor
        review = self.act_on(monitor["structuredContent"], "stop_request", {"policy": "keep"})
        fixtures["view-monitor-review"] = review
        fixtures["view-monitor-stopped"] = self.act_on(review["structuredContent"], "stop_confirm")
        incidents = self.present("incident", {})
        fixtures["present-incident-list"] = incidents
        fixtures["view-incident-explained"] = self.act_on(incidents["structuredContent"], "select", {"reference": JOB})
        leaderboard = self.present("leaderboard", {"sort": "return", "locale": "zh-CN"})
        fixtures["present-leaderboard"] = leaderboard
        fixtures["view-leaderboard-page2"] = self.act_on(leaderboard["structuredContent"], "page", {"page": 2})
        fixtures["present-leaderboard-redeem"] = self.present("leaderboard", {"access": "redeem_code", "locale": "zh-CN"})
        fixtures["present-installed"] = self.present("installed", {"locale": "zh-CN"})
        fixtures["present-glossary"] = self.present("glossary", {"metrics": ["sharpe", "max_drawdown_pct", "order_fraction"], "locale": "zh-CN"})
        fixtures["present-invalid-params"] = self.present("glossary", {"metrics": ["max_drawdown"], "locale": "zh-CN"})  # NR-D01
        fixtures["present-task"] = self.present("task", {})
        fixtures["present-task-empty"] = self.present("task", {}, thread="thread-empty")
        stop = OPERATIONS["trading.instance.stop"]
        executed = self.call("algorover_tool_execute", {"calls": [{
            "call_id": "stop", "operation_id": stop.id, "schema_revision": stop.schema_revision, "authority": "direct",
            "arguments": {"venue": "BINANCE", "mode": "demo", "instance_id": INSTANCE, "stop_policy": "keep", "idempotency_key": "stop-key-000000001"},
        }], "presentation": "if_required"}, thread=None)
        fixtures["confirmation-stop-presented"] = self.call("algorover_result_present", {"result_ref": executed["structuredContent"]["result_ref"]}, thread=None)
        # Last and in its own thread, so the identifiers of the fixtures above stay as they are.
        fixtures["present-configuration-not-installed"] = self.present(
            "configuration", {"strategy_slug": "thrush-scalper", "strategy_version": "1.0.2"}, thread="thread-missing")
        return fixtures

    def test_card_fixtures_are_what_the_host_returns(self) -> None:
        produced = self.produce()
        update = os.environ.get("ALGOROVER_UPDATE_CARD_FIXTURES") == "1"
        if update:
            FIXTURES.mkdir(parents=True, exist_ok=True)
        stale = []
        for name, value in produced.items():
            path = FIXTURES / f"{name}.json"
            text = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            if update:
                path.write_text(text, encoding="utf-8")
            elif not path.is_file() or path.read_text(encoding="utf-8") != text:
                stale.append(name)
        known = {path.stem for path in FIXTURES.glob("*.json")} if FIXTURES.is_dir() else set()
        self.assertEqual(sorted(stale), [], "card fixtures differ from the Host; rerun with ALGOROVER_UPDATE_CARD_FIXTURES=1")
        self.assertEqual(known, set(produced), "card fixtures without a Host producer")


if __name__ == "__main__":
    unittest.main()
