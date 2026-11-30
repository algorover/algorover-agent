"""A backtest may use another venue's data than the venue the configuration runs on (PRD 4.5, AC-06)."""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

from algorover_core.runtime_operations import OwnerFailure

from algorover.cli import build_parser
from algorover.platform.paths import strategies_state_root, strategy_configurations_state_root
from algorover.services.workspace import WorkspaceService
from algorover.strategies import configuration_store, workspace
from algorover.strategies.run_record import workspace_preset
from algorover.task.arguments import workspace_argv
from algorover.venues.derivation import resolve_preset
import test_strategy_workspace as fixtures


class BacktestVenueTests(unittest.TestCase):
    def setUp(self) -> None:
        fixtures.StrategyWorkspaceTests.setUp(self)
        self.preset = fixtures.binance_preset()
        (self.strategy / "configs" / "default.json").write_text(json.dumps(self.preset), encoding="utf-8")
        active = workspace.strategy_workspace("sample")["active_configuration"]
        configuration_store.create_configuration("sample", "default", {
            "base_preset": "default", "base_config_sha256": active["base_config_sha256"],
            "target_id": "BINANCE", "settings": {
                **active["settings"], "starting_balances": {"BINANCE": 3000}, "leverages": {"BINANCE": 3},
                "maker_fee_bps": {"BINANCE": 1.5}, "taker_fee_bps": {"BINANCE": 4.0},
            },
        })
        self.saved = (strategy_configurations_state_root() / "sample" / "default.json").read_bytes()
        self.workspace = workspace.strategy_workspace("sample")
        self.plan = workspace.resolved_workspace_plan(self.workspace, period_days=30)

    def tearDown(self) -> None:
        fixtures.StrategyWorkspaceTests.tearDown(self)

    def test_the_plan_moves_to_the_backtest_venue_keeping_capital_leverage_and_dropping_the_fee_overlay(self) -> None:
        plan = workspace.plan_for_backtest_venue(self.workspace, self.plan, "gateio")
        self.assertEqual((plan["venue"], plan["target_id"], plan["run_venue"]), ("GATEIO", "GATEIO", "BINANCE"))
        settings = plan["settings"]
        self.assertEqual(settings["starting_balances"], {"GATEIO": 3000})
        self.assertEqual(settings["leverages"], {"GATEIO": self.plan["settings"]["leverages"]["BINANCE"]})
        self.assertEqual((settings["maker_fee_bps"], settings["taker_fee_bps"]), ({"GATEIO": None}, {"GATEIO": None}))
        for field in ("configuration", "configuration_revision", "configuration_sha256", "base_preset", "period_days"):
            self.assertEqual(plan[field], self.plan[field])

    def test_coinbase_switch_uses_fixed_defaults_not_source_fees(self) -> None:
        plan = workspace.plan_for_backtest_venue(self.workspace, self.plan, "COINBASE_INTL")
        self.assertEqual(plan["settings"]["maker_fee_bps"], {"COINBASE_INTL": 1.5})
        self.assertEqual(plan["settings"]["taker_fee_bps"], {"COINBASE_INTL": 3.5})
        self.assertEqual((strategy_configurations_state_root() / "sample" / "default.json").read_bytes(), self.saved)

    def test_nothing_is_written_and_the_original_plan_is_unchanged(self) -> None:
        original = json.loads(json.dumps(self.plan))
        workspace.plan_for_backtest_venue(self.workspace, self.plan, "OKX")
        self.assertEqual(self.plan, original)
        self.assertEqual((strategy_configurations_state_root() / "sample" / "default.json").read_bytes(), self.saved)

    def test_the_run_venue_itself_keeps_the_plan_and_unknown_venues_are_refused(self) -> None:
        self.assertIs(workspace.plan_for_backtest_venue(self.workspace, self.plan, "BINANCE"), self.plan)
        with self.assertRaisesRegex(ValueError, "backtest venue is unavailable: NOWHERE"):
            workspace.plan_for_backtest_venue(self.workspace, self.plan, "NOWHERE")

    def test_the_backtest_arguments_run_the_other_venues_market_with_the_configurations_capital(self) -> None:
        plan = workspace.plan_for_backtest_venue(self.workspace, self.plan, "GATEIO")
        args = build_parser().parse_args(["backtest", "sample", "--venue", "GATEIO", *workspace_argv(plan)])
        preset = workspace_preset(resolve_preset(self.preset, "GATEIO"), args)
        self.assertEqual(list(preset["backtest"]["venues"]), ["GATEIO"])
        settings = preset["backtest"]["venues"]["GATEIO"]
        self.assertEqual((settings["starting_balance"], settings["default_leverage"]),
                         (3000, self.plan["settings"]["leverages"]["BINANCE"]))
        # No fee overlay on the plan, so the venue's own fees reach the engine.
        self.assertEqual((settings["maker_fee_bps"], settings["taker_fee_bps"]), (2.0, 5.0))
        self.assertEqual(preset["backtest"]["markets"][0]["instrument_id"], "ETH_USDT-PERP.GATEIO")

    def service(self) -> WorkspaceService:
        install = SimpleNamespace(
            strategies_root=strategies_state_root, package_digest=lambda slug, version: "p" * 64,
            manifest=lambda slug: {}, identity=SimpleNamespace(current_account=lambda: "101", require_account=lambda: "101"))
        schema = {"type": "object", "additionalProperties": True}
        return WorkspaceService(install, SimpleNamespace(), {}, detail_owner=lambda arguments: {"config_schema": schema})

    def resolve(self, venue: str | None) -> dict:
        active = self.workspace["active_configuration"]
        projected = self.service().workspace_get({"strategy": "sample", "configuration": "default", "locale": "en",
                                                  "period_days": 30})
        overrides = {"workspace": {
            "configuration": "default", "revision": active["revision"], "base_config_sha256": active["base_config_sha256"],
            "workspace_digest": projected["workspace_digest"], "period_days": 30}}
        if venue is not None:
            overrides["venue"] = venue
        return self.service().resolve_configuration({
            "strategy_slug": "sample", "strategy_version": "1.0.0", "preset": "default",
            "overrides": overrides, "account_ref": "101"})["resolved_configuration"]

    def test_the_resolved_configuration_follows_the_requested_backtest_venue(self) -> None:
        resolved = self.resolve("GATEIO")
        self.assertEqual(resolved["venue"], "GATEIO")
        self.assertEqual(resolved["workspace_plan"]["venue"], "GATEIO")
        self.assertEqual(resolved["workspace_plan"]["run_venue"], "BINANCE")
        self.assertEqual(resolved["configuration"]["strategy"]["instrument_id"], "ETH_USDT-PERP.GATEIO")

    def test_without_a_requested_venue_the_run_venue_is_used(self) -> None:
        for requested in (None, "", "binance"):
            with self.subTest(requested=requested):
                resolved = self.resolve(requested)
                self.assertEqual((resolved["venue"], resolved["workspace_plan"]["venue"]), ("BINANCE", "BINANCE"))
                self.assertNotIn("run_venue", resolved["workspace_plan"])

    def test_an_unknown_backtest_venue_is_a_configuration_error(self) -> None:
        with self.assertRaises(OwnerFailure) as raised:
            self.resolve("NOWHERE")
        self.assertEqual(raised.exception.code, "configuration_invalid")


if __name__ == "__main__":
    unittest.main()
