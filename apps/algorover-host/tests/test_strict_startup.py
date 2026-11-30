from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler

from algorover_runtime_host.application.service import RuntimeApplication
from algorover_core.contracts.errors import ContractError
from algorover_core.contracts.runtime_manifest import RuntimeProfile
from algorover_runtime_host.mcp import McpAdapter, ProfileTokens, RuntimeMcpServer
from algorover_runtime_host.plugin_staging import PluginArchiveAuditor, PluginStager


def isolated_node_env(**overrides: str) -> dict[str, str]:
    """Environment for a Node resolver test process.

    ``subprocess`` ``env`` replaces the parent environment. The replacement stays
    limited to PATH plus the test's own variables so a developer AlgoRover install
    cannot leak in. Windows Node also needs SYSTEMROOT before the script starts.
    """
    env = {"PATH": os.environ.get("PATH", "")}
    system_root = os.environ.get("SYSTEMROOT")
    if system_root:
        env["SYSTEMROOT"] = system_root
    env.update(overrides)
    return env


def host_binding(identity: str, version: str) -> dict[str, str]:
    """This machine's Runtime binding, named like the resolver (process.platform/process.arch)."""
    operating_system = {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")
    architecture = "arm64" if platform.machine().lower() in {"arm64", "aarch64"} else "amd64"
    return {"os": operating_system, "arch": architecture, "release_version": version, "runtime_id": identity}


REPOSITORY = Path(__file__).resolve().parents[3]
OLD = "sha256:" + "1" * 64
NEW = "sha256:" + "2" * 64


def runtime(home: Path, identity: str, version: str) -> None:
    release = home / "runtime/releases" / identity[7:23]
    release.mkdir(parents=True, exist_ok=True)
    (release / "RUNTIME.json").write_text(json.dumps({"runtime_id": identity, "payload": {"release_version": version, "contract_version": {"major": 1, "minor": 0}}}))
    (home / "runtime/current.json").write_text(json.dumps({"current_runtime_id": identity}))


class StrictBridgeTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX lock owner fixture")
    def test_only_a_live_matching_lock_owner_blocks_use_not_its_stale_journal(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            home = parent / "home"
            plugin = self.plugin(parent, RuntimeProfile.LIVE, "1.2.8", NEW)
            runtime(home, NEW, "1.2.8")
            if sys.platform == "darwin":
                birth = "macos:" + subprocess.check_output(["/bin/ps", "-o", "lstart=", "-p", str(os.getpid())], text=True).strip()
            else:
                birth = "linux:" + Path(f"/proc/{os.getpid()}/stat").read_text().split(") ")[1].split(" ")[19]
            lock = home / "runtime/lifecycle.lock"
            lock.mkdir()
            (lock / "owner.json").write_text(json.dumps({"pid": os.getpid(), "birth": birth}))
            (home / "runtime/lifecycle.json").write_text(json.dumps({"phase": "prepare"}))
            tokens = ProfileTokens("l" * 64)
            app = RuntimeApplication.with_catalog_search(lambda _: {"strategies": []})
            with RuntimeMcpServer(McpAdapter(app, tokens, runtime_id=NEW)) as server:
                PluginStager(home / "plugins").stage(REPOSITORY / "plugins/algorover-live", RuntimeProfile.LIVE,
                    endpoint=f"{server.url}/mcp/live", bearer_token=tokens.live, runtime_id=NEW)
                results = self.call(plugin, home, RuntimeProfile.LIVE, [self.request(1, "algorover_runtime_status"),
                    self.request(2, "algorover_runtime_start"), self.request(3, "algorover_onboarding_open", {"locale": "zh-CN"})])
                for item in results:
                    value = item["result"]["structuredContent"]
                    self.assertFalse(value["connection_ready"])
                    self.assertEqual(value["message"], "runtime_operation_pending")
                (lock / "owner.json").write_text(json.dumps({"pid": os.getpid(), "birth": "old-process-birth"}))
                result = self.call(plugin, home, RuntimeProfile.LIVE, [self.request(4, "algorover_runtime_status")])[0]["result"]["structuredContent"]
                self.assertEqual(result["state"], "ready")

    def test_ready_status_says_when_the_services_do_not_start_by_themselves(self) -> None:
        """Detached services (no service manager) come back after a crash but not after a reboot:
        the ready result carries the mode and tells the assistant to say so."""
        profile = RuntimeProfile.LIVE
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            home = parent / "home"
            plugin = self.plugin(parent, profile, "1.2.8", NEW)
            runtime(home, NEW, "1.2.8")
            tokens = ProfileTokens("l" * 64)
            app = RuntimeApplication.with_catalog_search(lambda _: {"strategies": []})
            with RuntimeMcpServer(McpAdapter(app, tokens, runtime_id=NEW)) as server:
                PluginStager(home / "plugins").stage(REPOSITORY / "plugins" / f"algorover-{profile.value}", profile,
                    endpoint=f"{server.url}/mcp/{profile.value}", bearer_token=getattr(tokens, profile.value), runtime_id=NEW)
                for mode, noticed in (("detached", True), ("systemd", False), (None, False)):
                    with self.subTest(mode=mode):
                        record = home / "runtime/services.json"
                        if mode is None:
                            record.unlink()
                        else:
                            record.write_text(json.dumps({"schema": "algorover-services-v1", "mode": mode}))
                        result = self.call(plugin, home, profile, [self.request(1, "algorover_runtime_status")])[0]["result"]
                        self.assertEqual((result["structuredContent"]["state"], result["structuredContent"]["service_mode"]), ("ready", mode))
                        self.assertEqual("will NOT start again after this machine restarts" in result["content"][0]["text"], noticed)

    def test_historical_phase_does_not_override_verified_ready_runtime(self) -> None:
        profile = RuntimeProfile.LIVE
        with self.subTest(profile=profile), tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            home = parent / "home"
            plugin = self.plugin(parent, profile, "1.2.8", NEW)
            runtime(home, NEW, "1.2.8")
            tokens = ProfileTokens("l" * 64)
            app = RuntimeApplication.with_catalog_search(lambda _: {"strategies": []})
            with RuntimeMcpServer(McpAdapter(app, tokens, runtime_id=NEW)) as server:
                PluginStager(home / "plugins").stage(REPOSITORY / "plugins" / f"algorover-{profile.value}", profile,
                    endpoint=f"{server.url}/mcp/{profile.value}", bearer_token=getattr(tokens, profile.value), runtime_id=NEW)
                for phase in ("prepare", "blocked", "repair_required"):
                    (home / "runtime/lifecycle.json").write_text(json.dumps({"phase": phase}))
                    results = self.call(plugin, home, profile, [self.request(1, "algorover_runtime_status"), self.request(2, "algorover_onboarding_open", {"locale": "zh-CN"})])
                    self.assertEqual(results[0]["result"]["structuredContent"]["state"], "ready")
                    self.assertEqual(results[1]["result"]["structuredContent"]["schema"], "algorover-strategy-onboarding-v1")

    def test_prepared_switch_is_returned_without_presenting_onboarding_and_can_resume(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            home = parent / "home"
            plugin = self.plugin(parent, RuntimeProfile.LIVE, "1.2.8", NEW)
            runtime(home, NEW, "1.2.8")
            tokens = ProfileTokens("l" * 64)
            app = RuntimeApplication.with_catalog_search(lambda _: {"strategies": []})
            selection = {"operation_id": "a" * 36, "snapshot_digest": "sha256:" + "b" * 64, "target_runtime_id": NEW,
                         "processes": [{"pid": 123, "birth": "fixture", "role": "host"}], "jobs": []}
            with RuntimeMcpServer(McpAdapter(app, tokens, runtime_id=NEW)) as server:
                PluginStager(home / "plugins").stage(REPOSITORY / "plugins/algorover-live", RuntimeProfile.LIVE,
                    endpoint=f"{server.url}/mcp/live", bearer_token=tokens.live, runtime_id=NEW)
                bootstrap = parent / "bootstrap.mjs"
                bootstrap.write_text("import {writeFileSync} from 'node:fs'; const args=process.argv.slice(2); const get=k=>args[args.indexOf(k)+1]; const selection=" + json.dumps(selection) + "; const confirmed=args.includes('--switch-action'); if(confirmed&&(get('--operation-id')!==selection.operation_id||get('--snapshot-digest')!==selection.snapshot_digest))process.exit(1); const lifecycle={phase:confirmed?'ready':'awaiting_confirmation',target_version:'1.2.8',selection}; writeFileSync(" + json.dumps(str(home / "runtime/lifecycle.json")) + ",JSON.stringify(lifecycle)); console.log(JSON.stringify(confirmed?{}:{state:'awaiting_confirmation',switch:selection,lifecycle,required_action:'choose_runtime_switch'}));")
                results = self.call(plugin, home, RuntimeProfile.LIVE, [self.request(1, "algorover_runtime_start"),
                    self.request(2, "algorover_onboarding_open", {"locale": "zh-CN"}),
                    self.request(3, "algorover_runtime_start", {"action": "stop_and_continue", "operation_id": selection["operation_id"], "snapshot_digest": selection["snapshot_digest"]}),
                    self.request(4, "algorover_onboarding_open", {"locale": "zh-CN"})], bootstrap)
                self.assertEqual(results[0]["result"]["structuredContent"]["state"], "awaiting_confirmation")
                self.assertEqual(results[1]["result"]["structuredContent"]["state"], "awaiting_confirmation")
                self.assertEqual(results[2]["result"]["structuredContent"]["state"], "ready", results[2])
                self.assertEqual(results[3]["result"]["structuredContent"]["schema"], "algorover-strategy-onboarding-v1")

    def test_binding_failure_requires_plugin_update_and_is_an_mcp_error(self) -> None:
        profile = RuntimeProfile.LIVE
        with self.subTest(profile=profile), tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            home = parent / "home"
            plugin = self.plugin(parent, profile, "1.2.8", NEW)
            bootstrap = parent / "bootstrap.mjs"
            bootstrap.write_text("process.stderr.write('AlgoRover bootstrap: runtime_identity_incompatible\\n');process.exit(1);")
            responses = self.call(plugin, home, profile, [self.request(1, "algorover_runtime_repair"), self.request(2, "algorover_runtime_status"), self.request(3, "algorover_runtime_repair")], bootstrap)
            for response in responses:
                result = response["result"]
                self.assertTrue(result["isError"])
                status = result["structuredContent"]
                self.assertFalse(status["repair_allowed"])
                self.assertEqual(status["required_action"], "update_plugin_and_reload")
                self.assertEqual(status["message"], "runtime_identity_incompatible")
                self.assertNotIn("completed", result["content"][0]["text"])

    def test_card_calls_never_install_update_or_start_the_runtime(self) -> None:
        """A card mounting in an old thread reads state; it must not start or upgrade AlgoRover (ADR 0020)."""
        card_calls = [
            ("algorover_view_get", {"view_id": "view_" + "0" * 32, "kind": "onboarding"}),
            ("algorover_view_act", {"view_id": "view_" + "0" * 32, "kind": "onboarding", "expected_revision": 0,
                                    "action_id": "act_00000001", "action": "back", "payload": {}}),
            ("algorover_view_open", {"kind": "onboarding", "params": {"locale": "en"}}),
            ("algorover_result_state", {"result_ref": "rr_" + "a" * 20, "revision": 0, "action": "read", "binding": None}),
        ]
        profile = RuntimeProfile.LIVE
        for installed, version in ((OLD, "1.2.7"), (NEW, "1.2.8")):
            with self.subTest(profile=profile, installed=installed), tempfile.TemporaryDirectory() as temporary:
                parent = Path(temporary)
                home = parent / "home"
                plugin = self.plugin(parent, profile, "1.2.8", NEW)
                runtime(home, installed, version)  # an older Runtime to update, or the right one stopped
                marker = parent / "bootstrap-ran"
                bootstrap = parent / "bootstrap.mjs"
                bootstrap.write_text("import {writeFileSync} from 'node:fs'; writeFileSync(" + json.dumps(str(marker)) + ", 'ran'); process.exit(3);")
                bootstrap.chmod(0o700)
                responses = self.call(plugin, home, profile, [self.request(index, name, arguments) for index, (name, arguments) in enumerate(card_calls, 1)], bootstrap)
                for response in responses:
                    result = response["result"]
                    self.assertTrue(result["isError"], response)
                    self.assertEqual(result["structuredContent"]["message"], "runtime_not_ready")
                    self.assertFalse(result["structuredContent"]["connection_ready"])
                self.assertFalse(marker.exists(), "a card call ran the lifecycle")
                # The same fixture does start the Runtime for a model call, so the check above is meaningful.
                self.call(plugin, home, profile, [self.request(9, "algorover_tool_search", {"query": "catalog"})], bootstrap)
                self.assertTrue(marker.exists())

    def plugin(self, parent: Path, profile: RuntimeProfile, version: str, identity: str, runtime_version: str | None = None) -> Path:
        root = parent / "plugin"
        shutil.copytree(REPOSITORY / "plugins" / f"algorover-{profile.value}", root)
        for name in (".codex-plugin/plugin.json", ".claude-plugin/plugin.json"):
            path = root / name
            value = json.loads(path.read_text())
            value["version"] = version
            path.write_text(json.dumps(value))
        path = root / "delivery.json"
        value = json.loads(path.read_text())
        value.update(product_version=version, runtime_bindings=[host_binding(identity, runtime_version or version)])
        path.write_text(json.dumps(value))
        return root

    def call(self, plugin: Path, home: Path, profile: RuntimeProfile, requests: list[dict], bootstrap: Path | None = None, *, include_notifications: bool = False) -> list[dict]:
        env = {**isolated_node_env(), "ALGOROVER_PLUGIN_STATE_ROOT": str(home / "plugins")}
        if bootstrap is not None:
            env["ALGOROVER_BOOTSTRAP_PATH"] = str(bootstrap)
        result = subprocess.run(["node", str(plugin / "resolver.mjs"), profile.value], input="".join(json.dumps(item) + "\n" for item in requests), text=True, capture_output=True, env=env, check=False, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        return [json.loads(line) for line in result.stdout.splitlines() if include_notifications or '"id":' in line]

    @staticmethod
    def request(number: int, name: str, arguments: dict | None = None) -> dict:
        return {"jsonrpc": "2.0", "id": number, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}

    def test_first_business_call_updates_older_runtime_for_both_products(self) -> None:
        profile = RuntimeProfile.LIVE
        with self.subTest(profile=profile), tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            home = parent / "home"
            plugin = self.plugin(parent, profile, "1.2.8", NEW)
            runtime(home, OLD, "1.2.7")
            app = RuntimeApplication.with_catalog_search(lambda _: {"strategies": []})
            tokens = ProfileTokens("l" * 64)
            with RuntimeMcpServer(McpAdapter(app, tokens, runtime_id=NEW), require_runtime_identity=True) as server:
                PluginStager(home / "plugins").stage(REPOSITORY / "plugins" / f"algorover-{profile.value}", profile, endpoint=f"{server.url}/mcp/{profile.value}", bearer_token=getattr(tokens, profile.value), runtime_id=NEW)
                runtime(home, NEW, "1.2.8")
                runtime(home, OLD, "1.2.7")
                bootstrap = parent / "bootstrap.mjs"
                bootstrap.write_text("import {writeFileSync} from 'node:fs'; import {join} from 'node:path'; const args=process.argv.slice(2); const get=(key)=>args[args.indexOf(key)+1]; if(get('--expected-product-version')!=='1.2.8'||get('--expected-runtime-id')!==" + json.dumps(NEW) + ")process.exit(2); writeFileSync(join(get('--runtime-home'),'runtime','current.json'),JSON.stringify({current_runtime_id:" + json.dumps(NEW) + "}));")
                bootstrap.chmod(0o700)
                messages = self.call(plugin, home, profile, [self.request(1, "algorover_runtime_status"), self.request(2, "algorover_tool_search", {"query": "catalog"}), self.request(3, "algorover_runtime_status")], bootstrap, include_notifications=True)
                self.assertTrue(any(item.get("method") == "notifications/tools/list_changed" for item in messages))
                result = [item for item in messages if "id" in item]
                self.assertEqual(result[0]["result"]["structuredContent"]["state"], "update_required")
                self.assertIn("operations", result[1]["result"]["structuredContent"])
                self.assertEqual(result[2]["result"]["structuredContent"]["runtime_id"], NEW)
                self.assertEqual(result[2]["result"]["structuredContent"]["state"], "ready")

    def test_failed_update_never_forwards_business_to_old_runtime(self) -> None:
        profile = RuntimeProfile.LIVE
        with self.subTest(profile=profile), tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            home = parent / "home"
            plugin = self.plugin(parent, profile, "1.2.8", NEW)
            runtime(home, OLD, "1.2.7")
            bootstrap = parent / "bootstrap.mjs"
            bootstrap.write_text("process.stderr.write('AlgoRover bootstrap: channel_unavailable\\n'); process.exit(1);")
            bootstrap.chmod(0o700)
            result = self.call(plugin, home, profile, [self.request(1, "algorover_tool_search", {"query": "catalog"}), self.request(2, "algorover_runtime_status")], bootstrap)
            self.assertTrue(result[0]["result"]["isError"])
            self.assertEqual(result[0]["result"]["structuredContent"]["state"], "error")
            self.assertEqual(result[1]["result"]["structuredContent"]["state"], "update_required")
            self.assertEqual(json.loads((home / "runtime/current.json").read_text())["current_runtime_id"], OLD)

    def test_same_version_different_build_and_lower_plugin_both_replace(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            home = parent / "home"
            plugin = self.plugin(parent, RuntimeProfile.LIVE, "1.2.8", NEW)
            runtime(home, OLD, "1.2.8")
            status = self.call(plugin, home, RuntimeProfile.LIVE, [self.request(1, "algorover_runtime_status")])[0]["result"]["structuredContent"]
            self.assertEqual(status["state"], "update_required")
            runtime(home, NEW, "1.2.9")
            bootstrap = parent / "bootstrap.mjs"
            bootstrap.write_text("import {writeFileSync} from 'node:fs'; import {join} from 'node:path'; const args=process.argv.slice(2); const get=(key)=>args[args.indexOf(key)+1]; if(get('--expected-product-version')!=='1.2.8'||get('--expected-runtime-id')!==" + json.dumps(NEW) + ")process.exit(2); writeFileSync(join(get('--runtime-home'),'runtime','current.json'),JSON.stringify({current_runtime_id:" + json.dumps(OLD) + "}));")
            bootstrap.chmod(0o700)
            started = self.call(plugin, home, RuntimeProfile.LIVE, [self.request(1, "algorover_runtime_status"), self.request(2, "algorover_runtime_start")], bootstrap)
            self.assertEqual(started[0]["result"]["structuredContent"]["state"], "update_required")
            self.assertTrue(started[0]["result"]["structuredContent"]["repair_allowed"])
            self.assertNotEqual(started[1]["result"]["structuredContent"]["state"], "stale_session")
            self.assertEqual(json.loads((home / "runtime/current.json").read_text())["current_runtime_id"], OLD)

    def test_plugin_update_keeps_this_platforms_older_bound_runtime(self) -> None:
        """A release that rebuilt only other platforms leaves this machine's Runtime in place."""
        profile = RuntimeProfile.LIVE
        with self.subTest(profile=profile), tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            home = parent / "home"
            plugin = self.plugin(parent, profile, "1.2.9", NEW, runtime_version="1.2.8")
            runtime(home, NEW, "1.2.8")
            app = RuntimeApplication.with_catalog_search(lambda _: {"strategies": []})
            tokens = ProfileTokens("l" * 64)
            with RuntimeMcpServer(McpAdapter(app, tokens, runtime_id=NEW), require_runtime_identity=True) as server:
                PluginStager(home / "plugins").stage(REPOSITORY / "plugins" / f"algorover-{profile.value}", profile, endpoint=f"{server.url}/mcp/{profile.value}", bearer_token=getattr(tokens, profile.value), runtime_id=NEW)
                calls = parent / "bootstrap-calls"
                bootstrap = parent / "bootstrap.mjs"
                bootstrap.write_text("import {appendFileSync} from 'node:fs'; appendFileSync(" + json.dumps(str(calls)) + ", JSON.stringify(process.argv.slice(2))+'\\n');")
                bootstrap.chmod(0o700)
                results = self.call(plugin, home, profile, [self.request(1, "algorover_runtime_status"), self.request(2, "algorover_tool_search", {"query": "catalog"}), self.request(3, "algorover_runtime_start")], bootstrap)
                status = results[0]["result"]["structuredContent"]
                self.assertEqual((status["state"], status["version"], status["expected_product_version"], status["runtime_version"]), ("ready", "1.2.9", "1.2.8", "1.2.8"))
                self.assertIn("operations", results[1]["result"]["structuredContent"])
                self.assertEqual(results[2]["result"]["structuredContent"]["runtime_id"], NEW)
                # Start passes this platform's binding, not the plugin version, to Bootstrap.
                arguments = json.loads(calls.read_text().splitlines()[-1])
                self.assertEqual(arguments[arguments.index("--expected-product-version") + 1], "1.2.8")
                self.assertEqual(arguments[arguments.index("--expected-runtime-id") + 1], NEW)
                self.assertEqual(arguments[arguments.index("--plugin-version") + 1], "1.2.9")
                self.assertEqual(json.loads((home / "runtime/current.json").read_text())["current_runtime_id"], NEW)

    def test_plugin_without_this_platforms_binding_never_runs_the_lifecycle(self) -> None:
        profile = RuntimeProfile.LIVE
        with self.subTest(profile=profile), tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            home = parent / "home"
            plugin = self.plugin(parent, profile, "1.2.9", NEW)
            path = plugin / "delivery.json"
            value = json.loads(path.read_text())
            here = host_binding(NEW, "1.2.9")
            other = {"os": "windows", "arch": "amd64"} if (here["os"], here["arch"]) != ("windows", "amd64") else {"os": "linux", "arch": "amd64"}
            value["runtime_bindings"] = [{**here, **other}]
            path.write_text(json.dumps(value))
            marker = parent / "bootstrap-ran"
            bootstrap = parent / "bootstrap.mjs"
            bootstrap.write_text("import {writeFileSync} from 'node:fs'; writeFileSync(" + json.dumps(str(marker)) + ", 'ran');")
            bootstrap.chmod(0o700)
            responses = self.call(plugin, home, profile, [self.request(1, "algorover_runtime_start"), self.request(2, "algorover_tool_search", {"query": "catalog"}), self.request(3, "algorover_runtime_status")], bootstrap)
            for response in responses:
                result = response["result"]
                self.assertTrue(result["isError"])
                status = result["structuredContent"]
                self.assertEqual((status["state"], status["message"], status["required_action"]), ("stale_session", "runtime_platform_unsupported", "update_plugin_and_reload"))
                self.assertFalse(status["repair_allowed"])
            self.assertFalse(marker.exists())

    def test_public_release_without_runtime_binding_fails_archive_audit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            plugin = self.plugin(Path(temporary), RuntimeProfile.LIVE, "1.2.8", NEW)
            path = plugin / "delivery.json"
            value = json.loads(path.read_text())
            value["runtime_bindings"] = []
            path.write_text(json.dumps(value))
            with self.assertRaises(ContractError) as error:
                PluginArchiveAuditor().audit_directory(plugin, RuntimeProfile.LIVE)
            self.assertEqual(error.exception.code, "runtime_binding_missing")

    def test_host_rejects_missing_or_wrong_runtime_header(self) -> None:
        app = RuntimeApplication.with_catalog_search(lambda _: {"strategies": []})
        tokens = ProfileTokens("l" * 64)
        opener = build_opener(ProxyHandler({}))
        with RuntimeMcpServer(McpAdapter(app, tokens, runtime_id=NEW), require_runtime_identity=True) as server:
            for identity in (None, OLD, NEW):
                headers = {"Authorization": "Bearer " + tokens.live, "Content-Type": "application/json"}
                if identity is not None:
                    headers["X-AlgoRover-Runtime-ID"] = identity
                request = Request(server.url + "/mcp/live", data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}).encode(), headers=headers)
                if identity != NEW:
                    with self.assertRaises(HTTPError) as error:
                        opener.open(request, timeout=2)
                    self.assertEqual(error.exception.code, 409)
                    error.exception.close()
                else:
                    with opener.open(request, timeout=2) as response:
                        self.assertEqual(json.load(response)["result"]["serverInfo"]["runtimeId"], NEW)

    def test_matching_host_without_verified_dashboard_is_not_ready(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            home = parent / "home"
            plugin = self.plugin(parent, RuntimeProfile.LIVE, "1.2.8", NEW)
            runtime(home, NEW, "1.2.8")
            app = RuntimeApplication.with_catalog_search(lambda _: {"strategies": []})
            tokens = ProfileTokens("l" * 64)
            with RuntimeMcpServer(McpAdapter(app, tokens, runtime_id=NEW, runtime_readiness=lambda _: False)) as server:
                PluginStager(home / "plugins").stage(REPOSITORY / "plugins/algorover-live", RuntimeProfile.LIVE, endpoint=f"{server.url}/mcp/live", bearer_token=tokens.live, runtime_id=NEW)
                status = self.call(plugin, home, RuntimeProfile.LIVE, [self.request(1, "algorover_runtime_status")])[0]["result"]["structuredContent"]
                self.assertEqual(status["state"], "stopped")
                self.assertFalse(status["connection_ready"])

    def test_status_names_the_plugin_and_environment_it_belongs_to(self) -> None:
        profile = RuntimeProfile.LIVE
        for environment in ("production", "local"):
            with self.subTest(profile=profile, environment=environment), tempfile.TemporaryDirectory() as temporary:
                parent = Path(temporary)
                plugin = self.plugin(parent, profile, "0.0.9", NEW)
                if environment == "local":
                    path = plugin / "delivery.json"
                    value = json.loads(path.read_text())
                    value["environment"] = "local"
                    value["channel_url"] = "http://127.0.0.1:18080/channels/local.json"
                    path.write_text(json.dumps(value))
                result = self.call(plugin, parent / "home", profile, [self.request(1, "algorover_runtime_status")])[0]["result"]
                status = result["structuredContent"]
                suffix = "-local" if environment == "local" else ""
                self.assertEqual((status["plugin_id"], status["environment"]), (f"algorover-{profile.value}{suffix}", environment))
                self.assertEqual((status["plugin_version"], status["runtime_version"]), ("0.0.9", None))
                self.assertIn(f"plugin_id=algorover-{profile.value}{suffix} environment={environment}", result["content"][0]["text"])

    def test_formal_dashboard_open_starts_its_own_runtime_while_a_local_environment_is_ready(self) -> None:
        """Local 0.0.7 is running, formal 0.0.9 was just installed without a Runtime: only the formal Runtime may answer."""
        local_url, formal_url = "http://127.0.0.1:9001/", "http://127.0.0.1:9002/"

        class DashboardBinding:
            def __init__(self, url: str) -> None:
                self.url = url

            def invoke(self, arguments):
                return {"profile": "live", "running": True, "url": self.url, "reused": True}

        local_id = "sha256:" + "7" * 64
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            local_home, formal_home = parent / "local-home", parent / "formal-home"
            runtime(local_home, local_id, "0.0.7")
            tokens = ProfileTokens("l" * 64)
            local_app = RuntimeApplication(profile_bindings={(RuntimeProfile.LIVE, "dashboard.open"): DashboardBinding(local_url)})
            formal_app = RuntimeApplication(profile_bindings={(RuntimeProfile.LIVE, "dashboard.open"): DashboardBinding(formal_url)})
            plugin = self.plugin(parent, RuntimeProfile.LIVE, "0.0.9", NEW)
            with RuntimeMcpServer(McpAdapter(local_app, tokens, runtime_id=local_id)) as local_server, RuntimeMcpServer(McpAdapter(formal_app, tokens, runtime_id=NEW)) as formal_server:
                for home, server, identity in ((local_home, local_server, local_id), (formal_home, formal_server, NEW)):
                    PluginStager(home / "plugins").stage(REPOSITORY / "plugins/algorover-live", RuntimeProfile.LIVE,
                        endpoint=f"{server.url}/mcp/live", bearer_token=tokens.live, runtime_id=identity)
                runtime(formal_home, NEW, "0.0.9")
                (formal_home / "runtime/current.json").unlink()  # installed release files, not yet the current Runtime
                marker = parent / "bootstrap-args"
                bootstrap = parent / "bootstrap.mjs"
                bootstrap.write_text("import {writeFileSync} from 'node:fs'; import {join} from 'node:path'; const args=process.argv.slice(2); const get=(key)=>args[args.indexOf(key)+1]; writeFileSync(" + json.dumps(str(marker)) + ",JSON.stringify({environment:get('--environment'),runtime:get('--expected-runtime-id')})); writeFileSync(join(get('--runtime-home'),'runtime','current.json'),JSON.stringify({current_runtime_id:" + json.dumps(NEW) + "}));")
                bootstrap.chmod(0o700)
                results = self.call(plugin, formal_home, RuntimeProfile.LIVE, [self.request(1, "algorover_runtime_status"), self.request(2, "algorover_dashboard_open"), self.request(3, "algorover_runtime_status")], bootstrap)
                bootstrap_arguments = json.loads(marker.read_text())
        before, opened, after = (item["result"] for item in results)
        self.assertEqual((before["structuredContent"]["state"], before["structuredContent"]["environment"]), ("not_installed", "production"))
        self.assertEqual(bootstrap_arguments, {"environment": "production", "runtime": NEW})
        self.assertEqual(opened["content"], [{"type": "text", "text": formal_url}])
        self.assertEqual(opened["structuredContent"]["identity"], {
            "plugin_id": "algorover-live", "environment": "production", "plugin_version": "0.0.9",
            "runtime_version": "0.0.9", "runtime_id": NEW, "dashboard_url": formal_url})
        self.assertEqual((after["structuredContent"]["state"], after["structuredContent"]["runtime_id"]), ("ready", NEW))

    def test_dashboard_link_is_refused_when_the_bound_runtime_changed_underneath(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            home = parent / "home"
            plugin = self.plugin(parent, RuntimeProfile.LIVE, "0.0.9", NEW)
            runtime(home, NEW, "0.0.9")

            class DashboardBinding:
                def invoke(self, arguments):
                    runtime(home, "sha256:" + "3" * 64, "0.0.7")  # another environment takes the slot mid-call
                    return {"profile": "live", "running": True, "url": "http://127.0.0.1:9002/", "reused": True}

            tokens = ProfileTokens("l" * 64)
            app = RuntimeApplication(profile_bindings={(RuntimeProfile.LIVE, "dashboard.open"): DashboardBinding()})
            with RuntimeMcpServer(McpAdapter(app, tokens, runtime_id=NEW)) as server:
                PluginStager(home / "plugins").stage(REPOSITORY / "plugins/algorover-live", RuntimeProfile.LIVE,
                    endpoint=f"{server.url}/mcp/live", bearer_token=tokens.live, runtime_id=NEW)
                result = self.call(plugin, home, RuntimeProfile.LIVE, [self.request(1, "algorover_dashboard_open")])[0]["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["message"], "environment_mismatch")
        self.assertNotIn("127.0.0.1:9002", result["content"][0]["text"])

    def test_runtime_changed_during_final_readback_is_never_overridden_to_ready(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            home = parent / "home"
            plugin = self.plugin(parent, RuntimeProfile.LIVE, "1.2.8", NEW)
            runtime(home, NEW, "1.2.8")
            runtime(home, OLD, "1.2.7")
            probes = 0

            def readiness(_):
                nonlocal probes
                probes += 1
                if probes == 2:
                    runtime(home, "sha256:" + "3" * 64, "1.2.9")
                return True

            app = RuntimeApplication.with_catalog_search(lambda _: {"strategies": []})
            tokens = ProfileTokens("l" * 64)
            with RuntimeMcpServer(McpAdapter(app, tokens, runtime_id=NEW, runtime_readiness=readiness)) as server:
                PluginStager(home / "plugins").stage(REPOSITORY / "plugins/algorover-live", RuntimeProfile.LIVE, endpoint=f"{server.url}/mcp/live", bearer_token=tokens.live, runtime_id=NEW)
                bootstrap = parent / "bootstrap.mjs"
                bootstrap.write_text("import {writeFileSync} from 'node:fs';writeFileSync(" + json.dumps(str(home / "runtime/current.json")) + ",JSON.stringify({current_runtime_id:" + json.dumps(NEW) + "}));")
                bootstrap.chmod(0o700)
                result = self.call(plugin, home, RuntimeProfile.LIVE, [self.request(1, "algorover_tool_search", {"query": "catalog"})], bootstrap)[0]["result"]
                self.assertTrue(result["isError"])
                self.assertNotEqual(result["structuredContent"]["state"], "ready")
                self.assertFalse(result["structuredContent"]["connection_ready"])


if __name__ == "__main__":
    unittest.main()
