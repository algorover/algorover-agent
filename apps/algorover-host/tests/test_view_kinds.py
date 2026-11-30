"""In-chat cards the model shows (ADR 0022) and the conversation's task (ADR 0023).

Every owner here is a fake binding behind the real application, so each card's owner calls pass
the operations' own input contracts and each answer passes their output contracts.
"""

from __future__ import annotations

import unittest

from algorover_runtime_host.application.presentation_store import MemoryPresentationStore
from algorover_runtime_host.application.service import BindingFailure, BindingResult, RuntimeApplication
from algorover_runtime_host.application.view_kinds.common import downsample, iso
from algorover_runtime_host.application.views import ViewContext, task_view_id
from algorover_core.contracts.errors import ContractError
from algorover_runtime_host.contracts.meta_tools import ToolExecutionCall, ViewActInput, ViewOutput, ViewPresentInput
from algorover_runtime_host.contracts.operation import EffectCertainty, first_operation_registry
from algorover_core.contracts.runtime_manifest import RuntimeProfile

LIVE = RuntimeProfile.LIVE
OPERATIONS = {operation.id: operation for operation in first_operation_registry().payload.operations}
JOB = "job_" + "a" * 24
# The installed trend-alpha@1.2.0 package; a run counts for that version only when it executed this one.
PACKAGE = "sha256:" + "1" * 64
INSTALLED = {"strategies": [{"slug": "trend-alpha", "version": "1.2.0", "presets": ["default"], "package_digest": PACKAGE}]}
INSTANCE = "si_abcdefgh"
THREAD = "thread-1"


class Owner:
    """One operation's fake owner: answers in order (the last repeats), records every call."""

    def __init__(self, *answers: object, effect: EffectCertainty = EffectCertainty.KNOWN_NO_EFFECT) -> None:
        self.answers = list(answers)
        self.calls: list[dict[str, object]] = []
        self.effect = effect
        self.details = None

    def invoke(self, arguments):
        self.calls.append(arguments)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BindingFailure):
            raise answer
        if isinstance(answer, BindingResult):
            return answer
        return BindingResult.completed(answer, self.effect, retry_safe=self.effect is EffectCertainty.KNOWN_NO_EFFECT)

    def confirmation_details(self, arguments):
        return self.details


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def job(state: str, *, completed: int = 1, total: int = 3, stage: str = "downloading_data", result=None, failure=None) -> dict:
    return {"job_ref": JOB, "state": state, "progress": {"completed_units": completed, "total_units": total, "stage": stage,
                                                         "parameters": {"done": 1, "total": 2, "instrument": "BTCUSDT-PERP.BINANCE"}},
            "failure": failure, "result": result}


def run(points: int = 300) -> dict:
    series = [{"timestamp": f"2026-01-{1 + index // 24:02d}T{index % 24:02d}:00:00Z", "pnl": 0, "equity": 10_000 + index * (-1) ** index,
               "drawdown_pct": -(index % 7)} for index in range(points)]
    return {"run": {
        "run_id": "20261012-091414-932407", "mode": "backtest",
        "strategy": {"name": "trend_alpha", "preset": "default", "parameters": {"leverage": 3}},
        "configuration": {"name": "default", "revision": 2, "sha256": "f" * 64},
        "markets": [{"instrument_id": "BTCUSDT-PERP.BINANCE", "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"}],
        "venues": [{"starting_balance": 10_000.0, "base_currency": "USDT", "maker_fee_bps": 2.0, "taker_fee_bps": 5.0, "default_leverage": 3.0}],
        "period": {"start": "2026-01-01T00:00:00+00:00", "end": "2026-03-31T00:00:00+00:00"},
        "metrics": {"return_pct": 12.5, "annualized_return_pct": 61.2, "max_drawdown_pct": 7.3, "sharpe": 1.4, "win_rate": 0.55,
                    "positions": 40, "orders": 80, "exposure_measurement": {"schema": "x"}},
        "timeseries": series,
    }}


def workspace(revision: int = 2, *, sizing: bool = True, stale: bool = False, balance: float = 10_000, leverage: float = 3) -> dict:
    leg = {"id": "binance", "venue": "BINANCE",
           "markets": [{"instrument_id": "BTCUSDT-PERP.BINANCE", "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL", "venue": "BINANCE", "data_type": "bars"}],
           "base_currency": "USDT", "account_type": "MARGIN", "oms_type": "NETTING",
           "defaults": {"starting_balance": 10_000, "leverage": 3, "maker_fee_bps": 2, "taker_fee_bps": 5},
           "constraints": {"starting_balance": {"minimum": 1, "maximum": 1e12}, "leverage_options": [1, 2, 3, 5, 20], "fee_bps": {"minimum": 0, "maximum": 10_000}}}
    settings = {"starting_balances": {"binance": balance}, "leverages": {"binance": leverage}, "maker_fee_bps": {"binance": None},
                "taker_fee_bps": {"binance": None}}
    if sizing:
        settings.update({"order_fraction": 0.1, "max_total_exposure_fraction": 0.5, "max_equivalent_leverage": 2.0})
    return {"workspace": {"schema_version": 2, "strategy": {"name": "trend_alpha", "display_name": "Trend Alpha"},
                          "configurations": [{"name": "default", "source": "user_override"}],
                          "active_configuration": {"name": "default", "source": "user_override", "revision": revision, "stale": stale,
                                                   "conflicts": [{"field": "leverage"}] if stale else [], "base_config_sha256": "b" * 64,
                                                   "selected_target_id": "binance", "targets": [{"id": "binance", "label": "Binance", "venue_model": "single_venue", "legs": [leg]}],
                                                   "settings": settings, "sizing": {"defaults": {"order_fraction": 0.1, "max_total_exposure_fraction": 0.5, "max_equivalent_leverage": 2.0},
                                                                                    "constraints": {"max_equivalent_leverage": {"minimum_exclusive": 0, "maximum": 125}}} if sizing else None}},
            "resolved_plan": {}, "workspace_revision": revision, "workspace_digest": "d" * 64}


def instance_output(actual: str = "running", *, blocked: bool = False) -> dict:
    actions = [{"action": "stop", "operation": "trading.instance.stop", "arguments": {"instance_id": INSTANCE, "stop_policy": "keep"}, "danger": None, "blocked": blocked},
               {"action": "stop_flatten", "operation": "trading.instance.stop", "arguments": {"instance_id": INSTANCE, "stop_policy": "flatten"}, "danger": "danger", "blocked": None}]
    return {"instance": {"instance_id": INSTANCE, "strategy": {"slug": "trend-alpha", "version": "1.2.0"}, "mode": "demo",
                         "desired": {"state": "running", "stop_policy": None}, "actual": {"state": actual, "reason": None, "since": "2026-10-15T00:00:00Z", "actions": actions},
                         "risk": {"mode": "normal", "reasons": []}, "instruments": ["BTCUSDT-PERP.BINANCE"], "preset": "default"},
            "spec_summary": {"display_name": "Trend Alpha 1.2.0", "leverage": 3, "max_total_exposure_fraction": 0.5},
            "segments": [{"segment_id": 1, "instance_id": INSTANCE, "started_at": "2026-10-15T00:00:00Z", "ended_at": None, "starting_equity": 1000}]}


MARKET = {"node_running": True, "updated_at": "2026-10-15T01:00:00Z",
          "positions": [{"instrument_id": "BTCUSDT-PERP.BINANCE", "instance_id": INSTANCE, "side": "LONG", "quantity": 0.01, "avg_px_open": 60000,
                         "mark_price": 61000, "unrealized_pnl": 10.0, "realized_pnl": 0, "currency": "USDT"},
                        {"instrument_id": "ETHUSDT-PERP.BINANCE", "instance_id": "si_other000", "side": "SHORT", "quantity": 1, "unrealized_pnl": -5.0, "currency": "USDT"}],
          "realized_pnl": [{"instance_id": INSTANCE, "currency": "USDT", "amount": 3.5}], "account": {"rows": [], "stale": False}, "reconcile": {"healthy": True}}
SNAPSHOT = {"engine": {"state": "ready"}, "instances": [], "exposures": [], "seq": 41,
            "open_intents": [{"instance_id": INSTANCE, "instrument_id": "BTCUSDT-PERP.BINANCE", "side": "SELL", "order_type": "LIMIT", "quantity": 0.01,
                              "price": 65000, "state": "accepted", "reduce_only": True, "origin": "strategy"},
                             {"instance_id": "si_other000", "state": "accepted"}]}
EVENTS = {"events": [{"seq": 40, "ts": "2026-10-15T00:59:00Z", "type": "fill.recorded", "subject": INSTANCE,
                      "payload": {"side": "BUY", "quantity": 0.01, "price": 60000, "secret_note": "x"}},
                     {"seq": 41, "ts": "2026-10-15T01:00:00Z", "type": "intent.changed", "subject": "si_other000", "payload": {}}], "has_more": False}

EXPLAIN = {"schema": "algorover-failure-diagnostics-v1",
           "subject": {"reference": JOB, "source": "product_job", "kind": "backtest.start", "state": "failed", "occurred_at": "2026-10-15T00:00:00Z",
                       "code": "market_data_network_unreachable", "phase": "job_execute", "effect": "known_no_effect", "strategy": "trend_alpha",
                       "job_ref": JOB, "run_id": None, "request_id": None, "diagnostic_id": None, "headline": "Download failed", "venue": None, "mode": None, "parameters": {}},
           "failure": {"code": "market_data_network_unreachable", "effect": "known_no_effect", "retry_safe": True, "recovery": {"kind": "retry_later"}},
           "effect_guidance": "Nothing changed.", "matches": [{"rule_id": "r", "category": "network", "title": "Exchange unreachable",
                                                              "confidence": "owner_classified", "cause": "The exchange API could not be reached.",
                                                              "actions": ["Check the VPN."], "verify": "Run again.", "evidence": [], "evidence_count": 0}],
           "evidence": {"log_events": [{}], "process_output": [], "nautilus": [], "run": None}, "gaps": []}


class Harness:
    def __init__(self, owners: dict[str, Owner]) -> None:
        self.owners = owners
        self.profile = LIVE
        self.clock = Clock()
        bindings = {(LIVE, OPERATIONS[name].binding): owner for name, owner in owners.items()}
        self.store = MemoryPresentationStore()
        self.app = RuntimeApplication(profile_bindings=bindings, presentation_stores={LIVE: self.store})
        self.app._views._clock = self.clock

    def present(self, kind: str, params: dict, thread: str | None = THREAD) -> tuple[dict, str]:
        output, text = self.app.view_present(self.profile, ViewPresentInput.from_dict({"kind": kind, "params": params}), thread)
        ViewOutput.from_dict(output)
        return output, text

    def get(self, view: dict, thread: str | None = THREAD) -> dict:
        from algorover_runtime_host.contracts.meta_tools import ViewGetInput

        output = self.app.view_get(self.profile, ViewGetInput.from_dict({"view_id": view["view_id"], "kind": view["kind"]}), thread)
        ViewOutput.from_dict(output)
        return output

    def act(self, view: dict, action: str, payload: dict | None = None, action_id: str = "act_00000001", thread: str | None = THREAD) -> dict:
        output = self.app.view_act(self.profile, ViewActInput.from_dict({
            "view_id": view["view_id"], "kind": view["kind"], "expected_revision": view["revision"],
            "action_id": action_id, "action": action, "payload": payload or {}}), thread)
        ViewOutput.from_dict(output)
        return output

    def later(self, seconds: float = 30) -> None:
        self.clock.now += seconds


class BacktestCardTests(unittest.TestCase):
    def test_fixed_fees_project_without_per_instrument_fields(self):
        from algorover_runtime_host.application.view_kinds.backtest import project_run
        result = project_run({"venues": [{"adapter": "COINBASE_INTL", "maker_fee_bps": 0, "taker_fee_bps": 6}],
                              "assumptions": ["fixed_backtest_fee", "funding_excluded", "existing_margin_model"]})
        self.assertEqual(result["fees"], {"maker_bps": 0, "taker_bps": 6})
        self.assertEqual(result["instrument_fees"], [])
        self.assertIn("fixed_backtest_fee", result["assumptions"])


    def test_a_basket_run_names_every_market_once(self):
        """Ten coins with two bar types each are ten markets, not the first eight rows."""
        from algorover_runtime_host.application.view_kinds.backtest import project_run
        coins = ["BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX", "LINK", "SUI"]
        markets = [{"instrument_id": f"{coin}USDT-PERP.BINANCE", "bar_type": f"{coin}USDT-PERP.BINANCE-{bar}-LAST-EXTERNAL"}
                   for coin in coins for bar in ("1-HOUR", "4-HOUR")]
        result = project_run({"markets": markets, "venues": [{"adapter": "BINANCE"}]})
        self.assertEqual(result["markets"], [f"{coin}USDT-PERP.BINANCE" for coin in coins])

    def test_a_basket_instance_names_every_market_and_the_restricted_ones(self):
        from algorover_runtime_host.application.view_kinds.monitor import project_instance
        coins = ["BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX", "LINK", "SUI"]
        output = instance_output()
        output["instance"]["instruments"] = [f"{coin}USDT-PERP.BINANCE" for coin in coins]
        output["instance"]["risk"] = {
            "mode": "reduce_only", "reasons": [{"code": "market_data_stale", "scope": "ETHUSDT-PERP.BINANCE"}],
            "restrictions": [{"scope": "ETHUSDT-PERP.BINANCE", "mode": "reduce_only"}]}
        projected = project_instance(output)
        self.assertEqual(len(projected["instruments"]), 10)
        self.assertEqual(projected["risk_restrictions"], [{"scope": "ETHUSDT-PERP.BINANCE", "mode": "reduce_only"}])
        # A restriction of every market (scope *) is the mode itself, not a list.
        output["instance"]["risk"]["restrictions"] = [{"scope": "*", "mode": "halted"}]
        self.assertEqual(project_instance(output)["risk_restrictions"], [])

    def test_per_instrument_fee_projection_preserves_both_rates_and_assumptions(self):
        from algorover_runtime_host.application.view_kinds.backtest import project_run
        fees = [{"instrument_id": "BTC.COINBASE_INTL", "maker_fee_bps":1.5, "taker_fee_bps":3.5,
                 "maker_source":"instrument_metadata", "taker_source":"user_override"},
                {"instrument_id": "ETH.COINBASE_INTL", "maker_fee_bps":2, "taker_fee_bps":4,
                 "maker_source":"instrument_metadata", "taker_source":"instrument_metadata"}]
        result = project_run({"instrument_fees":fees, "assumptions":["funding_excluded","private_unknown"],
                              "market_data_evidence":{"not_for_card":True}})
        self.assertEqual(result["instrument_fees"], fees)
        self.assertEqual(result["assumptions"], ["funding_excluded"])
        self.assertNotIn("market_data_evidence",result)

    def test_a_job_is_followed_until_its_result_and_the_model_hears_only_the_outcome(self) -> None:
        status = Owner(job("running"), job("completed", completed=3, stage="writing_report", result={"run_id": "20261012-091414-932407", "metrics": {}}))
        view_owner = Owner(run())
        harness = Harness({"job.status.get": status, "backtest.result.view": view_owner})
        card, text = harness.present("backtest", {"job_ref": JOB})
        self.assertEqual(card["status"], "running")
        self.assertEqual(card["state"]["job"]["progress"]["stage"], "downloading_data")
        self.assertEqual(card["model_summary"], "")
        self.assertIn("running", text)
        again = harness.get(card)  # within the refresh interval: the owner is not asked again
        self.assertEqual(len(status.calls), 1)
        self.assertEqual(again["revision"], card["revision"])
        harness.later(2)
        done = harness.get(card)
        self.assertEqual(done["status"], "completed")
        result = done["state"]["result"]
        self.assertEqual(result["metrics"]["return_pct"], 12.5)
        self.assertNotIn("exposure_measurement", result["metrics"])
        self.assertEqual((result["starting_balance"], result["fees"], result["venue"]), (10_000.0, {"maker_bps": 2.0, "taker_bps": 5.0}, "BINANCE"))
        self.assertLessEqual(len(result["equity"]), 96)
        self.assertEqual(result["equity"][0][0], "2026-01-01T00:00:00Z")
        self.assertIn("return 12.50%", done["model_summary"])
        self.assertIn("Historical simulation", done["model_summary"])
        harness.later(60)
        harness.get(card)
        self.assertEqual((len(status.calls), len(view_owner.calls)), (2, 1))  # settled: nothing is read again

    def test_a_running_backtest_is_cancelled_once_per_user_action(self) -> None:
        cancel = Owner(job("cancelled"), effect=EffectCertainty.APPLIED)
        harness = Harness({"job.status.get": Owner(job("running")), "job.cancel": cancel})
        card, _ = harness.present("backtest", {"job_ref": JOB})
        cancelled = harness.act(card, "cancel")
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancel.calls, [{"job_ref": JOB, "idempotency_key": "view-cancel-act_00000001"}])
        self.assertEqual(harness.act(card, "cancel")["revision"], cancelled["revision"])  # the same action id applies once
        with self.assertRaises(ContractError):
            harness.act(cancelled, "cancel", action_id="act_00000002")

    def test_a_failed_job_shows_its_code_and_an_unknown_job_is_unavailable(self) -> None:
        failure = {"code": "market_data_network_unreachable", "category": "network", "effect": "known_no_effect",
                   "retry": {"safe": True}, "diagnostic_id": "diag_1", "parameters": {"venue": "BINANCE"}}
        harness = Harness({"job.status.get": Owner(job("failed", failure=failure))})
        card, _ = harness.present("backtest", {"job_ref": JOB})
        self.assertEqual((card["status"], card["state"]["job"]["failure"]["code"], card["state"]["job"]["failure"]["venue"]),
                         ("failed", "market_data_network_unreachable", "BINANCE"))
        self.assertIn("market_data_network_unreachable", card["model_summary"])
        missing = Harness({"job.status.get": Owner(BindingFailure.known_no_effect("job_not_found", retry_safe=False, recovery=None))})
        self.assertEqual(missing.present("backtest", {"job_ref": JOB})[0]["status"], "unavailable")

    def test_a_saved_run_opens_directly_and_parameters_are_checked(self) -> None:
        harness = Harness({"backtest.result.view": Owner(run(points=10))})
        card, _ = harness.present("backtest", {"run_ref": "20261012-091414-932407"})
        self.assertEqual((card["status"], len(card["state"]["result"]["equity"])), ("completed", 10))
        for params in ({}, {"job_ref": "job_x"}, {"job_ref": JOB, "run_ref": "x"}, {"run_ref": "../x"}):
            with self.subTest(params=params), self.assertRaises(ContractError):
                harness.present("backtest", params)

    def test_the_card_is_titled_by_the_strategys_name_in_every_language_the_owner_knows(self) -> None:
        # A custom revision's run only records custom_fwqz85_r3; the owner adds the name people read.
        saved = run(points=10)
        saved["run"]["strategy"]["name"] = "custom_fwqz85_r3"
        saved["run"]["strategy_display_names"] = {"en": "Dual Linreg Trend · Custom 1 r3", "zh-CN": "双线性回归趋势跟随 · 自定义 1 r3",
                                                  "fr": "ignored", "ko": 7}
        harness = Harness({"backtest.result.view": Owner(saved)})
        card, _ = harness.present("backtest", {"run_ref": "20261012-091414-932407"})
        result = card["state"]["result"]
        self.assertEqual(result["strategy"], "custom_fwqz85_r3")
        self.assertEqual(result["display_names"], {"en": "Dual Linreg Trend · Custom 1 r3", "zh-CN": "双线性回归趋势跟随 · 自定义 1 r3"})
        self.assertIn("of Dual Linreg Trend · Custom 1 r3 (custom_fwqz85_r3) completed", card["model_summary"])
        # An owner that predates the names (or a removed strategy): the identifier stays the title.
        plain, _ = Harness({"backtest.result.view": Owner(run(points=10))}).present("backtest", {"run_ref": "20261012-091414-932407"})
        self.assertEqual(plain["state"]["result"]["display_names"], {})
        self.assertIn("of trend_alpha completed", plain["model_summary"])

    def test_downsampling_keeps_both_ends_and_the_extremes(self) -> None:
        points = [(str(index), float(index % 50)) for index in range(1000)]
        points[500] = ("500", -10.0)
        kept = downsample(points, 96)
        self.assertLessEqual(len(kept), 96)
        self.assertEqual((kept[0][0], kept[-1][0]), ("0", "999"))
        self.assertIn(["500", -10.0], kept)


class ConfigurationCardTests(unittest.TestCase):
    def owners(self, **extra: Owner) -> dict[str, Owner]:
        browse = {"runs": [{"run_id": "older", "strategy": {"name": "other"}},
                           {"run_id": "20261012-091414-932407", "strategy": {"name": "trend_alpha", "preset": "default", "parameters": {"max_equivalent_leverage": 2.0}},
                            "configuration": {"name": "default", "revision": 1}, "venues": [{"starting_balance": 5_000, "default_leverage": 3, "maker_fee_bps": 2, "taker_fee_bps": 5}],
                            "period": {"start": "2026-01-01", "end": "2026-03-31"}, "metrics": {"return_pct": 3.0}}]}
        return {"workspace.configuration.get": Owner(workspace()), "backtest.result.browse": Owner(browse), **extra}

    def test_editable_and_locked_fields_the_estimate_and_the_last_run(self) -> None:
        harness = Harness(self.owners())
        card, _ = harness.present("configuration", {"strategy_slug": "trend-alpha", "strategy_version": "1.2.0"})
        state = card["state"]["workspace"]
        self.assertEqual(card["status"], "ready")
        self.assertTrue(state["editable"])
        self.assertEqual(state["settings"]["order_fraction"], 0.1)
        self.assertEqual(state["estimate"], {"order_notional": 3_000.0, "max_notional": 20_000.0})
        self.assertEqual(state["target"]["markets"][0]["instrument_id"], "BTCUSDT-PERP.BINANCE")
        self.assertEqual(card["state"]["last_run"]["settings"]["starting_balance"], 5_000)
        self.assertEqual(harness.owners["workspace.configuration.get"].calls[0],
                         {"strategy": "trend_alpha", "configuration": "default", "locale": "en"})

    def test_the_position_cap_follows_the_exposure_gate_not_the_compat_fraction(self) -> None:
        """EP-608: ExposureGuard caps at equity x max equivalent leverage; the envelope is not a cap."""
        from algorover_backtest_core.order_sizing import ExposureGuard, ExposureSnapshot
        from algorover_runtime_host.application.view_kinds.configuration import estimate

        values = {"starting_balance": 1_000.0, "leverage": 2.0, "order_fraction": 0.1,
                  "max_total_exposure_fraction": 1.0, "max_equivalent_leverage": 5.0}
        self.assertEqual(estimate(values), {"order_notional": 200.0, "max_notional": 5_000.0})
        guard = ExposureGuard(leverage=2.0, max_total_exposure_fraction=1.0, max_equivalent_leverage=5.0)
        self.assertEqual(guard.maximum_notional(current_equity=1_000.0), estimate(values)["max_notional"])
        guard.approve(snapshot=ExposureSnapshot(1_000.0, 1_900.0, 0.0), target_notional=200.0)
        self.assertIsNone(estimate({**values, "max_equivalent_leverage": None})["max_notional"])

    def test_saving_sends_the_whole_panel_with_the_user_changes(self) -> None:
        save = Owner(workspace(3), effect=EffectCertainty.APPLIED)
        harness = Harness(self.owners(**{"workspace.configuration.save": save}))
        card, _ = harness.present("configuration", {"strategy_slug": "trend-alpha", "strategy_version": "1.2.0"})
        saved = harness.act(card, "save", {"starting_balance": 20_000, "leverage": 5, "taker_fee_bps": 4})
        self.assertEqual(save.calls, [{"strategy": "trend_alpha", "configuration": "default", "target_id": "binance", "locale": "en",
                                       "expected_revision": 2, "settings": {
                                           "starting_balances": {"binance": 20_000}, "leverages": {"binance": 5},
                                           "maker_fee_bps": {"binance": None}, "taker_fee_bps": {"binance": 4},
                                           "order_fraction": 0.1, "max_total_exposure_fraction": 0.5, "max_equivalent_leverage": 2.0}}])
        self.assertEqual(saved["state"]["saved_revision"], 3)
        self.assertIn("saved as revision 3", saved["model_summary"])
        for payload in ({"leverage": 4}, {"starting_balance": 0}, {"order_fraction": 0.2}, {"maker_fee_bps": -1}, {}):
            with self.subTest(payload=payload), self.assertRaises(ContractError):
                harness.act(saved, "save", payload, action_id="act_00000009")

    def test_the_package_configuration_is_saved_as_the_users_own_record(self) -> None:
        save = Owner(workspace(1), effect=EffectCertainty.APPLIED)
        harness = Harness(self.owners(**{"workspace.configuration.get": Owner(workspace(0)), "workspace.configuration.save": save}))
        card, _ = harness.present("configuration", {"strategy_slug": "trend-alpha", "strategy_version": "1.2.0"})
        harness.act(card, "save", {"starting_balance": 2_000})
        self.assertEqual((save.calls[0]["expected_revision"], save.calls[0]["base_configuration"]), (None, "default"))

    def test_a_backtest_follows_the_dashboard_sequence_and_is_then_followed(self) -> None:
        resolve = Owner({"strategy_slug": "trend-alpha", "strategy_version": "1.2.0", "package_digest": "sha256:" + "1" * 64,
                         "config_schema_digest": "sha256:" + "2" * 64, "resolved_configuration": {}})
        start = Owner(BindingResult.accepted(JOB))
        status = Owner(job("running"))
        harness = Harness(self.owners(**{"strategy.configuration.resolve": resolve, "backtest.run.start": start, "job.status.get": status}))
        card, _ = harness.present("configuration", {"strategy_slug": "trend-alpha", "strategy_version": "1.2.0"})
        started = harness.act(card, "backtest", {"period_days": 90})
        workspace_reads = harness.owners["workspace.configuration.get"].calls
        self.assertEqual(workspace_reads[-1]["period_days"], 90)
        self.assertEqual(resolve.calls[0]["overrides"]["workspace"], {"configuration": "default", "revision": 2, "base_config_sha256": "b" * 64,
                                                                      "workspace_digest": "d" * 64, "period_days": 90})
        self.assertEqual(start.calls[0]["idempotency_key"], "view-backtest-act_00000001")
        self.assertEqual(start.calls[0]["package_digest"], "sha256:" + "1" * 64)
        self.assertEqual(started["state"]["backtest"]["job_ref"], JOB)
        self.assertIn(JOB, started["model_summary"])
        harness.later(10)
        following = harness.get(started)
        self.assertEqual(following["state"]["backtest"]["job"]["state"], "running")
        with self.assertRaises(ContractError):
            harness.act(following, "backtest", {"period_days": 7}, action_id="act_00000002")
        stale = harness.act(started, "backtest", {"period_days": 30}, action_id="act_00000003")
        self.assertTrue(stale["conflict"])  # an older card's action is not applied
        self.assertEqual(len(start.calls), 1)

    def test_a_stale_configuration_is_not_edited(self) -> None:
        harness = Harness(self.owners(**{"workspace.configuration.get": Owner(workspace(stale=True))}))
        card, _ = harness.present("configuration", {"strategy_slug": "trend-alpha", "strategy_version": "1.2.0"})
        self.assertEqual((card["status"], card["state"]["workspace"]["editable"], card["state"]["workspace"]["conflicts"]), ("stale", False, ["leverage"]))
        with self.assertRaises(ContractError):
            harness.act(card, "save", {"starting_balance": 10})


    def test_a_strategy_that_is_not_installed_says_so_and_points_to_the_catalog(self) -> None:
        # A research request opened this card for a strategy that was only searched: the card answered a bare
        # "unavailable" and the model could not tell that the catalog read was the step to take.
        missing = Owner(BindingFailure.known_no_effect("strategy_not_installed", retry_safe=False, recovery=None))
        harness = Harness(self.owners(**{"workspace.configuration.get": missing}))
        with self.assertLogs("algorover_runtime_host.application.views", level="INFO") as logs:
            card, text = harness.present("configuration", {"strategy_slug": "thrush-scalper", "strategy_version": "1.0.2"})
        self.assertEqual((card["status"], card["state"]["unavailable"], card["state"]["workspace"]),
                         ("unavailable", {"code": "strategy_not_installed"}, None))
        self.assertIn("thrush-scalper@1.0.2", text)
        self.assertIn("strategy_not_installed", text)
        self.assertIn("catalog.strategy.inspect", text)
        opened = next(record for record in logs.records if getattr(record, "event", None) == "host.view.opened")
        self.assertEqual((opened.result, opened.code, opened.params["view_kind"]), ("unavailable", "strategy_not_installed", "configuration"))
        with self.assertRaises(ContractError):
            harness.act(card, "backtest", {"period_days": 30})
        harness.later(30)
        task = harness.present("task", {})[0]["state"]
        self.assertEqual((task["strategy"], task["timeline"]), (None, []))  # nothing was read: not a step of the task

    def test_another_installed_version_is_named_instead_of_shown_under_the_requested_one(self) -> None:
        installed = workspace()
        installed["workspace"]["strategy"]["version"] = "1.1.0"
        harness = Harness(self.owners(**{"workspace.configuration.get": Owner(installed)}))
        card, text = harness.present("configuration", {"strategy_slug": "trend-alpha", "strategy_version": "1.2.0"})
        self.assertEqual((card["status"], card["state"]["unavailable"]),
                         ("unavailable", {"code": "strategy_identity_changed", "installed_version": "1.1.0"}))
        self.assertIn("installed version is 1.1.0", text)
        with self.assertRaises(ContractError):
            harness.act(card, "save", {"starting_balance": 10})
        same, _ = harness.present("configuration", {"strategy_slug": "trend-alpha", "strategy_version": "1.1.0"})
        self.assertEqual(same["status"], "ready")


class MonitorCardTests(unittest.TestCase):
    def harness(self, instance: dict | None = None, market: dict | None = None) -> Harness:
        stop = Owner({"command": {"state": "accepted"}, "result": {}}, effect=EffectCertainty.APPLIED)
        stop.details = {"kind": "trading_stop_review", "operation": "stop", "stop_policy": "keep", "venue": "BINANCE", "mode": "demo",
                        "instance": {"instance_id": INSTANCE}, "positions": [{"instrument_id": "BTCUSDT-PERP.BINANCE", "side": "LONG", "quantity": 0.01}],
                        "open_orders": [], "complete": True}
        return Harness({"trading.instance.get": Owner(instance or instance_output()), "trading.market.get": Owner(market or MARKET),
                        "trading.state.get": Owner(SNAPSHOT), "trading.events.list": Owner(EVENTS),
                        "backtest.result.list": Owner({"runs": [{"run_ref": "r1", "strategy": "trend_alpha", "preset": "default", "mode": "backtest", "period": None, "completed_at": None, "package_digest": PACKAGE,
                                                                  "metrics": {"return_pct": 9.0}}]}),
                        "strategy.installed.list": Owner(INSTALLED), "trading.instance.stop": stop})

    def test_the_snapshot_shows_only_this_instance(self) -> None:
        harness = self.harness()
        card, text = harness.present("monitor", {"venue": "BINANCE", "mode": "demo", "instance_id": INSTANCE})
        state = card["state"]
        self.assertEqual(card["status"], "active")
        self.assertEqual([row["instrument_id"] for row in state["market"]["positions"]], ["BTCUSDT-PERP.BINANCE"])
        self.assertEqual(state["market"]["unrealized"], [{"currency": "USDT", "amount": 10.0}])
        self.assertEqual(state["market"]["realized"], [{"currency": "USDT", "amount": 3.5}])
        self.assertEqual([order["price"] for order in state["orders"]], [65000])
        self.assertEqual([event["type"] for event in state["events"]], ["fill.recorded"])
        self.assertNotIn("secret_note", state["events"][0]["facts"])
        self.assertEqual(state["baseline"]["metrics"], {"return_pct": 9.0})
        self.assertEqual(harness.owners["trading.events.list"].calls[0], {"venue": "BINANCE", "mode": "demo", "before_seq": 42, "limit": 100})
        self.assertIn("1 positions", text)
        self.assertEqual(card["model_summary"], "")

    def test_quantities_carry_what_they_count_when_the_engine_knows_the_unit(self) -> None:
        # On an exchange that trades contracts the number is a contract count: the card gets the unit, and an
        # event (printed as facts side by side) gets the quantity in coins.
        contract = {"kind": "contract", "unit": "BTC", "multiplier": "0.01"}
        events = {"events": [{"seq": 40, "ts": "2026-10-15T00:59:00Z", "type": "fill.recorded", "subject": INSTANCE,
                              "payload": {"instrument_id": "BTCUSDT-PERP.BINANCE", "side": "BUY", "quantity": "514.75", "price": 60000}}], "has_more": False}
        harness = self.harness(market={**MARKET, "quantity_units": {"BTCUSDT-PERP.BINANCE": {**contract, "note": "x"}, "ETHUSDT-PERP.BINANCE": "bad"}})
        harness.owners["trading.events.list"].answers = [events]
        card, _ = harness.present("monitor", {"venue": "BINANCE", "mode": "demo", "instance_id": INSTANCE})
        state = card["state"]
        self.assertEqual(state["market"]["positions"][0]["quantity_unit"], contract)
        self.assertEqual(state["orders"][0]["quantity_unit"], contract)
        self.assertEqual(state["events"][0]["facts"]["quantity"], "5.1475 BTC")

    def test_quantities_stay_plain_without_a_unit(self) -> None:
        card, _ = self.harness().present("monitor", {"venue": "BINANCE", "mode": "demo", "instance_id": INSTANCE})
        state = card["state"]
        self.assertIsNone(state["market"]["positions"][0]["quantity_unit"])
        self.assertIsNone(state["orders"][0]["quantity_unit"])
        self.assertEqual(state["events"][0]["facts"]["quantity"], 0.01)

    def test_dydx_unverified_snapshot_is_not_described_as_flat(self) -> None:
        unverified = {**MARKET, "positions": [], "account": {"rows": [], "stale": True},
                      "reconcile": {"healthy": False, "stale": True,
                                    "problem": {"code": "snapshot_unavailable"}}}
        harness = self.harness(market=unverified)
        card, description = harness.present("monitor", {"venue": "DYDX", "mode": "demo", "instance_id": INSTANCE})
        self.assertTrue(card["state"]["market"]["stale"])
        self.assertIn("positions unknown", description)
        self.assertNotIn("0 positions", description)

    def test_dydx_failed_refresh_discards_previous_position_snapshot(self) -> None:
        harness = self.harness(market={**MARKET, "reconcile": {"healthy": True, "stale": False}})
        harness.owners["trading.market.get"].answers.append(
            BindingFailure.known_no_effect("trading_service_unavailable", retry_safe=True, recovery=None))
        card, _ = harness.present("monitor", {"venue": "DYDX", "mode": "demo", "instance_id": INSTANCE})
        self.assertEqual(len(card["state"]["market"]["positions"]), 1)
        harness.later(5)
        refreshed = harness.get(card)
        self.assertIsNone(refreshed["state"]["market"])

    def test_dydx_failed_order_read_discards_previous_orders(self) -> None:
        from algorover_runtime_host.application.view_kinds.monitor import MonitorView

        harness = self.harness(market={**MARKET, "reconcile": {"healthy": True, "stale": False}})
        harness.owners["trading.state.get"].answers.append(
            BindingFailure.known_no_effect("trading_service_unavailable", retry_safe=True, recovery=None))
        card, _ = harness.present("monitor", {"venue": "DYDX", "mode": "demo", "instance_id": INSTANCE})
        self.assertEqual(len(card["state"]["orders"]), 1)
        harness.later(5)
        refreshed = harness.get(card)
        self.assertIsNone(refreshed["state"]["orders"])
        self.assertIn("open orders unknown", MonitorView(None).describe(refreshed["state"], refreshed["status"]))

    def test_dydx_stale_or_readonly_market_does_not_expose_owned_position(self) -> None:
        from algorover_runtime_host.application.view_kinds.monitor import project_market

        for market in ({**MARKET, "account": {"stale": True}},
                       {**MARKET, "reconcile": {"healthy": True, "stale": True}},
                       {**MARKET, "reconcile": None, "readonly": {"source": "indexer"}}):
            with self.subTest(market=market):
                projected = project_market(market, INSTANCE, dydx_demo=True)
                self.assertEqual(projected["positions"], [])
                self.assertTrue(projected["stale"])
        verified = {**MARKET, "reconcile": {"healthy": True, "stale": False}}
        self.assertEqual(len(project_market(verified, INSTANCE, dydx_demo=True)["positions"]), 1)
        self.assertEqual(len(project_market({**MARKET, "account": {"stale": True}}, INSTANCE)["positions"]), 1)

    def test_market_preserves_finite_decimal_text_without_float_rounding(self) -> None:
        from algorover_runtime_host.application.view_kinds.monitor import project_market

        market = {**MARKET, "positions": [
            {"instance_id": INSTANCE, "instrument_id": "BTC-USD-PERP.DYDX", "side": "LONG",
             "quantity": "0.123456789123456789", "avg_px_open": "4.5216e4", "mark_price": "NaN",
             "unrealized_pnl": "0.100000000000000001", "currency": "USDC"},
            {"instance_id": INSTANCE, "instrument_id": "ETH-USD-PERP.DYDX", "side": "LONG",
             "quantity": "1e-9", "avg_px_open": "Infinity", "mark_price": "2.5e3",
             "unrealized_pnl": "0.200000000000000002", "currency": "USDC"}],
            "reconcile": {"healthy": True, "stale": False},
            "realized_pnl": [{"instance_id": INSTANCE, "currency": "USDC", "amount": "123456789123456789.01"}]}
        projected = project_market(market, INSTANCE, dydx_demo=True)
        self.assertEqual(projected["positions"][0]["quantity"], "0.123456789123456789")
        self.assertEqual(projected["positions"][0]["avg_px_open"], "4.5216e4")
        self.assertIsNone(projected["positions"][0]["mark_price"])
        self.assertIsNone(projected["positions"][1]["avg_px_open"])
        self.assertEqual(projected["positions"][1]["quantity"], "1e-9")
        self.assertEqual(projected["unrealized"], [{"currency": "USDC", "amount": "0.300000000000000003"}])
        self.assertEqual(projected["realized"][0]["amount"], "123456789123456789.01")
        self.assertEqual(project_market(MARKET, INSTANCE)["unrealized"], [{"currency": "USDT", "amount": 10.0}])
        self.assertIsNone(project_market(market, INSTANCE)["positions"][0]["quantity"])

        from algorover_runtime_host.application.view_kinds.monitor import project_order

        order = {"quantity": "0.123456789123456789", "price": "4.5216e4"}
        self.assertEqual(project_order(order, dydx_demo=True)["quantity"], order["quantity"])
        self.assertEqual(project_order(order, dydx_demo=True)["price"], order["price"])
        self.assertIsNone(project_order(order)["quantity"])

    def test_dydx_verified_flat_is_described_as_zero_positions(self) -> None:
        verified = {**MARKET, "positions": [], "reconcile": {"healthy": True, "stale": False}}
        card, description = self.harness(market=verified).present(
            "monitor", {"venue": "DYDX", "mode": "demo", "instance_id": INSTANCE})
        self.assertFalse(card["state"]["market"]["stale"])
        self.assertIn("0 positions", description)

    def test_stopping_is_the_attended_stop_confirmed_by_the_users_click(self) -> None:
        harness = self.harness()
        card, _ = harness.present("monitor", {"venue": "BINANCE", "mode": "demo", "instance_id": INSTANCE})
        review = harness.act(card, "stop_request", {"policy": "keep"})
        stop = review["state"]["stop"]
        self.assertEqual((stop["state"], stop["details"]["kind"]), ("available", "trading_stop_review"))
        self.assertEqual(harness.owners["trading.instance.stop"].calls, [])  # nothing ran yet
        self.assertEqual(review["model_summary"], "")
        confirmed = harness.act(review, "stop_confirm", action_id="act_00000002")
        self.assertEqual(len(harness.owners["trading.instance.stop"].calls), 1)
        self.assertEqual(harness.owners["trading.instance.stop"].calls[0]["stop_policy"], "keep")
        self.assertEqual(confirmed["state"]["stop"]["state"], "resolved")
        self.assertIn("confirmed in the card: resolved", confirmed["model_summary"])
        with self.assertRaises(ContractError):  # the confirmation is used up
            harness.act(confirmed, "stop_confirm", action_id="act_00000003")

    def test_a_blocked_or_unknown_stop_is_refused(self) -> None:
        harness = self.harness(instance_output(blocked=True))
        card, _ = harness.present("monitor", {"venue": "BINANCE", "mode": "demo", "instance_id": INSTANCE})
        for payload in ({"policy": "keep"}, {"policy": "sell"}):
            with self.subTest(payload=payload), self.assertRaises(ContractError):
                harness.act(card, "stop_request", payload)
        for params in ({"venue": "binance", "mode": "demo", "instance_id": INSTANCE}, {"venue": "BINANCE", "mode": "paper", "instance_id": INSTANCE}):
            with self.subTest(params=params), self.assertRaises(ContractError):
                harness.present("monitor", params)

    def test_cancelling_the_review_runs_nothing(self) -> None:
        harness = self.harness()
        card, _ = harness.present("monitor", {"venue": "BINANCE", "mode": "demo", "instance_id": INSTANCE})
        review = harness.act(card, "stop_request", {"policy": "flatten"})
        cancelled = harness.act(review, "stop_cancel", action_id="act_00000002")
        self.assertIsNone(cancelled["state"]["stop"])
        self.assertEqual(harness.owners["trading.instance.stop"].calls, [])


class IncidentAndLookupCardTests(unittest.TestCase):
    def test_a_failure_names_the_account_it_happened_on(self) -> None:
        from algorover_runtime_host.application.view_kinds.incident import project_subject

        subject = project_subject({**EXPLAIN["subject"], "source": "trading_instance", "venue": "GATEIO", "mode": "live"})
        self.assertEqual((subject["venue"], subject["mode"]), ("GATEIO", "live"))

    def test_recent_failures_are_listed_and_one_is_explained(self) -> None:
        listing = {"schema": "algorover-failure-diagnostics-v1", "since": "2026-10-12T00:00:00Z", "truncated": False,
                   "failures": [EXPLAIN["subject"], {**EXPLAIN["subject"], "reference": "si_abcdefgh", "source": "trading_instance",
                                                          "kind": "instance.demo", "job_ref": None}]}
        explain = Owner(EXPLAIN)
        harness = Harness({"diagnostics.failure.list": Owner(listing), "diagnostics.failure.explain": explain})
        card, text = harness.present("incident", {})
        self.assertEqual(len(card["state"]["failures"]), 2)
        self.assertIn("2 in the last", text)
        chosen = harness.act(card, "select", {"reference": JOB})
        explanation = chosen["state"]["explanation"]
        self.assertEqual((explanation["matches"][0]["actions"], explanation["failure"]["recovery"]), (["Check the VPN."], "retry_later"))
        with self.assertRaises(ContractError):
            harness.act(chosen, "select", {"reference": "job_not_listed_0000000000"}, action_id="act_00000002")
        direct, text = harness.present("incident", {"reference": JOB})
        self.assertIn("Exchange unreachable", direct["state"]["explanation"]["matches"][0]["title"])
        self.assertIn("read-only", text)

    def test_the_leaderboard_pages_in_the_owners_order(self) -> None:
        page = {"strategies": [{"slug": f"s-{index}", "version": "1.0.0", "content_sha256": "c" * 64, "name": f"S{index}", "return_pct": index}
                               for index in range(5)], "total": 12}
        browse = Owner(page)
        harness = Harness({"catalog.strategy.browse": browse})
        card, text = harness.present("leaderboard", {"sort": "sharpe", "locale": "zh-CN"})
        self.assertEqual([item["slug"] for item in card["state"]["strategies"]], [f"s-{index}" for index in range(5)])
        self.assertEqual(browse.calls[0], {"sort": "sharpe", "page": 1, "page_size": 5, "locale": "zh-CN", "access": "all"})
        self.assertIn("1. s-0@1.0.0", text)
        second = harness.act(card, "page", {"page": 2})
        self.assertEqual((second["state"]["page"], browse.calls[-1]["page"]), (2, 2))
        resorted = harness.act(second, "page", {"page": 3, "sort": "return"}, action_id="act_00000002")
        self.assertEqual((resorted["state"]["page"], resorted["state"]["sort"]), (1, "return"))
        with self.assertRaises(ContractError):
            harness.act(resorted, "page", {"page": 4}, action_id="act_00000003")

    def test_the_leaderboard_lists_and_marks_redeem_code_strategies_on_live(self) -> None:
        def strategy(slug: str, mode: str) -> dict:
            return {"slug": slug, "version": "1.0.0", "content_sha256": "c" * 64, "name": slug.upper(), "access_mode": mode}

        browse = Owner({"strategies": [strategy("locked", "redeem_code"), strategy("unlocked", "redeem_code"),
                                       strategy("free", "open")], "total": 3})
        access = Owner({"items": [{"slug": "locked", "mode": "redeem_code", "entitled": False},
                                  {"slug": "unlocked", "mode": "redeem_code", "entitled": True}]})
        harness = Harness({"catalog.strategy.browse": browse, "catalog.strategy.access": access})
        card, text = harness.present("leaderboard", {"access": "redeem_code", "locale": "en"})
        self.assertEqual(browse.calls[0], {"sort": "return", "page": 1, "page_size": 5, "locale": "en", "access": "redeem_code"})
        # Only redeem-code strategies are asked about; an open one needs no lookup.
        self.assertEqual(access.calls, [{"slugs": ["locked", "unlocked"]}])
        self.assertEqual([(item["slug"], item["access_mode"], item.get("entitled")) for item in card["state"]["strategies"]],
                         [("locked", "redeem_code", False), ("unlocked", "redeem_code", True), ("free", "open", None)])
        self.assertNotIn("entitled", card["state"]["strategies"][2])
        self.assertIn("leaderboard of strategies that need a redeem code", text)
        self.assertIn("1. locked@1.0.0 (redeem code, locked); 2. unlocked@1.0.0 (redeem code, unlocked); 3. free@1.0.0.", text)
        paged = harness.act(card, "page", {"page": 1, "sort": "sharpe"})
        self.assertEqual(browse.calls[-1]["access"], "redeem_code")
        self.assertEqual(paged["state"]["access"], "redeem_code")
        with self.assertRaises(ContractError):
            harness.present("leaderboard", {"access": "locked"})

    def test_the_leaderboard_says_only_that_a_code_is_needed_when_the_account_is_unknown(self) -> None:
        browse = Owner({"strategies": [{"slug": "locked", "version": "1.0.0", "content_sha256": "c" * 64, "name": "L",
                                        "access_mode": "redeem_code"}], "total": 1})
        for answer in ({"items": [{"slug": "locked", "mode": "redeem_code", "entitled": None}]},
                       BindingFailure("service_unavailable", EffectCertainty.KNOWN_NO_EFFECT, True, None)):
            with self.subTest(answer=type(answer).__name__):
                harness = Harness({"catalog.strategy.browse": browse, "catalog.strategy.access": Owner(answer)})
                card, text = harness.present("leaderboard", {})
                self.assertIsNone(card["state"]["strategies"][0]["entitled"])
                self.assertIn("1. locked@1.0.0 (redeem code).", text)

    def test_a_card_never_offers_an_exchange_withheld_from_the_dashboard(self) -> None:
        from algorover_runtime_host.application.view_kinds.catalog import project_strategy

        card = project_strategy({"slug": "s", "version": "1.0.0", "deployable_venues": ["BINANCE", "RETIRED", "KRAKEN", 3]})
        self.assertEqual(card["venues"], ["BINANCE"])
        self.assertEqual(project_strategy({"slug": "s", "version": "1.0.0", "deployable_venues": "BINANCE"})["venues"], [])

    def test_installed_strategies_and_the_glossary(self) -> None:
        installed = {"strategies": [{"name": "trend_alpha", "display_name": "Trend Alpha", "source": "marketplace", "presets": ["default"],
                                     "marketplace": {"source": "algorover-marketplace", "slug": "trend-alpha", "version": "1.2.0", "content_sha256": "c" * 64}},
                                    {"name": "custom_k7m2q9_r3", "source": "custom", "marketplace": {"source": "custom", "slug": "custom-k7m2q9-r3", "version": "0.0.3"},
                                     "custom": {"id": "k7m2q9", "revision": 3, "label": "faster"}}]}
        harness = Harness({"strategy.installed.view": Owner(installed)})
        card, text = harness.present("installed", {})
        self.assertEqual([(item["slug"], item["content_sha256"] is not None) for item in card["state"]["strategies"]],
                         [("trend-alpha", True), ("custom-k7m2q9-r3", False)])
        self.assertIn("trend-alpha@1.2.0", text)
        glossary, _ = harness.present("glossary", {"metrics": ["sharpe", "sharpe", "max_drawdown_pct"]})
        self.assertEqual(glossary["state"]["metrics"], ["sharpe", "max_drawdown_pct"])
        with self.assertRaises(ContractError):
            harness.present("glossary", {"metrics": ["alpha"]})


class TaskTests(unittest.TestCase):
    def execute(self, harness: Harness, operation_id: str, arguments: dict, *, thread: str | None = THREAD, model: bool = True) -> dict:
        call = ToolExecutionCall("call-1", operation_id, OPERATIONS[operation_id].schema_revision, "direct", arguments)
        return harness.app.execute_tools(harness.profile, (call,), thread_id=thread, model_surface=model)

    def owners(self) -> dict[str, Owner]:
        return {"backtest.run.start": Owner(BindingResult.accepted(JOB)), "identity.status.get": Owner({"authenticated": True, "account_ref": "acct"}),
                "strategy.installed.list": Owner(INSTALLED),
                "backtest.result.list": Owner({"runs": [{"run_ref": "r1", "strategy": "trend_alpha", "preset": "default", "mode": "backtest", "period": None, "completed_at": None, "package_digest": PACKAGE, "metrics": {"return_pct": 2}}]}),
                "trading.instance.prepare": Owner({"command": {}, "result": {"prepared_ref": "pi_abcdefghijkl"}}, effect=EffectCertainty.APPLIED)}

    def start_backtest(self, harness: Harness, *, thread: str | None = THREAD, model: bool = True) -> None:
        self.execute(harness, "backtest.run.start", {"strategy_slug": "trend-alpha", "strategy_version": "1.2.0", "package_digest": "sha256:" + "1" * 64,
                                                      "config_schema_digest": "sha256:" + "2" * 64, "preset": "default", "overrides": {},
                                                      "idempotency_key": "k" * 16}, thread=thread, model=model)

    def test_a_conversation_has_one_task_built_from_its_steps_and_the_owners(self) -> None:
        harness = Harness(self.owners())
        self.start_backtest(harness)
        self.execute(harness, "trading.instance.prepare", {"venue": "BINANCE", "mode": "demo", "strategy_slug": "trend-alpha",
                                                            "strategy_version": "1.2.0", "preset": "default", "overrides": {}, "idempotency_key": "p" * 16})
        task, text = harness.present("task", {})
        self.assertEqual(task["view_id"], task_view_id(LIVE, THREAD))
        state = task["state"]
        self.assertEqual(state["strategy"], {"slug": "trend-alpha", "version": "1.2.0"})
        self.assertEqual(state["steps"]["backtests"][0]["job_ref"], JOB)
        self.assertEqual(state["steps"]["prepared"]["prepared_ref"], "pi_abcdefghijkl")
        self.assertEqual([(row["stage"], row["status"]) for row in state["stages"]],
                         [("needs", "done"), ("recommend", "done"), ("backtest", "done"), ("configure", "current"),
                          ("account", "done"), ("confirm", "todo"), ("run", "todo")])
        self.assertIn("trend-alpha@1.2.0", text)
        self.assertEqual(harness.present("task", {})[0]["view_id"], task["view_id"])  # shown again: the same task
        other_thread, _ = harness.present("task", {}, thread="thread-2")
        self.assertIsNone(other_thread["state"]["strategy"])
        looked = harness.get(task, thread="thread-2")  # another conversation only looks at this one
        self.assertEqual(looked["access"], "read_only")
        with self.assertRaises(ContractError):
            harness.act(looked, "fork", thread="thread-2")

    def test_the_task_names_its_strategies_as_the_owner_does_and_keeps_the_names_through_a_failed_read(self) -> None:
        names = Owner({"names": {"trend-alpha": {"en": "Trend Alpha", "zh-CN": "趋势阿尔法"}, "other": {"en": "Not asked"}}},
                      BindingFailure("service_unavailable", EffectCertainty.KNOWN_NO_EFFECT, True, None))
        harness = Harness({**self.owners(), "strategy.display.names": names})
        self.start_backtest(harness)
        task, _ = harness.present("task", {})
        self.assertEqual(names.calls[0], {"slugs": ["trend-alpha"]})
        self.assertEqual(task["state"]["projection"]["names"], {"trend-alpha": {"en": "Trend Alpha", "zh-CN": "趋势阿尔法"}})
        harness.later()
        self.assertEqual(harness.get(task)["state"]["projection"]["names"], {"trend-alpha": {"en": "Trend Alpha", "zh-CN": "趋势阿尔法"}})

    def test_the_task_card_shown_before_its_first_step_is_the_task_the_steps_write_to(self) -> None:
        # EP-AI-004: the card shown first had a random id; the steps recorded after it went to the
        # thread's fixed id, so the Dashboard listed an empty task beside the one with progress.
        harness = Harness(self.owners())
        empty, text = harness.present("task", {})
        self.assertEqual(empty["view_id"], task_view_id(LIVE, THREAD))
        self.assertIsNone(empty["state"]["strategy"])
        self.assertIn("no strategy chosen yet", text)
        self.start_backtest(harness)
        again, _ = harness.present("task", {})
        self.assertEqual(again["view_id"], empty["view_id"])
        self.assertEqual(again["state"]["strategy"], {"slug": "trend-alpha", "version": "1.2.0"})
        self.assertEqual([entry["type"] for entry in again["state"]["timeline"]], ["backtest"])
        self.assertEqual(harness.get(empty)["state"]["strategy"], again["state"]["strategy"])  # the old card's link
        without_thread, _ = harness.present("task", {}, thread=None)  # a host without threads: a task of its own
        self.assertNotEqual(without_thread["view_id"], empty["view_id"])

    def test_a_saved_custom_revision_and_its_configuration_are_steps_of_the_task(self) -> None:
        # EP-AI-004: custom_strategy.create / revision.commit / workspace.configuration.save all
        # succeeded and the task still said "no strategy chosen".
        owners = self.owners()
        committed = {"committed": True, "revision": {"revision": 1, "slug": "custom-ab23cd-r1", "version": "0.0.1", "created_at": "2026-11-03T00:00:00Z",
                                                     "change_summary": "x", "package_digest": PACKAGE, "content_digest": "1" * 64}, "notices": [], "synced": []}
        owners["custom_strategy.create"] = Owner({"custom_strategy": {"custom_id": "ab23cd"}, "label_adjusted": False}, effect=EffectCertainty.APPLIED)
        owners["custom_strategy.revision.commit"] = Owner({"committed": False, "problems": [{"kind": "load_error"}]}, committed, effect=EffectCertainty.APPLIED)
        owners["workspace.configuration.save"] = Owner({"workspace": workspace(1), "resolved_plan": {}, "workspace_revision": 1, "workspace_digest": "a" * 64},
                                                       effect=EffectCertainty.APPLIED)
        harness = Harness(owners)
        self.execute(harness, "custom_strategy.create", {"source_slug": "trend-alpha", "source_version": "1.2.0", "idempotency_key": "c" * 16})
        self.execute(harness, "custom_strategy.revision.commit", {"custom_id": "ab23cd", "idempotency_key": "d" * 16})  # refused: no step
        task, _ = harness.present("task", {})
        self.assertIsNone(task["state"]["strategy"])
        self.assertEqual(task["state"]["timeline"], [])
        self.execute(harness, "custom_strategy.revision.commit", {"custom_id": "ab23cd", "idempotency_key": "e" * 16})
        self.execute(harness, "workspace.configuration.save", {"strategy": "custom-ab23cd-r1", "configuration": "default", "expected_revision": 0,
                                                                "target_id": "BINANCE:BTCUSDT-PERP", "settings": {}})
        task, text = harness.present("task", {})
        state = task["state"]
        self.assertEqual(state["strategy"], {"slug": "custom-ab23cd-r1", "version": "0.0.1"})
        self.assertEqual([entry["type"] for entry in state["timeline"]], ["installed", "configuration"])
        self.assertEqual({key: value for key, value in state["steps"]["configuration"].items() if key != "at"},
                         {"source": "chat", "configuration": "default", "revision": 1})
        self.assertEqual(dict((row["stage"], row["status"]) for row in state["stages"])["configure"], "done")
        self.assertIn("custom-ab23cd-r1@0.0.1", text)

    def test_a_configuration_saved_before_any_other_step_names_the_strategy_the_task_follows(self) -> None:
        owners = self.owners()
        owners["workspace.configuration.save"] = Owner({"workspace": workspace(1), "resolved_plan": {}, "workspace_revision": 1, "workspace_digest": "a" * 64},
                                                       effect=EffectCertainty.APPLIED)
        harness = Harness(owners)
        self.execute(harness, "workspace.configuration.save", {"strategy": "trend_alpha", "configuration": "default", "expected_revision": 0,
                                                                "target_id": "BINANCE:BTCUSDT-PERP", "settings": {}})
        task, _ = harness.present("task", {})
        self.assertEqual(task["state"]["strategy"], {"slug": "trend-alpha", "version": None})
        self.assertEqual(task["state"]["steps"]["configuration"]["revision"], 1)
        self.start_backtest(harness)  # the first step with a version makes the focus exact and keeps the saved configuration
        task, _ = harness.present("task", {})
        self.assertEqual(task["state"]["strategy"], {"slug": "trend-alpha", "version": "1.2.0"})
        self.assertEqual(task["state"]["steps"]["configuration"]["revision"], 1)
        self.assertEqual(task["state"]["history"], [])
        self.execute(harness, "workspace.configuration.save", {"strategy": "other_one", "configuration": "default", "expected_revision": 0,
                                                                "target_id": "BINANCE:BTCUSDT-PERP", "settings": {}})
        self.assertEqual(harness.present("task", {})[0]["state"]["strategy"], {"slug": "trend-alpha", "version": "1.2.0"})  # a slug alone never moves a focus

    def test_dashboard_steps_join_the_task_following_that_strategy(self) -> None:
        owners = self.owners()
        owners["backtest.run.start"] = Owner(BindingResult.accepted(JOB), BindingResult.accepted("job_" + "b" * 24))  # each start is its own job
        harness = Harness(owners)
        self.start_backtest(harness)
        self.start_backtest(harness, thread=None, model=False)  # the same strategy, from the Dashboard
        task, _ = harness.present("task", {})
        sources = [entry.get("source") for entry in task["state"]["timeline"]]
        self.assertEqual(sources, ["chat", "dashboard"])

    def test_an_opened_configuration_is_viewed_and_only_a_save_is_saved(self) -> None:
        # NR-D02: opening the default configuration (revision 0) showed "Save configuration" in the timeline.
        from algorover_runtime_host.application.view_kinds.task import upgraded_timeline

        owners = {**self.owners(), "workspace.configuration.get": Owner(workspace(0)), "backtest.result.browse": Owner({"runs": []}),
                  "workspace.configuration.save": Owner(workspace(1), effect=EffectCertainty.APPLIED), "backtest.result.view": Owner(run())}
        harness = Harness(owners)
        card, _ = harness.present("configuration", {"strategy_slug": "trend-alpha", "strategy_version": "1.2.0"})

        def task() -> dict:
            harness.later(30)
            return harness.present("task", {})[0]["state"]

        state = task()
        self.assertEqual([(entry["type"], entry.get("revision")) for entry in state["timeline"]], [("configuration_viewed", 0)])
        self.assertEqual(state["steps"]["configuration"]["revision"], 0)
        self.assertEqual(next(row["status"] for row in state["stages"] if row["stage"] == "configure"), "current")
        harness.act(card, "save", {"starting_balance": 1_000})
        state = task()
        self.assertEqual([(entry["type"], entry.get("revision")) for entry in state["timeline"]],
                         [("configuration_viewed", 0), ("configuration", 1)])
        self.assertEqual(next(row["status"] for row in state["stages"] if row["stage"] == "configure"), "done")
        # The same card seen again (another action, its settle) is not a new step.
        harness.app._views.task_event(LIVE, THREAD, {**{key: value for key, value in state["timeline"][-1].items() if key != "at"},
                                                     "slug": "trend-alpha", "version": "1.2.0"})
        self.assertEqual(len(task()["timeline"]), 2)
        harness.present("backtest", {"run_ref": "20261012-091414-932407"})  # a saved run, only looked at
        self.assertEqual(task()["timeline"][-1]["type"], "backtest_viewed")
        # A revision saved earlier (in the Dashboard) and only opened here is viewed, though the stage is done.
        earlier = Harness({**self.owners(), "workspace.configuration.get": Owner(workspace(2)), "backtest.result.browse": Owner({"runs": []})})
        earlier.present("configuration", {"strategy_slug": "trend-alpha", "strategy_version": "1.2.0"})
        earlier.later(30)
        viewed = earlier.present("task", {})[0]["state"]
        self.assertEqual([(entry["type"], entry.get("revision")) for entry in viewed["timeline"]], [("configuration_viewed", 2)])
        self.assertEqual(next(row["status"] for row in viewed["stages"] if row["stage"] == "configure"), "done")
        # Tasks recorded before the fix: an unsaved revision 0 reads as viewed, a real save stays saved.
        self.assertEqual(upgraded_timeline([{"type": "configuration", "revision": 0}, {"type": "configuration", "revision": 3}]),
                         [{"type": "configuration_viewed", "revision": 0}, {"type": "configuration", "revision": 3}])

    def test_one_backtest_is_one_start_and_a_chosen_recommendation_is_its_own_step(self) -> None:
        # EP-AI-002: a job started in chat and then shown in its card read "Backtest started" twice; opening one
        # of the recommended strategies read as a second "Recommended".
        from algorover_runtime_host.application.view_kinds.task import TaskView, upgraded_timeline

        owners = {**self.owners(), "job.status.get": Owner(job("running")), "backtest.result.view": Owner(run())}
        harness = Harness(owners)
        self.start_backtest(harness)
        harness.present("backtest", {"job_ref": JOB})
        harness.present("backtest", {"job_ref": JOB})  # shown again in a later turn
        harness.present("backtest", {"run_ref": "20261012-091414-932407"})  # an earlier result, only looked at
        harness.present("backtest", {"run_ref": "20261012-091414-932407"})
        stored = harness.app._views._load(LIVE, task_view_id(LIVE, THREAD))["state"]["timeline"]  # as recorded, before any read
        self.assertEqual([entry["type"] for entry in stored], ["backtest", "backtest_viewed"])
        harness.later(30)
        timeline = harness.present("task", {})[0]["state"]["timeline"]
        self.assertEqual([(entry["type"], entry.get("job_ref"), entry.get("run_ref")) for entry in timeline],
                         [("backtest", JOB, None), ("backtest_viewed", None, "20261012-091414-932407")])

        view = TaskView(owners=None)
        context = lambda seconds: ViewContext(LIVE, 1_760_722_000.0 + seconds)
        cards = [{"role": role, "slug": slug, "version": "1.1.2", "content_sha256": char * 64}
                 for role, slug, char in (("safer", "darvas-box-ma-breakout", "a"), ("best_fit", "round-grid-mm-v29", "b"))]
        state = view.initial_state({}, context(0))
        for seconds, opened in ((0, []), (5, []), (60, [{"slug": "darvas-box-ma-breakout", "version": "1.1.2"}]),
                                (90, [{"slug": "darvas-box-ma-breakout", "version": "1.1.2"}])):
            state = view.record(state, {"type": "recommended", "cards": cards, "opened": opened}, context(seconds))
        self.assertEqual([(entry["type"], entry.get("slug")) for entry in state["timeline"]],
                         [("recommended", None), ("recommendation_opened", "darvas-box-ma-breakout")])
        self.assertEqual(state["strategy"]["slug"], "darvas-box-ma-breakout")
        renewed = view.record(state, {"type": "recommended", "cards": cards[:1], "opened": []}, context(120))
        self.assertEqual(renewed["timeline"][-1]["type"], "recommended")  # a new recommendation is one again
        # Tasks recorded before the fix: the card's repeated start of the same job is dropped.
        self.assertEqual(upgraded_timeline([{"type": "backtest", "job_ref": JOB, "source": "chat"}, {"type": "backtest", "job_ref": JOB},
                                            {"type": "backtest", "job_ref": "job_" + "b" * 24}]),
                         [{"type": "backtest", "job_ref": JOB, "source": "chat"}, {"type": "backtest", "job_ref": "job_" + "b" * 24}])

    def test_only_a_run_of_the_installed_version_is_its_backtest(self) -> None:
        # EP-AI-003: an upgrade keeps the older version's runs in the strategy's directory; matching the
        # directory alone showed a run without any version (here 999%) as the latest of 1.2.0.
        from algorover_runtime_host.application.view_kinds.common import version_run

        old = {"run_ref": "fixture-old-version-run", "strategy": "trend_alpha", "preset": "default", "mode": "backtest",
               "metrics": {"return_pct": 999.0}, "period": None, "completed_at": None, "package_digest": None}
        other = {**old, "run_ref": "other-version-run", "package_digest": "sha256:" + "9" * 64}
        mine = {**old, "run_ref": "this-version-run", "metrics": {"return_pct": 4.5}, "package_digest": PACKAGE}
        self.assertIsNone(version_run({"runs": [old, other]}, INSTALLED, "trend-alpha", "1.2.0"))
        self.assertEqual(version_run({"runs": [old, other, mine]}, INSTALLED, "trend-alpha", "1.2.0")["run_ref"], "this-version-run")
        self.assertIsNone(version_run({"runs": [mine]}, INSTALLED, "trend-alpha", "1.1.0"))  # the task follows a version not installed
        unrecorded = {"strategies": [{**INSTALLED["strategies"][0], "package_digest": None}]}
        self.assertIsNone(version_run({"runs": [mine]}, unrecorded, "trend-alpha", "1.2.0"))  # no digest to compare with

        harness = Harness({**self.owners(), "backtest.result.list": Owner({"runs": [old, other]})})
        self.start_backtest(harness)
        harness.later(30)
        projection = harness.present("task", {})[0]["state"]["projection"]
        self.assertIsNone(projection["latest_run"])  # "no local backtest of this version", not the 999%

    def test_dashboard_steps_join_only_recent_tasks_on_the_same_strategy(self) -> None:
        harness = Harness(self.owners())
        self.start_backtest(harness)
        other = {"strategy_slug": "fast-gamma", "strategy_version": "1.2.0", "package_digest": "sha256:" + "1" * 64,
                 "config_schema_digest": "sha256:" + "2" * 64, "preset": "default", "overrides": {}, "idempotency_key": "o" * 16}
        self.execute(harness, "backtest.run.start", other, thread=None, model=False)  # another strategy, from the Dashboard
        task, _ = harness.present("task", {})
        self.assertEqual([entry.get("slug") for entry in task["state"]["timeline"]], ["trend-alpha"])
        harness.clock.now += 8 * 86_400  # a week later the conversation is not reopened by Dashboard steps
        self.start_backtest(harness, thread=None, model=False)
        harness.later(30)
        self.assertEqual(len(harness.get(task)["state"]["timeline"]), 1)

    def test_a_host_without_threads_has_no_task_steps(self) -> None:
        harness = Harness(self.owners())
        self.start_backtest(harness, thread=None)
        task, _ = harness.present("task", {}, thread=None)
        self.assertEqual(task["state"]["timeline"], [])

    def test_the_onboarding_recommendation_and_the_opened_card_focus_the_task(self) -> None:
        from algorover_runtime_host.application.view_kinds.task import TaskView

        kind = TaskView(None)
        from algorover_runtime_host.application.views import ViewContext

        context = ViewContext(LIVE, 1_800_000_000.0)
        state = kind.initial_state({}, context)
        cards = [{"role": role, "slug": slug, "version": "1.2.0", "content_sha256": "a" * 64}
                 for role, slug in (("safer", "steady-beta"), ("best_fit", "trend-alpha"), ("more_aggressive", "fast-gamma"))]
        recommended = kind.record(state, {"type": "recommended", "cards": cards, "opened": []}, context)
        self.assertIsNone(recommended["strategy"])
        self.assertEqual(recommended["stages"][0], {"stage": "needs", "status": "done"})
        opened = kind.record(recommended, {"type": "recommended", "cards": cards, "opened": [{"slug": "trend-alpha", "version": "1.2.0"}]}, context)
        self.assertEqual(opened["strategy"], {"slug": "trend-alpha", "version": "1.2.0", "content_sha256": "a" * 64})
        self.assertEqual(kind.record(opened, {"type": "recommended", "cards": cards, "opened": [{"slug": "trend-alpha", "version": "1.2.0"}]}, context), opened)
        moved = kind.record(opened, {"type": "backtest", "slug": "fast-gamma", "version": "1.2.0", "job_ref": JOB}, context)
        self.assertEqual((moved["strategy"]["slug"], moved["history"][0]["slug"]), ("fast-gamma", "trend-alpha"))
        self.assertEqual(kind.record(moved, {"type": "configuration", "slug": "other", "configuration": "default", "revision": 2}, context), moved)
        self.assertEqual(kind.record(moved, {"type": "unknown"}, context), moved)


class StopReviewTests(unittest.TestCase):
    """The owner side of the stop review: what a stop, halt or flatten will touch (ADR 0022)."""

    def binding(self, name: str, answers: dict[str, object]):
        from types import SimpleNamespace

        from algorover_core.trading.protocol import ProtocolError
        from algorover_runtime_host.bindings.trading import ProductContext, TradingOperationBinding

        asked: list[str] = []

        def request(request_name, *, trading_account_key, arguments, idempotency_key, timeout):
            asked.append(request_name)
            answer = answers[request_name]
            if isinstance(answer, ProtocolError):
                raise answer
            return answer

        client = SimpleNamespace(environment="local", request=request)
        return TradingOperationBinding(name, client, ProductContext(lambda: "a" * 64, lambda arguments: {}, lambda slugs: [])), asked

    def test_a_stop_review_lists_only_the_instances_positions_and_open_orders(self) -> None:
        binding, asked = self.binding("trading.instance.stop", {"instance.get": instance_output(), "market.view": MARKET, "state.snapshot": SNAPSHOT})
        review = binding.confirmation_details({"venue": "binance", "mode": "demo", "instance_id": INSTANCE, "stop_policy": "flatten",
                                               "idempotency_key": "k" * 16})
        self.assertEqual((review["kind"], review["operation"], review["stop_policy"], review["venue"]), ("trading_stop_review", "stop", "flatten", "BINANCE"))
        self.assertEqual([row["instrument_id"] for row in review["positions"]], ["BTCUSDT-PERP.BINANCE"])
        self.assertEqual([row["price"] for row in review["open_orders"]], [65000])
        self.assertEqual((review["complete"], review["prices_known"], review["instance"]["display_name"]), (True, True, "Trend Alpha 1.2.0"))
        self.assertEqual(asked, ["instance.get", "market.view", "state.snapshot"])  # queries only
        self.assertIsNone(review["instance"]["actual_reason"])

    def test_a_stop_review_says_what_each_quantity_counts(self) -> None:
        from algorover_runtime_host.application.service import _review_summary

        contract = {"kind": "contract", "unit": "BTC", "multiplier": "0.01"}
        market = {**MARKET, "quantity_units": {"BTCUSDT-PERP.BINANCE": contract}}
        binding, _asked = self.binding("trading.instance.stop", {"instance.get": instance_output(), "market.view": market, "state.snapshot": SNAPSHOT})
        review = binding.confirmation_details({"venue": "binance", "mode": "demo", "instance_id": INSTANCE, "stop_policy": "flatten",
                                               "idempotency_key": "k" * 16})
        self.assertEqual([row["quantity_unit"] for row in review["positions"] + review["open_orders"]], [contract, contract])
        # What the model reads: the coins, with the contract count kept.
        self.assertIn("Positions: BTCUSDT-PERP.BINANCE LONG 0.0001 BTC (0.01 contracts)", _review_summary(review))
        # Without units from the engine the quantity is the plain number, as before.
        binding, _asked = self.binding("trading.instance.stop", {"instance.get": instance_output(), "market.view": MARKET, "state.snapshot": SNAPSHOT})
        review = binding.confirmation_details({"venue": "binance", "mode": "demo", "instance_id": INSTANCE, "stop_policy": "flatten",
                                               "idempotency_key": "k" * 16})
        self.assertIsNone(review["positions"][0]["quantity_unit"])
        self.assertIn("Positions: BTCUSDT-PERP.BINANCE LONG 0.01\n", _review_summary(review))

    def test_a_keep_stop_of_an_instance_whose_close_orders_rest_at_the_exchange_reads_as_cancelling_them(self) -> None:
        from algorover_runtime_host.application.service import _review_summary

        output = instance_output("stopped")
        output["instance"]["actual"]["reason"] = {"code": "close_pending", "parameters": {"detail": "BTCUSDT-PERP.BINANCE"}}
        binding, _asked = self.binding("trading.instance.stop", {"instance.get": output, "market.view": MARKET, "state.snapshot": SNAPSHOT})
        review = binding.confirmation_details({"venue": "binance", "mode": "demo", "instance_id": INSTANCE, "stop_policy": "keep",
                                               "idempotency_key": "k" * 16})
        self.assertEqual((review["instance"]["actual_state"], review["instance"]["actual_reason"]), ("stopped", "close_pending"))
        self.assertTrue(_review_summary(review).startswith("Cancel the close orders the exchange is holding"))
        # Closing instead, or a plain stop of a running strategy, keeps its usual wording.
        self.assertTrue(_review_summary({**review, "stop_policy": "flatten"}).startswith("Stop the strategy, closing"))
        self.assertTrue(_review_summary({**review, "instance": {**review["instance"], "actual_reason": None}})
                        .startswith("Stop the strategy, keeping"))

    def test_a_failed_read_leaves_the_review_incomplete_and_never_blocks_the_stop(self) -> None:
        from algorover_core.trading.protocol import ProtocolError

        down = ProtocolError("trading_service_unavailable", "down", {})
        binding, _ = self.binding("trading.instance.halt", {"instance.get": down, "market.view": down, "state.snapshot": SNAPSHOT})
        review = binding.confirmation_details({"venue": "BINANCE", "mode": "demo", "instance_id": INSTANCE, "idempotency_key": "k" * 16})
        self.assertEqual((review["complete"], review["positions"], review["stop_policy"]), (False, [], None))
        from algorover_runtime_host.application.service import _details_summary

        self.assertIn("could not be read", _details_summary(review))

    def test_dydx_unverified_market_is_not_a_complete_review(self) -> None:
        market = {**MARKET, "positions": [], "account": {"rows": [], "stale": True},
                  "reconcile": {"healthy": False, "stale": True,
                                "problem": {"code": "snapshot_unavailable"}}}
        binding, _ = self.binding("trading.instance.stop", {"instance.get": instance_output(),
                                  "market.view": market, "state.snapshot": SNAPSHOT})
        review = binding.confirmation_details({"venue": "DYDX", "mode": "demo", "instance_id": INSTANCE,
                                               "idempotency_key": "k" * 16})
        self.assertFalse(review["complete"])
        self.assertFalse(review["prices_known"])
        from algorover_runtime_host.application.service import _details_summary

        summary = _details_summary(review)
        self.assertIn("Positions: unknown", summary)
        self.assertNotIn("Positions: none", summary)

        # The normal path of other venues keeps its original semantics; the dYdX special case must not change it.
        other, _ = self.binding("trading.instance.stop", {"instance.get": instance_output(),
                                "market.view": market, "state.snapshot": SNAPSHOT})
        other_review = other.confirmation_details({"venue": "BINANCE", "mode": "demo", "instance_id": INSTANCE,
                                                   "idempotency_key": "k" * 16})
        self.assertTrue(other_review["complete"])

    def test_dydx_review_checks_fresh_account_reconcile_and_snapshot(self) -> None:
        args = {"venue": "DYDX", "mode": "demo", "instance_id": INSTANCE, "idempotency_key": "k" * 16}
        verified = {**MARKET, "reconcile": {"healthy": True, "stale": False}}
        for market, snapshot in [({**MARKET, "account": {"stale": True}}, SNAPSHOT),
                                 ({**MARKET, "reconcile": {"healthy": True, "stale": True}}, SNAPSHOT),
                                 (MARKET, SNAPSHOT),
                                 ({**MARKET, "reconcile": None, "readonly": {"source": "indexer"}}, SNAPSHOT),
                                 (verified, {})]:
            with self.subTest(market=market, snapshot=snapshot):
                binding, _ = self.binding("trading.instance.stop", {"instance.get": instance_output(),
                                          "market.view": market, "state.snapshot": snapshot})
                self.assertFalse(binding.confirmation_details(args)["complete"])
        binding, _ = self.binding("trading.instance.stop", {"instance.get": instance_output(),
                                  "market.view": verified, "state.snapshot": SNAPSHOT})
        self.assertTrue(binding.confirmation_details(args)["complete"])

        flat, _ = self.binding("trading.instance.stop", {"instance.get": instance_output(),
                               "market.view": {**verified, "positions": []},
                               "state.snapshot": {**SNAPSHOT, "open_intents": []}})
        review = flat.confirmation_details(args)
        from algorover_runtime_host.application.service import _details_summary

        self.assertTrue(review["complete"])
        self.assertIn("Positions: none", _details_summary(review))

    def test_resume_and_flatten_are_told_apart(self) -> None:
        binding, asked = self.binding("trading.instance.resume", {})
        self.assertIsNone(binding.confirmation_details({"venue": "BINANCE", "mode": "demo", "instance_id": INSTANCE, "idempotency_key": "k" * 16}))
        self.assertEqual(asked, [])
        flatten, _ = self.binding("trading.exposure.flatten", {"market.view": MARKET, "state.snapshot": SNAPSHOT})
        review = flatten.confirmation_details({"venue": "BINANCE", "mode": "demo", "instrument_id": "ETHUSDT-PERP.BINANCE", "idempotency_key": "k" * 16})
        self.assertEqual(([row["instrument_id"] for row in review["positions"]], review["instance"]), (["ETHUSDT-PERP.BINANCE"], None))
        from algorover_runtime_host.application.service import _details_summary

        self.assertIn("Close this instrument's position at market", _details_summary(review))


class ConfirmationTaskTests(unittest.TestCase):
    """A start confirmed in a card or the Dashboard tells the conversation that asked for it (ADR 0023)."""

    def test_the_task_learns_the_instance_a_confirmed_start_created_and_the_start_shows_evidence(self) -> None:
        from algorover_runtime_host.contracts.meta_tools import ResultStateInput

        start = Owner({"command": {"state": "applied"}, "result": {"instance_id": INSTANCE}}, effect=EffectCertainty.APPLIED)
        start.details = {"kind": "trading_prepared_intent", "prepared": {"prepared_ref": "pi_abcdefghijkl", "mode": "demo", "venue": "BINANCE",
                                                                         "expires_at": "2099-01-01T00:00:00Z", "summary": {"strategy": "trend-alpha", "version": "1.2.0"}}}
        harness = Harness({"trading.instance.start": start, "strategy.installed.list": Owner(INSTALLED), "backtest.result.list": Owner({"runs": [
            {"run_ref": "r9", "strategy": "trend_alpha", "preset": "default", "mode": "backtest", "period": None, "completed_at": None, "package_digest": PACKAGE, "venue": "gateio", "metrics": {"return_pct": 4.5, "sharpe": 1.1, "orders": 3}}]})})
        call = ToolExecutionCall("c", "trading.instance.start", OPERATIONS["trading.instance.start"].schema_revision, "direct",
                                 {"venue": "BINANCE", "mode": "demo", "prepared_ref": "pi_abcdefghijkl", "idempotency_key": "s" * 16})
        result_ref = harness.app.execute_tools(LIVE, (call,), thread_id=THREAD)["result_ref"]
        metadata = harness.app.result_metadata(LIVE, result_ref)
        # The evidence names the exchange the backtest ran on (here not the start's BINANCE), upper-cased.
        self.assertEqual(metadata["details"]["evidence"], {"run_ref": "r9", "preset": "default", "venue": "GATEIO", "metrics": {"return_pct": 4.5, "sharpe": 1.1}})
        # Confirmed from a card in another surface: no thread on the submit itself.
        harness.app.result_state(LIVE, ResultStateInput.from_dict({"result_ref": result_ref, "revision": metadata["revision"], "action": "submit",
                                                                    "binding": {"binding_id": metadata["binding_id"]}}))
        task, _ = harness.present("task", {})
        self.assertEqual(task["state"]["strategy"]["slug"], "trend-alpha")
        self.assertEqual(task["state"]["steps"]["instance"]["instance_id"], INSTANCE)
        self.assertEqual(task["state"]["steps"]["confirmation"]["state"], "resolved")
        self.assertEqual([entry["type"] for entry in task["state"]["timeline"]], ["confirmation", "confirmation", "deployed"])
        # A run the installed package did not execute is no evidence for this start (EP-AI-003).
        harness.owners["backtest.result.list"].answers = [{"runs": [{"run_ref": "r8", "strategy": "trend_alpha", "preset": "default", "mode": "backtest",
                                                                     "period": None, "completed_at": None, "package_digest": None, "metrics": {"return_pct": 999.0}}]}]
        again = harness.app.execute_tools(LIVE, (ToolExecutionCall("c2", "trading.instance.start", OPERATIONS["trading.instance.start"].schema_revision, "direct",
                                                                    {"venue": "BINANCE", "mode": "demo", "prepared_ref": "pi_abcdefghijkl", "idempotency_key": "t" * 16}),),
                                          thread_id=THREAD)["result_ref"]
        self.assertIsNone(harness.app.result_metadata(LIVE, again)["details"]["evidence"])

class McpViewPresentTests(unittest.TestCase):
    def test_the_model_tool_opens_a_card_and_reads_its_facts(self) -> None:
        from algorover_runtime_host.mcp import McpAdapter, ProfileTokens
        from algorover_runtime_host.presentation import VIEW_RESOURCE, AppResource, content_addressed_uri

        harness = Harness({"backtest.result.view": Owner(run(points=5))})
        runtime_id = "sha256:" + "e" * 64
        page = AppResource(content_addressed_uri(VIEW_RESOURCE, runtime_id), "view", "<html></html>")
        adapter = McpAdapter(harness.app, ProfileTokens("l" * 32), (page,), runtime_id=runtime_id)

        def call(params: dict) -> dict:
            response = adapter.handle(route="/mcp/live", authorization="Bearer " + "l" * 32, protocol_version="2025-06-18",
                                      request={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
            return response.body

        body = call({"name": "algorover_view_present", "arguments": {"kind": "backtest", "params": {"run_ref": "20261012-091414-932407"}},
                     "_meta": {"threadId": THREAD}})["result"]
        self.assertEqual(body["structuredContent"]["status"], "completed")
        self.assertEqual(body["_meta"]["algorover/view"], {"view_id": body["structuredContent"]["view_id"], "kind": "backtest"})
        self.assertIn("return 12.50%", body["content"][0]["text"])
        onboarding = call({"name": "algorover_view_present", "arguments": {"kind": "onboarding", "params": {"locale": "en"}}})
        self.assertEqual(onboarding["error"]["message"], "invalid_view")
        page_read = adapter.handle(route="/mcp/live", authorization="Bearer " + "l" * 32, protocol_version="2025-06-18",
                                   request={"jsonrpc": "2.0", "id": 2, "method": "resources/read",
                                            "params": {"uri": "ui://algorover/runtime-view-v1/" + "7" * 64 + ".html"}}).body
        self.assertEqual(page_read["result"]["contents"][0]["text"], "<html></html>")

    def test_params_the_model_got_wrong_answer_an_error_it_can_correct(self) -> None:
        # NR-D01: glossary {metrics: [max_drawdown]} answered a bare -32602 invalid_view, so the
        # model could not tell which name was wrong and answered without the card.
        from algorover_runtime_host.application.view_kinds.catalog import GLOSSARY
        from algorover_runtime_host.mcp import McpAdapter, ProfileTokens

        harness = Harness({})
        adapter = McpAdapter(harness.app, ProfileTokens("l" * 32), (), runtime_id="sha256:" + "e" * 64)

        def call(method: str, params: dict) -> dict:
            return adapter.handle(route="/mcp/live", authorization="Bearer " + "l" * 32, protocol_version="2025-06-18",
                                  request={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).body

        wrong = call("tools/call", {"name": "algorover_view_present",
                                    "arguments": {"kind": "glossary", "params": {"metrics": ["max_drawdown", "sharpe"]}}})["result"]
        self.assertIs(wrong["isError"], True)
        error = wrong["structuredContent"]["error"]
        self.assertEqual((error["code"], error["field"], error["unknown"], error["allowed"]),
                         ("invalid_view", "metrics", ["max_drawdown"], list(GLOSSARY)))
        self.assertIn("Not accepted: max_drawdown.", wrong["content"][0]["text"])
        self.assertIn("max_drawdown_pct", wrong["content"][0]["text"])
        right = call("tools/call", {"name": "algorover_view_present",
                                    "arguments": {"kind": "glossary", "params": {"metrics": ["max_drawdown_pct"]}}})["result"]
        self.assertNotIn("isError", right)
        self.assertEqual(right["structuredContent"]["state"]["metrics"], ["max_drawdown_pct"])
        cases = (
            ({"kind": "leaderboard", "params": {"sort": "returns"}}, "sort", ["returns"], ["return", "drawdown", "sharpe", "published"], None),
            ({"kind": "glossary", "params": {"locale": "zh"}}, "locale", ["zh"], ["en", "zh-CN", "zh-TW", "ko"], None),
            ({"kind": "monitor", "params": {"venue": "BINANCE", "mode": "paper", "instance_id": "si_abcdefgh"}}, "mode", ["paper"], ["demo", "live"], None),
            ({"kind": "configuration", "params": {"strategy_slug": "trend-alpha", "version": "1.2.0"}}, "params", ["version"],
             ["configuration", "strategy_slug", "strategy_version"], ["strategy_version"]),
            ({"kind": "backtest", "params": {}}, "params", None, ["job_ref", "run_ref"], None),
            ({"kind": "task", "params": {"strategy": "x"}}, "params", ["strategy"], [], None),
        )
        for arguments, field, unknown, allowed, missing in cases:
            with self.subTest(arguments=arguments):
                result = call("tools/call", {"name": "algorover_view_present", "arguments": arguments, "_meta": {"threadId": THREAD}})["result"]
                error = result["structuredContent"]["error"]
                self.assertIs(result["isError"], True)
                self.assertEqual((error["field"], error.get("unknown"), error["allowed"], error.get("missing")), (field, unknown, allowed, missing))
        # A request that is not a card call at all stays a protocol error.
        self.assertEqual(call("tools/call", {"name": "algorover_view_present", "arguments": {"params": {}}})["error"]["code"], -32600)
        description = next(tool["description"] for tool in call("tools/list", {})["result"]["tools"] if tool["name"] == "algorover_view_present")
        for name in (*GLOSSARY, "published", "redeem_code", "zh-TW", "demo"):
            self.assertIn(name, description)


class DashboardTargetTests(unittest.TestCase):
    def test_pages_open_only_in_the_live_dashboard(self) -> None:
        from algorover_runtime_host.presentation import dashboard_target_fragment

        self.assertEqual(dashboard_target_fragment({"kind": "page", "page": "live"}), "#/live")
        for target in ({"kind": "page", "page": "account"}, {"kind": "page", "page": "tasks"}, {"kind": "task", "view_id": "view_" + "0" * 32},
                       {"kind": "page", "page": "live", "x": 1}):
            with self.subTest(target=target), self.assertRaises(ContractError):
                dashboard_target_fragment(target)


if __name__ == "__main__":
    unittest.main()
