from __future__ import annotations

import json
from types import SimpleNamespace
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from algorover.platform.paths import activate_account
from algorover.platform.paths import deactivate_account
from algorover.platform.paths import strategies_state_root
from algorover.runtime_operations import LiveRuntimeOperations
from algorover.strategies.configuration_store import ConfigurationConflictError
from algorover.strategies.configuration_store import create_configuration
from algorover.strategies.configuration_store import delete_configuration
from algorover.strategies.configuration_store import load_configuration
from algorover.strategies.configuration_store import update_configuration
from algorover.strategies.workspace_settings import UnsupportedVenueModelError
from algorover.strategies.workspace_settings import ensure_single_venue_workspace
from algorover.strategies.workspace import resolved_workspace_plan
from algorover.strategies.workspace import strategy_workspace
from algorover.strategies.workspace import update_workspace_configuration
from algorover.strategies.workspace_settings import validate_settings


def binance_preset() -> dict[str, object]:
    return {
        "strategy": {
            "instrument_id": "ETHUSDT-PERP.BINANCE",
            "bar_type": "ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
            "fast_period": 12,
        },
        "backtest": {
            "days": 365,
            "markets": [
                {
                    "instrument_id": "ETHUSDT-PERP.BINANCE",
                    "bar_type": "ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                    "venue": "BINANCE",
                    "data_type": "bars",
                },
            ],
            "venues": {
                "BINANCE": {
                    "starting_balance": 100_000,
                    "base_currency": "USDT",
                    "account_type": "USDT_FUTURES",
                    "oms_type": "NETTING",
                    "maker_fee_bps": 2,
                    "taker_fee_bps": 5,
                    "default_leverage": 5,
                },
            },
        },
    }


def okx_variant() -> dict[str, object]:
    return {
        "markets": [
            {
                "instrument_id": "ETH-USDT-SWAP.OKX",
                "bar_type": "ETH-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL",
                "venue": "OKX",
                "data_type": "bars",
            },
        ],
        "venues": {
            "OKX": {
                "starting_balance": 80_000,
                "base_currency": "USDT",
                "account_type": "MARGIN",
                "oms_type": "NETTING",
                "maker_fee_bps": 1.2,
                "taker_fee_bps": 3,
                "default_leverage": 3,
            },
        },
        "strategy": {
            "instrument_id": "ETH-USDT-SWAP.OKX",
            "bar_type": "ETH-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL",
        },
    }


class StrategyWorkspaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = tempfile.TemporaryDirectory()
        self.environment = patch.dict(os.environ, {"ALGOROVER_HOME": self.state.name}, clear=False)
        self.environment.start()
        deactivate_account()
        self.account_key = activate_account("101", "https://marketplace.example")
        self.strategy = strategies_state_root() / "sample"
        (self.strategy / "configs").mkdir(parents=True)
        (self.strategy / "marketplace.json").write_text(
            json.dumps({
                "name": "Sample strategy",
                "execution_profile": {"maximum_supported_leverage": 10},
            }),
            encoding="utf-8",
        )
        (self.strategy / "configs" / "default.json").write_text(
            json.dumps(binance_preset()),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        deactivate_account()
        self.environment.stop()
        self.state.cleanup()

    def test_projects_single_venue_targets_and_locks_package_fields(self) -> None:
        preset = binance_preset()
        preset["backtest"]["venue_variants"] = {"OKX": okx_variant()}  # type: ignore[index]
        (self.strategy / "configs" / "default.json").write_text(json.dumps(preset), encoding="utf-8")

        workspace = strategy_workspace("sample")

        self.assertEqual(workspace["strategy"], {
            "name": "sample",
            "display_name": "Sample strategy",
            "display_names": {"en": "Sample strategy"},
            "venue_model": "single_venue",
            "venue_model_supported": True,
        })
        active = workspace["active_configuration"]
        self.assertEqual(workspace["schema_version"], 1)
        self.assertEqual(resolved_workspace_plan(workspace)["schema_version"], 1)
        # Declared venues first, then the catalog venues derived from the benchmark (PRD 4.1).
        self.assertEqual([target["id"] for target in active["targets"]], ["BINANCE", "OKX", "GATEIO", "BYBIT", "BITGET", "HYPERLIQUID", "DYDX", "LIGHTER", "ASTER", "KALSHI", "COINBASE_INTL", "DERIBIT", "UPBIT"])
        self.assertEqual(active["selected_target_id"], "BINANCE")
        self.assertEqual(active["settings"]["starting_balances"], {"BINANCE": 100_000.0})
        self.assertEqual(active["settings"]["leverages"], {"BINANCE": 5.0})
        self.assertEqual(active["settings"]["maker_fee_bps"], {"BINANCE": 2})
        self.assertEqual(active["settings"]["taker_fee_bps"], {"BINANCE": 5})
        leg = active["locked"]["legs"][0]
        self.assertEqual(leg["account_type"], "USDT_FUTURES")
        self.assertEqual(leg["markets"][0]["instrument_id"], "ETHUSDT-PERP.BINANCE")
        self.assertEqual(leg["constraints"]["leverage_options"], [0.5, 1.0, 2.0, 3.0, 5.0, 20.0, 50.0, 100.0])
        ensure_single_venue_workspace(workspace)
        self.assertEqual(workspace["parameter_definitions"], [])
        self.assertEqual(workspace["strategy_parameters"]["fast_period"], 12)

    def test_projects_manifest_parameter_definitions_for_dashboard_and_ai(self) -> None:
        (self.strategy / "marketplace.json").write_text(
            json.dumps({
                "name": "Sample strategy",
                "execution_profile": {"maximum_supported_leverage": 10},
                "parameter_definitions": [{
                    "name": "stop_loss_pct",
                    "path": "strategy.stop_loss_pct",
                    "role": "strategy_private",
                    "value_source": "configs/default.json",
                    "editable": True,
                    "value_type": "number",
                    "constraints": {"exclusive_minimum": 0},
                    "description": "Percent stop from entry.",
                }],
            }),
            encoding="utf-8",
        )
        preset = binance_preset()
        preset["strategy"]["stop_loss_pct"] = 8.0
        (self.strategy / "configs" / "default.json").write_text(json.dumps(preset), encoding="utf-8")
        workspace = strategy_workspace("sample")
        self.assertEqual(workspace["parameter_definitions"][0]["path"], "strategy.stop_loss_pct")
        self.assertEqual(workspace["strategy_parameters"]["stop_loss_pct"], 8.0)

    def test_legacy_leverage_values_are_ignored_in_favor_of_package_default(self) -> None:
        (self.strategy / "marketplace.json").write_text(
            json.dumps({"execution_profile": {"maximum_supported_leverage": 5}}), encoding="utf-8",
        )
        from algorover.strategies.workspace import create_workspace_configuration

        source = strategy_workspace("sample")["active_configuration"]
        for leverage in (1, 2, 3, 5, 20, 50, 100):
            with self.subTest(leverage=leverage):
                saved = create_workspace_configuration(
                    "sample", f"leverage-{leverage}", base_configuration="default", target_id="BINANCE",
                    settings={**source["settings"], "leverages": {"BINANCE": leverage}},
                )
                self.assertEqual(resolved_workspace_plan(saved)["settings"]["leverages"], {"BINANCE": 5.0})

    def test_strategy_level_leverage_alone_stays_legacy(self) -> None:
        preset = binance_preset()
        preset["strategy"]["leverage"] = 7  # type: ignore[index]
        (self.strategy / "configs" / "default.json").write_text(json.dumps(preset), encoding="utf-8")

        workspace = strategy_workspace("sample")

        self.assertEqual(workspace["schema_version"], 1)
        self.assertIsNone(workspace["active_configuration"]["sizing"])
        self.assertEqual(
            resolved_workspace_plan(workspace)["settings"]["leverages"],
            {"BINANCE": 5.0},
        )

    def test_partial_managed_sizing_marker_is_rejected(self) -> None:
        preset = binance_preset()
        preset["strategy"].update({  # type: ignore[union-attr]
            "leverage": 5,
            "order_fraction": 0.3,
        })
        (self.strategy / "configs" / "default.json").write_text(json.dumps(preset), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "managed sizing fields are incomplete"):
            strategy_workspace("sample")

    def test_managed_leverage_is_editable_and_locked_sizing_uses_package_defaults(self) -> None:
        preset = binance_preset()
        preset["strategy"].update({  # type: ignore[union-attr]
            "initial_capital": 100_000,
            "leverage": 5,
            "order_fraction": 0.3,
            "max_total_exposure_fraction": 1.0,
        })
        (self.strategy / "configs" / "default.json").write_text(json.dumps(preset), encoding="utf-8")
        source = strategy_workspace("sample")

        self.assertEqual(source["schema_version"], 2)
        self.assertEqual(source["active_configuration"]["sizing"]["method"], "capital_fraction")
        self.assertEqual(source["active_configuration"]["settings"]["order_fraction"], 0.3)
        self.assertEqual(source["active_configuration"]["settings"]["max_equivalent_leverage"], 5.0)
        self.assertEqual(
            source["active_configuration"]["targets"][0]["legs"][0]["constraints"]["leverage_options"],
            [0.5, 1.0, 2.0, 3.0, 5.0],
        )

        from algorover.strategies.workspace import create_workspace_configuration

        settings = {**source["active_configuration"]["settings"], "leverages": {"BINANCE": 3}}
        saved = create_workspace_configuration(
            "sample",
            "managed",
            base_configuration="default",
            target_id="BINANCE",
            settings=settings,
        )
        plan = resolved_workspace_plan(saved)
        self.assertEqual(plan["schema_version"], 2)
        self.assertEqual(plan["settings"]["leverages"], {"BINANCE": 3.0})
        self.assertEqual(plan["settings"]["order_fraction"], 0.3)
        self.assertEqual(plan["settings"]["max_equivalent_leverage"], 5.0)

        legacy_settings = {
            key: value
            for key, value in source["active_configuration"]["settings"].items()
            if key not in {"order_fraction", "max_total_exposure_fraction", "max_equivalent_leverage"}
        }
        create_configuration("sample", "legacy-managed", {
            "base_preset": "default",
            "base_config_sha256": source["active_configuration"]["base_config_sha256"],
            "target_id": "BINANCE",
            "settings": legacy_settings,
        })
        migrated = strategy_workspace("sample", "legacy-managed")["active_configuration"]["settings"]
        self.assertEqual(migrated["order_fraction"], 0.3)
        self.assertEqual(migrated["max_total_exposure_fraction"], 1.0)
        self.assertEqual(migrated["max_equivalent_leverage"], 5.0)

        with self.assertRaisesRegex(ValueError, "leverage is not supported"):
            create_workspace_configuration(
                "sample", "too-much-leverage", base_configuration="default", target_id="BINANCE",
                settings={**settings, "leverages": {"BINANCE": 20}},
            )
        self.assertIsNone(load_configuration("sample", "too-much-leverage"))

    def test_managed_order_leverage_does_not_follow_venue_default(self) -> None:
        import argparse

        from algorover.strategies.run_record import workspace_preset

        def apply(preset: dict[str, object]) -> dict[str, object]:
            (self.strategy / "configs" / "default.json").write_text(json.dumps(preset), encoding="utf-8")
            plan = resolved_workspace_plan(strategy_workspace("sample"))
            settings = plan["settings"]
            leg = next(iter(settings["leverages"]))
            return workspace_preset(preset, argparse.Namespace(
                workspace_configuration=plan["configuration"],
                starting_balance=settings["starting_balances"][leg],
                leverage=settings["leverages"][leg],
                maker_fee_bps=settings["maker_fee_bps"][leg],
                taker_fee_bps=settings["taker_fee_bps"][leg],
                order_fraction=settings.get("order_fraction"),
                max_total_exposure_fraction=settings.get("max_total_exposure_fraction"),
                max_equivalent_leverage=settings.get("max_equivalent_leverage"),
            ))

        preset = binance_preset()
        venue = preset["backtest"]["venues"]["BINANCE"]  # type: ignore[index]
        del venue["default_leverage"]
        preset["strategy"].update({  # type: ignore[union-attr]
            "initial_capital": 100_000,
            "leverage": 3,
            "order_fraction": 0.3,
            "max_total_exposure_fraction": 1.0,
        })
        (self.strategy / "configs" / "default.json").write_text(json.dumps(preset), encoding="utf-8")
        self.assertEqual(
            strategy_workspace("sample")["active_configuration"]["settings"]["leverages"],
            {"BINANCE": 3.0},
        )
        applied = apply(preset)
        self.assertEqual(applied["strategy"]["leverage"], 3.0)
        self.assertNotIn("default_leverage", applied["backtest"]["venues"]["BINANCE"])

        venue["default_leverage"] = 10
        preset["strategy"]["leverage"] = 1  # type: ignore[index]
        (self.strategy / "configs" / "default.json").write_text(json.dumps(preset), encoding="utf-8")
        self.assertEqual(
            strategy_workspace("sample")["active_configuration"]["settings"]["leverages"],
            {"BINANCE": 1.0},
        )
        applied = apply(preset)
        self.assertEqual(applied["strategy"]["leverage"], 1.0)
        self.assertEqual(applied["backtest"]["venues"]["BINANCE"]["default_leverage"], 10)

    def test_managed_backtest_capital_uses_strategy_value_not_venue_balance(self) -> None:
        import argparse

        from algorover.strategies.run_record import workspace_preset

        preset = binance_preset()
        preset["backtest"]["venues"]["BINANCE"]["starting_balance"] = 10_000  # type: ignore[index]
        preset["strategy"].update({  # type: ignore[union-attr]
            "initial_capital": 100_000,
            "leverage": 1,
            "order_fraction": 0.3,
            "max_total_exposure_fraction": 1.0,
        })
        (self.strategy / "configs" / "default.json").write_text(json.dumps(preset), encoding="utf-8")
        settings = strategy_workspace("sample")["active_configuration"]["settings"]
        self.assertEqual(settings["starting_balances"], {"BINANCE": 100_000.0})

        plan = resolved_workspace_plan(strategy_workspace("sample"))
        leg = next(iter(plan["settings"]["starting_balances"]))
        applied = workspace_preset(preset, argparse.Namespace(
            workspace_configuration=plan["configuration"],
            starting_balance=plan["settings"]["starting_balances"][leg],
            leverage=plan["settings"]["leverages"][leg],
            maker_fee_bps=plan["settings"]["maker_fee_bps"][leg],
            taker_fee_bps=plan["settings"]["taker_fee_bps"][leg],
            order_fraction=plan["settings"].get("order_fraction"),
            max_total_exposure_fraction=plan["settings"].get("max_total_exposure_fraction"),
            max_equivalent_leverage=plan["settings"].get("max_equivalent_leverage"),
        ))
        self.assertEqual(applied["strategy"]["initial_capital"], 100_000.0)
        self.assertEqual(applied["backtest"]["venues"]["BINANCE"]["starting_balance"], 100_000.0)

        untouched = workspace_preset(preset, argparse.Namespace(workspace_configuration="default"))
        self.assertEqual(untouched["strategy"]["initial_capital"], 100_000)
        self.assertEqual(untouched["backtest"]["venues"]["BINANCE"]["starting_balance"], 10_000)

    def test_max_equivalent_leverage_defaults_to_leverage_and_stays_independent(self) -> None:
        from algorover.strategies.workspace import create_workspace_configuration

        preset = binance_preset()
        preset["strategy"].update({  # type: ignore[union-attr]
            "initial_capital": 100_000,
            "leverage": 5,
            "order_fraction": 0.3,
            "max_total_exposure_fraction": 1.0,
            "max_equivalent_leverage": 2.5,
        })
        (self.strategy / "configs" / "default.json").write_text(json.dumps(preset), encoding="utf-8")
        source = strategy_workspace("sample")
        self.assertEqual(source["active_configuration"]["settings"]["max_equivalent_leverage"], 2.5)

        saved = create_workspace_configuration(
            "sample",
            "capped",
            base_configuration="default",
            target_id="BINANCE",
            settings={
                **source["active_configuration"]["settings"],
                "leverages": {"BINANCE": 3},
                "max_equivalent_leverage": 2,
            },
        )
        plan = resolved_workspace_plan(saved)
        self.assertEqual(plan["settings"]["leverages"], {"BINANCE": 3.0})
        self.assertEqual(plan["settings"]["max_equivalent_leverage"], 2.0)

        with self.assertRaisesRegex(ValueError, "max_equivalent_leverage must be greater than 0"):
            create_workspace_configuration(
                "sample",
                "zero-cap",
                base_configuration="default",
                target_id="BINANCE",
                settings={**source["active_configuration"]["settings"], "max_equivalent_leverage": 0},
            )

    def test_a_rejected_setting_names_its_field_and_limits_for_the_page(self) -> None:
        from algorover_core.runtime_operations import OwnerFailure

        from algorover.services.workspace import WorkspaceService
        from algorover.strategies.workspace_settings import SettingRejected
        from algorover.strategies.workspace import create_workspace_configuration

        source = strategy_workspace("sample")
        settings = source["active_configuration"]["settings"]
        target = source["active_configuration"]["selected_target_id"]
        leg = next(iter(settings["starting_balances"]))
        with self.assertRaises(SettingRejected) as rejected:
            create_workspace_configuration("sample", "zero-balance", base_configuration="default", target_id=target,
                                           settings={**settings, "starting_balances": {leg: 0}})
        self.assertEqual(rejected.exception.parameters(), {
            "field": "starting_balances", "reason": "range", "minimum": 1.0, "maximum": 1_000_000_000_000.0,
            "minimum_exclusive": False,
        })

        service = WorkspaceService(SimpleNamespace(identity=SimpleNamespace(require_account=lambda: None)), None, {})
        with self.assertRaises(OwnerFailure) as failure:
            service.workspace_save({"strategy": "sample", "configuration": "zero-balance", "base_configuration": "default",
                                    "expected_revision": None, "target_id": target,
                                    "settings": {**settings, "starting_balances": {leg: 0}}})
        self.assertEqual(failure.exception.code, "invalid_product_input")
        self.assertEqual(failure.exception.parameters["field"], "starting_balances")
        self.assertEqual(failure.exception.parameters["reason"], "range")

    def test_rebases_saved_legacy_settings_after_managed_schema_upgrade(self) -> None:
        source = strategy_workspace("sample")["active_configuration"]
        create_configuration("sample", "legacy-upgrade", {
            "base_preset": "default",
            "base_config_sha256": source["base_config_sha256"],
            "target_id": "BINANCE",
            "settings": {**source["settings"], "leverages": {"BINANCE": 20}},
        })
        preset = binance_preset()
        preset["strategy"].update({  # type: ignore[union-attr]
            "initial_capital": 100_000,
            "leverage": 5,
            "order_fraction": 0.3,
            "max_total_exposure_fraction": 1.0,
        })
        (self.strategy / "configs" / "default.json").write_text(json.dumps(preset), encoding="utf-8")

        upgraded = strategy_workspace("sample", "legacy-upgrade")
        active = upgraded["active_configuration"]
        self.assertEqual(upgraded["schema_version"], 2)
        self.assertTrue(active["stale"])
        self.assertEqual(active["settings"]["leverages"], {"BINANCE": 5.0})
        self.assertEqual(active["settings"]["order_fraction"], 0.3)
        self.assertEqual(active["settings"]["max_total_exposure_fraction"], 1.0)
        self.assertEqual(active["settings"]["max_equivalent_leverage"], 5.0)

        with self.assertRaisesRegex(ValueError, "leverage is not supported"):
            update_workspace_configuration(
                "sample", "legacy-upgrade", expected_revision=active["revision"],
                target_id=active["selected_target_id"], settings={**active["settings"], "leverages": {"BINANCE": 20}},
            )
        self.assertEqual(load_configuration("sample", "legacy-upgrade")["revision"], 1)

    def test_retains_package_leverage_when_legacy_saved_value_is_present(self) -> None:
        source = strategy_workspace("sample")["active_configuration"]
        for leverage in (10, 25, 125):
            with self.subTest(leverage=leverage):
                create_configuration("sample", f"legacy-{leverage}", {
                    "base_preset": "default", "base_config_sha256": source["base_config_sha256"],
                    "target_id": "BINANCE",
                    "settings": {**source["settings"], "leverages": {"BINANCE": leverage}},
                })
                saved = strategy_workspace("sample", f"legacy-{leverage}")
                self.assertEqual(resolved_workspace_plan(saved)["settings"]["leverages"], {"BINANCE": 5.0})
        preset = binance_preset()
        preset["backtest"]["venues"]["BINANCE"]["default_leverage"] = 10
        (self.strategy / "configs" / "default.json").write_text(json.dumps(preset), encoding="utf-8")
        self.assertEqual(resolved_workspace_plan(strategy_workspace("sample"))["settings"]["leverages"], {"BINANCE": 10})

    def test_defaults_missing_or_null_fees_without_overriding_explicit_values(self) -> None:
        preset = binance_preset()
        venue = preset["backtest"]["venues"]["BINANCE"]  # type: ignore[index]
        venue.pop("maker_fee_bps")
        venue["taker_fee_bps"] = None
        (self.strategy / "configs" / "default.json").write_text(json.dumps(preset), encoding="utf-8")

        workspace = strategy_workspace("sample")

        active = workspace["active_configuration"]
        self.assertEqual(active["settings"]["maker_fee_bps"], {"BINANCE": 2.0})
        self.assertEqual(active["settings"]["taker_fee_bps"], {"BINANCE": 5.0})
        self.assertEqual(active["targets"][0]["legs"][0]["defaults"]["maker_fee_bps"], 2.0)
        self.assertEqual(active["targets"][0]["legs"][0]["defaults"]["taker_fee_bps"], 5.0)
        self.assertEqual(resolved_workspace_plan(workspace)["settings"]["maker_fee_bps"], {"BINANCE": 2.0})
        self.assertEqual(resolved_workspace_plan(workspace)["settings"]["taker_fee_bps"], {"BINANCE": 5.0})

        venue["maker_fee_bps"] = 0
        venue["taker_fee_bps"] = 7
        (self.strategy / "configs" / "default.json").write_text(json.dumps(preset), encoding="utf-8")
        explicit = strategy_workspace("sample")["active_configuration"]
        self.assertEqual(explicit["settings"]["maker_fee_bps"], {"BINANCE": 0})
        self.assertEqual(explicit["settings"]["taker_fee_bps"], {"BINANCE": 7})

    def test_normalizes_legacy_null_fee_overlay_to_target_defaults(self) -> None:
        source = strategy_workspace("sample")["active_configuration"]
        settings = {field: dict(values) for field, values in source["settings"].items()}
        settings["maker_fee_bps"]["BINANCE"] = None
        settings["taker_fee_bps"]["BINANCE"] = None
        create_configuration("sample", "legacy-null", {
            "base_preset": "default",
            "base_config_sha256": source["base_config_sha256"],
            "target_id": "BINANCE",
            "settings": settings,
        })

        projected = strategy_workspace("sample", "legacy-null")["active_configuration"]

        self.assertEqual(projected["settings"]["maker_fee_bps"], {"BINANCE": 2})
        self.assertEqual(projected["settings"]["taker_fee_bps"], {"BINANCE": 5})

    def test_coinbase_fixed_fees_survive_saved_workspace_and_explicit_override(self) -> None:
        from algorover.strategies.workspace import create_workspace_configuration
        source = strategy_workspace("sample")["active_configuration"]
        target = next(item for item in source["targets"] if item["id"] == "COINBASE_INTL")
        defaults = target["legs"][0]["defaults"]
        settings = {key: {"COINBASE_INTL": defaults[field]} for key, field in
                    (("starting_balances", "starting_balance"), ("leverages", "leverage"),
                     ("maker_fee_bps", "maker_fee_bps"), ("taker_fee_bps", "taker_fee_bps"))}
        saved = create_workspace_configuration("sample", "coinbase", base_configuration="default",
                                                target_id="COINBASE_INTL", settings=settings)
        projected = resolved_workspace_plan(saved)["settings"]
        self.assertEqual(projected["maker_fee_bps"]["COINBASE_INTL"], 1.5)
        self.assertEqual(projected["taker_fee_bps"]["COINBASE_INTL"], 3.5)
        settings["maker_fee_bps"]["COINBASE_INTL"] = 0.0
        settings["taker_fee_bps"]["COINBASE_INTL"] = 6.0
        saved = create_workspace_configuration("sample", "coinbase-explicit", base_configuration="default",
                                                target_id="COINBASE_INTL", settings=settings)
        self.assertEqual(resolved_workspace_plan(saved)["settings"]["taker_fee_bps"], {"COINBASE_INTL": 6.0})
        self.assertEqual(resolved_workspace_plan(saved)["settings"]["maker_fee_bps"], {"COINBASE_INTL": 0.0})
        # An old configuration keeps its original file; only at read time is a null value interpreted as the new fixed default.
        settings["maker_fee_bps"]["COINBASE_INTL"] = None
        settings["taker_fee_bps"]["COINBASE_INTL"] = None
        create_configuration("sample", "coinbase-legacy", {
            "base_preset": "default", "base_config_sha256": source["base_config_sha256"],
            "target_id": "COINBASE_INTL", "settings": settings,
        })
        from algorover.platform.paths import strategy_configurations_state_root
        path = strategy_configurations_state_root() / "sample" / "coinbase-legacy.json"
        before = path.read_bytes()
        legacy = resolved_workspace_plan(strategy_workspace("sample", "coinbase-legacy"))["settings"]
        self.assertEqual(legacy["maker_fee_bps"], {"COINBASE_INTL": 1.5})
        self.assertEqual(legacy["taker_fee_bps"], {"COINBASE_INTL": 3.5})
        self.assertEqual(path.read_bytes(), before)

    def test_rejects_locked_or_partial_settings(self) -> None:
        workspace = strategy_workspace("sample")
        target = workspace["active_configuration"]["targets"][0]
        settings = workspace["active_configuration"]["settings"]
        with self.assertRaisesRegex(ValueError, "settings fields"):
            validate_settings({**settings, "markets": []}, target)
        with self.assertRaisesRegex(ValueError, "cover exactly"):
            validate_settings({**settings, "leverages": {}}, target)
        with self.assertRaisesRegex(ValueError, "not supported"):
            validate_settings({**settings, "leverages": {"BINANCE": 7}}, target)

    def test_account_override_follows_an_explicit_package_update_without_stale_review(self) -> None:
        source = strategy_workspace("sample")["active_configuration"]
        created = create_configuration("sample", "default", {
            "base_preset": "default",
            "base_config_sha256": source["base_config_sha256"],
            "target_id": "BINANCE",
            "settings": source["settings"],
        })
        self.assertEqual(created["revision"], 1)
        self.assertFalse(strategy_workspace("sample")["active_configuration"]["stale"])

        preset = binance_preset()
        preset["strategy"]["fast_period"] = 20  # type: ignore[index]
        (self.strategy / "configs" / "default.json").write_text(json.dumps(preset), encoding="utf-8")
        updated = strategy_workspace("sample")
        self.assertFalse(updated["active_configuration"]["stale"])
        self.assertNotEqual(
            updated["active_configuration"]["base_config_sha256"],
            source["base_config_sha256"],
        )
        self.assertEqual(resolved_workspace_plan(updated)["configuration_revision"], 1)

    def test_runtime_workspace_get_projects_an_updated_package_without_stale_review(self) -> None:
        source = strategy_workspace("sample")["active_configuration"]
        create_configuration("sample", "default", {
            "base_preset": "default",
            "base_config_sha256": source["base_config_sha256"],
            "target_id": "BINANCE",
            "settings": source["settings"],
        })
        preset = binance_preset()
        preset["strategy"].update({  # type: ignore[union-attr]
            "initial_capital": 100_000,
            "leverage": 5,
            "order_fraction": 0.3,
            "max_total_exposure_fraction": 1.0,
        })
        (self.strategy / "configs" / "default.json").write_text(json.dumps(preset), encoding="utf-8")

        projected = LiveRuntimeOperations(
            Path(self.state.name),
            runtime_id=f"sha256:{'9' * 64}",
        ).workspace.workspace_get({
            "strategy": "sample",
            "configuration": "default",
            "locale": "en",
            "period_days": 90,
        })

        active = projected["workspace"]["active_configuration"]
        self.assertFalse(active["stale"])
        self.assertEqual(active["revision"], 1)
        self.assertNotEqual(active["base_config_sha256"], source["base_config_sha256"])
        self.assertEqual(active["settings"]["starting_balances"], {"BINANCE": 100_000.0})
        self.assertEqual(active["settings"]["leverages"], {"BINANCE": 5.0})
        self.assertEqual(active["settings"]["order_fraction"], 0.3)
        self.assertEqual(active["settings"]["max_total_exposure_fraction"], 1.0)
        self.assertEqual(active["settings"]["max_equivalent_leverage"], 5.0)
        self.assertEqual(projected["resolved_plan"]["configuration_revision"], 1)
        self.assertEqual(projected["resolved_plan"]["period_days"], 90)
        self.assertEqual(projected["workspace_digest"], projected["resolved_plan"]["configuration_sha256"])

    def test_runtime_workspace_names_a_missing_strategy_and_the_installed_version(self) -> None:
        # A workspace read for a strategy that was never installed answered the catch-all
        # invalid_product_input, so a card could only say "not available right now".
        from algorover_core.runtime_operations import OwnerFailure

        operations = LiveRuntimeOperations(Path(self.state.name), runtime_id=f"sha256:{'9' * 64}")
        arguments = {"strategy": "never_installed", "configuration": "default", "locale": "en"}
        for read_missing in (operations.workspace.workspace_get, operations.workspace.workspace_open):
            with self.assertRaises(OwnerFailure) as failure:
                read_missing(arguments)
            self.assertEqual(failure.exception.code, "strategy_not_installed")

        read = lambda: operations.workspace.workspace_get({**arguments, "strategy": "sample"})
        digest = read()["workspace_digest"]
        self.assertNotIn("version", read()["workspace"]["strategy"])  # no install marker: shown as stored
        (self.strategy / ".marketplace.json").write_text(json.dumps({"slug": "sample", "version": "1.2.0"}), encoding="utf-8")
        self.assertEqual(read()["workspace"]["strategy"]["version"], "1.2.0")
        self.assertEqual(read()["workspace_digest"], digest)  # naming the version does not change what a run resolves

        # A saved configuration outlives its strategy: resetting it after an uninstall names the same cause.
        source = read()["workspace"]["active_configuration"]
        create_configuration("sample", "default", {"base_preset": "default", "base_config_sha256": source["base_config_sha256"],
                                                   "target_id": "BINANCE", "settings": source["settings"]})
        shutil.rmtree(self.strategy)
        with self.assertRaises(OwnerFailure) as failure:
            operations.workspace.workspace_reset({**arguments, "strategy": "sample", "expected_revision": 1})
        self.assertEqual(failure.exception.code, "strategy_not_installed")

    def test_configuration_store_is_revisioned_atomic_and_account_isolated(self) -> None:
        source = strategy_workspace("sample")["active_configuration"]
        values = {
            "base_preset": "default",
            "base_config_sha256": source["base_config_sha256"],
            "target_id": "BINANCE",
            "settings": source["settings"],
        }
        created = create_configuration("sample", "conservative", values)
        self.assertEqual(created["revision"], 1)
        updated = update_configuration("sample", "conservative", values, expected_revision=1)
        self.assertEqual(updated["revision"], 2)
        with self.assertRaises(ConfigurationConflictError):
            update_configuration("sample", "conservative", values, expected_revision=1)

        activate_account("202", "https://marketplace.example")
        self.assertIsNone(load_configuration("sample", "conservative"))
        activate_account("101", "https://marketplace.example")
        self.assertEqual(load_configuration("sample", "conservative")["revision"], 2)  # type: ignore[index]
        delete_configuration("sample", "conservative", expected_revision=2)
        self.assertIsNone(load_configuration("sample", "conservative"))

    def test_legacy_named_preset_remains_the_locked_base_for_an_explicit_override(self) -> None:
        legacy = binance_preset()
        legacy["strategy"]["fast_period"] = 30  # type: ignore[index]
        (self.strategy / "configs" / "conservative.json").write_text(json.dumps(legacy), encoding="utf-8")
        projected = strategy_workspace("sample", "conservative")
        self.assertEqual(projected["active_configuration"]["source"], "legacy")
        self.assertEqual(projected["active_configuration"]["base_preset"], "conservative")

        active = projected["active_configuration"]
        create_configuration("sample", "conservative", {
            "base_preset": "conservative",
            "base_config_sha256": active["base_config_sha256"],
            "target_id": active["selected_target_id"],
            "settings": active["settings"],
        })
        overridden = strategy_workspace("sample", "conservative")
        self.assertEqual(overridden["active_configuration"]["source"], "user_override")
        self.assertEqual(overridden["active_configuration"]["revision"], 1)
        self.assertEqual(json.loads((self.strategy / "configs" / "conservative.json").read_text(encoding="utf-8")), legacy)

    def test_multi_venue_preset_is_visible_but_not_executable_in_v1(self) -> None:
        preset = binance_preset()
        preset["backtest"]["markets"].append(okx_variant()["markets"][0])  # type: ignore[index,union-attr]
        preset["backtest"]["venues"].update(okx_variant()["venues"])  # type: ignore[index,union-attr]
        (self.strategy / "configs" / "default.json").write_text(json.dumps(preset), encoding="utf-8")

        workspace = strategy_workspace("sample")
        self.assertEqual(workspace["strategy"]["venue_model"], "multi_venue")
        self.assertFalse(workspace["strategy"]["venue_model_supported"])
        with self.assertRaisesRegex(UnsupportedVenueModelError, "MULTI_VENUE_NOT_SUPPORTED"):
            ensure_single_venue_workspace(workspace)


if __name__ == "__main__":
    unittest.main()
