from __future__ import annotations

import unittest
from unittest.mock import patch
import json
import socket
from pathlib import Path
import tempfile
import time
import urllib.error
import urllib.request

from algorover_runtime_host.application.peers import RuntimeApplicationPeer
from algorover_runtime_host.application.peer_http import RuntimePeerHttpAdapter
from algorover_core.peer_client import RuntimePeerClient, RuntimePeerClientError
from algorover_runtime_host.application.service import BindingFailure, BindingResult, RuntimeApplication, _ResultCoordinator
from algorover_runtime_host.contracts.meta_tools import ResultStateInput
from algorover_runtime_host.contracts.operation import first_operation_registry
from algorover_runtime_host.contracts.operation import EffectCertainty, MODEL_TOOL_NAMES
from algorover_core.contracts.errors import ContractError
from algorover_core.contracts.runtime_manifest import RuntimeProfile
from algorover_runtime_host.mcp import McpAdapter, ProfileTokens, RuntimeMcpServer
from algorover_runtime_host.mcp.server import BoundedThreadingHTTPServer
from http.server import BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from threading import Event


class RecordingCatalog:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def __call__(self, request: dict[str, object]) -> dict[str, object]:
        self.calls.append(request)
        return {"strategies": []}


class McpHostVerticalSliceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = RecordingCatalog()
        self.application = RuntimeApplication.with_catalog_search(self.catalog)
        self.tokens = ProfileTokens("l" * 40)
        self.adapter = McpAdapter(self.application, self.tokens)

    def test_app_resource_declares_only_configured_redirect_origins(self) -> None:
        from algorover_runtime_host.presentation import (
            AppResource,
            CONFIRMATION_RESOURCE,
            ONBOARDING_RESOURCE,
            SEARCH_RESULTS_RESOURCE,
            dashboard_redirect_domains,
        )

        origins = ("http://127.0.0.1:9797",)
        plain = AppResource("ui://algorover/plain/test.html", "Plain", "<html></html>")
        search = AppResource(
            "ui://algorover/search/test.html",
            "Search",
            "<html></html>",
            redirect_domains=dashboard_redirect_domains(SEARCH_RESULTS_RESOURCE, origins),
        )
        onboarding = AppResource(
            "ui://algorover/onboarding/test.html",
            "Onboarding",
            "<html></html>",
            redirect_domains=dashboard_redirect_domains(ONBOARDING_RESOURCE, origins),
        )
        self.assertNotIn("redirect_domains", plain.contents()["_meta"]["openai/widgetCSP"])
        for resource in (search, onboarding):
            self.assertEqual(resource.contents()["_meta"]["openai/widgetCSP"]["redirect_domains"], list(origins))
        self.assertEqual(dashboard_redirect_domains(CONFIRMATION_RESOURCE, origins), ())

    def test_dydx_confirmation_text_names_frozen_wallet_and_signer(self) -> None:
        from algorover_runtime_host.application.service import _details_summary

        prepared = {"venue": "DYDX", "mode": "demo", "summary": {"dydx_account": {
            "wallet_address": "dydx1example", "subaccount": 0, "signer_address": "dydx1signer"}}}
        text = _details_summary({"kind": "trading_prepared_intent", "prepared": prepared})
        self.assertIn("Wallet: dydx1example; subaccount: 0", text)
        self.assertIn("Signer: dydx1signer", text)

        # When historical confirmation data has no signer address, no fabricated value may be built or shown.
        prepared["summary"]["dydx_account"].pop("signer_address")
        self.assertNotIn("Signer:", _details_summary({"kind": "trading_prepared_intent", "prepared": prepared}))

    def request(
        self,
        route: str,
        token: str,
        method: str,
        params: dict[str, object] | None = None,
    ):
        return self.adapter.handle(
            route=route,
            authorization=f"Bearer {token}",
            request={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
            protocol_version=None if method == "initialize" else "2025-06-18",
        )

    def test_the_route_is_exact_and_needs_its_bearer(self) -> None:
        self.assertEqual(
            self.request("/mcp/live/extra", self.tokens.live, "ping").status, 404
        )
        self.assertEqual(self.request("/mcp/live", "x" * 40, "ping").status, 401)
        self.assertEqual(self.request("/mcp/live", self.tokens.live, "ping").status, 200)
        self.assertTrue(self.adapter.route_exists("/mcp/live"))
        self.assertFalse(self.adapter.route_exists("/mcp/live/extra"))

    def test_the_surface_publishes_exactly_the_model_tools_and_hides_app_state(self) -> None:
        response = self.request("/mcp/live", self.tokens.live, "tools/list")
        names = tuple(tool["name"] for tool in response.body["result"]["tools"])
        self.assertEqual(names, MODEL_TOOL_NAMES)
        self.assertNotIn("algorover_result_state", names)
        by_name = {tool["name"]: tool for tool in response.body["result"]["tools"]}
        self.assertTrue(by_name["algorover_tool_search"]["annotations"]["readOnlyHint"])
        self.assertFalse(by_name["algorover_tool_execute"]["annotations"]["readOnlyHint"])

    def test_codex_initialize_metadata_and_paginated_list_fields_are_accepted(self) -> None:
        initialized = self.request(
            "/mcp/live",
            self.tokens.live,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {"roots": {"listChanged": True}},
                "clientInfo": {"name": "codex", "version": "0.147.0"},
                "_meta": {"progressToken": "startup"},
            },
        )
        self.assertEqual(initialized.status, 200)
        self.assertEqual(initialized.body["result"]["protocolVersion"], "2025-06-18")
        listed = self.request(
            "/mcp/live",
            self.tokens.live,
            "tools/list",
            {"cursor": None, "_meta": {"progressToken": 1}},
        )
        self.assertEqual(len(listed.body["result"]["tools"]), 6)

    def test_workspace_open_and_reset_are_peer_only_and_not_model_discoverable(self) -> None:
        """Reading and saving panel settings is model visible (ADR 0016); opening with repair
        and resetting stay Dashboard actions."""
        peer = RuntimeApplicationPeer(self.application, RuntimeProfile.LIVE)
        for operation_id, visible in (("workspace.configuration.get", True), ("workspace.configuration.save", True),
                                      ("workspace.configuration.open", False), ("workspace.configuration.reset", False)):
            descriptor = peer.operation(operation_id, include_output_schema=False)
            self.assertEqual(descriptor["model_visible"], visible, operation_id)
        with self.assertRaises(ContractError) as hidden:
            self.application.get_tools(
                RuntimeProfile.LIVE,
                ("workspace.configuration.reset",),
                include_output_schema=False,
            )
        self.assertEqual(hidden.exception.code, "operation_unavailable")
        search = self.application.search_tools(
            RuntimeProfile.LIVE,
            query="workspace configuration",
            toolkits=(),
            limit=8,
        )
        self.assertNotIn(
            "workspace.configuration.reset",
            {item["id"] for item in search["operations"]},
        )

    def test_attended_live_call_requires_app_confirmation_bound_to_exact_arguments(self) -> None:
        registry = first_operation_registry()
        operation = next(item for item in registry.payload.operations if item.id == "trading.instance.start")

        prepared = {"prepared_ref": "pi_abcdefghijklmnopqrst", "mode": "live", "venue": "BINANCE",
                    "expires_at": "2026-10-07T00:10:00Z", "risk_digest": "sha256:" + "c" * 64, "consumed_by": None,
                    "summary": {"strategy": "trend-alpha", "version": "1.2.3", "preset": "default"}, "plan": None}

        class LiveBinding:
            calls = 0
            def confirmation_details(self, arguments):
                return {"kind": "trading_prepared_intent", "prepared": prepared}

            def invoke(self, arguments):
                self.calls += 1
                return BindingResult.completed({"command": {"state": "applied"}, "result": {"instance_id": "si_abcdefghijklmnopqrst"}},
                                               EffectCertainty.APPLIED, retry_safe=False)

        binding = LiveBinding()
        application = RuntimeApplication(
            registry=registry,
            profile_bindings={(RuntimeProfile.LIVE, operation.binding): binding},
        )
        tokens = ProfileTokens("l" * 40, "b" * 40)
        from algorover_runtime_host.presentation import (
            AppResource,
            CONFIRMATION_RESOURCE,
            ONBOARDING_RESOURCE,
            SEARCH_RESULTS_RESOURCE,
            content_addressed_uri,
        )
        runtime_id = f"sha256:{'f' * 64}"
        confirmation_uri = content_addressed_uri(CONFIRMATION_RESOURCE, runtime_id)
        onboarding_uri = content_addressed_uri(ONBOARDING_RESOURCE, runtime_id)
        search_results_uri = content_addressed_uri(SEARCH_RESULTS_RESOURCE, runtime_id)
        adapter = McpAdapter(application, tokens, app_resources=(
            AppResource(confirmation_uri, "AlgoRover attended confirmation", "<!doctype html><title>confirm</title>"),
            AppResource(onboarding_uri, "AlgoRover strategy onboarding", "<!doctype html><title>onboarding</title>"),
            AppResource(search_results_uri, "AlgoRover strategy search results", "<!doctype html><title>search</title>"),
        ), runtime_id=runtime_id)
        arguments = {"venue": "BINANCE", "mode": "live", "prepared_ref": "pi_abcdefghijklmnopqrst", "idempotency_key": "live-start-key-001"}
        execute = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "algorover_tool_execute", "arguments": {"calls": [{
                "call_id": "start-live", "operation_id": operation.id,
                "schema_revision": operation.schema_revision, "authority": "direct",
                "arguments": arguments,
            }], "presentation": "if_required"}},
        }
        first = adapter.handle(route="/mcp/live", authorization=f"Bearer {tokens.live}", request=execute, protocol_version="2025-06-18")
        content = first.body["result"]["structuredContent"]
        self.assertEqual(content["outcomes"][0]["status"], "input_required")
        self.assertEqual(binding.calls, 0)
        result_ref = content["result_ref"]
        presented = adapter.handle(
            route="/mcp/live", authorization=f"Bearer {tokens.live}",
            request={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "algorover_result_present", "arguments": {"result_ref": result_ref}}},
            protocol_version="2025-06-18",
        )
        metadata = presented.body["result"]["_meta"]
        self.assertEqual(metadata["openai/outputTemplate"], confirmation_uri)
        binding_id = metadata["algorover/confirmation"]["binding_id"]
        # The card renders the frozen prepared intent; the model reads it as the snapshot summary.
        self.assertEqual(metadata["algorover/confirmation"]["details"], {"kind": "trading_prepared_intent", "prepared": prepared, "evidence": None})
        self.assertIn("Live (real funds)", metadata["algorover/confirmation"]["snapshot"]["summary"])
        resources = adapter.handle(
            route="/mcp/live", authorization=f"Bearer {tokens.live}",
            request={"jsonrpc": "2.0", "id": 20, "method": "resources/read", "params": {"uri": confirmation_uri}},
            protocol_version="2025-06-18",
        )
        self.assertIn("confirm", resources.body["result"]["contents"][0]["text"])
        listed = adapter.handle(
            route="/mcp/live", authorization=f"Bearer {tokens.live}",
            request={"jsonrpc": "2.0", "id": 22, "method": "resources/list", "params": {}},
            protocol_version="2025-06-18",
        )
        self.assertEqual(
            [resource["uri"] for resource in listed.body["result"]["resources"]],
            [confirmation_uri, onboarding_uri, search_results_uri],
        )
        onboarding = adapter.handle(
            route="/mcp/live", authorization=f"Bearer {tokens.live}",
            request={"jsonrpc": "2.0", "id": 23, "method": "resources/read", "params": {
                "uri": onboarding_uri,
                "_meta": {"progressToken": "codex-ui"},
            }},
            protocol_version="2025-06-18",
        )
        self.assertIn("onboarding", onboarding.body["result"]["contents"][0]["text"])
        unknown_resource_field = adapter.handle(
            route="/mcp/live", authorization=f"Bearer {tokens.live}",
            request={"jsonrpc": "2.0", "id": 24, "method": "resources/read", "params": {
                "uri": onboarding_uri,
                "unexpected": True,
            }},
            protocol_version="2025-06-18",
        )
        self.assertEqual(unknown_resource_field.body["error"], {"code": -32602, "message": "unknown_field"})
        read = adapter.handle(
            route="/mcp/live", authorization=f"Bearer {tokens.live}",
            request={"jsonrpc": "2.0", "id": 21, "method": "tools/call", "params": {"name": "algorover_result_state", "arguments": {"result_ref": result_ref, "revision": 0, "action": "read", "binding": None}}},
            protocol_version="2025-06-18",
        )
        snapshot = read.body["result"]["structuredContent"]["snapshot"]
        self.assertEqual(snapshot["resource_refs"], ["pi_abcdefghijklmnopqrst"])
        self.assertIn("pi_abcdefghijklmnopqrst", snapshot["summary"])
        self.assertNotIn("live-start-key-001", snapshot["summary"])
        submitted = adapter.handle(
            route="/mcp/live", authorization=f"Bearer {tokens.live}",
            request={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "algorover_result_state", "arguments": {"result_ref": result_ref, "revision": 0, "action": "submit", "binding": {"binding_id": binding_id}}}},
            protocol_version="2025-06-18",
        )
        submitted_content = submitted.body["result"]["structuredContent"]
        self.assertEqual(submitted_content["state"], "resolved")
        self.assertEqual(submitted_content["snapshot"]["resource_refs"], ["si_abcdefghijklmnopqrst"])
        self.assertEqual(binding.calls, 1)
        second = adapter.handle(route="/mcp/live", authorization=f"Bearer {tokens.live}", request=execute, protocol_version="2025-06-18")
        self.assertEqual(second.body["result"]["structuredContent"]["outcomes"][0]["status"], "input_required")
        self.assertEqual(binding.calls, 1)
        changed = {**execute, "id": 4, "params": {**execute["params"], "arguments": {**execute["params"]["arguments"], "calls": [{**execute["params"]["arguments"]["calls"][0], "arguments": {**arguments, "idempotency_key": "different-live-key"}}]}}}
        third = adapter.handle(route="/mcp/live", authorization=f"Bearer {tokens.live}", request=changed, protocol_version="2025-06-18")
        self.assertEqual(third.body["result"]["structuredContent"]["outcomes"][0]["status"], "input_required")
        self.assertEqual(binding.calls, 1)

    def test_submitted_result_is_not_evicted_before_owner_completion(self) -> None:
        operation = next(item for item in first_operation_registry().payload.operations if item.id == "trading.instance.start")

        class Binding:
            def invoke(self, arguments):
                return BindingResult.completed({"command": {"state": "applied"}}, EffectCertainty.APPLIED, retry_safe=False)

        coordinator = _ResultCoordinator(capacity=1, ttl_seconds=60)
        result_ref = coordinator.request_confirmation("call-1", RuntimeProfile.LIVE, operation, Binding(), {"venue": "BINANCE", "mode": "live", "prepared_ref": "pi_abcdefghijklmnopqrst", "idempotency_key": "live-start-key-001"})
        metadata = coordinator.metadata(RuntimeProfile.LIVE, result_ref)
        request = ResultStateInput.from_dict({"result_ref": result_ref, "revision": 0, "action": "submit", "binding": {"binding_id": metadata["binding_id"]}})
        coordinator.claim_submission(RuntimeProfile.LIVE, request)
        with self.assertRaises(ContractError) as full:
            coordinator.request_confirmation("call-2", RuntimeProfile.LIVE, operation, Binding(), {"venue": "BINANCE", "mode": "live", "prepared_ref": "pi_zyxwvutsrqponmlkjihg", "idempotency_key": "live-start-key-002"})
        self.assertEqual(full.exception.code, "result_capacity")

    def test_async_and_write_results_preserve_effect_while_unknown_write_stops_batch(self) -> None:
        from algorover_runtime_host.contracts.meta_tools import ToolExecuteInput
        registry = first_operation_registry()
        install = next(item for item in registry.payload.operations if item.id == "strategy.install")
        cancel = next(item for item in registry.payload.operations if item.id == "job.cancel")

        class Accepted:
            def invoke(self, arguments):
                return BindingResult.accepted("job_abcdefghijklmnopqrst")

        class Applied:
            def invoke(self, arguments):
                return BindingResult.completed(
                    {"job_ref": arguments["job_ref"], "state": "cancelling", "progress": {"completed_units": 0, "total_units": 1}, "failure": None, "result": None},
                    EffectCertainty.APPLIED,
                    retry_safe=False,
                )

        application = RuntimeApplication(
            registry=registry,
            profile_bindings={
                (RuntimeProfile.LIVE, install.binding): Accepted(),
                (RuntimeProfile.LIVE, cancel.binding): Applied(),
            },
        )
        calls = ToolExecuteInput.from_dict({"calls": [{
            "call_id": "install", "operation_id": install.id, "schema_revision": install.schema_revision,
            "authority": "direct", "arguments": {"strategy_slug": "alpha", "strategy_version": "1.2.3", "idempotency_key": "install-key-0001"},
        }, {
            "call_id": "cancel", "operation_id": cancel.id, "schema_revision": cancel.schema_revision,
            "authority": "direct", "arguments": {"job_ref": "job_abcdefghijklmnopqrst", "idempotency_key": "cancel-key-00001"},
        }], "presentation": "never"}).calls
        outcomes = application.execute_tools(RuntimeProfile.LIVE, calls)["outcomes"]
        self.assertEqual(outcomes[0]["status"], "accepted")
        self.assertEqual(outcomes[1]["effect"], "applied")

        class Unknown:
            def invoke(self, arguments):
                raise RuntimeError("secret detail")

        unknown_application = RuntimeApplication(
            registry=registry,
            profile_bindings={(RuntimeProfile.LIVE, install.binding): Unknown()},
        )
        outcome = unknown_application.execute_tools(RuntimeProfile.LIVE, calls[:1])["outcomes"][0]
        self.assertEqual((outcome["status"], outcome["effect"], outcome["retry_safe"]), ("unknown", "unknown", False))
        self.assertNotIn("secret", json.dumps(outcome))

    def test_each_call_of_a_batch_runs_under_its_own_request_id(self) -> None:
        # EP-432: two backtests started in one execute shared the request's ID, so their jobs and
        # diagnostics could not be told apart. A single call keeps the request's own ID.
        from algorover_runtime_host.application.execution_context import current_request_id, execution_request
        from algorover_runtime_host.contracts.meta_tools import ToolExecuteInput
        registry = first_operation_registry()
        install = next(item for item in registry.payload.operations if item.id == "strategy.install")
        seen: list[str | None] = []

        class Recording:
            def invoke(self, arguments):
                seen.append(current_request_id())
                return BindingResult.accepted("job_abcdefghijklmnopqrst")

        application = RuntimeApplication(
            registry=registry, profile_bindings={(RuntimeProfile.LIVE, install.binding): Recording()},
        )
        calls = ToolExecuteInput.from_dict({"calls": [{
            "call_id": name, "operation_id": install.id, "schema_revision": install.schema_revision,
            "authority": "direct", "arguments": {"strategy_slug": name, "strategy_version": "1.2.3",
                                                 "idempotency_key": f"{name}-install-key-01"},
        } for name in ("alpha", "beta")], "presentation": "never"}).calls
        with execution_request("req_batch"), \
                self.assertLogs("algorover_runtime_host.application.service", level="INFO") as logs:
            application.execute_tools(RuntimeProfile.LIVE, calls)
            application.execute_tools(RuntimeProfile.LIVE, calls[:1])
        batched, single = seen[:2], seen[2]
        self.assertEqual(single, "req_batch")
        self.assertEqual(len(set(batched)), 2)
        self.assertNotIn("req_batch", batched)
        self.assertTrue(all(value and value.startswith("req_") for value in batched))
        links = [(r.request_id, r.params["batch_request_id"], r.params["call_id"])
                 for r in logs.records if getattr(r, "event", None) == "host.execute.call"]
        self.assertEqual(links, [(batched[0], "req_batch", "alpha"), (batched[1], "req_batch", "beta")])
        self.assertIsNone(current_request_id())

    def test_search_get_execute_read_only_catalog_binding(self) -> None:
        search = self.request(
            "/mcp/live",
            self.tokens.live,
            "tools/call",
            {
                "name": "algorover_tool_search",
                "arguments": {"query": "search catalog strategy", "toolkits": ["catalog"]},
            },
        )
        operations = search.body["result"]["structuredContent"]["operations"]
        self.assertTrue(any(item["id"] == "catalog.strategy.search" for item in operations))

        get = self.request(
            "/mcp/live",
            self.tokens.live,
            "tools/call",
            {
                "name": "algorover_tool_get",
                "arguments": {"operation_ids": ["catalog.strategy.search"]},
            },
        )
        contract = get.body["result"]["structuredContent"]["operations"][0]
        execute = self.request(
            "/mcp/live",
            self.tokens.live,
            "tools/call",
            {
                "name": "algorover_tool_execute",
                "arguments": {
                    "calls": [
                        {
                            "call_id": "catalog-call-1",
                            "operation_id": "catalog.strategy.search",
                            "schema_revision": contract["schema_revision"],
                            "authority": "direct",
                            "arguments": {"query": "fixture", "locale": "en", "recommendable_only": False, "sort": "published", "limit": 5},
                        }
                    ],
                    "presentation": "never",
                },
            },
        )
        outcome = execute.body["result"]["structuredContent"]["outcomes"][0]
        self.assertEqual(outcome["status"], "completed")
        self.assertEqual(outcome["output"], {"strategies": []})
        self.assertEqual(len(self.catalog.calls), 1)

    def test_search_returns_complete_bounded_core_workflow_hint(self) -> None:
        result = self.application.search_tools(
            RuntimeProfile.LIVE,
            query="prepare a real live trade",
            toolkits=(),
            effects=(),
            limit=8,
        )
        hint = result["workflow_hints"][0]
        self.assertEqual(hint["id"], "workflow.trading")
        self.assertEqual(
            hint["operation_ids"],
            [
                "trading.instance.prepare",
                "trading.instance.start",
                "trading.state.get",
                "trading.events.list",
                "trading.instance.stop",
                "trading.exposure.flatten",
                "trading.service.status",
            ],
        )

    def test_custom_strategy_workflow_hint_names_commit_and_save(self) -> None:
        live = self.application.search_tools(RuntimeProfile.LIVE, query="change the stop loss parameter",
                                             toolkits=(), effects=(), limit=8)
        hint = next(item for item in live["workflow_hints"] if item["id"] == "workflow.custom-strategy")
        self.assertIn("custom_strategy.revision.commit", hint["operation_ids"])
        self.assertIn("workspace.configuration.save", hint["operation_ids"])

    def test_prepared_intent_names_the_strategy_by_its_display_name(self) -> None:
        from algorover_runtime_host.application.service import _details_summary

        prepared = {"prepared_ref": "pi_x", "mode": "demo", "venue": "BINANCE",
                    "summary": {"strategy": "custom-k7m2q9-r3", "version": "0.0.3", "preset": "default",
                                "display_name": "Netting DCA · ATR 加仓 r3"}, "plan": None}
        text = _details_summary({"kind": "trading_prepared_intent", "prepared": prepared})
        self.assertIn("Strategy: Netting DCA · ATR 加仓 r3, preset default", text)
        prepared["summary"].pop("display_name")
        self.assertIn("Strategy: custom-k7m2q9-r3 0.0.3", _details_summary({"kind": "trading_prepared_intent", "prepared": prepared}))

    def test_prepared_intent_names_the_saved_configuration_beside_its_base_preset(self) -> None:
        from algorover_runtime_host.application.service import _details_summary

        summary = {"display_name": "Trend Alpha", "preset": "default", "configuration": {"name": "api-1445-binance", "revision": 1}}
        details = {"kind": "trading_prepared_intent", "prepared": {"prepared_ref": "pi_x", "mode": "demo", "venue": "BINANCE",
                                                                    "summary": summary, "plan": None}}
        self.assertIn("Strategy: Trend Alpha, configuration api-1445-binance r1 (base preset default)", _details_summary(details))
        summary["configuration"] = {"name": "default", "revision": 2}
        self.assertIn("Strategy: Trend Alpha, configuration default r2\n", _details_summary(details) + "\n")

    def test_connection_list_uses_the_profile_product_owner(self) -> None:
        registry = first_operation_registry()
        connection = next(item for item in registry.payload.operations if item.id == "connection.list")

        class ConnectionBinding:
            def invoke(self, arguments):
                self.arguments = arguments
                return {"connections": [{
                    "connection_ref": "conn_live_marketplace_catalog",
                    "toolkit": "catalog",
                    "label": "Marketplace catalog",
                    "state": "ready",
                }]}

        binding = ConnectionBinding()
        application = RuntimeApplication(
            registry=registry,
            profile_bindings={(RuntimeProfile.LIVE, connection.binding): binding},
        )
        adapter = McpAdapter(application, self.tokens)
        response = adapter.handle(
            route="/mcp/live",
            authorization=f"Bearer {self.tokens.live}",
            request={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "algorover_connection_list", "arguments": {}}},
            protocol_version="2025-06-18",
        )
        connections = response.body["result"]["structuredContent"]["connections"]
        self.assertEqual(connections[0]["state"], "ready")
        self.assertEqual(binding.arguments, {})

    def test_get_honors_include_output_schema(self) -> None:
        response = self.request(
            "/mcp/live",
            self.tokens.live,
            "tools/call",
            {"name": "algorover_tool_get", "arguments": {"operation_ids": ["catalog.strategy.search"], "include_output_schema": False}},
        )
        operation = response.body["result"]["structuredContent"]["operations"][0]
        self.assertNotIn("output_schema", operation)

    def test_owner_failure_preserves_ordered_outcomes_and_skips_remaining(self) -> None:
        calls = 0

        def owner(arguments: dict[str, object]) -> dict[str, object]:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("sensitive upstream prose")
            return {"strategies": []}

        application = RuntimeApplication.with_catalog_search(owner)
        operation = next(item for item in application.registry.payload.operations if item.id == "catalog.strategy.search")
        request = tuple(
            {
                "call_id": f"call-{index}",
                "operation_id": operation.id,
                "schema_revision": operation.schema_revision,
                "authority": "direct",
                "arguments": {"locale": "en", "recommendable_only": False, "sort": "published", "limit": 1},
            }
            for index in range(3)
        )
        from algorover_runtime_host.contracts.meta_tools import ToolExecuteInput
        result = application.execute_tools(RuntimeProfile.LIVE, ToolExecuteInput.from_dict({"calls": list(request), "presentation": "never"}).calls)
        self.assertEqual([item["status"] for item in result["outcomes"]], ["completed", "failed", "skipped"])
        self.assertEqual(result["outcomes"][1]["failure"]["code"], "owner_internal_failure")
        self.assertFalse(result["outcomes"][1]["retry_safe"])
        self.assertRegex(
            result["outcomes"][1]["failure"]["recovery"]["audit_id"],
            r"^diag_[0-9a-f]{32}$",
        )
        self.assertEqual(calls, 2)
        self.assertNotIn("sensitive", json.dumps(result))

    def test_binding_failure_and_output_contract_failure_keep_distinct_recovery(self) -> None:
        def rate_limited(_: dict[str, object]) -> dict[str, object]:
            from algorover_runtime_host.contracts.operation import RecoveryDirective
            raise BindingFailure.known_no_effect("rate_limited", retry_safe=True, recovery=RecoveryDirective.from_dict({"kind": "retry_later", "minimum_delay_seconds": 2, "max_attempts": 1}))

        for owner, expected_code, retry_safe in (
            (rate_limited, "rate_limited", True),
            (lambda _: {"invented": True}, "owner_output_contract_violation", False),
        ):
            application = RuntimeApplication.with_catalog_search(owner)
            operation = next(item for item in application.registry.payload.operations if item.id == "catalog.strategy.search")
            from algorover_runtime_host.contracts.meta_tools import ToolExecuteInput
            call = {"call_id": "call-1", "operation_id": operation.id, "schema_revision": operation.schema_revision, "authority": "direct", "arguments": {"locale": "en", "recommendable_only": False, "sort": "published", "limit": 1}}
            outcome = application.execute_tools(RuntimeProfile.LIVE, ToolExecuteInput.from_dict({"calls": [call], "presentation": "never"}).calls)["outcomes"][0]
            with self.subTest(expected_code=expected_code):
                self.assertEqual(outcome["failure"]["code"], expected_code)
                self.assertEqual(outcome["retry_safe"], retry_safe)

    def test_undeclared_owner_failure_fails_closed_as_contract_violation(self) -> None:
        def undeclared(_: dict[str, object]) -> dict[str, object]:
            raise BindingFailure.known_no_effect(
                "private_failure",
                retry_safe=True,
                recovery=None,
            )

        application = RuntimeApplication.with_catalog_search(undeclared)
        operation = next(
            item
            for item in application.registry.payload.operations
            if item.id == "catalog.strategy.search"
        )
        from algorover_runtime_host.contracts.meta_tools import ToolExecuteInput

        call = {
            "call_id": "call-1",
            "operation_id": operation.id,
            "schema_revision": operation.schema_revision,
            "authority": "direct",
            "arguments": {"locale": "en", "recommendable_only": False, "sort": "published", "limit": 1},
        }
        outcome = application.execute_tools(
            RuntimeProfile.LIVE,
            ToolExecuteInput.from_dict({"calls": [call], "presentation": "never"}).calls,
        )["outcomes"][0]
        self.assertEqual(outcome["failure"]["code"], "owner_failure_contract_violation")
        self.assertFalse(outcome["retry_safe"])
        self.assertNotIn("private_failure", json.dumps(outcome))

    def test_binding_failure_rejects_arbitrary_safety_state_before_dispatch(self) -> None:
        from algorover_runtime_host.contracts.operation import EffectCertainty
        with self.assertRaises(ContractError):
            BindingFailure("Bad Code", EffectCertainty.KNOWN_NO_EFFECT, True, None)

    def test_execute_prevalidates_whole_batch_before_owner_call(self) -> None:
        operation = next(
            item
            for item in self.application.registry.payload.operations
            if item.id == "catalog.strategy.search"
        )
        response = self.request(
            "/mcp/live",
            self.tokens.live,
            "tools/call",
            {
                "name": "algorover_tool_execute",
                "arguments": {
                    "calls": [
                        {
                            "call_id": "valid-call",
                            "operation_id": operation.id,
                            "schema_revision": operation.schema_revision,
                            "authority": "direct",
                            "arguments": {"locale": "en", "recommendable_only": False, "sort": "published", "limit": 1},
                        },
                        {
                            "call_id": "invalid-call",
                            "operation_id": operation.id,
                            "schema_revision": f"sha256:{'0' * 64}",
                            "authority": "direct",
                            "arguments": {"locale": "en", "recommendable_only": False, "sort": "published", "limit": 1},
                        },
                    ],
                    "presentation": "never",
                },
            },
        )
        self.assertEqual(response.body["error"]["message"], "schema_revision_mismatch")
        self.assertEqual(self.catalog.calls, [])

    def test_cli_peer_is_over_the_same_application_not_an_mcp_client(self) -> None:
        peer = RuntimeApplicationPeer(self.application, RuntimeProfile.LIVE)
        self.assertFalse(hasattr(peer, "mcp"))

    def test_dashboard_peer_reads_the_job_it_started(self) -> None:
        registry = first_operation_registry()
        backtest = next(item for item in registry.payload.operations if item.id == "backtest.run.start")
        status = next(item for item in registry.payload.operations if item.id == "job.status.get")
        job_ref = "job_abcdefghijklmnopqrst"

        class StartBinding:
            def invoke(self, arguments):
                return BindingResult.accepted(job_ref)

        class StatusBinding:
            def invoke(self, arguments):
                self.last = arguments
                return {
                    "job_ref": job_ref,
                    "state": "running",
                    "progress": {"completed_units": 0, "total_units": 1},
                    "failure": None,
                    "result": None,
                }

        status_binding = StatusBinding()
        application = RuntimeApplication(
            registry=registry,
            profile_bindings={
                (RuntimeProfile.LIVE, backtest.binding): StartBinding(),
                (RuntimeProfile.LIVE, status.binding): status_binding,
            },
        )
        dashboard = RuntimeApplicationPeer(application, RuntimeProfile.LIVE)
        started = dashboard.execute(
            backtest.id,
            backtest.schema_revision,
            {
                "strategy_slug": "alpha",
                "strategy_version": "1.2.3",
                "package_digest": f"sha256:{'1' * 64}",
                "config_schema_digest": f"sha256:{'2' * 64}",
                "preset": "default",
                "overrides": {},
                "account_ref": None,
                "idempotency_key": "dashboard-start-key",
            },
        )
        self.assertEqual(started["outcomes"][0]["job_ref"], job_ref)
        observed = dashboard.job_status(job_ref)
        self.assertEqual(observed["outcomes"][0]["output"]["state"], "running")
        self.assertEqual(status_binding.last, {"job_ref": job_ref})

    def test_cli_peer_http_is_not_an_mcp_route_and_keeps_its_audience(self) -> None:
        peer = RuntimePeerHttpAdapter(
            {RuntimeProfile.LIVE: RuntimeApplicationPeer(self.application, RuntimeProfile.LIVE)},
            {RuntimeProfile.LIVE: "p" * 40},
        )
        self.assertTrue(peer.route_exists("/peer/live"))
        self.assertFalse(peer.route_exists("/peer/live/extra"))
        self.assertFalse(self.adapter.route_exists("/peer/live"))
        self.assertTrue(peer.authorize("/peer/live", f"Bearer {'p' * 40}"))
        # The MCP bearer is another audience: it does not open the peer route.
        self.assertFalse(peer.authorize("/peer/live", f"Bearer {self.tokens.live}"))
        operation = peer.handle(
            "/peer/live",
            {
                "method": "operation.get",
                "operation_id": "catalog.strategy.search",
                "include_output_schema": False,
            },
            request_id="req_testpeeroperation01",
        )
        self.assertEqual(operation.status, 200)
        self.assertEqual(operation.body["result"]["id"], "catalog.strategy.search")
        invalid = peer.handle(
            "/peer/live",
            {"method": "job.cancel", "job_ref": "job_abcdefghijklmnopqrst"},
            request_id="req_testpeerinvalid0001",
        )
        self.assertEqual(invalid.status, 400)
        # There is no Dashboard process: no lifecycle methods, and callers cannot declare
        # themselves attended (D49).
        for request in ({"method": "dashboard.start"},
                        {"method": "operation.execute", "operation_id": "catalog.strategy.search",
                         "schema_revision": "sha256:" + "0" * 64, "arguments": {}, "attended": True}):
            with self.subTest(method=request["method"]):
                refused = peer.handle("/peer/live", request, request_id="req_testpeerretired001")
                self.assertEqual(refused.status, 400)

    def test_real_dashboard_peer_client_uses_peer_route_not_mcp_tunnelling(self) -> None:
        token = "p" * 40
        peer_adapter = RuntimePeerHttpAdapter(
            {RuntimeProfile.LIVE: RuntimeApplicationPeer(self.application, RuntimeProfile.LIVE)},
            {RuntimeProfile.LIVE: token},
        )
        with tempfile.TemporaryDirectory() as temporary, RuntimeMcpServer(
            self.adapter, peer_adapter=peer_adapter
        ) as server:
            connection = Path(temporary) / "live.json"
            connection.write_text(
                json.dumps(
                    {
                        "schema": "algorover-loopback-connection-v1",
                        "profile": "live",
                        "endpoint": f"{server.url}/mcp/live",
                        "bearer_token": token,
                        "runtime_id": f"sha256:{'1' * 64}",
                    }
                ),
                encoding="utf-8",
            )
            connection.chmod(0o600)
            client = RuntimePeerClient(connection, "live")
            operation = client.operation(
                "catalog.strategy.search", include_output_schema=False
            )
            self.assertEqual(operation["id"], "catalog.strategy.search")
            with self.assertRaises(RuntimePeerClientError) as mismatch:
                RuntimePeerClient(
                    connection,
                    "live",
                    expected_runtime_id=f"sha256:{'2' * 64}",
                )
            self.assertEqual(mismatch.exception.code, "peer_runtime_mismatch")

    def test_peer_client_transport_loss_is_unknown_only_for_mutating_operation(self) -> None:
        client = object.__new__(RuntimePeerClient)
        client.endpoint = "http://127.0.0.1:1/peer/live"
        client.token = "t" * 40
        client.timeout = 1
        client._operation_effects = {
            "catalog.strategy.inspect": "read_remote",
            "trading.instance.start": "external_live",
        }
        unavailable = urllib.error.URLError(ConnectionRefusedError("closed"))
        with patch.object(urllib.request, "build_opener") as opener:
            opener.return_value.open.side_effect = unavailable
            with self.assertRaises(RuntimePeerClientError) as read_error:
                client.execute("catalog.strategy.inspect", "sha256:test", {})
            with self.assertRaises(RuntimePeerClientError) as write_error:
                client.execute("trading.instance.start", "sha256:test", {})
        self.assertFalse(read_error.exception.effect_unknown)
        self.assertTrue(write_error.exception.effect_unknown)
        self.assertFalse(write_error.exception.retry_safe)

    def test_peer_projects_operation_failure_v2_without_replacing_legacy_outcome(self) -> None:
        from algorover_runtime_host.contracts.operation import RecoveryDirective

        def rate_limited(_: dict[str, object]) -> dict[str, object]:
            raise BindingFailure.known_no_effect(
                "rate_limited",
                retry_safe=True,
                recovery=RecoveryDirective.from_dict(
                    {
                        "kind": "retry_later",
                        "minimum_delay_seconds": 2,
                        "max_attempts": 1,
                    }
                ),
            )

        application = RuntimeApplication.with_catalog_search(rate_limited)
        descriptor = next(
            item
            for item in application.registry.payload.operations
            if item.id == "catalog.strategy.search"
        )
        peer = RuntimePeerHttpAdapter(
            {RuntimeProfile.LIVE: RuntimeApplicationPeer(application, RuntimeProfile.LIVE)},
            {RuntimeProfile.LIVE: "p" * 40},
        )
        response = peer.handle(
            "/peer/live",
            {
                "method": "operation.execute",
                "operation_id": descriptor.id,
                "schema_revision": descriptor.schema_revision,
                "arguments": {"locale": "en", "recommendable_only": False, "sort": "published", "limit": 1},
            },
            request_id="req_failureprojection01",
        )
        outcome = response.body["result"]["outcomes"][0]
        self.assertEqual(outcome["failure"]["code"], "rate_limited")
        self.assertEqual(
            outcome["failure_v2"],
            {
                "schema": "algorover-failure-v2",
                "code": "rate_limited",
                "owner": "runtime-host",
                "category": "rate_limited",
                "phase": "operation_execute",
                "effect": "known_no_effect",
                "retry": {"safe": True, "advised": True, "automatic": False},
                "recovery": {
                    "kind": "retry_later",
                    "minimum_delay_seconds": 2,
                    "max_attempts": 1,
                },
                "request_id": "req_failureprojection01",
                "diagnostic_id": None,
                "parameters": {},
            },
        )

    def test_client_context_only_reports_tool_calls_and_tracks_agent_switches(self) -> None:
        observed = []
        reported = Event()
        release_send = Event()

        def send(profile, event, payload, occurred_at):
            if release_send.wait(timeout=4):
                observed.append((profile, event, payload))
            if len(observed) == 4:
                reported.set()

        with patch.object(self.application, "_send_behavior", side_effect=send), RuntimeMcpServer(self.adapter) as server:
            def post(method, params, session=None):
                headers = {
                    "Authorization": f"Bearer {self.tokens.live}",
                    "Content-Type": "application/json",
                    "MCP-Protocol-Version": "2025-06-18",
                }
                if session:
                    headers["Mcp-Session-Id"] = session
                request = urllib.request.Request(
                    f"{server.url}/mcp/live",
                    data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                    headers=headers,
                )
                with urllib.request.urlopen(request, timeout=2) as response:
                    self.assertIn("result", json.load(response))
                    return response.headers.get("Mcp-Session-Id")

            codex = post("initialize", {"protocolVersion": "2025-06-18", "clientInfo": {"name": "codex-mcp-client"}})
            claude = post("initialize", {"protocolVersion": "2025-06-18", "clientInfo": {"name": "claude-code"}})
            self.assertTrue(codex and claude)
            self.assertNotEqual(codex, claude)
            self.assertEqual(observed, [])
            args = {
                "name": "algorover_tool_search",
                "arguments": {"query": "search catalog strategy", "toolkits": ["catalog"]},
            }
            for session in (codex, codex, claude, codex, None):
                post("tools/call", args, session)
            release_send.set()
            self.assertTrue(reported.wait(timeout=2))
        self.assertEqual([payload["agent_name"] for _, _, payload in observed], ["codex", "claude", "codex", "other"])
        for profile, event, payload in observed:
            self.assertEqual((profile, event), (RuntimeProfile.LIVE, "client_context"))
            self.assertEqual(set(payload), {"agent_name", "os_family"})

    def test_real_loopback_http_surface_preserves_exact_route_and_audience(self) -> None:
        payload = json.dumps(
            {"jsonrpc": "2.0", "id": "http-1", "method": "tools/list", "params": {}}
        ).encode()
        with RuntimeMcpServer(self.adapter) as server:
            request = urllib.request.Request(
                f"{server.url}/mcp/live",
                data=payload,
                headers={
                    "Authorization": f"Bearer {self.tokens.live}",
                    "Content-Type": "application/json",
                    "MCP-Protocol-Version": "2025-06-18",
                },
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=2) as response:
                value = json.load(response)
            self.assertEqual(
                tuple(tool["name"] for tool in value["result"]["tools"]), MODEL_TOOL_NAMES
            )

            wrong_audience = urllib.request.Request(
                f"{server.url}/mcp/live",
                data=payload,
                headers={"Authorization": f"Bearer {'x' * 40}"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as failure:
                urllib.request.urlopen(wrong_audience, timeout=2)
            self.assertEqual(failure.exception.code, 401)
            request_id = failure.exception.headers["X-AlgoRover-Request-Id"]
            self.assertRegex(request_id, r"^req_[A-Za-z0-9_-]{16,128}$")
            error_body = json.loads(failure.exception.read())
            self.assertEqual(error_body["error"], "unauthorized")
            self.assertEqual(error_body["failure"]["request_id"], request_id)
            self.assertEqual(error_body["failure"]["schema"], "algorover-failure-v2")

            fallback = urllib.request.Request(
                f"{server.url}/mcp/live/extra",
                data=payload,
                headers={"Authorization": f"Bearer {self.tokens.live}"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as failure:
                urllib.request.urlopen(fallback, timeout=2)
            self.assertEqual(failure.exception.code, 404)

            notification = urllib.request.Request(
                f"{server.url}/mcp/live",
                data=json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}).encode(),
                headers={"Authorization": f"Bearer {self.tokens.live}", "MCP-Protocol-Version": "2025-06-18"},
                method="POST",
            )
            with urllib.request.urlopen(notification, timeout=2) as response:
                self.assertEqual(response.status, 202)
                self.assertEqual(response.read(), b"")

            nonstandard_number = urllib.request.Request(
                f"{server.url}/mcp/live",
                data=b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"algorover_tool_execute","arguments":{"calls":[],"presentation":"never","value":NaN}}}',
                headers={"Authorization": f"Bearer {self.tokens.live}", "MCP-Protocol-Version": "2025-06-18"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as failure:
                urllib.request.urlopen(nonstandard_number, timeout=2)
            self.assertEqual(failure.exception.code, 400)

            host, port_text = server.url.removeprefix("http://").split(":")
            with socket.create_connection((host, int(port_text)), timeout=2) as client:
                client.sendall(
                    f"POST /mcp/live HTTP/1.1\r\nHost: {host}:{port_text}\r\nContent-Length: 262144\r\n\r\n".encode()
                )
                self.assertIn(b" 401 ", client.recv(256))

    def test_host_control_requires_app_audience_and_exact_runtime(self) -> None:
        runtime_id = f"sha256:{'7' * 64}"
        tokens = ProfileTokens("l" * 40, "b" * 40)
        stopped = Event()
        adapter = McpAdapter(self.application, tokens, runtime_id=runtime_id)
        self.assertTrue(adapter.authorize_control(f"Bearer {tokens.live_app}"))
        self.assertFalse(adapter.authorize_control(f"Bearer {tokens.live}"))
        with RuntimeMcpServer(adapter, on_stop=stopped.set) as server:
            status_request = urllib.request.Request(
                f"{server.url}/host/status", data=b"{}",
                headers={"Authorization": f"Bearer {tokens.live_app}", "Content-Type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(status_request, timeout=2) as response:
                self.assertEqual(json.loads(response.read())["runtime_id"], runtime_id)
            wrong_request = urllib.request.Request(
                f"{server.url}/host/stop", data=json.dumps({"runtime_id": f"sha256:{'8' * 64}"}).encode(),
                headers={"Authorization": f"Bearer {tokens.live_app}", "Content-Type": "application/json"}, method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as mismatch:
                urllib.request.urlopen(wrong_request, timeout=2)
            self.assertEqual(mismatch.exception.code, 409)
            stop_request = urllib.request.Request(
                f"{server.url}/host/stop", data=json.dumps({"runtime_id": runtime_id}).encode(),
                headers={"Authorization": f"Bearer {tokens.live_app}", "Content-Type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(stop_request, timeout=2) as response:
                self.assertEqual(response.status, 202)
            self.assertTrue(stopped.wait(1))

    def test_non_ascii_bearer_is_stable_unauthorized(self) -> None:
        response = self.adapter.handle(route="/mcp/live", authorization="Bearer 密钥", request={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}, protocol_version="2025-06-18")
        self.assertEqual(response.status, 401)

    def test_partial_headers_cannot_create_more_than_bounded_request_threads(self) -> None:
        clients = []
        with RuntimeMcpServer(self.adapter) as server:
            host, port_text = server.url.removeprefix("http://").split(":")
            try:
                for _ in range(40):
                    client = socket.create_connection((host, int(port_text)), timeout=2)
                    client.sendall(b"G")
                    clients.append(client)
                time.sleep(0.2)
                self.assertLessEqual(server.max_active_request_count, 32)
            finally:
                for client in clients:
                    client.close()

    def test_thread_start_failure_releases_slot_and_active_count(self) -> None:
        server = BoundedThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        left, right = socket.socketpair()
        try:
            with patch.object(ThreadingMixIn, "process_request", side_effect=RuntimeError("thread unavailable")):
                with self.assertRaises(RuntimeError):
                    server.process_request(left, ("127.0.0.1", 1))
            self.assertEqual(server.active_request_count, 0)
            acquired = [server._slots.acquire(blocking=False) for _ in range(32)]
            self.assertTrue(all(acquired))
            for _ in acquired:
                server._slots.release()
        finally:
            left.close()
            right.close()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
