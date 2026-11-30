"""Backtest result retention: limits, protected runs, link safety, settings and triggers."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import json
import logging
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from algorover_core.runtime_operations import OwnerFailure

from algorover.platform.paths import bound_account
from algorover.services import run_retention
from algorover.services.run_retention import (
    DEFAULTS,
    PassResult,
    RunRetentionService,
    after_run,
    prune_strategy,
    read_settings,
    settings_path,
    sweep,
    validate_settings,
    write_settings,
)


ACCOUNT = "a" * 64
OTHER = "b" * 64
NOW = datetime(2026, 11, 4, 12, 0, 0)


def run_id(days_ago: float, sequence: int = 0) -> str:
    return (NOW - timedelta(days=days_ago, microseconds=sequence)).strftime("%Y%m%d-%H%M%S-%f")


class _Identity:
    def __init__(self, account: str | None = ACCOUNT) -> None:
        self.account = account

    def require_account(self) -> str:
        if self.account is None:
            raise OwnerFailure("account_required")
        return self.account


class RetentionTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = patch.dict(os.environ, {"ALGOROVER_HOME": temporary.name})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("ALGOROVER_ACCOUNT_KEY", None)
        binding = bound_account(ACCOUNT)
        binding.__enter__()
        self.addCleanup(binding.__exit__, None, None, None)
        self.strategies = self.root / "accounts" / ACCOUNT / "strategies"

    def make_run(self, strategy: str, name: str, *, record: dict | None | str = "backtest",
                 strategies: Path | None = None, size: int = 10) -> Path:
        directory = (strategies or self.strategies) / strategy / "runs" / name
        directory.mkdir(parents=True)
        (directory / "fills.csv").write_bytes(b"x" * size)
        if record == "backtest":
            record = {"run_id": name, "mode": "backtest"}
        if isinstance(record, dict):
            (directory / "run.json").write_text(json.dumps(record), encoding="utf-8")
        elif isinstance(record, str):
            (directory / "run.json").write_text(record, encoding="utf-8")
        return directory

    def runs(self, strategy: str, strategies: Path | None = None) -> list[str]:
        return sorted(path.name for path in ((strategies or self.strategies) / strategy / "runs").iterdir())

    def prune(self, strategy: str, *, max_age_days: int = 0, max_runs_per_strategy: int = 0,
              references: set[str] | None = None, budget: int = 200) -> PassResult:
        result = PassResult(budget=budget)
        prune_strategy(self.strategies, strategy, {"max_age_days": max_age_days,
                                                   "max_runs_per_strategy": max_runs_per_strategy},
                       references or set(), result, now=NOW.timestamp())
        return result


class RetentionLimitTests(RetentionTestCase):
    def test_age_limit_deletes_only_runs_older_than_the_limit(self) -> None:
        old, recent = run_id(31), run_id(29)
        self.make_run("trend", old, size=100)
        self.make_run("trend", recent)

        result = self.prune("trend", max_age_days=30)

        self.assertEqual(self.runs("trend"), [recent])
        self.assertEqual((result.deleted, result.failed), (1, 0))
        self.assertGreaterEqual(result.bytes_freed, 100)
        self.assertEqual(list((self.strategies / ".run-trash").iterdir()), [])

    def test_count_limit_keeps_the_newest_runs_by_run_id_time_not_mtime(self) -> None:
        names = [run_id(days) for days in (1, 2, 3, 4)]
        for name in names:
            self.make_run("trend", name)
        # The newest run's files are the oldest on disk: order comes from the run id.
        os.utime(self.strategies / "trend" / "runs" / names[0] / "run.json", (0, 0))

        result = self.prune("trend", max_runs_per_strategy=2)

        self.assertEqual(self.runs("trend"), sorted(names[:2]))
        self.assertEqual(result.deleted, 2)

    def test_a_run_named_otherwise_is_ordered_by_its_record_write_time(self) -> None:
        self.make_run("trend", run_id(1))
        legacy = self.make_run("trend", "imported-run")
        os.utime(legacy / "run.json", ((NOW - timedelta(days=40)).timestamp(),) * 2)

        self.prune("trend", max_age_days=30)

        self.assertEqual(self.runs("trend"), [run_id(1)])

    def test_both_limits_delete_a_run_that_breaks_either(self) -> None:
        names = [run_id(days) for days in (1, 2, 40)]
        for name in names:
            self.make_run("trend", name)

        self.prune("trend", max_age_days=30, max_runs_per_strategy=1)

        self.assertEqual(self.runs("trend"), [names[0]])

    def test_zero_means_no_limit_for_that_dimension(self) -> None:
        names = [run_id(days) for days in (1, 100, 400)]
        for name in names:
            self.make_run("trend", name)

        nothing = self.prune("trend")
        self.assertEqual((self.runs("trend"), nothing.deleted), (sorted(names), 0))

        self.prune("trend", max_age_days=0, max_runs_per_strategy=2)
        self.assertEqual(self.runs("trend"), sorted(names[:2]))

        self.prune("trend", max_age_days=90, max_runs_per_strategy=0)
        self.assertEqual(self.runs("trend"), [names[0]])

    def test_limits_apply_per_strategy(self) -> None:
        for strategy in ("trend", "carry"):
            for days in (1, 2, 3):
                self.make_run(strategy, run_id(days))

        self.prune("trend", max_runs_per_strategy=1)

        self.assertEqual(len(self.runs("trend")), 1)
        self.assertEqual(len(self.runs("carry")), 3)

    def test_a_pass_deletes_at_most_its_budget_and_the_oldest_first(self) -> None:
        names = [run_id(days) for days in range(1, 8)]
        for name in names:
            self.make_run("trend", name)

        result = self.prune("trend", max_runs_per_strategy=1, budget=2)

        self.assertTrue(result.truncated)
        self.assertEqual(result.deleted, 2)
        self.assertEqual(self.runs("trend"), sorted(names[:5]))


class RetentionProtectionTests(RetentionTestCase):
    def test_running_or_unfinished_runs_without_a_record_are_kept(self) -> None:
        running = self.make_run("trend", run_id(100), record=None)
        self.make_run("trend", run_id(90))

        result = self.prune("trend", max_age_days=30, max_runs_per_strategy=1)

        self.assertEqual(self.runs("trend"), [running.name])
        self.assertEqual(result.incomplete, 1)

    def test_unreadable_and_non_backtest_records_are_kept(self) -> None:
        broken = self.make_run("trend", run_id(100), record="{not json")
        trading = self.make_run("trend", run_id(101, 1), record={"mode": "live"})

        result = self.prune("trend", max_age_days=30)

        self.assertEqual(self.runs("trend"), sorted([broken.name, trading.name]))
        self.assertEqual((result.deleted, result.protected), (0, 2))

    def test_referenced_and_benchmark_runs_are_kept(self) -> None:
        card, benchmark, plain = run_id(100), run_id(101), run_id(102)
        for name in (card, benchmark, plain):
            self.make_run("trend", name)
        (self.strategies / "trend" / "marketplace.json").write_text(
            json.dumps({"benchmark": {"run_id": benchmark}}), encoding="utf-8")

        result = self.prune("trend", max_age_days=30, references={card})

        self.assertEqual(self.runs("trend"), sorted([card, benchmark]))
        self.assertEqual(result.protected, 2)

    def test_card_records_of_the_host_name_the_runs_they_show(self) -> None:
        views = self.root / "presentation" / "views"
        confirmations = self.root / "presentation" / "confirmations"
        views.mkdir(parents=True)
        confirmations.mkdir(parents=True)
        (views / ("view_" + "0" * 32 + ".json")).write_text(json.dumps(
            {"record": {"state": {"timeline": [{"type": "backtest_viewed", "run_ref": "20261001-101010-000001"}]}}}))
        (confirmations / "rr_abcdefghijklmnop.json").write_text(json.dumps(
            {"record": {"evidence": {"run_ref": "20261002-101010-000002"}}}))
        (views / "broken.json").write_text("{")

        references = run_retention.presented_run_references(self.root)

        self.assertIn("20261001-101010-000001", references)
        self.assertIn("20261002-101010-000002", references)

    def test_unreadable_card_store_stops_every_deletion(self) -> None:
        target = self.root / "elsewhere"
        target.mkdir()
        (self.root / "presentation").symlink_to(target, target_is_directory=True)
        self.make_run("trend", run_id(100))

        self.assertIsNone(run_retention.presented_run_references(self.root))
        result = sweep(self.root)

        self.assertTrue(result.references_unavailable)
        self.assertEqual(len(self.runs("trend")), 1)


class RetentionLinkSafetyTests(RetentionTestCase):
    def test_links_are_never_followed_or_deleted(self) -> None:
        outside = Path(tempfile.mkdtemp(dir=self.root))
        (outside / "run.json").write_text(json.dumps({"mode": "backtest"}))
        (outside / "keep.txt").write_text("outside")
        runs = self.strategies / "trend" / "runs"
        self.make_run("trend", run_id(1))
        (runs / run_id(200)).symlink_to(outside, target_is_directory=True)
        inner = self.make_run("trend", run_id(300))
        (inner / "link-out").symlink_to(outside, target_is_directory=True)

        result = self.prune("trend", max_age_days=30)

        self.assertEqual(result.deleted, 1)
        self.assertEqual(self.runs("trend"), sorted([run_id(1), run_id(200)]))
        self.assertTrue((runs / run_id(200)).is_symlink())
        self.assertEqual((outside / "keep.txt").read_text(), "outside")

    def test_linked_strategy_and_runs_directories_are_skipped(self) -> None:
        checkout = Path(tempfile.mkdtemp(dir=self.root)) / "checkout"
        self.make_run("trend", run_id(100), strategies=checkout)
        self.strategies.mkdir(parents=True)
        (self.strategies / "trend").symlink_to(checkout / "trend", target_is_directory=True)
        self.make_run("carry", run_id(100), strategies=checkout)
        (self.strategies / "carry").mkdir()
        (self.strategies / "carry" / "runs").symlink_to(checkout / "carry" / "runs", target_is_directory=True)

        self.assertEqual(self.prune("trend", max_age_days=30).strategies, 0)
        self.assertEqual(self.prune("carry", max_age_days=30).strategies, 0)
        self.assertEqual(self.runs("trend", checkout), [run_id(100)])
        self.assertEqual(self.runs("carry", checkout), [run_id(100)])

    def test_a_linked_trash_directory_stops_deletion(self) -> None:
        outside = Path(tempfile.mkdtemp(dir=self.root))
        self.make_run("trend", run_id(100))
        (self.strategies / ".run-trash").symlink_to(outside, target_is_directory=True)

        result = self.prune("trend", max_age_days=30)

        self.assertEqual((result.deleted, result.failed), (0, 1))
        self.assertEqual(self.runs("trend"), [run_id(100)])
        self.assertEqual(list(outside.iterdir()), [])

    def test_leftovers_of_an_interrupted_pass_are_removed(self) -> None:
        self.make_run("trend", run_id(1))
        leftover = self.strategies / ".run-trash" / "trend.20260101-000000-000000.abcd"
        leftover.mkdir(parents=True)
        (leftover / "fills.csv").write_bytes(b"x" * 50)

        result = self.prune("trend", max_age_days=30)

        self.assertFalse(leftover.exists())
        self.assertGreaterEqual(result.bytes_freed, 50)
        self.assertEqual(self.runs("trend"), [run_id(1)])


class RetentionSettingsTests(RetentionTestCase):
    def test_defaults_and_validation(self) -> None:
        self.assertEqual(read_settings(), DEFAULTS)
        self.assertEqual(DEFAULTS, {"max_age_days": 30, "max_runs_per_strategy": 50})
        self.assertEqual(validate_settings({"max_age_days": None, "max_runs_per_strategy": 0}),
                         {"max_age_days": 0, "max_runs_per_strategy": 0})
        self.assertEqual(validate_settings({"max_age_days": 3650, "max_runs_per_strategy": 10000}),
                         {"max_age_days": 3650, "max_runs_per_strategy": 10000})
        for invalid in ({"max_age_days": 3651, "max_runs_per_strategy": 1},
                        {"max_age_days": 1, "max_runs_per_strategy": 10001},
                        {"max_age_days": -1, "max_runs_per_strategy": 1},
                        {"max_age_days": True, "max_runs_per_strategy": 1},
                        {"max_age_days": 1.5, "max_runs_per_strategy": 1},
                        {"max_age_days": "30", "max_runs_per_strategy": 1}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_settings(invalid)

    def test_settings_are_saved_per_account_and_bad_files_fall_back_to_defaults(self) -> None:
        write_settings({"max_age_days": 7, "max_runs_per_strategy": None})
        self.assertEqual(read_settings(), {"max_age_days": 7, "max_runs_per_strategy": 0})
        self.assertEqual(settings_path(), self.root / "accounts" / ACCOUNT / "backtest-retention.json")
        with bound_account(OTHER):
            self.assertEqual(read_settings(), DEFAULTS)
        settings_path().write_text(json.dumps({"max_age_days": 99999, "max_runs_per_strategy": 5}))
        self.assertEqual(read_settings(), {"max_age_days": 30, "max_runs_per_strategy": 5})
        settings_path().write_text("[")
        self.assertEqual(read_settings(), DEFAULTS)

    def test_operations_need_an_account_and_reject_values_out_of_range(self) -> None:
        service = RunRetentionService(_Identity(), self.root)
        self.assertEqual(service.get({}), DEFAULTS)
        self.assertEqual(service.set({"max_age_days": 0, "max_runs_per_strategy": 20}),
                         {"max_age_days": 0, "max_runs_per_strategy": 20})
        self.assertEqual(service.get({}), {"max_age_days": 0, "max_runs_per_strategy": 20})
        with self.assertRaises(OwnerFailure) as invalid:
            service.set({"max_age_days": 4000, "max_runs_per_strategy": 20})
        self.assertEqual(invalid.exception.code, "invalid_product_input")
        with self.assertRaises(OwnerFailure) as signed_out:
            RunRetentionService(_Identity(None), self.root).get({})
        self.assertEqual(signed_out.exception.code, "account_required")

    def test_host_contract_and_live_dispatch_agree_on_the_limits(self) -> None:
        from algorover_core.contracts.errors import ContractError
        from algorover_runtime_host.contracts.operation import first_operation_registry
        from algorover_core.contracts.schema_validation import validate_instance

        from algorover.runtime_operations import LiveRuntimeOperations

        operations = {item.id: item for item in first_operation_registry().payload.operations}
        accepted = {"max_age_days": None, "max_runs_per_strategy": 10000}
        validate_instance(accepted, operations["backtest.retention.set"].input_schema)
        for key, maximum in run_retention.MAXIMUMS.items():
            with self.subTest(key=key), self.assertRaises(ContractError):
                validate_instance({**accepted, key: maximum + 1}, operations["backtest.retention.set"].input_schema)
        self.assertFalse(operations["backtest.retention.set"].model_visible)

        live = LiveRuntimeOperations(self.root, runtime_id="sha256:" + "0" * 64, account_owner=lambda: ACCOUNT)
        saved = live.execute("backtest.retention.set", {"max_age_days": 14, "max_runs_per_strategy": None})
        read = live.execute("backtest.retention.get", {})
        self.assertEqual(saved.output, {"max_age_days": 14, "max_runs_per_strategy": 0})
        self.assertEqual(read.output, saved.output)
        validate_instance(read.output, operations["backtest.retention.get"].output_schema)


class RetentionTriggerTests(RetentionTestCase):
    def test_after_run_prunes_only_that_strategy_keeps_the_new_run_and_logs_one_line(self) -> None:
        write_settings({"max_age_days": 30, "max_runs_per_strategy": 1})
        old = run_id(100)
        self.make_run("trend", old)
        self.make_run("carry", old)
        new = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        self.make_run("trend", new)

        with self.assertLogs("algorover.services.run_retention", logging.INFO) as logs:
            result = after_run("trend", new)

        self.assertEqual(self.runs("trend"), [new])
        self.assertEqual(self.runs("carry"), [old])
        self.assertEqual(result.deleted, 1)
        self.assertEqual(len(logs.records), 1)
        params = logs.records[0].params
        self.assertEqual((logs.records[0].event, params["trigger"], params["deleted"]),
                         ("backtest.retention.pass", "backtest_completed", 1))
        self.assertEqual((params["max_age_days"], params["max_runs_per_strategy"]), (30, 1))

    def test_after_run_never_fails_the_backtest(self) -> None:
        with patch.object(run_retention, "prune_strategy", side_effect=RuntimeError("disk")), \
                self.assertLogs("algorover.services.run_retention", logging.WARNING):
            self.assertIsNone(after_run("trend", run_id(0)))

    def test_run_backtest_applies_retention_after_the_run_is_saved(self) -> None:
        from algorover.application import cli

        write_settings({"max_age_days": 0, "max_runs_per_strategy": 1})
        old = run_id(5)
        self.make_run("trend", old)
        new = run_id(0)

        def execute(request: object) -> tuple[str, dict]:
            directory = request.runs_path / new
            directory.mkdir()
            (directory / "run.json").write_text(json.dumps({"run_id": new, "mode": "backtest"}))
            self.assertEqual(self.runs("trend"), sorted([old, new]))  # nothing pruned before it is saved
            return new, {"return_pct": 1.0}

        args = argparse.Namespace(strategy="trend", config_path=None, preset=None, venue=None, set=[],
                                  no_download=True, skip_chart=True)
        strategy = SimpleNamespace(name="trend")
        with patch.object(cli, "resolve_strategy", return_value=strategy), \
                patch.object(cli, "_run_package_digest", return_value=None), \
                patch.object(cli, "load_preset", return_value=("default", {})), \
                patch.object(cli, "resolve_preset", side_effect=lambda preset, venue: preset), \
                patch.object(cli, "workspace_preset", side_effect=lambda preset, args: preset), \
                patch.object(cli, "preset_backtest_values", return_value={}), \
                patch.object(cli, "preset_strategy_values", return_value={}), \
                patch.object(cli, "_period", return_value=(NOW - timedelta(days=1), NOW)), \
                patch.object(cli, "run_markets", return_value=[]), \
                patch.object(cli, "run_venues", return_value=[]), \
                patch.object(cli, "require_pinned_market_arguments"), \
                patch.object(cli, "workspace_snapshot", return_value=None), \
                patch.object(cli, "execute_backtest", side_effect=execute), \
                patch("algorover.backtesting.backtest.BacktestRequest", side_effect=lambda **values: SimpleNamespace(**values)):
            result = cli.run_backtest(args)

        self.assertEqual(result["run_id"], new)
        self.assertEqual(self.runs("trend"), [new])

    def test_startup_sweep_covers_every_account_with_its_own_settings(self) -> None:
        write_settings({"max_age_days": 30, "max_runs_per_strategy": 0})
        self.make_run("trend", run_id(100))
        other = self.root / "accounts" / OTHER / "strategies"
        self.make_run("trend", run_id(100), strategies=other)
        with bound_account(OTHER):
            write_settings({"max_age_days": 0, "max_runs_per_strategy": 0})
        legacy = self.root / "strategies"
        self.make_run("trend", run_id(100), strategies=legacy)  # account-less state: default 30 days

        with self.assertLogs("algorover.services.run_retention", logging.INFO) as logs:
            result = sweep(self.root)

        self.assertEqual(self.runs("trend"), [])
        self.assertEqual(self.runs("trend", other), [run_id(100)])
        self.assertEqual(self.runs("trend", legacy), [])
        self.assertEqual((result.deleted, result.strategies), (2, 3))
        self.assertEqual([record.params["trigger"] for record in logs.records], ["startup"])

    def test_startup_sweep_runs_in_a_background_thread(self) -> None:
        with patch.object(run_retention, "sweep") as swept:
            thread = RunRetentionService(_Identity(), self.root).start_startup_sweep(delay=0)
            thread.join(timeout=5)

        self.assertTrue(thread.daemon)
        swept.assert_called_once_with(self.root)

    def test_live_product_starts_the_sweep_only_when_it_prewarms(self) -> None:
        from algorover import runtime_operations

        runtime_id = "sha256:" + "0" * 64
        with patch.object(runtime_operations.Inspection, "prewarm_adapters"), \
                patch.object(RunRetentionService, "start_startup_sweep") as started:
            runtime_operations.create_runtime_operations(self.root, runtime_id=runtime_id, prewarm=False)
            started.assert_not_called()
            runtime_operations.create_runtime_operations(self.root, runtime_id=runtime_id, prewarm=True)
            started.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
