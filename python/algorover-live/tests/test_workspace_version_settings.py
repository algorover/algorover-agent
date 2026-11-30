import json
import argparse
import shutil
import unittest
from concurrent.futures import ThreadPoolExecutor

from algorover.custom_strategies.store import CustomStrategyStore
from algorover.strategies import configuration_store, workspace
from algorover.services.workspace import _workspace_projection
from algorover.platform.paths import bound_account, strategy_configurations_state_root
import test_strategy_workspace as fixtures
from algorover.strategies.workspace import inherit_workspace_configuration


class WorkspaceVersionSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        fixtures.StrategyWorkspaceTests.setUp(self)
        self.preset = fixtures.binance_preset()
        self.preset["strategy"].update(initial_capital=100_000, leverage=5,
                                       order_fraction=0.95, max_total_exposure_fraction=1)
        self.write_preset()
        active = workspace.strategy_workspace("sample")["active_configuration"]
        configuration_store.create_configuration("sample", "default", {
            "base_preset": "default", "base_config_sha256": active["base_config_sha256"],
            "target_id": "BINANCE", "settings": {
                **active["settings"], "starting_balances": {"BINANCE": 3000},
                "maker_fee_bps": {"BINANCE": 1.2},
            },
        })
        self.path = strategy_configurations_state_root() / "sample" / "default.json"
        self.original = self.path.read_bytes()
        self.preset["strategy"]["order_fraction"] = 0.4
        self.write_preset()

    def tearDown(self) -> None:
        fixtures.StrategyWorkspaceTests.tearDown(self)

    def write_preset(self) -> None:
        (self.strategy / "configs" / "default.json").write_text(json.dumps(self.preset), encoding="utf-8")

    def test_old_locked_value_is_stale_without_mutating_saved_configuration(self) -> None:
        current = workspace.open_strategy_workspace("sample")
        active = current["active_configuration"]
        self.assertTrue(active["stale"])
        self.assertEqual(active["settings"]["order_fraction"], 0.4)
        self.assertEqual(active["settings"]["starting_balances"], {"BINANCE": 3000})
        self.assertEqual(active["conflicts"], [{"field": "order_fraction", "previous": 0.95, "current": 0.4}])
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(active["stored_base_config_sha256"], json.loads(self.original)["base_config_sha256"])
        self.assertEqual(_workspace_projection(current)["resolved_plan"], {})
        with self.assertRaisesRegex(ValueError, "configuration is stale"):
            workspace.resolved_workspace_plan(current, period_days=30)

    def test_explicit_sync_preserves_editable_values_and_original_backup(self) -> None:
        active = workspace.strategy_workspace("sample")["active_configuration"]
        updated = workspace.update_workspace_configuration("sample", "default", expected_revision=1,
            target_id=active["selected_target_id"], settings=active["settings"])
        self.assertFalse(updated["active_configuration"]["stale"])
        self.assertEqual(self.path.with_suffix(".json.bak").read_bytes(), self.original)
        plan = workspace.resolved_workspace_plan(updated, period_days=90)
        self.assertEqual(plan["settings"]["order_fraction"], 0.4)
        self.assertEqual(plan["settings"]["starting_balances"], {"BINANCE": 3000})
        self.assertEqual(plan["settings"]["maker_fee_bps"], {"BINANCE": 1.2})
        self.assertEqual(plan["configuration_revision"], 2)

    def test_api_cannot_override_a_locked_parameter(self) -> None:
        active = workspace.strategy_workspace("sample")["active_configuration"]
        with self.assertRaisesRegex(ValueError, "locked"):
            workspace.update_workspace_configuration("sample", "default", expected_revision=1,
                target_id="BINANCE", settings={**active["settings"], "order_fraction": 0.95})
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_task_and_trading_execution_reject_locked_overrides(self) -> None:
        from algorover.strategies.run_record import workspace_preset
        from algorover.task.arguments import workspace_argv
        from algorover.cli import build_parser

        active = workspace.strategy_workspace("sample")["active_configuration"]
        updated = workspace.update_workspace_configuration("sample", "default", expected_revision=1,
            target_id="BINANCE", settings=active["settings"])
        plan = workspace.resolved_workspace_plan(updated, period_days=30)
        args = build_parser().parse_args(["backtest", "sample", *workspace_argv(plan)])
        actual = workspace_preset(self.preset, args)
        self.assertEqual(actual["strategy"]["order_fraction"], 0.4)
        self.assertEqual(actual["strategy"]["initial_capital"], 3000)
        with self.assertRaisesRegex(ValueError, "locked"):
            workspace_preset(self.preset, argparse.Namespace(workspace_configuration="default", order_fraction=0.95))

    def test_revision_inheritance_rebases_locked_values_and_keeps_source_unchanged(self) -> None:
        name = "custom_abc123_r3"
        target = self.strategy.parent / name
        shutil.copytree(self.strategy, target)
        store = CustomStrategyStore(self.strategy.parent.parent, owner_id=self.account_key)
        store._copy_configurations({"id": "abc123", "source_configurations": "sample"}, 0, name, inherit_workspace_configuration)
        rebased = configuration_store.load_configuration(name, "default")
        self.assertEqual(rebased["settings"]["order_fraction"], 0.4)
        self.assertEqual(rebased["settings"]["starting_balances"], {"BINANCE": 3000})
        self.assertNotEqual(rebased["base_config_sha256"], json.loads(self.original)["base_config_sha256"])
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(workspace.resolved_workspace_plan(workspace.strategy_workspace(name))["settings"]["order_fraction"], 0.4)
        # A retry after an interrupted copy of an unpublished version must not reuse the configuration left over from last time.
        copied_path = self.path.parent.parent / name / "default.json"
        copied_path.write_bytes(self.original)
        store._copy_configurations({"id": "abc123", "source_configurations": "sample"}, 0, name, inherit_workspace_configuration)
        self.assertEqual(configuration_store.load_configuration(name, "default"), rebased)

    def test_revision_inheritance_takes_sizing_the_new_package_changed(self) -> None:
        # QA1023: capital, order multiplier and maximum equivalent leverage live in the package and in the
        # saved configuration; the inherited configuration follows the new package only where it changed them.
        name = "custom_abc123_r3"
        target = self.strategy.parent / name
        shutil.copytree(self.strategy, target)
        preset = json.loads((target / "configs" / "default.json").read_text())
        preset["strategy"].update(initial_capital=3100, leverage=2, max_equivalent_leverage=1.5)
        (target / "configs" / "default.json").write_text(json.dumps(preset))
        store = CustomStrategyStore(self.strategy.parent.parent, owner_id=self.account_key)
        synced = store._copy_configurations({"id": "abc123", "source_configurations": "sample"}, 0, name, inherit_workspace_configuration)
        rebased = configuration_store.load_configuration(name, "default")
        self.assertEqual(rebased["settings"]["starting_balances"], {"BINANCE": 3100})
        self.assertEqual(rebased["settings"]["leverages"], {"BINANCE": 2})
        self.assertEqual(rebased["settings"]["max_equivalent_leverage"], 1.5)
        self.assertEqual(rebased["settings"]["maker_fee_bps"], {"BINANCE": 1.2})  # the rest of the configuration stays
        self.assertEqual(synced, [
            {"configuration": "default", "field": "initial_capital", "previous": 3000, "current": 3100},
            {"configuration": "default", "field": "leverage", "previous": 5, "current": 2},
            {"configuration": "default", "field": "max_equivalent_leverage", "previous": 5, "current": 1.5},
        ])
        plan = workspace.resolved_workspace_plan(workspace.strategy_workspace(name))["settings"]
        self.assertEqual((plan["starting_balances"], plan["leverages"], plan["max_equivalent_leverage"]),
                         ({"BINANCE": 3100}, {"BINANCE": 2}, 1.5))
        self.assertEqual(self.path.read_bytes(), self.original)  # the source's configuration is untouched

    def test_target_and_preset_removal_require_explicit_sync(self) -> None:
        for field in ("target_id", "base_preset"):
            with self.subTest(field=field):
                record = json.loads(self.original)
                record[field] = "removed"
                original = json.dumps(record).encode()
                self.path.write_bytes(original)
                value = workspace.open_strategy_workspace("sample")
                self.assertTrue(value["active_configuration"]["stale"])
                self.assertEqual(value["active_configuration"]["conflicts"][0]["field"], field)
                self.assertEqual(self.path.read_bytes(), original)
                self.assertEqual(_workspace_projection(value)["resolved_plan"], {})

    def test_unsupported_leverage_requires_sync_and_keeps_other_settings(self) -> None:
        record = json.loads(self.original)
        record["settings"]["leverages"]["BINANCE"] = 20
        self.path.write_text(json.dumps(record))
        active = workspace.open_strategy_workspace("sample")["active_configuration"]
        self.assertTrue(active["stale"])
        self.assertEqual(active["settings"]["leverages"], {"BINANCE": 5})
        self.assertEqual(active["settings"]["starting_balances"], {"BINANCE": 3000})
        self.assertEqual(active["conflicts"][-1]["field"], "leverages.BINANCE")

    def test_old_revision_remains_executable_and_market_changes_follow_new_package(self) -> None:
        self.preset["strategy"]["order_fraction"] = 0.95
        self.write_preset()
        self.assertFalse(workspace.strategy_workspace("sample")["active_configuration"]["stale"])
        self.preset["strategy"]["instrument_id"] = "BTCUSDT-PERP.BINANCE"
        self.preset["strategy"]["bar_type"] = "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"
        market = self.preset["backtest"]["markets"][0]
        market.update(instrument_id=self.preset["strategy"]["instrument_id"], bar_type=self.preset["strategy"]["bar_type"])
        self.write_preset()
        active = workspace.strategy_workspace("sample")["active_configuration"]
        self.assertFalse(active["stale"])
        self.assertEqual(active["locked"]["legs"][0]["markets"][0]["instrument_id"], "BTCUSDT-PERP.BINANCE")
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_concurrent_sync_saves_once_and_keeps_original_backup(self) -> None:
        from algorover.strategies.configuration_store import ConfigurationConflictError

        active = workspace.strategy_workspace("sample")["active_configuration"]
        def sync():
            with bound_account(self.account_key):
                return workspace.update_workspace_configuration("sample", "default", expected_revision=1,
                    target_id="BINANCE", settings=active["settings"])
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = [executor.submit(sync), executor.submit(sync)]
        self.assertEqual(sum(item.exception() is None for item in results), 1)
        self.assertEqual(sum(isinstance(item.exception(), ConfigurationConflictError) for item in results), 1)
        self.assertEqual(self.path.with_suffix(".json.bak").read_bytes(), self.original)

    def _managed_source_with_saved_configuration(self):
        """A managed source strategy (capital 1000, order multiplier 2) whose saved ``default``
        configuration holds a starting balance of 3000, and a custom copy of it."""
        from pathlib import Path
        from algorover.inspection import Inspection
        from test_custom_strategies import install_source, STRATEGY, NAME, SLUG

        source = install_source(self.strategy.parent)
        (source / "strategy.py").write_text(STRATEGY.replace("    period: int = 10", (
            "    initial_capital: float = 1000\n"
            "    leverage: float = 2\n"
            "    order_fraction: float = 0.95\n"
            "    max_total_exposure_fraction: float = 1\n"
            "    period: int = 10"
        )))
        preset_path = source / "configs" / "default.json"
        preset = json.loads(preset_path.read_bytes())
        preset["strategy"].update(initial_capital=1000, leverage=2, order_fraction=0.95, max_total_exposure_fraction=1)
        preset_path.write_text(json.dumps(preset))
        active = workspace.strategy_workspace(NAME)["active_configuration"]
        configuration_store.create_configuration(NAME, "default", {
            "base_preset": "default", "base_config_sha256": active["base_config_sha256"],
            "target_id": "BINANCE", "settings": {**active["settings"], "starting_balances": {"BINANCE": 3000}},
        })
        store = CustomStrategyStore(self.strategy.parent.parent, owner_id=self.account_key)
        custom_id = store.create(source_slug=SLUG, source_version="1.2.0", label=None, idempotency_key=None)["custom_id"]
        runtime_id = "sha256:" + "9" * 64
        inspection = Inspection(Path(self.state.name), runtime_id, wait_seconds=60)
        return store, custom_id, inspection, runtime_id

    def test_real_revision_commit_syncs_sizing_the_parameters_changed(self) -> None:
        # QA1023: r1 inherits the source's saved configuration (3000); r2 changes capital and order multiplier
        # on the parameters page, so its configuration follows; r1's stays as it was.
        from algorover.services.custom_strategies import validate_parameter_types

        store, custom_id, inspection, _ = self._managed_source_with_saved_configuration()
        first = store.commit(custom_id, change_summary=None, parameters={}, preset="default",
                             check=inspection.check_package, validate_parameters=validate_parameter_types,
                             inherit_configuration=inherit_workspace_configuration, idempotency_key=None)
        self.assertEqual((first.get("committed"), first.get("synced")), (True, []), first)
        second = store.commit(custom_id, change_summary=None, parameters={"initial_capital": 3100, "leverage": 3}, preset="default",
                              check=inspection.check_package, validate_parameters=validate_parameter_types,
                             inherit_configuration=inherit_workspace_configuration, idempotency_key=None)
        self.assertTrue(second.get("committed"), second)
        # The preset has no max_equivalent_leverage, so the package runs with its leverage there: that followed too.
        self.assertEqual(second["synced"], [
            {"configuration": "default", "field": "initial_capital", "previous": 3000, "current": 3100},
            {"configuration": "default", "field": "leverage", "previous": 2, "current": 3},
            {"configuration": "default", "field": "max_equivalent_leverage", "previous": 2, "current": 3},
        ])
        for revision, balance, leverage in ((1, 3000, 2), (2, 3100, 3)):
            plan = workspace.resolved_workspace_plan(workspace.strategy_workspace(f"custom_{custom_id}_r{revision}"))
            self.assertEqual((plan["settings"]["starting_balances"], plan["settings"]["leverages"]),
                             ({"BINANCE": balance}, {"BINANCE": leverage}))

    def test_real_revision_commit_and_runtime_resolution_share_locked_values(self) -> None:
        from pathlib import Path
        from algorover.runtime_operations import LiveRuntimeOperations
        from algorover.services.custom_strategies import validate_parameter_types
        from algorover_core.runtime_operations import OwnerFailure
        from test_custom_strategies import NAME

        store, custom_id, inspection, runtime_id = self._managed_source_with_saved_configuration()
        for parameters in ({}, {"period": 20}, {"order_fraction": 0.4}):
            result = store.commit(custom_id, change_summary=None, parameters=parameters, preset="default",
                check=inspection.check_package, validate_parameters=validate_parameter_types,
                             inherit_configuration=inherit_workspace_configuration, idempotency_key=None)
            self.assertTrue(result.get("committed"), result)
        name = f"custom_{custom_id}_r3"
        for revision, fraction in ((1, 0.95), (2, 0.95), (3, 0.4)):
            plan = workspace.resolved_workspace_plan(workspace.strategy_workspace(f"custom_{custom_id}_r{revision}"))
            self.assertEqual(plan["settings"]["order_fraction"], fraction)
            self.assertEqual(plan["settings"]["starting_balances"], {"BINANCE": 3000})
        service = LiveRuntimeOperations(Path(self.state.name), runtime_id=runtime_id, inspection=inspection).workspace
        projected = service.workspace_get({"strategy": name, "configuration": "default", "period_days": 30})
        active = projected["workspace"]["active_configuration"]
        arguments = {"strategy_slug": name.replace("_", "-"), "strategy_version": "0.0.3", "preset": "default",
            "overrides": {"workspace": {"configuration": "default", "revision": active["revision"],
                "base_config_sha256": active["base_config_sha256"], "workspace_digest": projected["workspace_digest"],
                "period_days": 30}}}
        self.assertEqual(service.resolve_configuration(arguments)["resolved_configuration"]["workspace_plan"]["settings"]["order_fraction"], 0.4)
        path = strategy_configurations_state_root() / name / "default.json"
        record = json.loads(path.read_bytes())
        record["settings"]["order_fraction"] = 0.95
        path.write_text(json.dumps(record))
        with self.assertRaises(OwnerFailure) as failure:
            service.resolve_configuration(arguments)
        self.assertEqual(failure.exception.code, "workspace_identity_changed")
