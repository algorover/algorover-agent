"""Host trading bindings against a real trading service supervisor (simulated venue)."""

from __future__ import annotations

import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from algorover_core.trading.endpoints import ensure_auth_token
from algorover_core.trading.protocol import ProtocolError

from algorover_runtime_host.application.service import BindingFailure
from algorover_runtime_host.bindings.service_control import service_control_bindings
from algorover_runtime_host.bindings.trading import (
    EntitlementRefresher, ProductContext, TradingOperationBinding, TradingServiceClient, trading_operation_bindings,
)
from algorover_runtime_host.contracts.operation import EffectCertainty, first_operation_registry

from entitlement_fixtures import entitlement, open_entitlement
from support.sim_venue import SimVenueState

HERE = Path(__file__).resolve().parent


def NO_ENTITLEMENTS(slugs):
    raise AssertionError(f"no entitlement expected for {slugs}")


class RegistryTests(unittest.TestCase):
    def test_every_trading_operation_has_a_trading_binding(self) -> None:
        # trading.service.* start and restart the service through the service manager
        # (bindings/service_control.py); every other trading operation goes to the service.
        registry = first_operation_registry()
        trading = {op.binding for op in registry.payload.operations if op.id.startswith("trading.")}
        bindings = {binding for (_profile, binding) in trading_operation_bindings(None, None)}
        control = {binding for (_profile, binding) in service_control_bindings(Path("unused"))}
        self.assertFalse(bindings & control)
        self.assertEqual(trading, bindings | control)
        for op in registry.payload.operations:
            if op.id.startswith("trading."):
                self.assertEqual([p.value for p in op.profiles], ["live"])


class DeliveryMappingTests(unittest.TestCase):
    """P9: a command the service may have received has an unknown outcome; one never sent has no effect."""

    def invoke(self, binding: str, error: ProtocolError) -> BindingFailure:
        def request(*_args, **_kwargs):
            raise error

        client = SimpleNamespace(environment="local", request=request)
        context = ProductContext(lambda: "a" * 64, lambda arguments: {}, NO_ENTITLEMENTS)
        with self.assertRaises(BindingFailure) as caught:
            TradingOperationBinding(binding, client, context).invoke(
                {"venue": "BINANCE", "mode": "demo", "instance_id": "si_x", "stop_policy": "keep",
                 "idempotency_key": "stop-" + "x" * 16})
        return caught.exception

    def test_a_sent_command_without_reply_has_an_unknown_outcome(self) -> None:
        for code, parameters in (("trading_service_unavailable", {"delivery": "sent"}),
                                 ("engine_unavailable", {"process": "running", "delivery": "sent"}),
                                 ("protocol_invalid_message", {"delivery": "sent"})):
            with self.subTest(code=code):
                failure = self.invoke("trading.instance.stop", ProtocolError(code, "EOFError", parameters))
                self.assertEqual((failure.code, failure.effect, failure.retry_safe),
                                 ("trading_command_outcome_unknown", EffectCertainty.UNKNOWN, False))
                self.assertEqual(failure.recovery.kind, "read_status")

    def test_an_unsent_command_has_no_effect_and_may_be_retried_later(self) -> None:
        for code, parameters in (("trading_service_unavailable", {"delivery": "not_sent"}),
                                 ("engine_unavailable", {"process": "backoff", "delivery": "not_sent"}),
                                 ("trading_service_busy", {"delivery": "not_sent"}),
                                 ("trading_service_unavailable", {})):
            with self.subTest(code=code, parameters=parameters):
                failure = self.invoke("trading.instance.stop", ProtocolError(code, "TimeoutError", parameters))
                self.assertEqual((failure.code, failure.effect, failure.retry_safe),
                                 (code, EffectCertainty.KNOWN_NO_EFFECT, True))
                self.assertEqual(failure.recovery.kind, "retry_later")

    def test_a_query_is_never_reported_with_an_unknown_outcome(self) -> None:
        failure = self.invoke("trading.instance.get",
                              ProtocolError("trading_service_unavailable", "TimeoutError", {"delivery": "sent"}))
        self.assertEqual((failure.code, failure.effect), ("trading_service_unavailable", EffectCertainty.KNOWN_NO_EFFECT))


PREPARED = {"prepared_ref": "pi_abcdefghijklmnopqrst", "mode": "live", "venue": "BINANCE",
            "expires_at": "2026-10-07T00:10:00Z", "risk_digest": "sha256:" + "c" * 64, "consumed_by": None,
            "summary": {"strategy": "trend-alpha", "version": "1.2.3", "preset": "default", "venue": "BINANCE",
                        "mode": "live", "instruments": ["BTCUSDT-PERP.BINANCE"], "bar_types": [], "leverage": 5,
                        "max_total_exposure_fraction": 0.5, "resume": "auto"},
            "plan": {"venue": "BINANCE", "mode": "live", "account_type": "MARGIN", "oms_type": "NETTING",
                     "position_mode_required": "one_way",
                     "instruments": [{"instrument_id": "BTCUSDT-PERP.BINANCE",
                                      "bar_types": ["BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"], "leverage": 5,
                                      "leverage_control": "set_and_verify"}],
                     "starting_capital_policy": "exchange_account_total_at_start_v1", "resume": "auto",
                     "adopt_external_position": False, "max_total_exposure_fraction": 0.5, "order_fraction": 0.1,
                     "max_equivalent_leverage": 3,
                     "notices": [{"code": "position_mode_unverified", "parameters": {"venue": "BINANCE"}}]}}
START = {"venue": "BINANCE", "mode": "live", "prepared_ref": "pi_abcdefghijklmnopqrst",
         "idempotency_key": "start-" + "x" * 16}


class ConfirmationDetailsTests(unittest.TestCase):
    """P19: a start is confirmed against the frozen prepared intent, read before the confirmation exists."""

    def application(self, answer):
        from algorover_runtime_host.application import RuntimeApplication
        from algorover_core.contracts.runtime_manifest import RuntimeProfile

        requests: list[tuple[str, dict]] = []

        def request(name, *, trading_account_key, arguments, idempotency_key, timeout):
            requests.append((name, arguments))
            return answer(name)

        client = SimpleNamespace(environment="local", request=request)
        context = ProductContext(lambda: "a" * 64, lambda arguments: {}, NO_ENTITLEMENTS)
        start = TradingOperationBinding("trading.instance.start", client, context)
        application = RuntimeApplication(profile_bindings={(RuntimeProfile.LIVE, "trading.instance.start"): start})
        return application, requests

    def execute(self, application):
        from algorover_runtime_host.contracts.meta_tools import ToolExecutionCall
        from algorover_core.contracts.runtime_manifest import RuntimeProfile

        operation = next(op for op in first_operation_registry().payload.operations if op.id == "trading.instance.start")
        call = ToolExecutionCall("browser_1", operation.id, operation.schema_revision, "direct", dict(START))
        return application.execute_tools(RuntimeProfile.LIVE, (call,), attended_authority=False, model_surface=False,
                                         failure_parameters=True)

    def test_the_confirmation_carries_the_frozen_prepared_intent(self) -> None:
        from algorover_core.contracts.runtime_manifest import RuntimeProfile

        application, requests = self.application(lambda name: {"prepared": PREPARED})
        value = self.execute(application)
        self.assertEqual(value["outcomes"][0]["status"], "input_required")
        self.assertEqual(requests, [("prepared.get", {"prepared_ref": "pi_abcdefghijklmnopqrst"})])  # not started
        metadata = application.result_metadata(RuntimeProfile.LIVE, value["result_ref"])
        # No local backtest of the strategy: the evidence beside the intent is empty (ADR 0022).
        self.assertEqual(metadata["details"], {"kind": "trading_prepared_intent", "prepared": PREPARED, "evidence": None})
        summary = metadata["snapshot"]["summary"]
        self.assertIn("pi_abcdefghijklmnopqrst on BINANCE Live (real funds)", summary)
        self.assertIn("BTCUSDT-PERP.BINANCE 5x (set and verified at connect)", summary)
        self.assertIn("Max total exposure: 50%", summary)
        self.assertIn("cannot read whether this account is one-way or hedge", summary)
        self.assertNotIn("start-xxxx", summary)
        self.assertEqual(set(metadata["snapshot"]), {"kind", "title", "summary", "resource_refs"})

    def test_an_expired_prepared_intent_fails_without_a_confirmation(self) -> None:
        def answer(name):
            raise ProtocolError("prepared_intent_expired", "expired")

        application, requests = self.application(answer)
        value = self.execute(application)
        self.assertIsNone(value["result_ref"])
        outcome = value["outcomes"][0]
        self.assertEqual((outcome["status"], outcome["failure"]["code"], outcome["effect"]),
                         ("failed", "prepared_intent_expired", "known_no_effect"))
        self.assertEqual(application._results._records, {})
        self.assertEqual([name for name, _ in requests], ["prepared.get"])

    def test_failure_parameters_reach_only_the_surface_that_asks_for_them(self) -> None:
        from algorover_runtime_host.contracts.meta_tools import ToolExecutionCall
        from algorover_core.contracts.runtime_manifest import RuntimeProfile
        from algorover_runtime_host.application import RuntimeApplication

        def request(*_args, **_kwargs):
            raise ProtocolError("instance_state_conflict", "stopping", {"actual": "stopping"})

        client = SimpleNamespace(environment="local", request=request)
        resume = TradingOperationBinding("trading.instance.resume", client,
                                         ProductContext(lambda: "a" * 64, lambda a: {}, NO_ENTITLEMENTS))
        application = RuntimeApplication(profile_bindings={(RuntimeProfile.LIVE, "trading.instance.resume"): resume})
        operation = next(op for op in first_operation_registry().payload.operations if op.id == "trading.instance.resume")
        call = ToolExecutionCall("c1", operation.id, operation.schema_revision, "direct",
                                 {"venue": "BINANCE", "mode": "demo", "instance_id": "si_1", "idempotency_key": "resume-" + "x" * 16})
        browser = application.execute_tools(RuntimeProfile.LIVE, (call,), attended_authority=True, model_surface=False,
                                            failure_parameters=True)
        self.assertEqual(browser["outcomes"][0]["failure"]["parameters"], {"actual": "stopping"})
        model = application.execute_tools(RuntimeProfile.LIVE, (call,), attended_authority=True, model_surface=False)
        self.assertNotIn("parameters", model["outcomes"][0]["failure"])


TREND = entitlement("trend")


class StrategyEntitlementBindingTests(unittest.TestCase):
    """Redeem-code expiry: deploys and resumes carry the strategy's entitlement; entitlements are pushed to engines again."""

    def setUp(self) -> None:
        self.refresher = None
        self.requests: list[tuple[str, dict]] = []
        self.checked: list[list] = []

        def request(name, *, trading_account_key, arguments, idempotency_key, timeout):
            self.requests.append((name, arguments))
            if name == "instance.get":
                return {"instance": {"instance_id": arguments["instance_id"], "strategy": {"slug": "trend", "version": "1.0.0"}}}
            if name == "state.snapshot":
                return {"instances": [{"instance_id": "si_1", "strategy": {"slug": "trend"}},
                                      {"instance_id": "si_2", "strategy": {"slug": "custom-abc123-r1"}}]}
            if name == "instance.entitlement_update":
                return {"command": {"state": "applied"}, "result": {"instance_ids": ["si_1"]}}
            return {"command": {"state": "applied"}, "result": {}}

        def resolve(arguments):
            return {"strategy_slug": arguments["strategy_slug"], "strategy_version": arguments["strategy_version"],
                    "package_digest": "sha256:" + "a" * 64, "config_schema_digest": "sha256:" + "b" * 64,
                    "resolved_configuration": {"preset": "default", "venue": "BINANCE"}}

        def entitlements(slugs):
            self.checked.append(slugs)
            return [{"strategy_slug": slug, "entitlement": TREND} for slug in slugs]

        self.client = SimpleNamespace(environment="local", request=request)
        self.context = ProductContext(lambda: "a" * 64, resolve, entitlements)

    def invoke(self, binding, **arguments):
        return TradingOperationBinding(binding, self.client, self.context, self.refresher).invoke(
            {"venue": "BINANCE", "mode": "demo", **arguments})

    def test_a_deploy_carries_the_strategy_entitlement(self) -> None:
        self.invoke("trading.instance.prepare", strategy_slug="trend", strategy_version="1.0.0", preset="default",
                    overrides={}, idempotency_key="prepare-" + "x" * 16)
        name, arguments = self.requests[-1]
        self.assertEqual((name, arguments["strategy_entitlement"]), ("instance.prepare", TREND))

    def test_a_resume_carries_the_entitlement_of_the_instance_strategy(self) -> None:
        self.invoke("trading.instance.resume", instance_id="si_1", idempotency_key="resume-" + "x" * 16)
        self.assertEqual([name for name, _ in self.requests], ["instance.get", "instance.set_desired"])
        self.assertEqual(self.requests[-1][1], {"instance_id": "si_1", "desired": "running", "strategy_entitlement": TREND})

    def test_a_stop_needs_no_entitlement(self) -> None:
        self.invoke("trading.instance.stop", instance_id="si_1", stop_policy="keep", idempotency_key="stop-" + "x" * 16)
        self.assertEqual(self.checked, [])

    def test_refresh_pushes_the_entitlements_of_every_instance_strategy(self) -> None:
        result = self.invoke("trading.entitlement.refresh")
        self.assertEqual(result.output["instance_ids"], ["si_1"])
        self.assertEqual(self.checked, [["custom-abc123-r1", "trend"]])
        name, arguments = self.requests[-1]
        # The custom copy runs under its source strategy's entitlement: pushed once.
        self.assertEqual((name, arguments), ("instance.entitlement_update", {"entitlements": [TREND]}))

    def test_refresh_pushes_what_it_has_when_a_strategy_is_left_out(self) -> None:
        self.context = ProductContext(lambda: "a" * 64, None, lambda slugs: [{"strategy_slug": "trend", "entitlement": TREND}])
        self.invoke("trading.entitlement.refresh")
        self.assertEqual(self.requests[-1], ("instance.entitlement_update", {"entitlements": [TREND]}))

    def test_a_deploy_or_resume_of_a_strategy_left_out_is_refused(self) -> None:
        self.context = ProductContext(lambda: "a" * 64, None, lambda slugs: [])
        with self.assertRaises(BindingFailure) as refused:
            self.invoke("trading.instance.resume", instance_id="si_1", idempotency_key="resume-" + "x" * 16)
        self.assertEqual(refused.exception.code, "entitlement_required")
        self.assertNotIn("instance.set_desired", [name for name, _ in self.requests])

    def test_a_resume_of_a_deleted_strategy_says_it_is_not_installed(self) -> None:
        # A deleted custom strategy has no entitlement to show; the refusal must not ask for a redeem code.
        self.context = ProductContext(lambda: "a" * 64, None, lambda slugs: [], strategies_not_installed=lambda slugs: slugs)
        with self.assertRaises(BindingFailure) as refused:
            self.invoke("trading.instance.resume", instance_id="si_1", idempotency_key="resume-" + "x" * 16)
        self.assertEqual(refused.exception.code, "strategy_not_installed")
        self.assertNotIn("instance.set_desired", [name for name, _ in self.requests])

    def test_reading_the_state_pushes_entitlements_at_most_every_ten_minutes(self) -> None:
        # The Host's one refresher thread (no round of its own here) pushes a due account once.
        self.refresher = EntitlementRefresher(self.client, self.context, first_delay=3600)
        self.addCleanup(self.refresher.close)
        self.refresher.start()
        self.invoke("trading.state.snapshot")
        self.invoke("trading.state.snapshot")
        deadline = time.monotonic() + 5
        while not self.checked and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.1)
        self.assertEqual(len(self.checked), 1)
        self.assertEqual([name for name, _ in self.requests].count("instance.entitlement_update"), 1)


class HostTradingBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "run").mkdir()
        patcher = patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.root / "run"), "ALGOROVER_HOME": str(self.root)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.venue = SimVenueState(self.root / "venue.json")
        self.venue.reset()
        self.account_ref = secrets.token_hex(32)
        self.resolved: list[dict] = []

        def resolve(arguments: dict) -> dict:
            self.resolved.append(arguments)
            return {"strategy_slug": arguments["strategy_slug"], "strategy_version": arguments["strategy_version"],
                    "package_digest": "sha256:" + "a" * 64, "config_schema_digest": "sha256:" + "b" * 64,
                    "resolved_configuration": {"preset": arguments["preset"], "venue": "BINANCE"}}

        def entitlements(slugs: list) -> list:
            self.checked.append(slugs)
            return [{"strategy_slug": slug, "entitlement": open_entitlement(slug)} for slug in slugs]

        self.checked: list[list] = []
        self.context = ProductContext(lambda: self.account_ref, resolve, entitlements)
        self.client = TradingServiceClient(self.root, "local", "sha256:test")
        self.addCleanup(self.client.close)

    def binding(self, name: str) -> TradingOperationBinding:
        return TradingOperationBinding(name, self.client, self.context)

    def call(self, name: str, **arguments):
        return self.binding(name).invoke(arguments)

    def start_service(self) -> subprocess.Popen:
        ensure_auth_token(self.root)
        log = open(self.root / "tradingd.log", "ab")
        process = subprocess.Popen([sys.executable, "-B", str(HERE / "support" / "sim_tradingd.py"),
                                    "--venue-state", str(self.venue.path)], stdout=log, stderr=subprocess.STDOUT)
        log.close()

        def stop() -> None:
            if process.poll() is None:
                process.kill()
                process.wait(10)
            subprocess.run(["pkill", "-9", "-f", str(self.venue.path)], check=False)

        self.addCleanup(stop)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                self.call("trading.service.status")
                return process
            except BindingFailure:
                time.sleep(0.2)
        raise AssertionError((self.root / "tradingd.log").read_text()[-2000:])

    def test_unavailable_service_is_a_retry_safe_failure_without_effect(self) -> None:
        with self.assertRaises(BindingFailure) as caught:
            self.call("trading.state.snapshot", venue="BINANCE", mode="demo")
        self.assertEqual((caught.exception.code, caught.exception.effect, caught.exception.retry_safe),
                         ("trading_service_unavailable", EffectCertainty.KNOWN_NO_EFFECT, True))

    def test_deploy_stop_and_error_mapping_through_the_host_binding(self) -> None:
        self.start_service()
        empty = self.call("trading.state.snapshot", venue="BINANCE", mode="demo")
        self.assertEqual((empty.output["engine"]["state"], empty.output["instances"]), ("standby", []))
        prepared = self.call("trading.instance.prepare", venue="BINANCE", mode="demo", strategy_slug="sim-entry",
                             strategy_version="1.0.0", preset="default", overrides={}, idempotency_key="prepare-" + "x" * 16)
        self.assertEqual(prepared.effect, EffectCertainty.APPLIED)
        self.assertEqual(self.resolved[0]["account_ref"], self.account_ref)
        prepared_ref = prepared.output["result"]["prepared_ref"]
        details = self.binding("trading.instance.start").confirmation_details(
            {"venue": "BINANCE", "mode": "demo", "prepared_ref": prepared_ref, "idempotency_key": "start-" + "x" * 16})
        self.assertEqual(details["kind"], "trading_prepared_intent")
        self.assertEqual((details["prepared"]["prepared_ref"], details["prepared"]["mode"], details["prepared"]["consumed_by"]),
                         (prepared_ref, "demo", None))
        self.assertEqual(details["prepared"]["summary"]["strategy"], "sim-entry")
        with self.assertRaises(BindingFailure) as missing:
            self.binding("trading.instance.start").confirmation_details(
                {"venue": "BINANCE", "mode": "demo", "prepared_ref": "pi_missing", "idempotency_key": "start-" + "y" * 16})
        self.assertEqual(missing.exception.code, "prepared_intent_not_found")
        with self.assertRaises(BindingFailure) as unused:  # an account that never prepared anything
            self.binding("trading.instance.start").confirmation_details(
                {"venue": "BINANCE", "mode": "live", "prepared_ref": "pi_missing", "idempotency_key": "start-" + "z" * 16})
        self.assertEqual(unused.exception.code, "prepared_intent_not_found")
        started = self.call("trading.instance.start", venue="BINANCE", mode="demo",
                            prepared_ref=prepared_ref, idempotency_key="start-" + "x" * 16)
        instance_id = started.output["result"]["instance_id"]
        self.assertTrue(started.output["trading_account_key"].startswith("ta_"))

        def actual() -> tuple[str, str | None]:
            state = self.call("trading.state.snapshot", venue="BINANCE", mode="demo").output
            item = next(i for i in state["instances"] if i["instance_id"] == instance_id)
            return item["actual"]["state"], (item["actual"]["reason"] or {}).get("code")

        deadline = time.monotonic() + 60
        while actual()[0] != "running" and time.monotonic() < deadline:
            time.sleep(0.3)
        self.assertEqual(actual()[0], "running")
        self.call("trading.instance.stop", venue="BINANCE", mode="demo", instance_id=instance_id, stop_policy="keep",
                  idempotency_key="stop-" + "x" * 16)
        deadline = time.monotonic() + 60
        while actual() != ("stopped", "kept") and time.monotonic() < deadline:
            time.sleep(0.3)
        self.assertEqual(actual(), ("stopped", "kept"))
        # Same idempotency key replays the original outcome.
        again = self.call("trading.instance.stop", venue="BINANCE", mode="demo", instance_id=instance_id,
                          stop_policy="keep", idempotency_key="stop-" + "x" * 16)
        self.assertEqual(again.output["command"]["state"], "applied")
        with self.assertRaises(BindingFailure) as caught:
            self.call("trading.instance.resume", venue="BINANCE", mode="demo", instance_id="si_missing",
                      idempotency_key="resume-" + "x" * 16)
        self.assertEqual((caught.exception.code, caught.exception.retry_safe), ("instance_not_found", False))
        status = self.call("trading.service.status").output
        self.assertEqual(status["engines"][0]["process"], "running")


if __name__ == "__main__":
    unittest.main()
