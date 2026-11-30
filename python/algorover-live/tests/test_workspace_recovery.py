from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import unittest
from unittest.mock import patch

from algorover.platform.paths import strategy_configurations_state_root, bound_account
from algorover.runtime_operations import LiveRuntimeOperations
from algorover_core.runtime_operations import OwnerFailure
from algorover.strategies import configuration_store, workspace
import test_strategy_workspace as fixtures
from algorover.strategies import workspace_files as strategies_workspace_files


class WorkspaceRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        fixtures.StrategyWorkspaceTests.setUp(self)
        preset = fixtures.binance_preset()
        preset["strategy"].update(initial_capital=100_000, leverage=1,
                                  order_fraction=0.1, max_total_exposure_fraction=1)
        preset["backtest"]["venues"]["BINANCE"]["default_leverage"] = 1
        (self.strategy / "configs" / "default.json").write_text(json.dumps(preset))
        (self.strategy / "marketplace.json").write_text(json.dumps({
            "name": "Sample", "execution_profile": {"maximum_supported_leverage": 1},
        }))
        self.defaults = workspace.strategy_workspace("sample")["active_configuration"]
        self.directory = strategy_configurations_state_root() / "sample"

    def tearDown(self) -> None:
        fixtures.StrategyWorkspaceTests.tearDown(self)

    def save(self, name: str, leverage: float = 126) -> Path:
        configuration_store.create_configuration("sample", name, {
            "base_preset": "default", "base_config_sha256": self.defaults["base_config_sha256"],
            "target_id": "BINANCE",
            "settings": {**self.defaults["settings"], "leverages": {"BINANCE": leverage},
                         "starting_balances": {"BINANCE": 1234}},
        })
        return self.directory / f"{name}.json"

    def test_only_selected_incompatible_configuration_is_replaced_and_backed_up_once(self) -> None:
        paths = {name: self.save(name, 1 if name == "compatible" else 126)
                 for name in ("default", "conservative", "aggressive", "compatible")}
        originals = {name: path.read_bytes() for name, path in paths.items()}
        value = workspace.open_strategy_workspace("sample", "conservative")
        active = value["active_configuration"]
        self.assertTrue(value["configuration_recovered"])
        self.assertEqual(active["name"], "conservative")
        self.assertEqual(active["revision"], 2)
        self.assertEqual(active["settings"], self.defaults["settings"])
        self.assertEqual((self.directory / "conservative.json.bak").read_bytes(), originals["conservative"])
        self.assertEqual({name: path.read_bytes() for name, path in paths.items() if name != "conservative"},
                         {name: raw for name, raw in originals.items() if name != "conservative"})
        saved = paths["conservative"].read_bytes()
        again = workspace.open_strategy_workspace("sample", "conservative")
        self.assertFalse(again["configuration_recovered"])
        self.assertEqual(paths["conservative"].read_bytes(), saved)
        self.assertEqual((self.directory / "conservative.json.bak").read_bytes(), originals["conservative"])
        self.assertEqual(workspace.resolved_workspace_plan(value), workspace.resolved_workspace_plan(again))
        self.assertNotIn("conservative.json.bak", [item["name"] for item in again["configurations"]])
        workspace.open_strategy_workspace("sample", "compatible")
        self.assertEqual(paths["compatible"].read_bytes(), originals["compatible"])
        self.assertFalse((self.directory / "compatible.json.bak").exists())

    def test_corrupt_unknown_schema_and_settings_recover(self) -> None:
        for kind in ("json", "schema", "settings", "fields"):
            with self.subTest(kind=kind):
                path = self.save(kind)
                record = json.loads(path.read_bytes())
                if kind == "schema": record["schema_version"] = 999
                if kind == "settings": record["settings"]["leverages"] = None
                if kind == "fields": record["settings"]["retired_field"] = 42
                raw = b"{broken" if kind == "json" else json.dumps(record).encode()
                path.write_bytes(raw)
                value = workspace.open_strategy_workspace("sample", kind)
                self.assertTrue(value["configuration_recovered"])
                self.assertEqual(value["active_configuration"]["settings"], self.defaults["settings"])
                self.assertEqual((self.directory / f"{kind}.json.bak").read_bytes(), raw)
                self.assertIsNotNone(configuration_store.load_configuration("sample", kind))

    def test_invalid_package_defaults_leave_original_and_backup_untouched(self) -> None:
        path = self.save("default")
        original = path.read_bytes()
        (self.strategy / "configs" / "default.json").write_text("{}")
        with self.assertRaises(workspace.WorkspaceDefaultsError):
            workspace.open_strategy_workspace("sample")
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse((self.directory / "default.json.bak").exists())

    def test_failed_backup_or_replace_keeps_original_and_retry_recovers(self) -> None:
        path = self.save("default")
        original = path.read_bytes()
        replace = configuration_store.os.replace
        for filename in ("default.json.bak", "default.json"):
            def fail(source, destination):
                if Path(destination).name == filename:
                    raise OSError("disk failure")
                return replace(source, destination)
            with self.subTest(filename=filename), patch.object(configuration_store.os, "replace", side_effect=fail):
                with self.assertRaises(OSError):
                    workspace.open_strategy_workspace("sample")
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(self.directory.glob("*.tmp")), [])
        self.assertTrue(workspace.open_strategy_workspace("sample")["configuration_recovered"])
        self.assertEqual((self.directory / "default.json.bak").read_bytes(), original)

    def test_read_only_get_and_new_invalid_save_do_not_recover_or_write(self) -> None:
        path = self.save("default")
        original = path.read_bytes()
        with self.assertRaises(ValueError):
            workspace.resolved_workspace_plan(workspace.strategy_workspace("sample"))
        self.assertEqual(path.read_bytes(), original)
        workspace.open_strategy_workspace("sample")
        recovered = path.read_bytes()
        with self.assertRaises(ValueError):
            workspace.update_workspace_configuration(
                "sample", "default", expected_revision=2, target_id="BINANCE",
                settings={**self.defaults["settings"], "leverages": {"BINANCE": 5}},
            )
        self.assertEqual(path.read_bytes(), recovered)

    def test_concurrent_opens_repair_once_and_keep_original_backup(self) -> None:
        path = self.save("default")
        original = path.read_bytes()
        def open_selected(_):
            with bound_account(self.account_key):
                return workspace.open_strategy_workspace("sample")
        with ThreadPoolExecutor(max_workers=3) as executor:
            results = list(executor.map(open_selected, range(3)))
        self.assertEqual(sum(result["configuration_recovered"] for result in results), 1)
        self.assertEqual({result["active_configuration"]["revision"] for result in results}, {2})
        self.assertEqual((self.directory / "default.json.bak").read_bytes(), original)

    def test_concurrent_save_wins_over_recovery_snapshot(self) -> None:
        path = self.save("default")
        replacement = workspace.replace_incompatible_configuration
        def concurrent_save(*args, **kwargs):
            configuration_store.update_configuration("sample", "default", {
                "base_preset": "default", "base_config_sha256": self.defaults["base_config_sha256"],
                "target_id": "BINANCE", "settings": self.defaults["settings"],
            }, expected_revision=1)
            return replacement(*args, **kwargs)
        with patch.object(workspace, "replace_incompatible_configuration", side_effect=concurrent_save):
            with self.assertRaises(configuration_store.ConfigurationConflictError):
                workspace.open_strategy_workspace("sample")
        self.assertEqual(json.loads(path.read_bytes())["revision"], 2)
        self.assertFalse((self.directory / "default.json.bak").exists())

    def test_unsafe_paths_oversize_and_permission_errors_never_recover(self) -> None:
        path = self.save("default")
        original = path.read_bytes()
        backup = self.directory / "default.json.bak"
        outside = Path(self.state.name) / "outside.json"
        outside.write_bytes(original)
        path.unlink()
        path.symlink_to(outside)
        with self.assertRaises(ValueError): workspace.open_strategy_workspace("sample")
        self.assertEqual(outside.read_bytes(), original)
        self.assertFalse(backup.exists())
        path.unlink()
        path.write_bytes(b" " * (configuration_store.MAX_CONFIGURATION_BYTES + 1))
        with self.assertRaises(ValueError): workspace.open_strategy_workspace("sample")
        self.assertFalse(backup.exists())
        path.write_bytes(original)
        backup.symlink_to(outside)
        with self.assertRaises(ValueError): workspace.open_strategy_workspace("sample")
        self.assertEqual(outside.read_bytes(), original)
        self.assertEqual(path.read_bytes(), original)
        backup.unlink()
        with patch.object(configuration_store, "_read_bytes", side_effect=PermissionError("denied")):
            with self.assertRaises(PermissionError): workspace.open_strategy_workspace("sample")
        self.assertFalse(backup.exists())

    def test_runtime_open_matches_read_plan_and_other_accounts_are_untouched(self) -> None:
        path = self.save("conservative")
        with bound_account("b" * 64):
            other = strategy_configurations_state_root() / "sample" / "conservative.json"
            other.parent.mkdir(parents=True)
            other.write_bytes(b"other account")
        service = LiveRuntimeOperations(Path(self.state.name), runtime_id=f"sha256:{'9' * 64}").workspace
        args = {"strategy": "sample", "configuration": "conservative", "locale": "en", "period_days": 90}
        opened = service.workspace_open(args)
        read = service.workspace_get(args)
        self.assertEqual(opened["resolved_plan"], read["resolved_plan"])
        self.assertEqual(opened["workspace_digest"], read["workspace_digest"])
        self.assertEqual(opened["resolved_plan"]["configuration"], "conservative")
        self.assertEqual(opened["resolved_plan"]["base_preset"], "default")
        self.assertEqual(opened["resolved_plan"]["settings"], json.loads(path.read_bytes())["settings"])
        self.assertEqual(other.read_bytes(), b"other account")

        # A same-named package preset must not replace the repaired default base
        # when backtest / trading preparation resolves the saved configuration.
        legacy = fixtures.binance_preset()
        legacy["strategy"]["fast_period"] = 99
        (self.strategy / "configs" / "conservative.json").write_text(json.dumps(legacy))
        active = opened["workspace"]["active_configuration"]
        identity = {"configuration": "conservative", "revision": active["revision"],
                    "base_config_sha256": active["base_config_sha256"],
                    "workspace_digest": opened["workspace_digest"], "period_days": 90}
        arguments = {"strategy_slug": "sample", "strategy_version": "1.0.0", "preset": "conservative",
                     "overrides": {"workspace": identity}}
        with patch.object(service.install, "package_digest", return_value="sha256:" + "a" * 64), \
                patch.object(service, "_detail", return_value={"config_schema": {"type": "object"}}), \
                patch.object(service, "resolved_market", return_value=None):
            resolved = service.resolve_configuration(arguments)["resolved_configuration"]
            self.assertEqual(resolved["workspace_plan"], opened["resolved_plan"])
            self.assertEqual(resolved["preset"], "default")
            self.assertEqual(resolved["configuration"]["strategy"]["fast_period"], 12)
            with self.assertRaises(OwnerFailure) as failure:
                service.resolve_configuration({**arguments, "overrides": {"workspace": {**identity, "revision": 1}}})
            self.assertEqual(failure.exception.code, "workspace_identity_changed")

    def test_runtime_reports_invalid_defaults_without_modifying_saved_file(self) -> None:
        path = self.save("default")
        original = path.read_bytes()
        preset = json.loads((self.strategy / "configs" / "default.json").read_bytes())
        # A managed-capital strategy goes by the order multiplier; the default configuration is invalid only
        # when it exceeds the maximum the strategy declares.
        preset["strategy"]["leverage"] = 5
        (self.strategy / "configs" / "default.json").write_text(json.dumps(preset))
        service = LiveRuntimeOperations(Path(self.state.name), runtime_id=f"sha256:{'9' * 64}").workspace
        with self.assertRaises(OwnerFailure) as failure:
            service.workspace_open({"strategy": "sample", "configuration": "default"})
        self.assertEqual(failure.exception.code, "workspace_defaults_invalid")
        self.assertEqual(path.read_bytes(), original)

    def test_recovered_configuration_can_be_edited_without_replacing_backup(self) -> None:
        path = self.save("custom")
        original = path.read_bytes()
        workspace.open_strategy_workspace("sample", "custom")
        updated = workspace.update_workspace_configuration(
            "sample", "custom", expected_revision=2, target_id="BINANCE",
            settings={**self.defaults["settings"], "starting_balances": {"BINANCE": 5000}},
        )
        self.assertEqual(updated["active_configuration"]["revision"], 3)
        self.assertEqual(workspace.open_strategy_workspace("sample", "custom")["active_configuration"]["settings"]["starting_balances"], {"BINANCE": 5000})
        self.assertEqual((self.directory / "custom.json.bak").read_bytes(), original)

    def test_unsafe_package_preset_and_unexpected_exception_do_not_recover(self) -> None:
        path = self.save("default")
        original = path.read_bytes()
        preset = self.strategy / "configs" / "default.json"
        outside = Path(self.state.name) / "preset.json"
        outside.write_bytes(preset.read_bytes())
        preset.unlink()
        preset.symlink_to(outside)
        with self.assertRaises(strategies_workspace_files.WorkspacePathError):
            workspace.open_strategy_workspace("sample")
        preset.unlink()
        preset.write_bytes(outside.read_bytes())
        with patch.object(workspace, "_workspace_from_configuration", side_effect=RuntimeError("unexpected bug")):
            with self.assertRaises(RuntimeError): workspace.open_strategy_workspace("sample")
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse((self.directory / "default.json.bak").exists())


if __name__ == "__main__":
    unittest.main()
