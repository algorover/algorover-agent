"""``instance.prepare`` with the real preparer against a self-contained installed package."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from algorover_core.trading.protocol import ProtocolError

from algorover.trading_engine.prepare import EnginePreparer, refresh_strategy_modules

ACCOUNT = "c" * 64
NAME = "prep_alpha"
SLUG = "prep-alpha"
DIGEST = "sha256:" + "a" * 64
STRATEGY_SOURCE = '''
from nautilus_trader.config import StrategyConfig
from nautilus_trader.trading.strategy import Strategy


class PrepAlphaConfig(StrategyConfig, frozen=True):
    instrument_id: str = "BTCUSDT-PERP.BINANCE"
    bar_type: str = "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"
    period: int = 10
    leverage: float = 1.0
    max_total_exposure_fraction: float = 1.0


class PrepAlpha(Strategy):
    def __init__(self, config: PrepAlphaConfig) -> None:
        super().__init__(config)
'''
PRESET = {
    "strategy": {"instrument_id": "BTCUSDT-PERP.BINANCE", "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                 "period": 14, "leverage": 2.0, "max_total_exposure_fraction": 0.5},
    "backtest": {
        "markets": [{"instrument_id": "BTCUSDT-PERP.BINANCE", "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                     "venue": "BINANCE"}],
        "venues": {"BINANCE": {"starting_balance": 1000, "base_currency": "USDT", "account_type": "USDT_FUTURES",
                               "oms_type": "NETTING", "default_leverage": 2}},
    },
}


class PrepareTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        patcher = patch.dict(os.environ, {"ALGOROVER_HOME": str(self.home), "ALGOROVER_ACCOUNT_KEY": ACCOUNT})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._forget_modules)
        self.account_root = self.home / "accounts" / ACCOUNT
        self.package = self.account_root / "strategies" / NAME
        (self.package / "configs").mkdir(parents=True)
        (self.package / "__init__.py").write_text(STRATEGY_SOURCE)
        (self.package / "configs" / "default.json").write_text(json.dumps(PRESET))
        (self.package / ".marketplace.json").write_text(json.dumps(
            {"slug": SLUG, "version": "1.0.0", "package_sha256": "a" * 64}))
        self.manifest({})
        (self.account_root / ".env").write_text("BINANCE_DEMO_API_KEY=key\nBINANCE_DEMO_API_SECRET=secret\n")
        self.listed = ["BTCUSDT-PERP.BINANCE"]
        self.listing_error: str | None = None
        self.listing_fetches = 0
        from algorover.venues.position_mode import PositionModeReading

        self.credential_check: dict | None = {"result": "ok", "steps": [{"step": "rest", "status": "passed"}]}
        self.credential_checks: list[tuple[str, str]] = []
        self.preparer = EnginePreparer(
            venue="BINANCE", mode="demo", listing_refresh=self._refresh_listing,
            position_mode_reader=lambda _venue, _mode, _record: PositionModeReading("one_way", "account"),
            credential_checker=self._credential_check,
        )

    def _credential_check(self, venue: str, mode: str) -> dict | None:
        """What the credential preflight learned about the saved key, without touching the network."""
        self.credential_checks.append((venue, mode))
        return self.credential_check

    def _refresh_listing(self, venue: str, mode: str, path) -> None:
        """What the venue-listing child would leave behind, without touching the network."""
        from datetime import datetime, timezone

        from algorover.inspect.__main__ import write_atomic
        from algorover.venues import listing_cache as cache

        self.listing_fetches += 1
        now = datetime.now(timezone.utc)
        if self.listing_error is not None:
            write_atomic(cache.error_path(path), cache.failure_record(venue, mode, self.listing_error, "stub", now))
        else:
            write_atomic(path, cache.listing_record(venue, mode, self.listed, now))

    def _forget_modules(self) -> None:
        for name in [name for name in sys.modules if name == f"strategies.{NAME}" or name.startswith(f"strategies.{NAME}.")]:
            del sys.modules[name]
        for key in ("BINANCE_DEMO_API_KEY", "BINANCE_DEMO_API_SECRET"):
            os.environ.pop(key, None)

    def manifest(self, capabilities: dict) -> None:
        (self.package / "marketplace.json").write_text(json.dumps({"slug": SLUG, "live_capabilities": capabilities}))

    def arguments(self, **changes) -> dict:
        value = {"strategy_slug": SLUG, "strategy_version": "1.0.0", "package_digest": DIGEST,
                 "config_schema_digest": "sha256:" + "b" * 64, "mode": "demo", "venue": "BINANCE",
                 "resolved_configuration": {"preset": "default", "venue": "BINANCE", "workspace_plan": None}}
        value.update(changes)
        return value

    def refused(self, code: str, **changes) -> ProtocolError:
        with self.assertRaises(ProtocolError) as caught:
            self.preparer.prepare(self.arguments(**changes))
        self.assertEqual(caught.exception.code, code, caught.exception.detail)
        return caught.exception

    def test_an_instrument_the_exchange_does_not_list_is_refused_with_the_missing_ones(self) -> None:
        self.listed = ["ETHUSDT-PERP.BINANCE"]
        refused = self.refused("instrument_not_listed")
        self.assertEqual(refused.parameters, {"venue": "BINANCE", "mode": "demo",
                                              "instrument_ids": ["BTCUSDT-PERP.BINANCE"]})

    def test_a_listing_that_cannot_be_fetched_refuses_with_the_reason_and_can_be_retried(self) -> None:
        self.listing_error = "region_restricted"
        refused = self.refused("venue_listing_unavailable")
        self.assertEqual(refused.parameters["reason"], "region_restricted")
        self.assertTrue(refused.retry_safe)

    def test_the_listing_is_fetched_once_and_then_served_from_the_cache(self) -> None:
        self.preparer.prepare(self.arguments())
        self.preparer.prepare(self.arguments())
        self.assertEqual(self.listing_fetches, 1)

    def test_prepare_freezes_the_resolved_record(self) -> None:
        self.preset(default_leverage=3)
        spec = self.preparer.prepare(self.arguments())
        self.assertEqual((spec["strategy_class"], spec["package_digest"], spec["resume"]), ("PrepAlpha", DIGEST, "auto"))
        self.assertEqual(spec["instruments"], ["BTCUSDT-PERP.BINANCE"])
        record = spec["record"]
        self.assertEqual([venue["adapter"] for venue in record["venues"]], ["BINANCE"])
        self.assertEqual(record["strategy"]["parameters"]["period"], 14)
        self.assertEqual(record["strategy"]["strategy_path"], f"strategies.{NAME}:PrepAlpha")
        self.assertEqual(spec["summary"]["leverage"], 2.0)
        self.assertEqual(spec["summary"]["order_multiplier"], record["strategy"]["parameters"]["leverage"])
        self.assertEqual(spec["summary"]["order_multiplier"], 2.0)
        self.assertEqual(spec["plan"]["instruments"][0]["leverage"], 3.0)
        self.assertEqual(self.preparer.installed_digest(SLUG, "1.0.0"), DIGEST)
        self.assertIsNone(self.preparer.installed_digest(SLUG, "9.9.9"))

    def test_package_identity_and_venue_are_checked(self) -> None:
        self.refused("strategy_package_changed", package_digest="sha256:" + "f" * 64)
        self.refused("strategy_not_installed", strategy_slug="unknown-strategy")
        self.refused("arguments_invalid", resolved_configuration={"preset": "default", "venue": "OKX"})

    def test_a_venue_withheld_from_the_dashboard_is_refused_before_anything_is_loaded(self) -> None:
        # No adapter, credentials or package work happens for a venue the product does not offer.
        preparer = EnginePreparer(venue="KRAKEN", mode="demo", listing_refresh=self._refresh_listing)
        with self.assertRaises(ProtocolError) as caught:
            preparer.prepare(self.arguments(venue="KRAKEN",
                                            resolved_configuration={"preset": "default", "venue": "KRAKEN"}))
        self.assertEqual(caught.exception.code, "configuration_invalid")
        self.assertEqual(caught.exception.parameters, {"venue": "KRAKEN"})
        self.assertEqual(self.listing_fetches, 0)

    def test_missing_credentials_are_reported_by_name(self) -> None:
        (self.account_root / ".env").write_text("BINANCE_DEMO_API_KEY=key\n")
        error = self.refused("credentials_missing")
        self.assertEqual(error.parameters["missing"], ["BINANCE_DEMO_API_SECRET"])

    def test_a_saved_key_the_check_refuses_is_reported_before_the_configuration_is_built(self) -> None:
        self.credential_check = {"result": "permission_missing", "checked_at": "2026-11-09T08:00:00Z", "steps": [
            {"step": "fields", "status": "passed"},
            {"step": "rest", "status": "failed", "code": "permission_missing", "venue_code": "FORBIDDEN", "missing": ["futures"]}]}
        error = self.refused("credential_check_failed")
        self.assertFalse(error.retry_safe)
        self.assertEqual(error.parameters, {"venue": "BINANCE", "mode": "demo", "result": "permission_missing",
                                            "missing": ["futures"], "step": "rest", "venue_code": "FORBIDDEN",
                                            "checked_at": "2026-11-09T08:00:00Z"})
        self.assertEqual(self.credential_checks, [("BINANCE", "demo")])
        self.assertEqual(self.listing_fetches, 0)

    def test_a_check_that_says_nothing_about_the_key_does_not_refuse(self) -> None:
        for result in ("network_unreachable", "venue_rate_limited", "venue_unavailable", "unknown_error"):
            with self.subTest(result):
                self.credential_check = {"result": result, "steps": [{"step": "rest", "status": "failed", "code": result}]}
                self.assertEqual(self.preparer.prepare(self.arguments())["venue"], "BINANCE")
        self.credential_check = None  # the check could not run at all
        self.assertEqual(self.preparer.prepare(self.arguments())["venue"], "BINANCE")

    def test_missing_fields_are_reported_before_the_key_is_checked(self) -> None:
        (self.account_root / ".env").write_text("BINANCE_DEMO_API_KEY=key\n")
        self.refused("credentials_missing")
        self.assertEqual(self.credential_checks, [])

    def test_contract_declarations_are_enforced(self) -> None:
        self.manifest({"resume": "stateful"})
        self.refused("strategy_contract_unsupported")  # no on_save/on_load
        self.manifest({"exec_algorithms": True})
        self.refused("strategy_contract_unsupported")
        self.manifest({"resume": "sometimes"})
        self.refused("strategy_contract_unsupported")
        self.manifest({"resume": "none", "adopt_external_position": True})
        spec = self.preparer.prepare(self.arguments())
        self.assertEqual((spec["resume"], spec["adopt_external_position"]), ("none", True))

    def two_markets(self, **strategy_changes) -> None:
        """The package trades ETH and reads BTC (``signal_instrument_id``), both on Binance."""
        (self.package / "__init__.py").write_text(STRATEGY_SOURCE.replace(
            "    period: int = 10\n", '    period: int = 10\n    signal_instrument_id: str = "BTCUSDT-PERP.BINANCE"\n'))
        preset = json.loads(json.dumps(PRESET))
        eth = "ETHUSDT-PERP.BINANCE"
        preset["strategy"].update({"instrument_id": eth, "bar_type": f"{eth}-1-HOUR-LAST-EXTERNAL",
                                   "signal_instrument_id": "BTCUSDT-PERP.BINANCE", **strategy_changes})
        preset["backtest"]["markets"].append({"instrument_id": eth, "bar_type": f"{eth}-1-HOUR-LAST-EXTERNAL", "venue": "BINANCE"})
        (self.package / "configs" / "default.json").write_text(json.dumps(preset))
        self.listed = ["BTCUSDT-PERP.BINANCE", eth]
        self._forget_modules()
        os.environ.update({"BINANCE_DEMO_API_KEY": "key", "BINANCE_DEMO_API_SECRET": "secret"})

    def test_a_package_without_the_multi_market_declaration_is_frozen_as_before(self) -> None:
        self.two_markets()
        spec = self.preparer.prepare(self.arguments())
        self.assertEqual(spec["instruments"], ["BTCUSDT-PERP.BINANCE", "ETHUSDT-PERP.BINANCE"])
        self.assertNotIn("multi_market", spec)
        self.assertNotIn("multi_market", spec["plan"])
        self.assertNotIn("signal_instruments", spec["summary"])

    def test_the_multi_market_declaration_is_resolved_and_frozen(self) -> None:
        self.two_markets()
        self.manifest({"multi_market": {"signal_instrument_parameters": ["signal_instrument_id"],
                                        "opening_requires": "all_markets"}})
        spec = self.preparer.prepare(self.arguments())
        expected = {"signal_instruments": ["BTCUSDT-PERP.BINANCE"], "opening_requires": "all_markets"}
        self.assertEqual(spec["multi_market"], expected)
        self.assertEqual(spec["plan"]["multi_market"], expected)
        self.assertEqual(spec["summary"]["signal_instruments"], ["BTCUSDT-PERP.BINANCE"])
        # own_market is the default, and a declaration may name no signal market at all.
        self.manifest({"multi_market": {}})
        self.assertEqual(self.preparer.prepare(self.arguments())["multi_market"],
                         {"signal_instruments": [], "opening_requires": "own_market"})

    def test_a_multi_market_declaration_that_does_not_fit_is_refused(self) -> None:
        self.two_markets()
        for declaration in ({"opening_requires": "sometimes"}, {"signal_instrument_parameters": "signal_instrument_id"},
                            {"signal_instrument_parameters": ["no_such_parameter"]},
                            {"signal_instrument_parameters": ["period"]},            # not an instrument
                            {"signal_instrument_parameters": ["signal_instrument_id", "instrument_id"]},  # nothing left to trade
                            {"future_rule": True}, "all_markets"):
            with self.subTest(declaration=declaration):
                self.manifest({"multi_market": declaration})
                self.refused("strategy_contract_unsupported")
        # A signal market that is not a market of the configuration never gets that far: building the
        # record already refuses a strategy instrument the selected venue's markets do not contain.
        self.two_markets(signal_instrument_id="SOLUSDT-PERP.BINANCE")
        self.manifest({"multi_market": {"signal_instrument_parameters": ["signal_instrument_id"]}})
        self.refused("configuration_invalid")

    def test_invalid_preset_is_a_configuration_error(self) -> None:
        (self.package / "configs" / "default.json").write_text("{")
        self.refused("configuration_invalid")

    def preset(self, **venue_changes) -> None:
        preset = json.loads(json.dumps(PRESET))
        preset["backtest"]["venues"]["BINANCE"].update(venue_changes)
        bar_type = venue_changes.pop("bar_type", None)
        if bar_type:
            preset["backtest"]["markets"][0]["bar_type"] = bar_type
            preset["strategy"]["bar_type"] = bar_type
            preset["backtest"]["venues"]["BINANCE"].pop("bar_type")
        (self.package / "configs" / "default.json").write_text(json.dumps(preset))

    def test_the_execution_plan_is_frozen_with_the_spec(self) -> None:
        """P19 / Q5: what the instance really runs with, shown before confirming."""
        plan = self.preparer.prepare(self.arguments())["plan"]
        self.assertEqual((plan["venue"], plan["account_type"], plan["oms_type"], plan["position_mode_required"]),
                         ("BINANCE", "USDT_FUTURES", "NETTING", "one_way"))
        self.assertEqual(plan["instruments"], [{"instrument_id": "BTCUSDT-PERP.BINANCE",
                                                "bar_types": ["BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"],
                                                "leverage": 2.0, "leverage_control": "set_and_verify"}])
        self.assertEqual(plan["notices"], [])

    def test_coinbase_demo_prepare_is_refused_before_listing_or_credentials(self):
        self.preparer.venue = "COINBASE_INTL"
        self.preparer.mode = "demo"
        error = self.refused("venue_capability_insufficient", venue="COINBASE_INTL", mode="demo",
                             resolved_configuration={"preset":"default", "venue":"COINBASE_INTL", "workspace_plan":None})
        self.assertEqual(error.parameters["capability"], "demo_environment")
        self.assertEqual(self.listing_fetches, 0)

    def test_aster_direct_prepare_is_refused_without_listing_or_credentials(self):
        self.preparer.venue = "ASTER"
        self.preparer.mode = "demo"
        error = self.refused("venue_capability_insufficient", venue="ASTER", mode="demo",
                             resolved_configuration={"preset": "default", "venue": "ASTER", "workspace_plan": None})
        self.assertEqual(error.parameters["capability"], "demo_environment")
        self.assertEqual(self.listing_fetches, 0)

    def test_upbit_and_bithumb_demo_say_there_is_no_demo_before_asking_for_credentials(self):
        """V4.1 UP-18: Upbit demo was refused as credentials_missing naming UPBIT_DEMO_API_KEY."""
        for venue in ("UPBIT", "BITHUMB"):
            with self.subTest(venue=venue):
                self.preparer.venue = venue
                self.preparer.mode = "demo"
                error = self.refused("venue_capability_insufficient", venue=venue, mode="demo",
                                     resolved_configuration={"preset": "default", "venue": venue, "workspace_plan": None})
                self.assertEqual(error.parameters, {"venue": venue, "capability": "demo_environment", "mode": "demo"})
                self.assertEqual(error.detail, f"{venue} has no demo environment")
        self.assertEqual(self.listing_fetches, 0)

    def test_binance_margin_perpetuals_are_refused(self) -> None:
        """Q3 (a). A cash account is a spot account and is allowed."""
        self.preset(account_type="MARGIN")
        self.assertEqual(self.refused("venue_capability_insufficient").parameters["capability"], "account_type")

    def test_the_mode_travels_with_the_refusal_and_unverified_order_lookup_is_only_a_notice(self) -> None:
        from algorover.trading_engine.prepare import execution_plan
        from algorover.venues.capabilities import capabilities

        self.preset(account_type="MARGIN")
        self.assertEqual(self.refused("venue_capability_insufficient").parameters["mode"], self.preparer.mode)
        record = {"venues": [{"account_type": "USDT_FUTURES", "oms_type": "NETTING"}], "strategy": {"parameters": {}},
                  "markets": [{"instrument_id": "BTC_USDT-PERP.GATEIO", "bar_type": "BTC_USDT-PERP.GATEIO-1-HOUR-LAST-EXTERNAL"}]}
        contract = {"resume": "none", "adopt_external_position": False}
        for venue, expected in (("GATEIO", capabilities("GATEIO").order_lookup == "unverified"), ("UNMEASURED", True), ("BINANCE", False)):
            plan = execution_plan(venue, "live", record, contract, "exchange_account_total_at_start_v1")
            self.assertEqual("order_lookup_unverified" in [notice["code"] for notice in plan["notices"]], expected, venue)

    def test_verified_lighter_has_no_unverified_order_lookup_notice(self) -> None:
        """Once order lookup and fill recovery are registered as tested, both environments drop the unverified notice and keep the account leverage notice."""
        from algorover.trading_engine.prepare import execution_plan

        record = {
            "venues": [{"account_type": "MARGIN", "oms_type": "NETTING"}],
            "strategy": {"parameters": {}},
            "markets": [{"instrument_id": "BTC-PERP.LIGHTER",
                         "bar_type": "BTC-PERP.LIGHTER-1-HOUR-LAST-EXTERNAL"}],
        }
        contract = {"resume": "none", "adopt_external_position": False}
        for mode in ("demo", "live"):
            with self.subTest(mode=mode):
                plan = execution_plan("LIGHTER", mode, record, contract, "exchange_account_total_at_start_v1")
                notices = [notice["code"] for notice in plan["notices"]]
                self.assertNotIn("order_lookup_unverified", notices)
                self.assertIn("leverage_venue_account", notices)

    def test_a_cash_account_runs_at_1x_and_explains_an_order_multiplier_above_1(self) -> None:
        """V4.1 UP-04: netting_dca_test on Upbit froze 10x and told the user leverage follows the account."""
        from algorover.trading_engine.prepare import execution_plan

        def plan(venue, account_type, multiplier):
            record = {"venues": [{"account_type": account_type, "oms_type": "NETTING", "default_leverage": 1.0}],
                      "strategy": {"parameters": {} if multiplier is None else {"leverage": multiplier}},
                      "markets": [{"instrument_id": f"BTC-USDT.{venue}", "bar_type": f"BTC-USDT.{venue}-1-MINUTE-LAST-INTERNAL"}]}
            return execution_plan(venue, "live", record, {"resume": "none", "adopt_external_position": False},
                                  "exchange_account_total_at_start_v1")

        upbit = plan("UPBIT", "CASH", 10.0)
        self.assertEqual([(item["leverage"], item["leverage_control"]) for item in upbit["instruments"]], [(1.0, "cash")])
        codes = [notice["code"] for notice in upbit["notices"]]
        self.assertNotIn("leverage_venue_account", codes)
        self.assertIn({"code": "cash_account_order_multiplier", "parameters": {"venue": "UPBIT", "multiplier": 10.0}},
                      upbit["notices"])
        for multiplier in (None, 1.0, 0.5):
            with self.subTest(multiplier=multiplier):
                codes = [notice["code"] for notice in plan("BITHUMB", "CASH", multiplier)["notices"]]
                self.assertNotIn("cash_account_order_multiplier", codes)
                self.assertNotIn("leverage_venue_account", codes)
        # A broker preset says CASH for its backtest; the run uses the adapter's MARGIN account.
        alpaca = plan("ALPACA", "CASH", 2.0)
        self.assertEqual(alpaca["account_type"], "MARGIN")
        self.assertNotIn("cash_account_order_multiplier", [notice["code"] for notice in alpaca["notices"]])

    def test_bars_the_venue_does_not_stream_are_refused_before_confirming(self) -> None:
        """A missing interval is prepared when a finer streamed candle divides it, and refused when none does."""
        two_minute = "BTCUSDT-PERP.BINANCE-2-MINUTE-LAST-EXTERNAL"
        self.preset(bar_type=two_minute)
        plan = self.preparer.prepare(self.arguments())["plan"]
        self.assertEqual(plan["instruments"][0]["bar_types"], [two_minute])

        ninety_seconds = "BTCUSDT-PERP.BINANCE-90-SECOND-LAST-EXTERNAL"
        self.preset(bar_type=ninety_seconds)
        error = self.refused("venue_capability_insufficient")
        self.assertEqual((error.parameters["capability"], error.parameters["bar_type"]),
                         ("bars", ninety_seconds))

    def test_the_summary_names_the_saved_configuration_beside_its_base_preset(self) -> None:
        plan = {"configuration": "api-1445-binance", "configuration_revision": 1, "configuration_sha256": "c" * 64,
                "settings": {"starting_balances": {"BINANCE": 1000.0}, "leverages": {"BINANCE": 2.0},
                             "maker_fee_bps": {"BINANCE": None}, "taker_fee_bps": {"BINANCE": None}}}
        configuration = {"preset": "default", "venue": "BINANCE", "workspace_plan": plan}
        spec = self.preparer.prepare(self.arguments(resolved_configuration=configuration))
        self.assertEqual(spec["summary"]["configuration"], {"name": "api-1445-binance", "revision": 1})
        self.assertEqual(spec["summary"]["preset"], "default")
        self.assertEqual(spec["record"]["configuration"]["name"], "api-1445-binance")
        self.assertIsNone(self.preparer.prepare(self.arguments())["summary"]["configuration"])

    def test_strategy_parameters_come_only_from_the_installed_package(self) -> None:
        """ADR 0016: a parameter change is a custom strategy revision, never a per-deployment override."""
        configuration = {"preset": "default", "venue": "BINANCE", "workspace_plan": None,
                         "strategy_overrides": {"period": 21}}
        spec = self.preparer.prepare(self.arguments(resolved_configuration=configuration))
        self.assertEqual(spec["record"]["strategy"]["parameters"]["period"], 14)
        # The confirmation names the strategy, not only its slug.
        self.assertEqual(spec["summary"]["display_name"], f"{SLUG} {spec['summary']['version']}")

    def test_bitget_hedging_is_not_refused_before_the_account_is_read(self) -> None:
        from algorover.trading_engine.prepare import check_venue_support

        record = {
            "venues": [{"account_type": "MARGIN", "oms_type": "HEDGING"}],
            "markets": [{"instrument_id": "BTCUSDT-USDT-FUTURES.BITGET",
                         "bar_type": "BTCUSDT-USDT-FUTURES.BITGET-1-MINUTE-LAST-EXTERNAL"}],
        }
        check_venue_support("BITGET", "demo", record)

    def test_a_hedge_account_is_refused_when_the_strategy_is_netting(self) -> None:
        from algorover.venues.position_mode import PositionModeReading

        self.preparer._position_mode_reader = lambda *_args: PositionModeReading("hedge", "account")
        with self.assertRaises(ProtocolError) as caught:
            self.preparer._account_position_mode({"venues": [{"oms_type": "NETTING"}]})
        self.assertEqual(caught.exception.code, "position_mode_mismatch")
        self.assertFalse(caught.exception.retry_safe)
        self.assertEqual(caught.exception.parameters["required"], "one_way")
        self.assertEqual(caught.exception.parameters["actual"], "hedge")

    def test_an_unreadable_position_mode_can_be_retried(self) -> None:
        from algorover.venues.position_mode import PositionModeUnread

        def reader(*_args):
            raise PositionModeUnread("posMode")

        self.preparer._position_mode_reader = reader
        with self.assertRaises(ProtocolError) as caught:
            self.preparer._account_position_mode({"venues": [{"oms_type": "NETTING"}]})
        self.assertEqual(caught.exception.code, "position_mode_unreadable")
        self.assertTrue(caught.exception.retry_safe)

    def test_a_refused_position_mode_read_reports_the_reason_and_its_retry_rule(self) -> None:
        from algorover.venues.position_mode import PositionModeUnread

        cases = {"position_mode_permission_denied": False, "position_mode_account_unsupported": False,
                 "position_mode_account_switching": True}
        for code, retry_safe in cases.items():
            def reader(*_args, failure=code):
                raise PositionModeUnread("bitget_error_1", failure)

            self.preparer._position_mode_reader = reader
            with self.subTest(code), self.assertRaises(ProtocolError) as caught:
                self.preparer._account_position_mode({"venues": [{"oms_type": "HEDGING"}]})
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(caught.exception.retry_safe, retry_safe)
            self.assertEqual(caught.exception.parameters["detail"], "bitget_error_1")

    def test_an_unqueryable_venue_does_not_fail_prepare(self) -> None:
        from algorover.venues.position_mode import PositionModeReading

        self.preparer._position_mode_reader = lambda *_args: PositionModeReading(None, "unqueryable")
        reading = self.preparer._account_position_mode({"venues": [{"oms_type": "HEDGING"}]})
        self.assertEqual(reading.source, "unqueryable")

    def test_a_session_dependent_strategy_is_not_refused_on_a_crypto_venue(self) -> None:
        """Stock tokens and stock contracts trade 24 hours on every crypto venue."""
        from algorover.trading_engine.prepare import check_venue_support
        from algorover.venues.capabilities import known_gaps
        from algorover_core.venue_catalog import CATALOG

        # Venues without an execution client are closed for every strategy, not for its sessions.
        backtest_only = {gap.venue for gap in known_gaps() if gap.mode == "any"}
        for profile in CATALOG.values():
            if profile.asset_class != "crypto" or profile.venue in backtest_only:
                continue
            if profile.allowed_quotes and "USDT" not in profile.allowed_quotes:
                continue
            instrument = profile.instrument_id("PLTR", "USDT")
            with self.subTest(venue=profile.venue):
                check_venue_support(
                    profile.venue, "live",
                    {"venues": [{"account_type": profile.account_type, "oms_type": "NETTING"}],
                     "markets": [{"instrument_id": instrument,
                                  "bar_type": f"{instrument}-1-HOUR-LAST-EXTERNAL"}]},
                    {"session_dependent": True},
                )

    def test_a_session_dependent_strategy_is_not_refused_on_a_broker(self) -> None:
        from algorover.trading_engine.prepare import check_venue_support

        check_venue_support(
            "ALPACA", "demo",
            {"venues": [{"account_type": "CASH"}],
             "markets": [{"instrument_id": "SPY:ARCA.ALPACA",
                          "bar_type": "SPY:ARCA.ALPACA-1-DAY-LAST-EXTERNAL"}]},
            {"session_dependent": True},
        )

    def test_bybit_refuses_a_strategy_that_submits_a_trailing_stop_market(self) -> None:
        """The order type is rejected by the adapter before any request, so prepare stops first."""
        from algorover.trading_engine.prepare import check_venue_support

        record = {"venues": [{"account_type": "MARGIN", "oms_type": "NETTING"}],
                  "markets": [{"instrument_id": "BTCUSDT-LINEAR.BYBIT",
                               "bar_type": "BTCUSDT-LINEAR.BYBIT-4-HOUR-LAST-EXTERNAL"}]}
        manifest = {"required_order_types": ["TRAILING_STOP_MARKET"]}
        with self.assertRaises(ProtocolError) as caught:
            check_venue_support("BYBIT", "demo", record, manifest)
        error = caught.exception
        self.assertEqual(error.code, "venue_capability_insufficient")
        self.assertEqual(error.parameters["capability"], "order_type")
        self.assertEqual(error.parameters["order_type"], "TRAILING_STOP_MARKET")
        self.assertEqual(error.parameters["mode"], "demo")
        check_venue_support("BINANCE", "demo", {
            "venues": [{"account_type": "USDT_FUTURES", "oms_type": "NETTING"}],
            "markets": [{"instrument_id": "BTCUSDT-PERP.BINANCE",
                         "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"}],
        }, manifest)

    def test_upbit_spot_refuses_a_strategy_whose_manifest_requires_shorting(self) -> None:
        """V4.1: three flip strategies declaring shorting_required were prepared on Upbit's cash spot account."""
        from algorover.trading_engine.prepare import check_venue_support

        record = {"venues": [{"account_type": "CASH", "oms_type": "NETTING"}],
                  "markets": [{"instrument_id": "SOL-USDT.UPBIT",
                               "bar_type": "SOL-USDT.UPBIT-4-HOUR-LAST-EXTERNAL"}]}
        manifest = {"execution_profile": {"shorting_required": True, "shorting_supported": True}}
        with self.assertRaises(ProtocolError) as caught:
            check_venue_support("UPBIT", "live", record, manifest)
        self.assertEqual(caught.exception.code, "venue_capability_insufficient")
        self.assertEqual(caught.exception.parameters,
                         {"venue": "UPBIT", "capability": "shorting", "account_type": "CASH", "mode": "live"})
        # Shorting supported but not required: the strategy runs long only on spot.
        check_venue_support("UPBIT", "live", record,
                            {"execution_profile": {"shorting_required": False, "shorting_supported": True}})

    def test_bitget_accepts_order_operations_read_from_the_strategy_source(self) -> None:
        """build_trading_record then check_venue_support, with no manifest order declaration."""
        from algorover.trading_engine.prepare import build_trading_record, check_venue_support, trading_arguments

        (self.package / "strategy.py").write_text(
            "order_list = self.order_factory.bracket(\n"
            "    instrument_id=self.config.instrument_id, order_side=side, quantity=quantity,\n"
            "    tp_price=target, sl_trigger_price=stop)\n"
            "self.submit_order_list(order_list)\n"
            "stop_order = self.order_factory.stop_market(\n"
            "    instrument_id=self.config.instrument_id, order_side=side, quantity=quantity,\n"
            "    trigger_price=stop, reduce_only=True)\n"
            "self.modify_order(stop_order, trigger_price=stop)\n",
            encoding="utf-8",
        )
        _strategy, record = build_trading_record(
            trading_arguments("demo", "BINANCE", SLUG, self.arguments()["resolved_configuration"]), "demo")
        self.assertIn("STOP_MARKET", record["execution_requirements"]["order_types"])
        self.assertEqual(record["execution_requirements"]["operations"], ["modify", "order_list"])
        check_venue_support("BITGET", "demo", record)
        check_venue_support("BINANCE", "demo", record)
        (self.package / "strategy.py").write_text(
            "order = self.order_factory.market(\n"
            "    instrument_id=self.config.instrument_id, order_side=side, quantity=quantity)\n"
            "self.submit_order(order)\n",
            encoding="utf-8",
        )
        _strategy, market_only = build_trading_record(
            trading_arguments("demo", "BINANCE", SLUG, self.arguments()["resolved_configuration"]), "demo")
        self.assertEqual(market_only["execution_requirements"]["order_types"], ["MARKET"])
        check_venue_support("BITGET", "demo", market_only)

    def test_hyperliquid_refuses_gtd_read_from_the_strategy_source(self) -> None:
        """GTD is denied before Hyperliquid builds a request. GTC and IOC are not."""
        from algorover.trading_engine.prepare import check_venue_support

        hyperliquid = {
            "venues": [{"account_type": "MARGIN", "oms_type": "NETTING"}],
            "markets": [{"instrument_id": "BTC-USD-PERP.HYPERLIQUID",
                         "bar_type": "BTC-USD-PERP.HYPERLIQUID-1-HOUR-LAST-EXTERNAL"}],
            "execution_requirements": {
                "order_types": ["LIMIT"],
                "operations": [],
                "time_in_forces": ["GTC", "GTD", "IOC"],
            },
        }
        with self.assertRaises(ProtocolError) as caught:
            check_venue_support("HYPERLIQUID", "demo", hyperliquid)
        error = caught.exception
        self.assertEqual(error.code, "venue_capability_insufficient")
        self.assertEqual(error.parameters["capability"], "time_in_force")
        self.assertEqual(error.parameters["time_in_force"], "GTD")
        self.assertIn("rejects GTD before sending the order", error.detail)
        accepted = {
            **hyperliquid,
            "execution_requirements": {
                "order_types": ["LIMIT", "MARKET"],
                "operations": [],
                "time_in_forces": ["GTC", "IOC"],
            },
        }
        check_venue_support("HYPERLIQUID", "live", accepted)
        check_venue_support("BINANCE", "demo", {
            "venues": [{"account_type": "USDT_FUTURES", "oms_type": "NETTING"}],
            "markets": [{"instrument_id": "BTCUSDT-PERP.BINANCE",
                         "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"}],
            "execution_requirements": hyperliquid["execution_requirements"],
        })

    def test_kalshi_rejects_source_order_combination_before_start(self) -> None:
        from algorover.trading_engine.prepare import check_venue_support
        from algorover.strategies.execution_requirements import execution_requirements

        # Pass the real scan result into prepare; testing only hand-built capability fields is not enough.
        record = {
            "venues": [{"account_type": "MARGIN", "oms_type": "NETTING"}],
            "markets": [],
            "execution_requirements": execution_requirements('self.order_factory.limit(reduce_only=True)'),
        }
        sources = (
            ('self.order_factory.limit(reduce_only=True)', True),
            ('self.order_factory.limit(i, side, qty, price, TimeInForce.GTC, None, False, True)', True),
            ('self.order_factory.limit(i, side, qty, price, TimeInForce.IOC, reduce_only=True)', False),
            ('self.order_factory.limit(i, side, qty, price, TimeInForce.FOK, None, False, True)', False),
            ('self.order_factory.market(reduce_only=True)', False),
        )
        for source, blocked in sources:
            with self.subTest(source=source):
                record["execution_requirements"] = execution_requirements(source)
                if blocked:
                    with self.assertRaises(ProtocolError) as caught:
                        check_venue_support("KALSHI", "demo", record)
                    self.assertEqual(caught.exception.code, "venue_capability_insufficient")
                    self.assertEqual(caught.exception.parameters["capability"], "order_combination")
                else:
                    check_venue_support("KALSHI", "demo", record)

    def test_lighter_refuses_time_in_forces_its_adapter_denies(self) -> None:
        """EP-349: prepare refuses FOK on Lighter instead of letting the first order be denied."""
        from algorover.trading_engine.prepare import check_venue_support

        lighter = {
            "venues": [{"account_type": "MARGIN", "oms_type": "NETTING"}],
            "markets": [{"instrument_id": "BTC-PERP.LIGHTER",
                         "bar_type": "BTC-PERP.LIGHTER-1-HOUR-LAST-EXTERNAL"}],
            "execution_requirements": {
                "order_types": ["LIMIT", "STOP_LIMIT"],
                "operations": [],
                "time_in_forces": ["GTC", "FOK"],
            },
        }
        with self.assertRaises(ProtocolError) as caught:
            check_venue_support("LIGHTER", "demo", lighter)
        error = caught.exception
        self.assertEqual(error.code, "venue_capability_insufficient")
        self.assertEqual(error.parameters["capability"], "time_in_force")
        self.assertEqual(error.parameters["time_in_force"], "FOK")
        self.assertIn("LIGHTER rejects FOK before sending the order", error.detail)
        check_venue_support("LIGHTER", "live", {
            **lighter,
            "execution_requirements": {**lighter["execution_requirements"], "time_in_forces": ["GTC", "IOC"]},
        })

    def test_lighter_unsupported_time_in_forces_match_the_installed_adapter(self) -> None:
        """The prepare table and lighter_order_denial_reason must deny the same time in force names."""
        from types import SimpleNamespace

        from algorover.venues.capabilities import TIME_IN_FORCE_NAMES, unsupported_time_in_forces_of
        from nautilus_trader.adapters.lighter.execution import lighter_order_denial_reason
        from nautilus_trader.model.enums import OrderType, TimeInForce

        denied = set()
        for name in TIME_IN_FORCE_NAMES:
            order = SimpleNamespace(
                order_type=OrderType.LIMIT, is_quote_quantity=False, time_in_force=TimeInForce[name],
                tif_string=lambda name=name: name,
            )
            if lighter_order_denial_reason(order) is not None:
                denied.add(name)
        self.assertEqual(denied, set(unsupported_time_in_forces_of("LIGHTER")))

    def test_a_malformed_order_type_declaration_does_not_refuse_prepare(self) -> None:
        from algorover.trading_engine.prepare import check_venue_support

        check_venue_support(
            "BYBIT", "demo",
            {"venues": [{"account_type": "MARGIN"}],
             "markets": [{"instrument_id": "BTCUSDT-LINEAR.BYBIT",
                          "bar_type": "BTCUSDT-LINEAR.BYBIT-4-HOUR-LAST-EXTERNAL"}]},
            {"required_order_types": "TRAILING_STOP_MARKET"},
        )

    def test_a_non_boolean_session_dependent_does_not_refuse_prepare(self) -> None:
        (self.package / "marketplace.json").write_text(json.dumps(
            {"slug": SLUG, "live_capabilities": {}, "session_dependent": "yes"}))
        spec = self.preparer.prepare(self.arguments())
        self.assertEqual(spec["venue"], "BINANCE")

    def test_an_unreadable_marketplace_manifest_is_refused(self) -> None:
        """P35: the market and exception checks were skipped silently."""
        (self.package / "marketplace.json").write_text("{not json")
        self.refused("configuration_invalid")

    def test_changed_package_is_imported_again(self) -> None:
        self.preparer.prepare(self.arguments())
        self.assertIn(f"strategies.{NAME}", sys.modules)
        refresh_strategy_modules(NAME, DIGEST)
        self.assertIn(f"strategies.{NAME}", sys.modules)
        refresh_strategy_modules(NAME, "sha256:" + "e" * 64)
        self.assertNotIn(f"strategies.{NAME}", sys.modules)


class BitgetAdapterBoundaryTests(unittest.TestCase):
    """The measured Bitget submit boundary is the installed client, not a separate guess."""

    def test_documented_order_types_and_list_and_modify_are_on_the_client(self) -> None:
        from nautilus_trader.adapters.bitget import execution as bitget_execution
        from nautilus_trader.live.execution_client import LiveExecutionClient
        from nautilus_trader.model.enums import OrderType

        self.assertEqual(set(bitget_execution._ORDER_TYPES), {
            OrderType.MARKET, OrderType.LIMIT, OrderType.STOP_MARKET, OrderType.STOP_LIMIT,
            OrderType.MARKET_IF_TOUCHED, OrderType.LIMIT_IF_TOUCHED,
            OrderType.TRAILING_STOP_MARKET, OrderType.TRAILING_STOP_LIMIT,
        })
        client = bitget_execution.BitgetExecutionClient
        self.assertIsNot(client._submit_order_list, LiveExecutionClient._submit_order_list)
        self.assertIsNot(client._modify_order, LiveExecutionClient._modify_order)


class HyperliquidTimeInForceBoundaryTests(unittest.TestCase):
    """The GTD denial is the installed client's gate, measured without a network client."""

    def test_gtd_is_denied_before_submit_and_gtc_and_ioc_pass(self) -> None:
        from types import SimpleNamespace

        from nautilus_trader.adapters.hyperliquid.execution import HyperliquidExecutionClient
        from nautilus_trader.model.enums import TimeInForce

        denied: list[str] = []

        def generate_order_denied(**kwargs):
            denied.append(kwargs["reason"])

        client = SimpleNamespace(
            generate_order_denied=generate_order_denied,
            _clock=SimpleNamespace(timestamp_ns=lambda: 1),
        )

        def order(time_in_force):
            return SimpleNamespace(
                time_in_force=time_in_force,
                strategy_id="S-1",
                instrument_id="BTC-USD-PERP.HYPERLIQUID",
                client_order_id="O-1",
            )

        self.assertTrue(HyperliquidExecutionClient._check_time_in_force(client, order(TimeInForce.GTC)))
        self.assertTrue(HyperliquidExecutionClient._check_time_in_force(client, order(TimeInForce.IOC)))
        self.assertFalse(HyperliquidExecutionClient._check_time_in_force(client, order(TimeInForce.GTD)))
        self.assertEqual(denied, ["UNSUPPORTED_TIME_IN_FORCE: GTD not supported by Hyperliquid"])


if __name__ == "__main__":
    unittest.main()
