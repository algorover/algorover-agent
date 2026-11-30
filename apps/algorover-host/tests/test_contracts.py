from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from algorover_core.contracts.schema_validation import validate_instance
from algorover_core.contracts.canonical import canonical_json_bytes
from algorover_core.contracts.errors import ContractError
from algorover_runtime_host.contracts.generate import contracts_root, generate
from algorover_runtime_host.contracts.operation import (
    APP_ONLY_TOOL_NAMES,
    ApprovalClass,
    ConfirmationMode,
    EffectCertainty,
    EffectClass,
    IdempotencyMode,
    MODEL_TOOL_NAMES,
    OperationFailure,
    OperationRegistry,
    ReadbackMode,
    UnknownEffectPolicy,
    first_operation_registry,
)
from algorover_runtime_host.contracts.meta_tools import (
    ConnectionListOutput,
    ResultStateOutput,
    ToolExecuteOutput,
    ResultPresentInput,
    ResultStateInput,
    ToolExecuteInput,
    ToolGetInput,
    ToolSearchInput,
)
from algorover_runtime_host.contracts.runtime_manifest_example import linux_example_manifest
from algorover_core.contracts.runtime_manifest import (
    RuntimeManifestEnvelope,
    RuntimeFile,
    RuntimeFileKind,
    RuntimeProfile,
    TargetOs,
    to_dict as runtime_dict,
    valid_semver,
    validate_target_path,
)
from algorover_core.contracts.version import ContractVersion
from algorover_core.contracts.schema_validation import ensure_supported_schema, validate_instance


class CanonicalContractTests(unittest.TestCase):
    def test_owner_failure_literals_are_declared_by_runtime_contract(self) -> None:
        repository = Path(__file__).resolve().parents[3]
        source_roots = (repository / "python/algorover-live/src",)
        emitted: set[str] = set()
        pattern = re.compile(r'OwnerFailure\(\s*["\x27]([a-z][a-z0-9_]+)["\x27]')
        for source_root in source_roots:
            for path in source_root.rglob("*.py"):
                emitted.update(pattern.findall(path.read_text(encoding="utf-8")))

        declared = {
            code
            for operation in first_operation_registry().payload.operations
            for code in operation.failure_codes
        }
        self.assertTrue(emitted)
        self.assertEqual(emitted - declared, set())
        self.assertIn("market_resolution", declared)

    def test_dashboard_inline_writes_do_not_require_an_impossible_idempotency_field(self) -> None:
        operations = {item.id: item for item in first_operation_registry().payload.operations}
        for operation_id in (
            "credentials.save",
            "credentials.delete",
            "workspace.configuration.save",
            "workspace.configuration.reset",
        ):
            with self.subTest(operation_id=operation_id):
                self.assertEqual(operations[operation_id].safety.idempotency, IdempotencyMode.NONE)

    def test_nested_object_key_order_is_stable_without_reordering_arrays(self) -> None:
        left = {"z": [{"b": 2, "a": 1}], "a": {"d": 4, "c": 3}}
        right = {"a": {"c": 3, "d": 4}, "z": [{"a": 1, "b": 2}]}
        expected = b'{"a":{"c":3,"d":4},"z":[{"a":1,"b":2}]}'
        self.assertEqual(canonical_json_bytes(left), expected)
        self.assertEqual(canonical_json_bytes(right), expected)

    def test_version_accepts_known_minor_and_rejects_future_minor_or_major(self) -> None:
        reader = ContractVersion(1, 2)
        ContractVersion(1, 0).require_supported_by(reader)
        with self.assertRaisesRegex(ContractError, "newer than reader") as minor:
            ContractVersion(1, 3).require_supported_by(reader)
        self.assertEqual(minor.exception.code, "unsupported_minor")
        with self.assertRaisesRegex(ContractError, "unsupported") as major:
            ContractVersion(2, 0).require_supported_by(reader)
        self.assertEqual(major.exception.code, "unsupported_major")

    def test_generated_contracts_are_current_and_legacy_rust_names_are_absent(self) -> None:
        generate(check=True)
        root = contracts_root()
        self.assertFalse((root / "worker-ipc").exists())
        for path in root.rglob("*.json"):
            json.loads(path.read_text(encoding="utf-8"))

    def test_integrated_catalog_contract_allows_auto_and_relevance_and_retires_history(self) -> None:
        from algorover_runtime_host.contracts.operation import first_operation_registry
        from algorover_core.contracts.schema_validation import validate_instance
        operations = {item.id: item for item in first_operation_registry().payload.operations}
        self.assertNotIn("catalog.strategy.versions.list", operations)
        search = operations["catalog.strategy.search"].input_schema
        validate_instance({"query": "d", "locale": "en", "limit": 25, "recommendable_only": False}, search)
        validate_instance({"query": "d", "locale": "en", "sort": "relevance", "limit": 25, "recommendable_only": False}, search)
        discover = operations["catalog.strategy.discover"].input_schema
        validate_instance(
            {
                "query": "BTC trend",
                "locale": "zh-CN",
                "filters": {"asset": ["BTC"], "recommendable_only": True},
                "diversity": "strategy_family",
                "limit": 10,
            },
            discover,
        )
        self.assertEqual(
            discover,
            json.loads((contracts_root() / "generated/server-mcp-owner-export-v2.json").read_text(encoding="utf-8"))["discover"]["input"],
        )

    def test_server_owner_export_is_current(self) -> None:
        repository = Path(__file__).resolve().parents[3]
        server_root = Path(os.environ.get("ALGOROVER_SERVER_ROOT", repository.parent / "algorover-server")).resolve()
        subprocess.run(
            ["node", "apps/algorover-host/scripts/export-server-contracts.mjs", "--check"],
            cwd=repository,
            env={**os.environ, "ALGOROVER_SERVER_ROOT": str(server_root)},
            check=True,
        )
        subprocess.run(
            ["node", "apps/algorover-host/tests/validate-contract-schemas.mjs"],
            cwd=repository,
            env={**os.environ, "ALGOROVER_SERVER_ROOT": str(server_root)},
            check=True,
        )

    def test_contract_import_graph_is_lightweight(self) -> None:
        forbidden = {"nautilus_trader", "pyarrow", "matplotlib", "longbridge"}
        self.assertTrue(forbidden.isdisjoint(sys.modules))

    def test_runtime_schema_validator_fails_closed_for_owner_keywords(self) -> None:
        for value, schema in (
            (float("nan"), {"type": "number", "minimum": 0, "maximum": 10}),
            (0, {"type": "number", "exclusiveMinimum": 0}),
            ({"key": 123}, {"type": "object", "additionalProperties": {"type": "string"}}),
            ([123, "x"], {"type": "array", "prefixItems": [{"type": "string"}, {"type": "integer"}]}),
        ):
            with self.subTest(value=value), self.assertRaises(ContractError):
                validate_instance(value, schema)
        with self.assertRaises(ContractError) as unsupported:
            ensure_supported_schema({"type": "object", "inventedKeyword": True})
        self.assertEqual(unsupported.exception.code, "unsupported_schema_keyword")
        referenced = {
            "$defs": {"row": {"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"], "additionalProperties": False}},
            "$ref": "#/$defs/row",
        }
        validate_instance({"value": 1}, referenced)
        with self.assertRaises(ContractError):
            validate_instance({"value": "wrong"}, referenced)
        with self.assertRaises(ContractError) as remote_reference:
            validate_instance({}, {"$ref": "https://example.test/schema"})
        self.assertEqual(remote_reference.exception.code, "unsupported_schema_reference")


class RuntimeManifestTests(unittest.TestCase):
    def test_linux_example_binds_cpython_sbom_and_disabled_longbridge(self) -> None:
        manifest = linux_example_manifest()
        manifest.validate()
        self.assertEqual(manifest.payload.python.version, "3.12.12")
        self.assertTrue(manifest.payload.python.isolated)
        self.assertFalse(manifest.payload.python.user_site_enabled)
        self.assertFalse(manifest.payload.capabilities["longbridge"].available)
        self.assertEqual(
            manifest.payload.capabilities["longbridge"].reason,
            "linux_initial_release_disabled",
        )
        decoded = RuntimeManifestEnvelope.from_dict(runtime_dict(manifest))
        self.assertEqual(decoded, manifest)

    def test_unknown_fields_escape_paths_and_digest_tampering_fail_closed(self) -> None:
        value = runtime_dict(linux_example_manifest())
        value["unexpected"] = True
        with self.assertRaises(ContractError) as unknown:
            RuntimeManifestEnvelope.from_dict(value)
        self.assertEqual(unknown.exception.code, "unknown_field")

        value = runtime_dict(linux_example_manifest())
        value["payload"]["files"][0]["path"] = "../SBOM.spdx.json"
        with self.assertRaises(ContractError) as path:
            RuntimeManifestEnvelope.from_dict(value)
        self.assertEqual(path.exception.code, "invalid_path")

        value = runtime_dict(linux_example_manifest())
        value["payload"]["files"][0]["size"] += 1
        with self.assertRaises(ContractError) as digest:
            RuntimeManifestEnvelope.from_dict(value)
        self.assertEqual(digest.exception.code, "runtime_mismatch")

        # A manifest from a release that still carried the placeholder field is another format.
        value = runtime_dict(linux_example_manifest())
        value["signatures"] = []
        with self.assertRaises(ContractError) as legacy:
            RuntimeManifestEnvelope.from_dict(value)
        self.assertEqual(legacy.exception.code, "unknown_field")

    def test_archive_identity_is_explicit(self) -> None:
        manifest = linux_example_manifest()
        self.assertEqual(set(runtime_dict(manifest)), {"runtime_id", "payload"})
        self.assertGreater(manifest.payload.archive_size, 0)
        self.assertRegex(manifest.payload.archive_sha256, r"^sha256:[0-9a-f]{64}$")

    def test_semver_and_target_path_boundaries(self) -> None:
        self.assertTrue(valid_semver("1.2.3-alpha.1+build.7"))
        self.assertFalse(valid_semver("1.2.3-01"))
        self.assertFalse(valid_semver("1.2.3-.."))
        for path in ("NUL", "dir/con.txt", "tail. ", "control\x00name"):
            with self.subTest(path=path), self.assertRaises(ContractError):
                validate_target_path(path, TargetOs.WINDOWS)
        manifest = linux_example_manifest()
        colliding = RuntimeFile(
            "sbom.spdx.json",
            RuntimeFileKind.FILE,
            1,
            f"sha256:{'a' * 64}",
            False,
        )
        for target_os in (TargetOs.WINDOWS, TargetOs.MACOS):
            target = replace(manifest.payload.target, os=target_os, libc_family=None, minimum_libc_version=None)
            payload = replace(manifest.payload, target=target, files=(*manifest.payload.files, colliding))
            with self.subTest(target_os=target_os), self.assertRaises(ContractError) as collision:
                RuntimeManifestEnvelope.new(payload)
            self.assertEqual(collision.exception.code, "path_collision")
        unicode_files = (
            RuntimeFile("e\u0301.txt", RuntimeFileKind.FILE, 1, f"sha256:{'b' * 64}", False),
            RuntimeFile("é.txt", RuntimeFileKind.FILE, 1, f"sha256:{'c' * 64}", False),
        )
        mac_target = replace(manifest.payload.target, os=TargetOs.MACOS, libc_family=None, minimum_libc_version=None)
        payload = replace(manifest.payload, target=mac_target, files=tuple(sorted((*manifest.payload.files, *unicode_files), key=lambda item: item.path)))
        with self.assertRaises(ContractError) as unicode_collision:
            RuntimeManifestEnvelope.new(payload)
        self.assertEqual(unicode_collision.exception.code, "path_collision")


class OperationRegistryTests(unittest.TestCase):
    def test_workspace_open_is_a_live_local_write_and_get_remains_read_only(self) -> None:
        operations = {item.id: item for item in first_operation_registry().payload.operations}
        opened = operations["workspace.configuration.open"]
        self.assertEqual(opened.effect, EffectClass.WRITE_LOCAL)
        self.assertEqual(opened.approval, ApprovalClass.OWNER_GUARDED)
        self.assertFalse(opened.model_visible)
        self.assertEqual(opened.profiles, (RuntimeProfile.LIVE,))
        self.assertEqual(operations["workspace.configuration.get"].effect, EffectClass.READ_LOCAL)

    def test_job_status_contract_exposes_strict_runtime_events(self) -> None:
        registry = first_operation_registry()
        operation = next(
            item for item in registry.payload.operations if item.id == "job.status.get"
        )
        base = {
            "job_ref": "job_abcdefghijklmnopqrst",
            "state": "running",
            "progress": {"completed_units": 0, "total_units": 1},
            "failure": None,
            "failure_v2": None,
            "result": None,
            "events": [
                {
                    "schema": "algorover.runtime-event/v1",
                    "event": "order_sizing.approved",
                    "level": "INFO",
                    "stage": "sizing",
                    "strategy_slug": "alpha",
                    "context": {"quantity": 1.0},
                    "run_id": "runtime-event-run-0001",
                }
            ],
        }

        validate_instance(base, operation.output_schema)
        validate_instance({**base, "process_evidence": "running", "can_stop": True}, operation.output_schema)
        for extra in ({"process_evidence": "probably_exited"}, {"can_stop": "true"}):
            with self.assertRaises(ContractError):
                validate_instance({**base, **extra}, operation.output_schema)
        invalid = {**base, "events": [{**base["events"][0], "unexpected": True}]}
        with self.assertRaises(ContractError):
            validate_instance(invalid, operation.output_schema)

    def test_trading_review_operations_are_retired(self) -> None:
        operations = {item.id: item for item in first_operation_registry().payload.operations}
        self.assertNotIn("dashboard.trading.blockers.get", operations)
        self.assertNotIn("dashboard.trading.review", operations)

    def test_meta_tool_inputs_are_strict_and_bounded(self) -> None:
        ToolSearchInput.from_dict({"query": "catalog", "limit": 8})
        ToolGetInput.from_dict({"operation_ids": ["catalog.strategy.search"]})
        ToolExecuteInput.from_dict({"calls": [{"call_id": "c1", "operation_id": "catalog.strategy.search", "schema_revision": f"sha256:{'1' * 64}", "authority": "direct", "arguments": {}}], "presentation": "never"})
        ResultPresentInput.from_dict({"result_ref": "rr_abcdefghijklmnop"})
        ResultStateInput.from_dict({"result_ref": "rr_abcdefghijklmnop", "revision": 0, "action": "read", "binding": None})
        with self.assertRaises(ContractError) as unknown:
            ToolSearchInput.from_dict({"query": "catalog", "invented": True})
        self.assertEqual(unknown.exception.code, "unknown_field")
        with self.assertRaises(ContractError):
            ResultPresentInput.from_dict({"result_ref": "rr_"})
        with self.assertRaises(ContractError):
            ToolSearchInput.from_dict({"query": "catalog", "toolkits": [f"t{i}" for i in range(10_000)]})
        with self.assertRaises(ContractError):
            ToolExecuteInput.from_dict({"calls": [{"call_id": "c1", "operation_id": "catalog.strategy.search", "schema_revision": "1" * 64, "authority": "direct", "arguments": {}}], "presentation": "never"})
        with self.assertRaises(ContractError):
            ResultStateInput.from_dict({"result_ref": "rr_abcdefghijklmnop", "revision": 1, "action": "submit", "binding": {"binding_id": "x" * 257}})
        ConnectionListOutput.from_dict({"connections": []})
        ResultStateOutput.from_dict({"result_ref": "rr_abcdefghijklmnop", "revision": 1, "state": "available", "snapshot": None, "outcome": None, "expires_at": None})
        ToolExecuteOutput.from_dict({"outcomes": [{"call_id": "c1", "operation_id": "catalog.strategy.search", "status": "completed", "effect": "known_no_effect", "retry_safe": True, "output": {}, "job_ref": None, "failure": None}], "result_ref": None})
        with self.assertRaises(ContractError):
            ToolExecuteOutput.from_dict({"outcomes": [{"call_id": "x" * 129, "operation_id": "catalog.strategy.search", "status": "accepted", "effect": "known_no_effect", "retry_safe": True, "output": None, "job_ref": "arbitrary", "failure": None}], "result_ref": None})

    def test_meta_contract_changes_registry_and_runtime_identity(self) -> None:
        registry = first_operation_registry()
        self.assertRegex(registry.payload.meta_contract_digest, r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(linux_example_manifest().payload.operation_registry_digest, registry.registry_digest)
    def test_fixed_tools_and_the_exact_live_surface(self) -> None:
        registry = first_operation_registry()
        registry.validate()
        self.assertEqual(registry.payload.model_tools, MODEL_TOOL_NAMES)
        self.assertEqual(registry.payload.app_only_tools, APP_ONLY_TOOL_NAMES)
        self.assertEqual(
            tuple(surface.route for surface in registry.payload.surfaces),
            ("/mcp/live",),
        )
        self.assertTrue(all(operation.profiles == (RuntimeProfile.LIVE,) for operation in registry.payload.operations))

    def test_venue_availability_is_a_live_read_that_the_model_cannot_call(self) -> None:
        registry = first_operation_registry()
        availability = next(item for item in registry.payload.operations if item.id == "strategy.venue.availability")
        self.assertEqual(availability.profiles, (RuntimeProfile.LIVE,))
        self.assertEqual(availability.effect, EffectClass.READ_LOCAL)
        self.assertEqual(availability.capability_requirements, ())
        self.assertFalse(availability.model_visible)

    def test_market_discover_is_live_read_without_nautilus_capability(self) -> None:
        registry = first_operation_registry()
        discover = next(item for item in registry.payload.operations if item.id == "strategy.market.discover")
        self.assertEqual(discover.profiles, (RuntimeProfile.LIVE,))
        self.assertEqual(discover.effect, EffectClass.READ_LOCAL)
        self.assertEqual(discover.capability_requirements, ())
        self.assertFalse(discover.model_visible)
        self.assertEqual(discover.input_schema["required"], ["strategy_slug", "strategy_version"])
        self.assertTrue(
            {"strategy_slug", "strategy_version", "venues", "resolved_markets"}.issubset(
                discover.output_schema["required"]
            )
        )

    def test_dynamic_strategy_operations_require_package_and_schema_digests(self) -> None:
        registry = first_operation_registry()
        resolve = next(item for item in registry.payload.operations if item.id == "strategy.configuration.resolve")
        self.assertNotIn("package_digest", resolve.input_schema["required"])
        self.assertNotIn("config_schema_digest", resolve.input_schema["required"])
        self.assertTrue({"package_digest", "config_schema_digest"}.issubset(resolve.output_schema["required"]))
        backtest = next(item for item in registry.payload.operations if item.id == "backtest.run.start")
        required = set(backtest.input_schema["required"])
        self.assertTrue({"package_digest", "config_schema_digest", "idempotency_key"}.issubset(required))
        self.assertEqual(backtest.input_schema["properties"]["overrides"]["type"], "object")
        # Trading prepare resolves digests itself (the engine checks the installed package);
        # the signed-in account comes from the Host session, never from the caller.
        prepare = next(item for item in registry.payload.operations if item.id == "trading.instance.prepare")
        self.assertEqual(set(prepare.input_schema["required"]),
                         {"mode", "venue", "strategy_slug", "strategy_version", "preset", "overrides", "idempotency_key"})
        self.assertNotIn("account_ref", prepare.input_schema["properties"])
        install = next(item for item in registry.payload.operations if item.id == "strategy.install")
        cancel = next(item for item in registry.payload.operations if item.id == "job.cancel")
        self.assertIn("idempotency_key", install.input_schema["required"])
        self.assertIn("idempotency_key", cancel.input_schema["required"])
        status = next(item for item in registry.payload.operations if item.id == "job.status.get")
        self.assertIn("result", status.output_schema["required"])
        self.assertEqual(status.output_schema["properties"]["output"]["maxLength"], 32768)
        self.assertNotIn("output", status.output_schema["required"])

    def test_server_owner_parity_contracts_are_versioned_and_closed(self) -> None:
        registry = first_operation_registry()
        recommend = next(item for item in registry.payload.operations if item.id == "catalog.strategy.recommend")
        encoded = json.dumps(recommend.input_schema, sort_keys=True)
        self.assertIn('"const": "2.0"', encoded)
        self.assertIn('"const": "3.0"', encoded)
        for operation_id in ("catalog.strategy.search", "catalog.strategy.inspect", "catalog.strategy.recommend", "strategy.configuration.resolve", "job.status.get", "trading.instance.prepare"):
            operation = next(item for item in registry.payload.operations if item.id == operation_id)
            self.assertNotIn('"additionalProperties": true', json.dumps(operation.output_schema, sort_keys=True))
        slug = next(item for item in registry.payload.operations if item.id == "catalog.strategy.inspect").input_schema["properties"]["slug"]
        self.assertEqual(slug["maxLength"], 80)
        self.assertEqual(slug["pattern"], r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
        version_pattern = next(item for item in registry.payload.operations if item.id == "catalog.strategy.inspect").input_schema["properties"]["version"]["pattern"]
        self.assertIsNotNone(re.fullmatch(version_pattern, "1.2.3-alpha.1+build.7"))
        self.assertIsNone(re.fullmatch(version_pattern, "1.2.3-01"))

    def test_dashboard_open_is_model_visible_and_host_owned(self) -> None:
        from algorover_core.contracts.schema_validation import validate_instance

        operations = {item.id: item for item in first_operation_registry().payload.operations}
        operation = operations["dashboard.open"]
        self.assertTrue(operation.model_visible)
        self.assertEqual(operation.binding, "dashboard.open")
        self.assertEqual(operation.profiles, (RuntimeProfile.LIVE,))
        self.assertEqual(operation.input_schema["required"], [])
        strategy, redeem, custom, page, account = operation.input_schema["properties"]["target"]["oneOf"]
        self.assertEqual(account["required"], ["kind", "venue", "mode"])
        validate_instance({"target": {"kind": "trading_account", "venue": "GATEIO", "mode": "live", "instance_id": "si_abc123"}}, operation.input_schema)
        self.assertEqual(page["properties"]["page"]["enum"], ["strategies", "live"])
        self.assertEqual(strategy["properties"]["kind"]["const"], "strategy")
        self.assertEqual(strategy["required"], ["kind", "slug", "version", "content_sha256"])
        self.assertEqual(redeem["properties"]["kind"]["const"], "redeem")
        self.assertEqual(redeem["required"], ["kind", "code"])
        self.assertEqual(custom["properties"]["kind"]["const"], "custom_strategy")
        self.assertEqual(custom["required"], ["kind", "custom_id"])
        validate_instance({"target": {"kind": "custom_strategy", "custom_id": "k7m2q9", "revision": 3}}, operation.input_schema)
        self.assertNotIn("dashboard.handoff.get", operations)
        valid = {
            "profile": "live",
            "running": True,
            "url": f"http://127.0.0.1:9797/#/_target/v1/strategy/trend-alpha/1.2.3%2Bbuild.1/{'a' * 64}",
            "reused": False,
        }
        validate_instance(valid, operation.output_schema)
        validate_instance({**valid, "url": "http://127.0.0.1:9797/"}, operation.output_schema)
        validate_instance({**valid, "url": "http://127.0.0.1:9797/#/_target/v1/redeem/EP-7K3M-9QX2-H8WD-4TRC"},
                          operation.output_schema)
        for url in ("http://127.0.0.1:9797/#/_target/v1/trading-account/GATEIO/live", "http://127.0.0.1:9797/#/_target/v1/trading-account/GATEIO/demo/si_abc123",
                    "http://127.0.0.1:9797/#/_target/v1/custom/k7m2q9", "http://127.0.0.1:9797/#/_target/v1/custom/k7m2q9/r12",
                    "http://127.0.0.1:9797/#/live"):
            validate_instance({**valid, "url": url}, operation.output_schema)
        for url in (
            f"http://127.0.0.1:9797/#/_target/v1/strategy/trend-alpha/latest/{'a' * 64}",
            f"http://127.0.0.1:9797/#/_target/v1/strategy/{'a' * 81}/1.2.3/{'a' * 64}",
            f"http://127.0.0.1:9797/#/_target/v1/strategy/trend-alpha/1.2.3-{'a' * 59}/{'a' * 64}",
            "http://127.0.0.1:9797/#/_target/v1/redeem/EP%207K3M",
            "http://127.0.0.1:9797/#/_target/v1/redeem/short",
            "http://127.0.0.1:9797/#/_target/v1/custom/K7M2Q9",
            "http://127.0.0.1:9797/#/_target/v1/custom/k7m2q9/r0",
            "http://127.0.0.1:9797/#/account",
            "http://127.0.0.1:9797/#/tasks",
            f"http://127.0.0.1:9797/#/_target/v1/task/view_{'0' * 32}",
            # No sign-in link any more (ADR 0015).
            f"http://127.0.0.1:9797/#launch={'t' * 43}&next=/_target/v1/strategy/trend-alpha/1.2.3/{'a' * 64}",
            "http://127.0.0.1:9797/#/_target/v1/trading-account/gateio/live",
            "http://127.0.0.1:9797/#/_target/v1/trading-account/GATEIO/paper",
            "http://127.0.0.1:9797/#/_target/v1/trading-account/GATEIO/live/job_1",
        ):
            with self.subTest(url=url), self.assertRaises(ContractError):
                validate_instance({**valid, "url": url}, operation.output_schema)

    def test_trading_start_is_exact_attended_and_never_boolean_confirmed(self) -> None:
        operation = next(
            item
            for item in first_operation_registry().payload.operations
            if item.id == "trading.instance.start"
        )
        self.assertEqual(operation.profiles, (RuntimeProfile.LIVE,))
        self.assertIs(operation.effect, EffectClass.EXTERNAL_LIVE)
        self.assertIs(operation.approval, ApprovalClass.ATTENDED)
        self.assertEqual(operation.binding, "trading.instance.start")
        self.assertIs(operation.safety.confirmation, ConfirmationMode.EXACT_PREPARED_INTENT)
        self.assertIs(operation.safety.idempotency, IdempotencyMode.REQUIRED)
        self.assertIs(operation.safety.readback, ReadbackMode.REQUIRED)
        self.assertIs(operation.safety.unknown_effect, UnknownEffectPolicy.STOP_AND_RECONCILE)
        properties = operation.input_schema["properties"]
        self.assertIn("prepared_ref", properties)
        self.assertNotIn("confirm", properties)
        self.assertNotIn("confirm_live", properties)

    def test_failure_list_of_the_real_owner_fits_its_output_schema(self) -> None:
        # The page treats a rejected list as "no failures", so a mismatch would hide every row.
        from algorover.services.diagnostics import FailureDiagnostics
        reason = {"code": "position_mode_unsupported", "parameters": {"venue": "BINANCE", "mode": "demo", "detail": "private"}}
        engine = {"trading_account_key": "tak_waiting", "mode": "demo", "process": "running",
                  "engine": {"state": "connecting", "reason": reason, "since": "2026-10-31T10:29:31Z"}}
        with tempfile.TemporaryDirectory() as directory:
            listed = FailureDiagnostics(Path(directory), "a" * 64, now=datetime(2026, 10, 31, 11, tzinfo=timezone.utc),
                                        trading_snapshots=lambda _account: [(engine, None)],
                                        trading_logs=lambda _key, _output: {"lines": []}).list_failures()
        self.assertEqual(listed["failures"][0]["parameters"], {"venue": "BINANCE", "mode": "demo"})
        operation = next(item for item in first_operation_registry().payload.operations
                         if item.id == "diagnostics.failure.list")
        validate_instance(listed, operation.output_schema)

    def test_google_open_answers_of_the_real_owner_fit_the_dashboard_only_schema(self) -> None:
        from algorover.identity import google_browser
        operation = next(item for item in first_operation_registry().payload.operations
                         if item.id == "identity.login.google.open")
        self.assertFalse(operation.model_visible)
        validate_instance(google_browser._started(None), operation.output_schema)
        validate_instance(google_browser._started("https://api.example.test/api/auth/google/browser?ticket=t"),
                          operation.output_schema)
        for rejected in ({"opened": True, "status": "pending", "browser_opened": False, "authorization_url": "http://api.example.test/x"},
                         {"opened": True, "status": "pending", "browser_opened": False, "authorization_url": "javascript:alert(1)"},
                         {"opened": True, "status": "pending"}):
            with self.assertRaises(ContractError):
                validate_instance(rejected, operation.output_schema)

    def test_invite_code_operations_are_browser_only_and_bound_the_page_input(self) -> None:
        operations = {item.id: item for item in first_operation_registry().payload.operations}
        bind, read = operations["identity.login.referral.set"], operations["account.referral.get"]
        for operation in (bind, read):
            # The invite page lists redeem codes in clear, and a sign-in flow is the browser's alone.
            self.assertFalse(operation.model_visible)
            self.assertEqual(operation.profiles, (RuntimeProfile.LIVE,))
        login_id = "L" * 32
        for accepted in ({"login_id": login_id, "referral_code": "AR-7K3M-9QX2", "locale": "zh-TW"},
                         {"login_id": login_id, "referral_code": ""}):
            validate_instance(accepted, bind.input_schema)
        for rejected in ({"login_id": login_id}, {"login_id": login_id, "referral_code": "A" * 33},
                         {"login_id": login_id, "referral_code": "AR-7K3M-9QX2", "locale": "fr"},
                         {"login_id": login_id, "referral_code": "AR-7K3M-9QX2", "email": "a@example.test"}):
            with self.assertRaises(ContractError):
                validate_instance(rejected, bind.input_schema)
        validate_instance({"accepted": False}, bind.output_schema)
        validate_instance({}, read.input_schema)
        validate_instance({"locale": "ko"}, read.input_schema)
        with self.assertRaises(ContractError):
            validate_instance({"locale": "fr"}, read.input_schema)
        answer = {"enabled": True, "code": "AR-7K3M-9QX2", "invited_count": 3, "inviter_validity_days": 20,
                  "invitee_validity_days": 20, "invited": False, "rewards": [
                      {"role": "inviter", "code": "EP-AAAA-BBBB-CCCC-DDDD", "validity_days": 20, "status": "claimed",
                       "claimed_strategy_slug": "alpha", "claimed_at": "2026-11-10T00:00:00.000Z",
                       "issued_at": "2026-11-09T00:00:00.000Z"},
                      {"role": "invitee", "code": "EP-EEEE-FFFF-GGGG-HHHH", "validity_days": 20, "status": "unused",
                       "claimed_strategy_slug": None, "claimed_at": None, "issued_at": None}]}
        validate_instance(answer, read.output_schema)
        validate_instance({**answer, "added_later": 1}, read.output_schema)
        for rejected in ({**answer, "rewards": [{**answer["rewards"][0], "status": "lost"}]},
                         {key: value for key, value in answer.items() if key != "code"}):
            with self.assertRaises(ContractError):
                validate_instance(rejected, read.output_schema)
        for code in ("referral_code_invalid", "referral_unavailable", "redeem_strategy_required",
                     "redeem_strategy_not_eligible", "redeem_code_upgrade_required"):
            self.assertIn(code, bind.failure_codes)

    def test_redeem_operations_carry_a_universal_code_to_the_chosen_strategy(self) -> None:
        operations = {item.id: item for item in first_operation_registry().payload.operations}
        resolve, claim = operations["redeem.code.resolve"], operations["redeem.code.claim"]
        self.assertFalse(claim.model_visible)
        strategy = {"slug": "alpha", "name": "Alpha", "available": True, "access_mode": "redeem_code",
                    "current_version": "1.0.0", "content_sha256": "a" * 64}
        validate_instance({"code_status": "available", "strategy": strategy, "agent": {"display_name": "Agent One"},
                           "validity_days": 30}, resolve.output_schema)
        universal = {"code_status": "used", "universal": True, "strategy": None, "agent": None, "validity_days": 20,
                     "claimed_strategy": {"slug": "alpha", "name": "Alpha"},
                     "viewer": {"entitled": False, "expires_at": None, "expired": False, "used_by_viewer": True}}
        validate_instance(universal, resolve.output_schema)
        validate_instance({**universal, "code_status": "available", "claimed_strategy": None}, resolve.output_schema)
        for rejected in ({key: value for key, value in universal.items() if key != "strategy"},
                         {**universal, "claimed_strategy": {"slug": "alpha"}}, {**universal, "universal": "yes"}):
            with self.assertRaises(ContractError):
                validate_instance(rejected, resolve.output_schema)
        key = "redeem-key-000000001"
        validate_instance({"code": "EP-AAAA-BBBB-CCCC-DDDD", "idempotency_key": key}, claim.input_schema)
        validate_instance({"code": "EP-AAAA-BBBB-CCCC-DDDD", "idempotency_key": key, "strategy_slug": "alpha"},
                          claim.input_schema)
        for rejected in ({"code": "EP-AAAA-BBBB-CCCC-DDDD", "idempotency_key": key, "strategy_slug": "Not A Slug"},
                         {"code": "EP-AAAA-BBBB-CCCC-DDDD", "idempotency_key": key, "renew": False},
                         {"code": "EP-AAAA-BBBB-CCCC-DDDD"}):
            with self.assertRaises(ContractError):
                validate_instance(rejected, claim.input_schema)
        validate_instance({"result": "already_claimed_by_you", "strategy": None, "entitlement": None}, claim.output_schema)
        validate_instance({"result": "claimed", "strategy": {"slug": "alpha", "name": "Alpha"},
                           "entitlement": {"expires_at": "2026-12-01T00:00:00.000Z"}}, claim.output_schema)

    def test_schema_revision_unknown_fields_and_unknown_effect_retry_fail_closed(self) -> None:
        value = json.loads(
            (contracts_root() / "mcp-operation/v1/examples/operation-inventory.json").read_text()
        )
        value["payload"]["operations"][0]["input_schema"]["x-new"] = True
        with self.assertRaises(ContractError) as drift:
            OperationRegistry.from_dict(value)
        self.assertEqual(drift.exception.code, "schema_revision_mismatch")

        value = json.loads(
            (contracts_root() / "mcp-operation/v1/examples/operation-inventory.json").read_text()
        )
        value["payload"]["operations"][0]["unexpected"] = True
        with self.assertRaises(ContractError) as unknown:
            OperationRegistry.from_dict(value)
        self.assertEqual(unknown.exception.code, "unknown_field")

        with self.assertRaises(ContractError) as retry:
            OperationFailure.from_dict(
                {
                    "code": "provider_unknown",
                    "effect": EffectCertainty.UNKNOWN.value,
                    "retry_safe": True,
                    "recovery": None,
                }
            )
        self.assertEqual(retry.exception.code, "unsafe_retry")


if __name__ == "__main__":
    unittest.main()
