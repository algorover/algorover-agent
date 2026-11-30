from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from algorover.runtime_operations import LiveRuntimeOperations
from algorover.services.backtests import BacktestConfigurationError, prepare_backtest
from algorover.task.arguments import backtest_argv
from algorover.services.catalog import _public_strategies as _strategies
from algorover.marketplace_client.transport import MarketplaceRequestError
from algorover_core.runtime_operations import OwnerFailure
from algorover.strategies import run_record
from algorover.trading_engine import prepare
from support.fake_inspection import FakeInspection
from support.stub_tasks import StubJobs
from entitlement_fixtures import open_access


RUNTIME_ID = f"sha256:{'9' * 64}"
ACCOUNT = "a" * 64


class LiveRuntimeOperationTests(unittest.TestCase):
    def setUp(self) -> None:
        # Runs ask the Marketplace about strategies installed without an access mode; these are open.
        patcher = patch("algorover.marketplace_client.account.strategy_access", side_effect=open_access)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_credentials_map_stale_account_owner_to_retryable_owner_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            adapter = self.adapter(Path(temporary), account_owner=lambda: (_ for _ in ()).throw(RuntimeError("stale")))
            with self.assertRaises(OwnerFailure) as failure:
                adapter.execute("credentials.list", {})
            self.assertEqual(failure.exception.code, "owner_temporarily_unavailable")
            self.assertTrue(failure.exception.retry_safe)

    def test_recommendation_preserves_controlled_marketplace_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            def fail(_arguments):
                raise MarketplaceRequestError("CATALOG_COVERAGE_INSUFFICIENT", 409, True)

            adapter = self.adapter(Path(temporary))
            adapter.catalog._recommend = fail
            with self.assertRaises(OwnerFailure) as raised:
                adapter.execute("catalog.strategy.recommend", {"questionnaire_version": "2.0"})
            self.assertEqual(raised.exception.code, "catalog_coverage_insufficient")
            self.assertTrue(raised.exception.retry_safe)

    def test_marketplace_rate_limit_keeps_the_wait_the_server_asked_for(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            adapter = self.adapter(Path(temporary))
            limited = MarketplaceRequestError("RATE_LIMITED", 429, True, retry_after=41)
            with patch.object(adapter.identity, "authenticated", return_value=False), \
                    patch("algorover.marketplace_client.catalog.guest_search", side_effect=limited), \
                    self.assertRaises(OwnerFailure) as raised:
                adapter.execute("catalog.strategy.browse", {"query": "macd", "page": 1, "page_size": 15})
            self.assertEqual((raised.exception.code, raised.exception.retry_safe), ("rate_limited", True))
            self.assertEqual(raised.exception.parameters, {"retry_after": 41})

            adapter.catalog._recommend = lambda _arguments: (_ for _ in ()).throw(
                MarketplaceRequestError("RATE_LIMITED", 429, True))
            with self.assertRaises(OwnerFailure) as raised:
                adapter.execute("catalog.strategy.recommend", {"questionnaire_version": "2.0"})
            self.assertEqual(raised.exception.parameters, {})

    def test_recommendation_does_not_relabel_unknown_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            adapter = self.adapter(Path(temporary))
            adapter.catalog._recommend = lambda _arguments: (_ for _ in ()).throw(RuntimeError("private upstream detail"))
            with self.assertRaisesRegex(RuntimeError, "private upstream detail"):
                adapter.execute("catalog.strategy.recommend", {"questionnaire_version": "2.0"})



    def test_credentials_follow_the_account_file_and_never_touch_the_environment(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "accounts" / ACCOUNT / ".env"
            path.parent.mkdir(parents=True)
            path.write_text("TEST_DEMO_API_KEY=first\n", encoding="utf-8")
            adapter = self.adapter(root)
            environment = dict(os.environ)
            with patch.dict(os.environ, {"ALGOROVER_HOME": str(root)}):
                environment = dict(os.environ)
                listed = adapter.execute("credentials.list", {}).output["credentials"]
                self.assertEqual([(field["field"], field["configured"]) for field in listed[0]["modes"]["demo"]],
                                 [("api_key", True), ("api_secret", False)])
                saved = adapter.execute("credentials.save", {
                    "venue": "test", "mode": "demo", "values": {"api_secret": "second"}}).output
                self.assertEqual(saved, {"venue": "TEST", "mode": "demo", "saved_fields": ["api_secret"]})
                from algorover.platform.env_file import read_env
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("first", text)  # the value saved in the clear was sealed when listed
                self.assertNotIn("second", text)
                self.assertEqual(read_env(path), {"TEST_DEMO_API_KEY": "first", "TEST_DEMO_API_SECRET": "second"})
                listed = adapter.execute("credentials.list", {}).output["credentials"]
                self.assertTrue(all(field["configured"] for field in listed[0]["modes"]["demo"]))
                deleted = adapter.execute("credentials.delete", {"venue": "TEST", "mode": "demo"}).output
                self.assertEqual(deleted["deleted_fields"], ["TEST_DEMO_API_KEY", "TEST_DEMO_API_SECRET"])
                self.assertEqual(dict(os.environ), environment)
                for arguments, code in (
                    ({"venue": "TEST", "mode": "paper", "values": {"api_key": "x"}}, "credential_venue_unknown"),
                    ({"venue": "OTHER", "mode": "demo", "values": {"api_key": "x"}}, "credential_venue_unknown"),
                    ({"venue": "TEST", "mode": "demo", "values": {"passphrase": "x"}}, "credential_value_invalid"),
                    ({"venue": "TEST", "mode": "demo", "values": {"api_key": "a\nb"}}, "credential_value_invalid"),
                ):
                    with self.subTest(arguments=arguments), self.assertRaises(OwnerFailure) as failure:
                        adapter.execute("credentials.save", arguments)
                    self.assertEqual(failure.exception.code, code)
            anonymous = self.adapter(root, account_owner=lambda: None)
            for operation_id, payload in (
                ("credentials.list", {}),
                ("credentials.save", {"venue": "TEST", "mode": "demo", "values": {"api_key": "x"}}),
            ):
                with self.subTest(operation_id=operation_id), self.assertRaises(OwnerFailure) as failure:
                    anonymous.execute(operation_id, payload)
                self.assertEqual(failure.exception.code, "account_required")

    def test_credentials_refuse_a_linked_credentials_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            outside = root / "outside"
            outside.write_text("TEST_DEMO_API_KEY=secret\n", encoding="utf-8")
            path = root / "accounts" / ACCOUNT / ".env"
            path.parent.mkdir(parents=True)
            path.symlink_to(outside)
            with patch.dict(os.environ, {"ALGOROVER_HOME": str(root)}), self.assertRaises(OwnerFailure) as failure:
                self.adapter(root).execute("credentials.delete", {"venue": "TEST", "mode": "demo"})
            self.assertEqual(failure.exception.code, "credential_store_error")
            self.assertEqual(outside.read_text(encoding="utf-8"), "TEST_DEMO_API_KEY=secret\n")



    def test_workspace_operations_require_an_account(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            adapter = self.adapter(Path(temporary), account_owner=lambda: None)
            for operation_id, arguments in (
                ("workspace.configuration.get", {"strategy": "sample", "configuration": "default", "locale": "en"}),
                ("workspace.configuration.open", {"strategy": "sample", "configuration": "default", "locale": "en"}),
                ("workspace.configuration.save", {
                    "strategy": "sample", "configuration": "default", "base_configuration": "default",
                    "expected_revision": None, "target_id": "BINANCE", "settings": {}, "locale": "en"}),
                ("workspace.configuration.reset", {
                    "strategy": "sample", "configuration": "default", "expected_revision": None, "locale": "en"}),
            ):
                with self.subTest(operation_id=operation_id), self.assertRaises(OwnerFailure) as failure:
                    adapter.execute(operation_id, arguments)
                self.assertEqual(failure.exception.code, "account_required")

    def test_catalog_projection_removes_server_only_localization_fields(self) -> None:
        projected = _strategies({"strategies": [{
            "slug": "alpha",
            "name": "Alpha",
            "description": "Dashboard detail",
            "content_locale": "en",
            "warnings": [],
        }]})
        self.assertEqual(projected, [{"slug": "alpha", "name": "Alpha", "warnings": []}])

    def installed(self, root: Path) -> None:
        strategy = root / "accounts" / ACCOUNT / "strategies" / "alpha"
        (strategy / "configs").mkdir(parents=True)
        (strategy / ".marketplace.json").write_text(json.dumps({"source": "algorover-marketplace", "slug": "alpha", "version": "1.2.3", "package_sha256": "b" * 64}))
        (strategy / "strategy.py").write_text("strategy = True\n")
        (strategy / "configs" / "default.json").write_text("{}")

    def adapter(self, root: Path, *, account_owner=None, identity_status_owner=None, logout_owner=None,
                real_config=False) -> LiveRuntimeOperations:
        return LiveRuntimeOperations(
            root,
            runtime_id=RUNTIME_ID,
            inspection=FakeInspection(),
            jobs=StubJobs(root / "runtime-jobs"),
            account_owner=account_owner or (lambda: ACCOUNT),
            search_owner=lambda arguments: {"strategies": []},
            discover_owner=lambda arguments: {"contract_version": "2.1", "strategies": [], "candidate_count": 0},
            inspect_owner=lambda arguments: {"strategy": {}},
            recommend_owner=lambda arguments: {"cards": []},
            detail_owner=lambda arguments: {"config_schema": {"type": "object", "additionalProperties": True}},
            config_owner=None if real_config else (
                lambda arguments: {"venue": arguments.get("venue") or "BINANCE", "config": {"strategy": {}}}),
            identity_status_owner=identity_status_owner,
            logout_owner=logout_owner,
        )

    def test_discover_owner_result_is_not_down_projected_to_v1(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            response = {"contract_version": "2.1", "strategies": [], "candidate_count": 0, "facets": {}}
            adapter = LiveRuntimeOperations(
                Path(temporary),
                runtime_id=RUNTIME_ID,
                discover_owner=lambda request: response,
            )
            result = adapter.execute(
                "catalog.strategy.discover",
                {"locale": "en", "diversity": "none", "limit": 10},
            )
            self.assertEqual(result.output, response)

    def wait(self, adapter: LiveRuntimeOperations, job_ref: str, owner_scope: str | None = ACCOUNT) -> dict:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            value = adapter.jobs.status(job_ref, owner_scope=owner_scope)
            if value["state"] in {"completed", "failed", "cancelled"}:
                return value
            time.sleep(0.02)
        self.fail("job did not finish")

    def test_configuration_and_backtest_recheck_account_package_and_schema(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); self.installed(root)
            adapter = self.adapter(root)
            request = {"strategy_slug": "alpha", "strategy_version": "1.2.3", "preset": "default", "overrides": {"venue": "BINANCE", "period_days": 30}, "account_ref": ACCOUNT}
            resolved = adapter.execute("strategy.configuration.resolve", request).output
            self.assertEqual(resolved["package_digest"], f"sha256:{'b' * 64}")
            with patch("algorover_backtest_core.preset_schema.resolve_preset", return_value={}):
                started = adapter.execute("backtest.run.start", {**request, "package_digest": resolved["package_digest"], "config_schema_digest": resolved["config_schema_digest"], "idempotency_key": "backtest-key-0001"})
            done = self.wait(adapter, started.job_ref)
            self.assertEqual(done["state"], "completed", done)
            # The task process runs for the requesting account in this product's state root.
            self.assertEqual((done["result"]["account"], done["result"]["home"]), (ACCOUNT, str(root)))
            self.assertEqual(done["result"]["arguments"]["strategy"], "alpha")
            with self.assertRaises(OwnerFailure) as stale:
                adapter.execute("backtest.run.start", {**request, "package_digest": "sha256:" + "0" * 64, "config_schema_digest": resolved["config_schema_digest"], "idempotency_key": "backtest-key-0002"})
            self.assertEqual(stale.exception.code, "strategy_identity_changed")
            with self.assertRaises(OwnerFailure) as account:
                adapter.execute("strategy.configuration.resolve", {**request, "account_ref": "c" * 64})
            self.assertEqual(account.exception.code, "account_mismatch")

    def test_configuration_resolve_drops_the_release_path_flag(self) -> None:
        # strategy.is_backtest in configs/default.json selects the Marketplace release path;
        # the config class has no such field and its schema forbids unknown keys.
        schema = {"$ref": "#/$defs/SampleConfig", "$defs": {"SampleConfig": {
            "type": "object", "additionalProperties": False, "properties": {"fast_period": {"type": "integer"}}}}}
        for strategy_values, error in (({"is_backtest": False, "fast_period": 12}, None),
                                       ({"is_live": False, "fast_period": 12}, "invalid_product_input")):
            with self.subTest(values=strategy_values), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary); self.installed(root)
                adapter = self.adapter(root)
                adapter.workspace._detail = lambda arguments: {"config_schema": schema}
                adapter.workspace._config = lambda arguments: {"venue": "BINANCE", "config": {"strategy": dict(strategy_values)}}
                request = {"strategy_slug": "alpha", "strategy_version": "1.2.3", "preset": "default",
                           "overrides": {"venue": "BINANCE", "period_days": 30}, "account_ref": ACCOUNT}
                if error is not None:
                    with self.assertRaises(OwnerFailure) as refused:
                        adapter.execute("strategy.configuration.resolve", request)
                    self.assertEqual(refused.exception.code, error)
                    continue
                resolved = adapter.execute("strategy.configuration.resolve", request).output
                self.assertEqual(resolved["resolved_configuration"]["configuration"]["strategy"], {"fast_period": 12})

    def test_backtest_uses_resolved_preset_and_preserves_workspace_plan(self) -> None:
        for configuration_name in ("doudou", "default"):
            with self.subTest(configuration=configuration_name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.installed(root)
                plan = {
                    "configuration": configuration_name, "base_preset": "default",
                    "configuration_revision": 2, "configuration_sha256": "c" * 64,
                    "venue": "OKX", "period_days": 30,
                    "settings": {
                        "starting_balances": {"main": 2500}, "leverages": {"main": 3},
                        "order_fraction": 0.4, "max_total_exposure_fraction": 0.8,
                        "max_equivalent_leverage": 2,
                        "maker_fee_bps": {"main": 2}, "taker_fee_bps": {"main": 5},
                    },
                }
                projected = {
                    "workspace": {"active_configuration": {"revision": 2, "base_config_sha256": "d" * 64, "stale": False}},
                    "workspace_digest": "e" * 64, "resolved_plan": plan,
                }
                request = {
                    "strategy_slug": "alpha", "strategy_version": "1.2.3",
                    "preset": configuration_name, "account_ref": ACCOUNT,
                    "overrides": {"workspace": {
                        "configuration": configuration_name, "revision": 2,
                        "base_config_sha256": "d" * 64, "workspace_digest": "e" * 64,
                        "period_days": 30,
                    }},
                }
                adapter = self.adapter(root)
                with (
                    patch.object(adapter.workspace, "workspace_get", return_value=projected),
                    patch("algorover_backtest_core.preset_schema.resolve_preset", return_value={}),
                ):
                    resolved = adapter.execute("strategy.configuration.resolve", request).output
                    self.assertEqual(resolved["resolved_configuration"]["preset"], "default")
                    started = adapter.execute("backtest.run.start", {
                        **request, "package_digest": resolved["package_digest"],
                        "config_schema_digest": resolved["config_schema_digest"],
                        "idempotency_key": "workspace-backtest-key",
                    })
                    arguments = self.wait(adapter, started.job_ref)["result"]["arguments"]
                    command = backtest_argv(arguments)
                    for flag, value in {
                        "--preset": "default", "--venue": "OKX",
                        "--workspace-configuration": configuration_name,
                        "--workspace-revision": "2", "--workspace-digest": "c" * 64,
                        "--starting-balance": "2500", "--leverage": "3",
                        "--order-fraction": "0.4", "--max-total-exposure-fraction": "0.8",
                        "--max-equivalent-leverage": "2",
                        "--maker-fee-bps": "2", "--taker-fee-bps": "5",
                    }.items():
                        self.assertEqual(command[command.index(flag) + 1], value)
                    from datetime import datetime
                    start = datetime.fromisoformat(command[command.index("--start") + 1])
                    end = datetime.fromisoformat(command[command.index("--end") + 1])
                    self.assertEqual((end - start).days, 30)
                    for field, changed in (
                        ("revision", 3), ("base_config_sha256", "f" * 64),
                        ("workspace_digest", "f" * 64),
                    ):
                        stale = {**request["overrides"]["workspace"], field: changed}
                        with self.subTest(stale=field), self.assertRaises(OwnerFailure) as raised:
                            adapter.execute("backtest.run.start", {
                                **request, "overrides": {"workspace": stale},
                                "package_digest": resolved["package_digest"],
                                "config_schema_digest": resolved["config_schema_digest"],
                                "idempotency_key": "stale-workspace-backtest-key",
                            })
                        self.assertEqual(raised.exception.code, "workspace_identity_changed")

    def test_trading_start_uses_resolved_preset_and_preserves_workspace_plan(self) -> None:
        from algorover.strategies import presets

        for mode in ("demo", "live"):
            for configuration_name, base_preset in (
                ("hhh", "default"), ("default", "default"), ("custom", "balanced"), ("balanced", "default"),
            ):
                with self.subTest(mode=mode, configuration=configuration_name, base_preset=base_preset), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    self.installed(root)
                    strategies = root / "accounts" / ACCOUNT / "strategies"
                    configs = strategies / "alpha" / "configs"
                    source = {
                        "strategy": {
                            "signal_period": 12,
                            "initial_capital": 100_000,
                            "leverage": 1,
                            "order_fraction": 0.4,
                            "max_total_exposure_fraction": 0.8,
                        },
                        "backtest": {
                            "markets": [{
                                "venue": "BINANCE", "instrument_id": "ETHUSDT-PERP.BINANCE",
                                "bar_type": "ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                            }],
                            "venues": {"BINANCE": {
                                "starting_balance": 100_000, "default_leverage": 1,
                                "maker_fee_bps": 2, "taker_fee_bps": 7,
                            }},
                        },
                    }
                    (configs / f"{base_preset}.json").write_text(json.dumps(source), encoding="utf-8")
                    if configuration_name == "balanced" and base_preset == "default":
                        # A valid same-name package preset must not replace the reviewed base.
                        collision = {**source, "strategy": {"signal_period": 99}}
                        (configs / "balanced.json").write_text(json.dumps(collision), encoding="utf-8")
                    plan = {
                        "configuration": configuration_name, "base_preset": base_preset,
                        "configuration_revision": 2, "configuration_sha256": "c" * 64,
                        "venue": "BINANCE", "period_days": None,
                        "settings": {
                            "starting_balances": {"main": 2500}, "leverages": {"main": 3},
                            "order_fraction": 0.4, "max_total_exposure_fraction": 0.8,
                            "max_equivalent_leverage": 2,
                            "maker_fee_bps": {"main": 0}, "taker_fee_bps": {"main": 5},
                        },
                    }
                    projected = {
                        "workspace": {"active_configuration": {"revision": 2, "base_config_sha256": "d" * 64, "stale": False}},
                        "workspace_digest": "c" * 64, "resolved_plan": plan,
                    }
                    request = {
                        "strategy_slug": "alpha", "strategy_version": "1.2.3", "preset": configuration_name,
                        "account_ref": ACCOUNT, "overrides": {"workspace": {
                            "configuration": configuration_name, "revision": 2,
                            "base_config_sha256": "d" * 64, "workspace_digest": "c" * 64, "period_days": None,
                        }},
                    }
                    adapter = self.adapter(root, real_config=True)
                    with (
                        patch.object(adapter.workspace, "workspace_get", return_value=projected),
                        patch.object(presets, "strategies_root", return_value=strategies),
                    ):
                        resolved = adapter.execute("strategy.configuration.resolve", request).output
                        assert resolved is not None
                        configuration = resolved["resolved_configuration"]
                        self.assertEqual(configuration["preset"], base_preset)
                        # The trading engine turns the resolved configuration into the same
                        # selection the retired CLI command received (trading_engine.prepare).
                        args = prepare.trading_arguments(mode, "BINANCE", "alpha", configuration)
                        selected, loaded = presets.load_preset(SimpleNamespace(name=args.strategy), args.preset)
                        self.assertEqual(selected, base_preset)
                        applied = run_record.workspace_preset(presets.resolve_preset(loaded, args.venue), args)
                        self.assertEqual(applied["strategy"], {
                            "signal_period": 12,
                            "initial_capital": 2500,
                            "leverage": 3,
                            "order_fraction": 0.4,
                            "max_total_exposure_fraction": 0.8,
                            "max_equivalent_leverage": 2,
                        })
                        self.assertEqual(applied["backtest"]["venues"]["BINANCE"], {
                            "starting_balance": 2500, "default_leverage": 1,
                            "maker_fee_bps": 0, "taker_fee_bps": 5,
                        })
                        self.assertEqual(run_record.workspace_snapshot(args), {
                            "name": configuration_name, "revision": 2, "sha256": "c" * 64,
                        })
                        self.assertEqual((args.strategy, args.preset, args.venue, args.confirm_live),
                                         ("alpha", base_preset, "BINANCE", mode == "live"))
                        self.assertEqual(json.loads((configs / f"{base_preset}.json").read_text(encoding="utf-8")), source)

    def test_trading_arguments_preserve_package_preset_without_workspace(self) -> None:
        for mode in ("demo", "live"):
            for preset in ("default", "balanced"):
                with self.subTest(mode=mode, preset=preset):
                    args = prepare.trading_arguments(mode, "BINANCE", "alpha-beta",
                                                     {"preset": preset, "venue": "BINANCE", "workspace_plan": None})
                    self.assertEqual((args.strategy, args.preset, args.venue, args.workspace_configuration,
                                      args.instrument_id), ("alpha_beta", preset, "BINANCE", None, None))
                    pinned = prepare.trading_arguments(mode, "BINANCE", "alpha", {
                        "preset": preset, "venue": "BINANCE", "workspace_plan": None,
                        "resolved_market": {"instrument_id": "ETHUSDT-PERP.BINANCE",
                                            "bar_type": "ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"}})
                    self.assertEqual((pinned.instrument_id, pinned.bar_type),
                                     ("ETHUSDT-PERP.BINANCE", "ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"))

    def test_strategy_parameter_overrides_are_refused_and_the_backtest_runs_the_package(self) -> None:
        """ADR 0016: changed parameters are a custom strategy revision; a run never overrides them."""
        from algorover.application.cli import build_parser

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); self.installed(root)
            adapter = self.adapter(root)
            request = {"strategy_slug": "alpha", "strategy_version": "1.2.3", "preset": "default", "account_ref": ACCOUNT,
                       "overrides": {"venue": "BINANCE", "strategy": {"period": 21}}}
            with self.assertRaises(OwnerFailure) as refused:
                adapter.execute("strategy.configuration.resolve", request)
            self.assertEqual(refused.exception.code, "configuration_invalid")
            request["overrides"] = {"venue": "BINANCE"}
            resolved = adapter.execute("strategy.configuration.resolve", request).output
            self.assertNotIn("strategy_overrides", resolved["resolved_configuration"])
            with patch("algorover_backtest_core.preset_schema.resolve_preset", return_value={}):
                started = adapter.execute("backtest.run.start", {
                    **request, "package_digest": resolved["package_digest"],
                    "config_schema_digest": resolved["config_schema_digest"], "idempotency_key": "override-key-0001"})
            arguments = self.wait(adapter, started.job_ref)["result"]["arguments"]
            self.assertNotIn("strategy_overrides", arguments)
            self.assertEqual(build_parser().parse_args(backtest_argv(arguments)).set, [])

    def test_backtest_without_workspace_keeps_package_preset_and_rejects_known_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.installed(root)
            strategies = root / "accounts" / ACCOUNT / "strategies"
            (strategies / "alpha" / "configs" / "custom_package_preset.json").write_text("{}")
            payload = {"strategy": "alpha", "preset": "custom_package_preset", "venue": "OKX", "period_days": 90}
            with patch("algorover_backtest_core.preset_schema.resolve_preset", return_value={}):
                prepared = prepare_backtest(strategies, payload)
                command = backtest_argv({**prepared, "workspace_plan": None, "resolved_market": None})
                self.assertEqual(command[command.index("--preset") + 1], "custom_package_preset")
                self.assertNotIn("--workspace-configuration", command)
                for changes, code in (({"preset": "missing"}, "backtest_preset_unknown"),
                                      ({"period_days": 7}, "backtest_period_invalid"),
                                      ({"strategy": "absent"}, "strategy_not_installed")):
                    with self.subTest(code=code), self.assertRaises(BacktestConfigurationError) as raised:
                        prepare_backtest(strategies, {**payload, **changes})
                    self.assertEqual(raised.exception.code, code)

    def test_core_read_operations_share_runtime_and_product_state(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.installed(root)
            run = root / "accounts" / ACCOUNT / "strategies" / "alpha" / "runs" / "run-001"
            run.mkdir(parents=True)
            (run / "run.json").write_text(json.dumps({
                "run_id": "run-001",
                "mode": "backtest",
                "strategy": {"name": "alpha", "preset": "default"},
                "metrics": {"return_pct": 2.5},
            }))
            adapter = self.adapter(root)
            connections = adapter.execute("connection.list", {}).output["connections"]
            self.assertEqual(connections[-1]["state"], "ready")
            self.assertNotIn(ACCOUNT, json.dumps(connections))
            runtime = adapter.execute("runtime.status.get", {}).output
            self.assertEqual((runtime["runtime_id"], runtime["profile"]), (RUNTIME_ID, "live"))
            locks = root / "accounts" / ACCOUNT / "strategies" / ".locks"
            locks.mkdir()
            (locks / "trading-start.lock").write_text("", encoding="utf-8")
            installed = adapter.execute("strategy.installed.list", {"limit": 10}).output
            self.assertEqual([item["slug"] for item in installed["strategies"]], ["alpha"])
            self.assertEqual(installed["strategies"][0]["version"], "1.2.3")
            self.assertEqual(installed["strategies"][0]["package_digest"], "sha256:" + "b" * 64)
            runs = adapter.execute("backtest.result.list", {"limit": 10}).output
            self.assertEqual(runs["runs"][0]["run_ref"], "run-001")
            self.assertTrue(runs["runs"][0]["completed_at"].endswith("Z"))
            detail = adapter.execute("backtest.result.get", {"run_ref": "run-001"}).output
            self.assertEqual(detail["run"]["metrics"]["return_pct"], 2.5)
            self.assertNotIn("trade_report", detail["run"])  # a run saved before the report existed

    def test_backtest_result_carries_the_trade_report_without_its_trade_list(self) -> None:
        summary = {
            "schema_version": 1,
            "starting_balance": 10000.0,
            "overview": {"all": {"net_profit": 52.75, "profit_factor": None, "note": "a } and \"trades\": [ in text"},
                         "long": {"net_profit": 35.0}, "short": {"net_profit": 17.75}},
            "trade_stats": {"all": {"total": 2, "win_rate": 1.0}, "long": {"total": 1}, "short": {"total": 1}},
            "buy_and_hold": [{"instrument_id": "BTCUSDT-PERP.BINANCE", "first_close": 100.0, "last_close": 110.0,
                              "return_pct": 10.0}],
        }
        trade = {"index": 1, "instrument_id": "BTCUSDT-PERP.BINANCE", "side": "long", "pnl": 35.0, "open": False}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.installed(root)
            runs = root / "accounts" / ACCOUNT / "strategies" / "alpha" / "runs"
            adapter = self.adapter(root)

            def saved(run_id: str, report: str | None) -> dict:
                (runs / run_id).mkdir(parents=True)
                (runs / run_id / "run.json").write_text(json.dumps({"run_id": run_id, "mode": "backtest", "metrics": {}}))
                if report is not None:
                    (runs / run_id / "trade_report.json").write_text(report, encoding="utf-8")
                return adapter.execute("backtest.result.get", {"run_ref": run_id}).output["run"]

            # The file as backtest-core writes it: indented, the trade list last.
            written = saved("run-101", json.dumps({**summary, "trades": [trade] * 3}, indent=2))
            self.assertEqual(written["trade_report"], summary)
            # The list alone is far larger than what is read; the summary before it still arrives whole.
            long_run = saved("run-102", json.dumps({**summary, "trades": [trade] * 40_000}, indent=2))
            self.assertEqual(long_run["trade_report"], summary)
            # No list at all, compact separators: still the same object.
            self.assertEqual(saved("run-103", json.dumps(summary, separators=(",", ":")))["trade_report"], summary)
            # Unreadable reports leave the run readable and simply carry no report.
            for run_id, report in (("run-104", "{\"schema_version\": 1, \"overview\": {\"all\""),
                                   ("run-105", "[1, 2]"), ("run-106", "{}"), ("run-107", "")):
                with self.subTest(report=report):
                    self.assertNotIn("trade_report", saved(run_id, report))
            # The summary itself does not fit in what is read: nothing partial is returned.
            oversized = json.dumps({"schema_version": 1, "overview": {"all": {"padding": "x" * 1_100_000}}, "trades": []})
            self.assertNotIn("trade_report", saved("run-108", oversized))

    def test_identity_operations_are_secret_free_and_owner_backed(self) -> None:
        logged_out = []
        with tempfile.TemporaryDirectory() as temporary:
            adapter = self.adapter(
                Path(temporary),
                identity_status_owner=lambda: {"authenticated": True, "account_ref": ACCOUNT},
                logout_owner=lambda **kwargs: logged_out.append(kwargs) or {},
            )
            self.assertTrue(adapter.execute("identity.status.get", {}).output["authenticated"])
            self.assertEqual(adapter.execute("identity.logout", {"local_only": True}).output, {"logged_out": True})
            self.assertEqual(logged_out, [{"all_devices": False, "local_only": True}])

    def test_install_runs_once_per_idempotency_key_as_a_task(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); self.installed(root)
            adapter = self.adapter(root)
            install = {"strategy_slug": "alpha", "strategy_version": "1.2.3", "idempotency_key": "install-key-0001"}
            first = adapter.execute("strategy.install", install)
            done = self.wait(adapter, first.job_ref)
            self.assertEqual(done["result"]["arguments"],
                             {"strategy_slug": "alpha", "strategy_version": "1.2.3", "runtime_id": RUNTIME_ID})
            self.assertEqual(adapter.execute("strategy.install", install).job_ref, first.job_ref)
            self.assertEqual(len(list((root / "runtime-jobs").glob("job_*.json"))), 1)

    def test_install_job_preserves_controlled_marketplace_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            adapter = self.adapter(Path(temporary))
            started = adapter.execute("strategy.install", {
                "strategy_slug": "quota",
                "strategy_version": "1.2.3",
                "idempotency_key": "install-failure-key-001",
            })
            failed = self.wait(adapter, started.job_ref)
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["failure"]["code"], "download_quota_unavailable")
        self.assertEqual(failed["failure"]["category"], "unavailable")
        self.assertTrue(failed["failure"]["retry"]["safe"])
        self.assertTrue(failed["failure"]["retry"]["advised"])
        self.assertEqual(failed["failure"]["recovery"], {"kind": "retry_later"})
        self.assertIsNone(failed["failure"]["diagnostic_id"])

    def test_non_live_jobs_are_hidden_after_account_switch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); self.installed(root)
            active_account = [ACCOUNT]
            adapter = self.adapter(root, account_owner=lambda: active_account[0])
            started = adapter.execute("strategy.install", {"strategy_slug": "slow", "strategy_version": "1.0.0",
                                                           "idempotency_key": "account-install-key"})
            active_account[0] = "b" * 64
            with self.assertRaises(OwnerFailure) as hidden:
                adapter.execute("job.status.get", {"job_ref": started.job_ref})
            self.assertEqual(hidden.exception.code, "job_not_found")
            (root / "release").touch()
            self.assertEqual(self.wait(adapter, started.job_ref)["state"], "completed")

    def test_linux_runtime_rejects_longbridge_before_product_owner_call(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); self.installed(root)
            adapter = LiveRuntimeOperations(
                root,
                runtime_id=RUNTIME_ID,
                capabilities={"nautilus": True, "longbridge": False},
                account_owner=lambda: ACCOUNT,
                search_owner=lambda arguments: {"strategies": []},
                inspect_owner=lambda arguments: {"strategy": {}},
                recommend_owner=lambda arguments: {"cards": []},
                detail_owner=lambda arguments: {"config_schema": {"type": "object", "additionalProperties": True}},
                config_owner=lambda arguments: self.fail("Longbridge config owner must not run"),
            )
            with self.assertRaises(OwnerFailure) as unavailable:
                adapter.execute(
                    "strategy.configuration.resolve",
                    {
                        "strategy_slug": "alpha",
                        "strategy_version": "1.2.3",
                        "preset": "default",
                        "overrides": {"venue": "LONGBRIDGE"},
                        "account_ref": ACCOUNT,
                    },
                )
            self.assertEqual(unavailable.exception.code, "capability_unavailable")


class BrowserOperationTests(unittest.TestCase):
    """Operations the Host-served front end uses (docs/architecture/design/12 section 5, D24)."""

    def adapter(self, root: Path) -> LiveRuntimeOperations:
        return LiveRuntimeOperations(root, runtime_id=RUNTIME_ID, inspection=FakeInspection(),
                                     jobs=StubJobs(root / "runtime-jobs"), account_owner=lambda: ACCOUNT)

    def test_config_installed_view_and_result_view(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"ALGOROVER_HOME": temporary}):
            root = Path(temporary)
            package = root / "accounts" / ACCOUNT / "strategies" / "alpha"
            (package / "configs").mkdir(parents=True)
            (package / ".marketplace.json").write_text(json.dumps({"slug": "alpha", "version": "1.0.0"}))
            (package / "marketplace.json").write_text(json.dumps({"name": "Alpha", "summary": "Trend",
                                                                 "translations": {"zh-CN": {"name": "阿尔法"}}}))
            (package / "configs" / "default.json").write_text(json.dumps({"backtest": {"venues": {"BINANCE": {}}}}))
            run = package / "runs" / "run-00000001"
            run.mkdir(parents=True)
            (run / "run.json").write_text(json.dumps({"mode": "backtest"}))
            (run / "positions.csv").write_text("position_id,instrument_id,entry,ts_opened,ts_closed,avg_px_open,avg_px_close,realized_pnl\n"
                                               "P-1,ETHUSDT-PERP.BINANCE,BUY,2026-09-27 00:00:00+00:00,,2520.74,,\n")
            adapter = self.adapter(root)
            config = adapter.execute("app.config.get", {}).output
            self.assertEqual((config["product"], config["runtime_id"]), ("algorover", RUNTIME_ID))
            view = adapter.execute("strategy.installed.view", {"locale": "zh-CN"}).output["strategies"]
            self.assertEqual((view[0]["name"], view[0]["display_name"], view[0]["venue_model"]),
                             ("alpha", "阿尔法", "single_venue"))
            browsed = adapter.execute("backtest.result.browse", {}).output["runs"]
            self.assertEqual([(run["run_id"], run["status"]) for run in browsed], [("run-00000001", "COMPLETE")])
            detail = adapter.execute("backtest.result.view", {"run_ref": "run-00000001"}).output["run"]
            # Only the fields the price chart marks; fills are paged by backtest.result.fills.
            self.assertEqual((detail["status"], "fills" in detail), ("COMPLETE", False))
            # run.json only knows the package directory: the name is looked up when the run is read.
            self.assertEqual(detail["strategy_display_names"], {"en": "Alpha", "zh-CN": "阿尔法"})
            self.assertEqual(adapter.execute("strategy.display.names", {"slugs": ["alpha", "missing", "alpha"]}).output,
                             {"names": {"alpha": {"en": "Alpha", "zh-CN": "阿尔法"}}})
            self.assertEqual(detail["positions"], [{"instrument_id": "ETHUSDT-PERP.BINANCE", "entry": "BUY",
                                                    "ts_opened": "2026-09-27 00:00:00+00:00", "ts_closed": "",
                                                    "avg_px_open": "2520.74", "avg_px_close": ""}])
            with self.assertRaises(OwnerFailure) as missing:
                adapter.execute("backtest.result.view", {"run_ref": "run-00000002"})
            self.assertEqual(missing.exception.code, "run_not_found")

    def test_result_fills_pages_orders_in_fill_time_order_with_position_roles(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"ALGOROVER_HOME": temporary}):
            root = Path(temporary)
            run = root / "accounts" / ACCOUNT / "strategies" / "alpha" / "runs" / "run-00000001"
            run.mkdir(parents=True)
            (run / "run.json").write_text(json.dumps({"mode": "backtest"}))
            eth, btc = "ETHUSDT-PERP.BINANCE", "BTCUSDT-PERP.BINANCE"
            # Nautilus sorts fills.csv by client order id, so "-10" comes before "-2" and a limit
            # order created first can fill last.
            fills = [
                ("O-20260927-000000-001-000-10", eth, "SELL", "MARKET", "0.2", "2530", "2026-09-27 00:03:00+00:00", "['0.2 USDT']"),
                ("O-20260927-000000-001-000-2", eth, "SELL", "LIMIT", "0.4", "2525", "2026-09-27 00:05:00+00:00", "['0.1 USDT', '0.001 BNB']"),
                ("O-20260927-000000-001-000-3", btc, "BUY", "MARKET", "0.01", "65000", "2026-09-27 00:01:00+00:00", "['0.5 USDT']"),
                ("O-20260927-000000-001-000-4", eth, "BUY", "MARKET", "0.4", "2521", "2026-09-27 00:00:00+00:00", "[]"),
                ("O-20260927-000000-001-000-5", eth, "BUY", "MARKET", "0.2", "2522", "2026-09-27 00:02:00+00:00", "['0.2 USDT']"),
            ]
            (run / "fills.csv").write_text("client_order_id,instrument_id,side,type,quantity,filled_qty,avg_px,liquidity_side,"
                                           "slippage,commissions,ts_last\n" + "".join(
                f'{order},{instrument},{side},{kind},{quantity},{quantity},{price},TAKER,0.0,"{fees}",{ts}\n'
                for order, instrument, side, kind, quantity, price, ts, fees in fills))
            (run / "positions.csv").write_text(
                "position_id,instrument_id,opening_order_id,closing_order_id,realized_pnl\n"
                f"P-1,{eth},O-20260927-000000-001-000-4,O-20260927-000000-001-000-10,4.5 USDT\n"
                f"P-2,{eth},O-20260927-000000-001-000-10,O-20260927-000000-001-000-2,-1.25 USDT\n"
                f"P-3,{btc},O-20260927-000000-001-000-3,,\n")
            adapter = self.adapter(root)

            first = adapter.execute("backtest.result.fills", {"run_ref": "run-00000001", "limit": 3}).output
            self.assertEqual((first["total"], first["has_more"], first["instruments"]), (5, True, [btc, eth]))
            self.assertEqual([(item["order_id"][-2:], item["action"]) for item in first["items"]],
                             [("-4", "open"), ("-3", "open"), ("-5", "adjust")])
            self.assertEqual(first["items"][0], {
                "order_id": "O-20260927-000000-001-000-4", "ts": "2026-09-27T00:00:00+00:00", "instrument_id": eth,
                "side": "BUY", "order_type": "MARKET", "quantity": "0.4", "price": "2521", "liquidity_side": "TAKER",
                "fees": [], "action": "open", "realized_pnl": None, "quantity_unit": None})
            second = adapter.execute("backtest.result.fills", {"run_ref": "run-00000001", "limit": 3, "offset": 3}).output
            self.assertEqual([(item["action"], item["realized_pnl"], item["fees"]) for item in second["items"]],
                             [("reverse", "4.5 USDT", ["0.2 USDT"]), ("close", "-1.25 USDT", ["0.1 USDT", "0.001 BNB"])])
            self.assertFalse(second["has_more"])
            btc_only = adapter.execute("backtest.result.fills", {"run_ref": "run-00000001", "instrument_id": btc}).output
            self.assertEqual(([item["order_id"][-2:] for item in btc_only["items"]], btc_only["total"]), (["-3"], 1))

            (run / "fills.csv").unlink()
            empty = adapter.execute("backtest.result.fills", {"run_ref": "run-00000001"}).output
            self.assertEqual(empty, {"items": [], "total": 0, "has_more": False, "instruments": []})
            with self.assertRaises(OwnerFailure) as missing:
                adapter.execute("backtest.result.fills", {"run_ref": "run-00000002"})
            self.assertEqual(missing.exception.code, "run_not_found")

    def test_uninstall_refuses_a_strategy_whose_stopped_instance_still_holds_exposure(self) -> None:
        # Deleting the package would leave the position with nothing that can run again to manage it.
        engine = {"trading_account_key": "tak_1", "account_ref": ACCOUNT, "venue": "BINANCE", "mode": "demo", "process": "running"}
        stopped = {"instance_id": "si_1", "strategy": {"slug": "alpha", "version": "1.0.0"},
                   "desired": {"state": "stopped"}, "actual": {"state": "stopped"}}

        def snapshots(position_qty: str, intents: list[dict] | None = None, owner: str = "si_1"):
            exposure = {"state": "owned", "instrument_id": "BTCUSDT-PERP.BINANCE", "instance_id": owner,
                        "position_qty": position_qty, "open_orders": 0}
            return [(engine, {"instances": [stopped], "exposures": [exposure], "open_intents": intents or []})]

        order = {"state": "accepted", "instance_id": "si_1", "instrument_id": "BTCUSDT-PERP.BINANCE",
                 "client_order_id": "O-1", "reduce_only": True}
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"ALGOROVER_HOME": temporary}):
            root = Path(temporary)
            package = root / "accounts" / ACCOUNT / "strategies" / "alpha"
            package.mkdir(parents=True)
            adapter = self.adapter(root)
            for held in (snapshots("0.010"), snapshots("0", [order])):
                with patch("algorover.trading_usage.account_trading_snapshots", return_value=held), \
                        self.assertRaises(OwnerFailure) as refused:
                    adapter.execute("strategy.uninstall", {"strategy": "alpha"})
                self.assertEqual(refused.exception.code, "strategy_has_exposure")
                self.assertTrue(package.exists())
            # A flat stopped instance, or a position another instance owns, does not hold the package.
            with patch("algorover.trading_usage.account_trading_snapshots", return_value=snapshots("0.010", owner="si_2")):
                from algorover.trading_usage import strategy_holdings
                self.assertEqual(strategy_holdings("alpha"), [])
            with patch("algorover.trading_usage.account_trading_snapshots", return_value=snapshots("0")):
                self.assertEqual(adapter.execute("strategy.uninstall", {"strategy": "alpha"}).output,
                                 {"strategy": "alpha", "removed": True})

    def test_uninstall_refuses_strategies_in_use_and_unknown_usage(self) -> None:
        from algorover.trading_usage import StrategyUsageUnknown

        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"ALGOROVER_HOME": temporary}):
            root = Path(temporary)
            package = root / "accounts" / ACCOUNT / "strategies" / "alpha"
            package.mkdir(parents=True)
            adapter = self.adapter(root)
            for usage, code in ((lambda name: [{"instance_id": "si_1"}], "strategy_in_use"),
                                (lambda name: (_ for _ in ()).throw(StrategyUsageUnknown("down")), "trading_service_unavailable")):
                with self.subTest(code=code), patch("algorover.trading_usage.strategy_instances", side_effect=usage), \
                        self.assertRaises(OwnerFailure) as refused:
                    adapter.execute("strategy.uninstall", {"strategy": "alpha"})
                self.assertEqual(refused.exception.code, code)
                self.assertTrue(package.exists())
            with patch("algorover.trading_usage.strategy_instances", return_value=[]):
                self.assertEqual(adapter.execute("strategy.uninstall", {"strategy": "alpha"}).output,
                                 {"strategy": "alpha", "removed": True})
                self.assertFalse(package.exists())
                with self.assertRaises(OwnerFailure) as missing:
                    adapter.execute("strategy.uninstall", {"strategy": "alpha"})
                self.assertEqual(missing.exception.code, "strategy_not_installed")

    def test_history_telemetry_and_job_list(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            adapter = self.adapter(root)
            package = root / "accounts" / ACCOUNT / "strategies" / "alpha"
            package.mkdir(parents=True)
            (package / "marketplace.json").write_text(json.dumps({"name": "Alpha", "translations": {"zh-CN": {"name": "阿尔法"}}}))
            cloud = {"installations": [{"strategy_slug": "alpha", "last_installed_version": "1.0.0"},
                                       {"strategy_slug": "removed", "last_installed_version": "2.0.0"}]}
            with patch("algorover.marketplace_client.account.installation_history", return_value=cloud), \
                    patch("algorover.marketplace_client.account.clear_installation_history", return_value={"deleted": 1}) as clear, \
                    patch("algorover.marketplace_client.behavior_events.record_behavior_event") as record:
                # The cloud history only has slugs; a strategy still installed here gets its names.
                self.assertEqual(adapter.execute("marketplace.history.list", {}).output["installations"], [
                    {"strategy_slug": "alpha", "last_installed_version": "1.0.0", "display_names": {"en": "Alpha", "zh-CN": "阿尔法"}},
                    {"strategy_slug": "removed", "last_installed_version": "2.0.0", "display_names": {}}])
                adapter.execute("marketplace.history.delete", {"strategy_slug": "alpha"})
                clear.assert_called_once_with("alpha")
                adapter.execute("telemetry.behavior.record", {"event": {"event": "page_view"}})
                record.assert_called_once_with({"event": "page_view"})
            started = adapter.execute("strategy.install", {"strategy_slug": "alpha", "strategy_version": "1.0.0",
                                                           "idempotency_key": "list-install-key-01"})
            jobs = adapter.execute("job.list", {"limit": 5}).output["jobs"]
            self.assertEqual([(job["job_ref"], job["kind"]) for job in jobs], [(started.job_ref, "strategy.install")])

    def test_catalog_browse_pages_with_the_signed_in_or_guest_catalog(self) -> None:
        page = {"strategies": [{"slug": "alpha"}], "total": 31, "page": 2, "page_size": 15}
        with tempfile.TemporaryDirectory() as temporary:
            adapter = self.adapter(Path(temporary))
            for signed_in, owner in ((True, "search"), (False, "guest_search")):
                with self.subTest(owner=owner), \
                        patch.object(adapter.identity, "authenticated", return_value=signed_in), \
                        patch(f"algorover.marketplace_client.catalog.{owner}", return_value=page) as called:
                    # ALPACA: a broker stays a filter on declared exchanges (crypto exchanges: test_catalog_venue_search).
                    output = adapter.execute("catalog.strategy.browse", {"query": "trend", "venue": "ALPACA", "locale": "ko",
                                                                         "page": 2, "page_size": 15, "sort": "return"}).output
                    self.assertEqual(output, page)
                    called.assert_called_once_with(query="trend", venue="ALPACA", risk_profile="", min_capacity_usd=None,
                                                   sort="return", locale="ko", page=2, page_size=15, access=None,
                                                   access_order=None, timeout=4.0, attempts=2)
                with self.subTest(owner=owner, access=True), \
                        patch.object(adapter.identity, "authenticated", return_value=signed_in), \
                        patch(f"algorover.marketplace_client.catalog.{owner}", return_value=page) as called:
                    adapter.execute("catalog.strategy.browse", {"access": "redeem_code", "access_order": "redeem_code_first"})
                    self.assertEqual((called.call_args.kwargs["access"], called.call_args.kwargs["access_order"]),
                                     ("redeem_code", "redeem_code_first"))

    def test_catalog_browse_without_a_response_is_a_retry_safe_service_failure(self) -> None:
        from algorover.identity import facade as auth

        with tempfile.TemporaryDirectory() as temporary:
            adapter = self.adapter(Path(temporary))
            with patch.object(adapter.identity, "authenticated", return_value=True), \
                    patch("algorover.identity.facade.authenticated_request",
                          side_effect=auth.AuthError("AUTH_SERVICE_UNAVAILABLE")) as request, \
                    patch("algorover.marketplace_client.transport.time.sleep"), \
                    self.assertLogs("algorover.marketplace_client", "WARNING"), \
                    self.assertRaises(OwnerFailure) as raised:
                adapter.execute("catalog.strategy.browse", {"query": "macd", "page": 1, "page_size": 15})
        self.assertEqual((raised.exception.code, raised.exception.retry_safe), ("auth_service_unavailable", True))
        self.assertEqual(request.call_count, 2)


if __name__ == "__main__":
    unittest.main()
