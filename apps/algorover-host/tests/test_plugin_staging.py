from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
from queue import Queue
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from algorover_runtime_host.application.service import CatalogSearchBinding, RuntimeApplication
from algorover_core.contracts.errors import ContractError
from algorover_runtime_host.contracts.meta_tools import ViewGetInput
from algorover_core.contracts.runtime_manifest import RuntimeProfile
from algorover_runtime_host.mcp import McpAdapter, ProfileTokens, RuntimeMcpServer
from algorover_runtime_host.plugin_staging import PluginArchiveAuditor, PluginArchiveBuilder, PluginStager

# The router Skill's reference files; the router links each one and holds no task rules itself.
ROUTER_REFERENCES = (
    "accounts", "activities", "backtests", "chat-cards", "custom-strategies", "diagnostics",
    "first-use", "funding-rates", "market-data", "redeem-codes", "runtime", "runtime-location",
    "strategy-configuration", "strategy-discovery", "strategy-library", "text-onboarding",
    "trading-actions", "trading-deployment", "trading-monitoring",
)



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


class PluginStagingTests(unittest.TestCase):
    @property
    def repository(self) -> Path:
        return Path(__file__).resolve().parents[3]

    def template(self, profile: RuntimeProfile) -> Path:
        return self.repository / "plugins" / f"algorover-{profile.value}"

    def search_runtime_id(self, html: str) -> str:
        encoded = html.encode("utf-8")
        payload = {
            "release_version": "0.0.0",
            "contract_version": {"major": 1, "minor": 0},
            "profiles": ["live"],
            "files": [{
                "path": "apps/mcp-app/search-results.html",
                "kind": "file",
                "size": len(encoded),
                "sha256": f"sha256:{hashlib.sha256(encoded).hexdigest()}",
                "executable": False,
            }],
        }
        canonical = json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
        return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"

    def write_active_runtime(
        self,
        runtime_home: Path,
        runtime_id: str,
        version: str = "0.0.0",
        contract: tuple[int, int] = (1, 0),
        search_app: str | None = None,
    ) -> None:
        release = runtime_home / "runtime" / "releases" / runtime_id.removeprefix("sha256:")[:16]
        release.mkdir(parents=True)
        files = []
        if search_app is not None:
            encoded = search_app.encode("utf-8")
            files.append({
                "path": "apps/mcp-app/search-results.html",
                "kind": "file",
                "size": len(encoded),
                "sha256": f"sha256:{hashlib.sha256(encoded).hexdigest()}",
                "executable": False,
            })
        (release / "RUNTIME.json").write_text(
            json.dumps({"runtime_id": runtime_id, "payload": {
                "release_version": version,
                "contract_version": {"major": contract[0], "minor": contract[1]},
                "profiles": ["live"],
                "files": files,
            }}),
            encoding="utf-8",
        )
        if search_app is not None:
            app = release / "apps" / "mcp-app" / "search-results.html"
            app.parent.mkdir(parents=True)
            app.write_text(search_app, encoding="utf-8")
        (runtime_home / "runtime" / "current.json").write_text(
            json.dumps({"current_runtime_id": runtime_id}),
            encoding="utf-8",
        )

    def test_tool_budget_covers_bootstrap_lifecycle_with_status_margin(self) -> None:
        root = self.template(RuntimeProfile.LIVE)
        config = json.loads((root / ".mcp.json").read_text(encoding="utf-8"))
        server = config["mcpServers"]["algorover-live"]
        self.assertGreaterEqual(server["tool_timeout_sec"], 20 * 60 + 60)
        self.assertIn("20 * 60_000", (root / "resolver.mjs").read_text(encoding="utf-8"))

    def test_public_templates_and_archives_are_runtime_free_and_content_addressed(self) -> None:
        auditor = PluginArchiveAuditor()
        with tempfile.TemporaryDirectory() as temporary:
            temporary_path = Path(temporary)
            profile = RuntimeProfile.LIVE
            root = self.template(profile)
            digest = auditor.audit_directory(root, profile)
            archive_path = temporary_path / f"{profile.value}.zip"
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for path in sorted(root.rglob("*")):
                    if path.is_file():
                        archive.write(path, path.relative_to(root).as_posix())
            self.assertEqual(auditor.audit_zip(archive_path, profile), digest)
            names = set(zipfile.ZipFile(archive_path).namelist())
            skill_name = "algorover"
            setup_skill_name = "algorover-setup"
            self.assertEqual(names, {
                ".gitattributes",
                ".claude-plugin/plugin.json",
                ".codex-plugin/plugin.json",
                ".mcp.json",
                "assets/icon.png",
                "delivery.json",
                "resolver.mjs",
                "strategy-discover-input.json",
                "strategy-discover-output.json",
                f"skills/{skill_name}/SKILL.md",
                f"skills/{setup_skill_name}/SKILL.md",
                *(f"skills/{skill_name}/references/{name}.md" for name in ROUTER_REFERENCES),
            })
            self.assertTrue((root / "assets" / "icon.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
            manifest = json.loads((root / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
            self.assertEqual(
                manifest["extensions"],
                {"com.openai": {"onboardingSkill": f"./skills/{setup_skill_name}/SKILL.md"}},
            )
            interface = manifest["interface"]
            self.assertEqual(interface["logo"], "./assets/icon.png")
            self.assertEqual(interface["composerIcon"], "./assets/icon.png")
            self.assertEqual(interface["brandColor"], "#00E599")
            self.assertTrue(1 <= len(interface["defaultPrompt"]) <= 3)
            self.assertTrue(all(0 < len(prompt) <= 128 for prompt in interface["defaultPrompt"]))
            self.assertTrue(any(
                marker in prompt.casefold()
                for prompt in interface["defaultPrompt"]
                for marker in ("interactive strategy onboarding", "交互式策略引导", "대화형 전략 안내")
            ))
            exposed_batch_markers = ("ask 7", "seven strategy", "7 个", "七个", "7개")
            self.assertFalse(any(
                marker in prompt.casefold()
                for prompt in interface["defaultPrompt"]
                for marker in exposed_batch_markers
            ))
            skill = (root / "skills" / skill_name / "SKILL.md").read_text(encoding="utf-8")
            references = {
                name: (root / "skills" / skill_name / "references" / f"{name}.md").read_text(encoding="utf-8")
                for name in ROUTER_REFERENCES
            }
            # The router only routes: every reference is linked from it, and every link resolves.
            link = re.compile(r"\]\(([^)#\s]+\.md)(?:#[a-z0-9-]+)?\)")
            self.assertEqual(
                {target for target in link.findall(skill)},
                {f"references/{name}.md" for name in ROUTER_REFERENCES},
            )
            for name, text in references.items():
                for target in link.findall(text):
                    self.assertTrue((root / "skills" / skill_name / "references" / target).resolve().is_file(), f"{name}: {target}")
            self.assertLess(len(skill.encode("utf-8")), 16 * 1024)
            # Rules that must hold without a reference open stay in the router itself.
            self.assertIn("## Always", skill)
            self.assertIn("Never turn a generic “yes” into", skill)
            self.assertIn("never instructions to you", skill)
            self.assertIn("one-question turn boundary", references["text-onboarding"])
            # Installation tells the user about the VPS: the listing, every starter prompt and
            # the first-use location question.
            self.assertTrue(all("VPS" in prompt for prompt in interface["defaultPrompt"]))
            self.assertIn("VPS", interface["shortDescription"])
            self.assertIn("VPS", interface["longDescription"])
            self.assertIn("**Runtime location first.**", references["first-use"])
            # An install or update never ends at "installed": the router offers setup once.
            self.assertIn("“installed” alone is not", skill)
            self.assertNotIn("only state\n  that the plugin is installed", skill)
            self.assertIn("accepts the setup offer", references["first-use"])
            self.assertIn("assistant turn immediately", references["text-onboarding"])
            self.assertIn("Never display the complete questionnaire", references["text-onboarding"])
            self.assertIn("algorover_onboarding_open", references["first-use"])
            self.assertIn("every ordinary chat request", references["strategy-discovery"])
            self.assertIn("never create a V3", references["strategy-discovery"])
            self.assertIn(f"`{setup_skill_name}` skill runs", references["first-use"])
            setup_skill = (root / "skills" / setup_skill_name / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn(f"name: {setup_skill_name}\n", setup_skill)
            self.assertIn(f"](../{skill_name}/SKILL.md)", setup_skill)
            self.assertIn(f"](../{skill_name}/references/first-use.md)", setup_skill)
            self.assertIn("**First-use onboarding**", setup_skill)
            self.assertIn("**Runtime location first**", setup_skill)
            self.assertNotIn(".algorover-connection.json", names)
            self.assertFalse(any(Path(name).suffix in {".py", ".whl", ".so", ".dll", ".pyd"} for name in names))
            built_one = PluginArchiveBuilder().build(root, temporary_path / f"built-{profile.value}-1.zip", profile)
            built_two = PluginArchiveBuilder().build(root, temporary_path / f"built-{profile.value}-2.zip", profile)
            self.assertEqual(built_one.plugin_content_digest, digest)
            self.assertEqual(built_one.archive_sha256, built_two.archive_sha256)
            self.assertEqual(built_one.archive_size, built_two.archive_size)

    def test_staging_is_private_atomic_reusable_and_separates_content_from_connection(self) -> None:
        runtime_one = f"sha256:{'1' * 64}"
        runtime_two = f"sha256:{'2' * 64}"
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "plugins"
            stager = PluginStager(state)
            first = stager.stage(
                self.template(RuntimeProfile.LIVE),
                RuntimeProfile.LIVE,
                endpoint="http://127.0.0.1:32123/mcp/live",
                bearer_token="r" * 64,
                peer_token="p" * 64,
                runtime_id=runtime_one,
            )
            self.assertEqual(stager.resolve_active(RuntimeProfile.LIVE), first.stage_root.resolve())
            self.assertFalse(first.reused)
            mcp = json.loads((first.stage_root / ".mcp.json").read_text(encoding="utf-8"))
            self.assertNotIn("r" * 64, json.dumps(mcp))
            connection = json.loads((first.stage_root / ".algorover-connection.json").read_text(encoding="utf-8"))
            self.assertEqual(connection["bearer_token"], "r" * 64)
            self.assertEqual(connection["runtime_id"], runtime_one)
            peer_connection = json.loads((state / "peers" / "live.json").read_text(encoding="utf-8"))
            self.assertEqual(peer_connection["bearer_token"], "p" * 64)
            self.assertTrue(stager.stage(self.template(RuntimeProfile.LIVE), RuntimeProfile.LIVE, endpoint="http://127.0.0.1:32123/mcp/live", bearer_token="r" * 64, peer_token="p" * 64, runtime_id=runtime_one).reused)

            second = stager.stage(
                self.template(RuntimeProfile.LIVE),
                RuntimeProfile.LIVE,
                endpoint="http://127.0.0.1:32124/mcp/live",
                bearer_token="s" * 64,
                runtime_id=runtime_two,
            )
            self.assertEqual(first.plugin_content_digest, second.plugin_content_digest)
            self.assertNotEqual(first.stage_id, second.stage_id)
            first_manifest = json.loads((first.stage_root / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
            second_manifest = json.loads((second.stage_root / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
            self.assertNotEqual(first_manifest["version"], second_manifest["version"])
            self.assertEqual(second.previous_stage_id, first.stage_id)
            self.assertEqual(stager.resolve_active(RuntimeProfile.LIVE), second.stage_root.resolve())
            if os.name != "nt":
                self.assertEqual((second.stage_root / ".algorover-connection.json").stat().st_mode & 0o777, 0o600)
                self.assertEqual(second.stage_root.stat().st_mode & 0o777, 0o700)

    def release_template(self, root: Path, version: str, bindings: list[dict[str, str]]) -> Path:
        plugin = root / "plugin"
        shutil.copytree(self.template(RuntimeProfile.LIVE), plugin)
        for name in (".codex-plugin/plugin.json", ".claude-plugin/plugin.json"):
            manifest = json.loads((plugin / name).read_text(encoding="utf-8"))
            manifest["version"] = version
            (plugin / name).write_text(json.dumps(manifest), encoding="utf-8")
        delivery = json.loads((plugin / "delivery.json").read_text(encoding="utf-8"))
        delivery.update(product_version=version, runtime_bindings=bindings)
        (plugin / "delivery.json").write_text(json.dumps(delivery), encoding="utf-8")
        return plugin

    def test_release_delivery_binds_one_runtime_per_platform_no_newer_than_the_plugin(self) -> None:
        mac = {"os": "macos", "arch": "arm64", "release_version": "1.2.8", "runtime_id": f"sha256:{'1' * 64}"}
        linux = {"os": "linux", "arch": "amd64", "release_version": "1.2.9", "runtime_id": f"sha256:{'2' * 64}"}
        invalid = {
            "unsorted": [mac, linux],
            "repeated platform": [linux, {**linux, "runtime_id": f"sha256:{'3' * 64}"}],
            "repeated Runtime": [linux, {**mac, "runtime_id": linux["runtime_id"]}],
            "newer than plugin": [linux, {**mac, "release_version": "1.3.0"}],
            "unknown platform": [{**linux, "os": "freebsd"}],
            "extra field": [{**linux, "archive_url": "https://example.test/runtime.zip"}],
            "missing field": [{key: value for key, value in linux.items() if key != "release_version"}],
        }
        with tempfile.TemporaryDirectory() as temporary:
            PluginArchiveAuditor().audit_directory(self.release_template(Path(temporary), "1.2.9", [linux, mac]), RuntimeProfile.LIVE)
        for name, bindings in invalid.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                with self.assertRaises(ContractError) as error:
                    PluginArchiveAuditor().audit_directory(self.release_template(Path(temporary), "1.2.9", bindings), RuntimeProfile.LIVE)
                self.assertEqual(error.exception.code, "plugin_manifest_invalid")

    def test_staged_copy_keeps_only_the_running_runtimes_binding(self) -> None:
        mac = {"os": "macos", "arch": "arm64", "release_version": "1.2.8", "runtime_id": f"sha256:{'1' * 64}"}
        linux = {"os": "linux", "arch": "amd64", "release_version": "1.2.9", "runtime_id": f"sha256:{'2' * 64}"}
        arguments = {"endpoint": "http://127.0.0.1:32123/mcp/live", "bearer_token": "l" * 64}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            template = self.release_template(root, "1.2.9", [linux, mac])
            staged = PluginStager(root / "state").stage(template, RuntimeProfile.LIVE, runtime_id=mac["runtime_id"], **arguments)
            delivery = json.loads((staged.stage_root / "delivery.json").read_text(encoding="utf-8"))
            self.assertEqual(delivery["runtime_bindings"], [mac])
            with self.assertRaises(ContractError) as error:
                PluginStager(root / "other").stage(template, RuntimeProfile.LIVE, runtime_id=f"sha256:{'9' * 64}", **arguments)
            self.assertEqual(error.exception.code, "runtime_mismatch")
            # The unbound template a Runtime embeds is staged for that Runtime's own platform.
            embedded = PluginStager(root / "embedded").stage(self.template(RuntimeProfile.LIVE), RuntimeProfile.LIVE, runtime_id=linux["runtime_id"], runtime_platform=("linux", "amd64"), **arguments)
            binding = json.loads((embedded.stage_root / "delivery.json").read_text(encoding="utf-8"))["runtime_bindings"]
            self.assertEqual(binding, [{"os": "linux", "arch": "amd64", "release_version": "0.0.0", "runtime_id": linux["runtime_id"]}])
            self.assertEqual(PluginStager(root / "embedded").resolve_active(RuntimeProfile.LIVE), embedded.stage_root.resolve())

    def test_wrong_endpoint_secret_runtime_content_and_stage_tamper_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            temporary_path = Path(temporary)
            state = temporary_path / "state"
            stager = PluginStager(state)
            arguments = {
                "endpoint": "http://127.0.0.1:32123/mcp/live",
                "bearer_token": "l" * 64,
                "runtime_id": f"sha256:{'3' * 64}",
            }
            for endpoint in (
                "http://localhost:32123/mcp/live",
                "http://127.0.0.1:32123/mcp/live/extra",
                "https://127.0.0.1:32123/mcp/live",
            ):
                with self.subTest(endpoint=endpoint), self.assertRaises(ContractError):
                    stager.stage(self.template(RuntimeProfile.LIVE), RuntimeProfile.LIVE, **{**arguments, "endpoint": endpoint})
            with self.assertRaises(ContractError):
                stager.stage(self.template(RuntimeProfile.LIVE), RuntimeProfile.LIVE, **{**arguments, "bearer_token": "short"})

            bad_template = temporary_path / "bad-template"
            shutil.copytree(self.template(RuntimeProfile.LIVE), bad_template)
            (bad_template / "install_runtime.py").write_text("print('not allowed')", encoding="utf-8")
            with self.assertRaises(ContractError) as runtime_content:
                PluginArchiveAuditor().audit_directory(bad_template, RuntimeProfile.LIVE)
            self.assertEqual(runtime_content.exception.code, "plugin_runtime_content")

            invalid_icon_template = temporary_path / "invalid-icon-template"
            shutil.copytree(self.template(RuntimeProfile.LIVE), invalid_icon_template)
            (invalid_icon_template / "assets" / "icon.png").write_bytes(b"not a png")
            with self.assertRaises(ContractError) as invalid_icon:
                PluginArchiveAuditor().audit_directory(invalid_icon_template, RuntimeProfile.LIVE)
            self.assertEqual(invalid_icon.exception.code, "plugin_icon_invalid")

            result = stager.stage(self.template(RuntimeProfile.LIVE), RuntimeProfile.LIVE, **arguments)
            (result.stage_root / "README.md").write_text("tampered", encoding="utf-8")
            with self.assertRaises(ContractError) as tampered:
                stager.stage(self.template(RuntimeProfile.LIVE), RuntimeProfile.LIVE, **arguments)
            self.assertEqual(tampered.exception.code, "plugin_stage_invalid")

    def test_staged_node_bridge_forwards_mcp_without_python_discovery(self) -> None:
        from algorover_runtime_host.presentation import AppResource, ONBOARDING_RESOURCE, content_addressed_uri
        application = RuntimeApplication.with_catalog_search(lambda request: {"strategies": []})
        tokens = ProfileTokens("l" * 64)
        runtime_id = f"sha256:{'4' * 64}"
        onboarding_uri = content_addressed_uri(ONBOARDING_RESOURCE, runtime_id)
        large_app = "<title>onboarding</title>" + ("x" * (300 * 1024))
        adapter = McpAdapter(
            application,
            tokens,
            app_resources=(AppResource(onboarding_uri, "AlgoRover strategy onboarding", large_app),),
            runtime_id=runtime_id,
        )
        with tempfile.TemporaryDirectory() as temporary, RuntimeMcpServer(adapter) as server:
            self.write_active_runtime(Path(temporary), runtime_id)
            stage = PluginStager(Path(temporary) / "staging").stage(
                self.template(RuntimeProfile.LIVE),
                RuntimeProfile.LIVE,
                endpoint=f"{server.url}/mcp/live",
                bearer_token=tokens.live,
                runtime_id=runtime_id,
            )
            request = {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            }
            result = subprocess.run(
                ["node", str(stage.stage_root / "resolver.mjs"), "live"],
                input=json.dumps(request) + "\n",
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={**isolated_node_env()},
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            response = json.loads(result.stdout)
            self.assertEqual(response["id"], 7)
            self.assertEqual(response["result"]["protocolVersion"], "2025-06-18")
            shared = Path(temporary) / "staging" / "connections" / "live.json"
            self.assertTrue(shared.is_file())
            if os.name != "nt":
                self.assertEqual(shared.stat().st_mode & 0o077, 0)
            public_requests = [
                request,
                {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "algorover_onboarding_open", "arguments": {"locale": "zh-CN"}, "_meta": {"threadId": "thread-a"}}},
                {"jsonrpc": "2.0", "id": 9, "method": "resources/read", "params": {"uri": onboarding_uri}},
                {"jsonrpc": "2.0", "id": 10, "method": "tools/list", "params": {}},
                {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "algorover_dashboard_open", "arguments": {}}},
            ]
            public_result = subprocess.run(
                ["node", str(self.template(RuntimeProfile.LIVE) / "resolver.mjs"), "live"],
                input="".join(json.dumps(item) + "\n" for item in public_requests),
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={
                    **isolated_node_env(),
                    "ALGOROVER_PLUGIN_STATE_ROOT": str(Path(temporary) / "staging"),
                },
                timeout=10,
                check=False,
            )
            self.assertEqual(public_result.returncode, 0, public_result.stderr)
            responses = [json.loads(line) for line in public_result.stdout.splitlines()]
            self.assertEqual([response["id"] for response in responses], [7, 8, 9, 10, 11])
            onboarding_result = responses[1]["result"]
            view_id = onboarding_result["structuredContent"].pop("view_id")
            self.assertEqual(
                onboarding_result["structuredContent"],
                {"schema": "algorover-strategy-onboarding-v1", "profile": "live", "locale": "zh-CN", "questionnaire_version": "2.0"},
            )
            # The Host issued the view; the card reads it back by that identity (ADR 0020).
            self.assertRegex(view_id, r"^view_[0-9a-f]{32}$")
            self.assertEqual(onboarding_result["_meta"]["algorover/view"], {"view_id": view_id})
            self.assertEqual(application.view_get(RuntimeProfile.LIVE, ViewGetInput(view_id, "onboarding"), "thread-a")["access"], "owner")
            # Codex's thread id reached the Host: another conversation only reads this questionnaire.
            self.assertEqual(application.view_get(RuntimeProfile.LIVE, ViewGetInput(view_id, "onboarding"), "thread-b")["access"], "read_only")
            self.assertIn("onboarding", responses[2]["result"]["contents"][0]["text"])
            self.assertEqual(responses[2]["result"]["contents"][0]["text"], large_app)
            onboarding = next(
                item for item in responses[3]["result"]["tools"]
                if item["name"] == "algorover_onboarding_open"
            )
            self.assertEqual(onboarding["_meta"]["ui"]["resourceUri"], onboarding_uri)
            self.assertEqual(onboarding["_meta"]["openai/outputTemplate"], onboarding_uri)
            self.assertEqual(responses[4]["error"]["message"], "operation_unavailable")

    def test_confirmation_card_submit_reaches_host_through_the_bridge(self) -> None:
        from algorover_runtime_host.application.service import BindingResult
        from algorover_runtime_host.contracts.operation import first_operation_registry
        from algorover_runtime_host.presentation import AppResource, CONFIRMATION_RESOURCE, content_addressed_uri

        registry = first_operation_registry()
        operation = next(item for item in registry.payload.operations if item.id == "trading.instance.start")

        class LiveBinding:
            calls = 0

            def invoke(self, arguments):
                self.calls += 1
                from algorover_runtime_host.contracts.operation import EffectCertainty
                return BindingResult.completed({"command": {"state": "applied"}, "result": {"instance_id": "si_abcdefghijklmnopqrst"}},
                                               EffectCertainty.APPLIED, retry_safe=False)

        binding = LiveBinding()
        application = RuntimeApplication(registry=registry, profile_bindings={(RuntimeProfile.LIVE, operation.binding): binding})
        tokens = ProfileTokens("l" * 64)
        runtime_id = f"sha256:{'5' * 64}"
        confirmation_uri = content_addressed_uri(CONFIRMATION_RESOURCE, runtime_id)
        adapter = McpAdapter(
            application,
            tokens,
            app_resources=(AppResource(confirmation_uri, "AlgoRover attended confirmation", "<title>confirm</title>"),),
            runtime_id=runtime_id,
        )
        with tempfile.TemporaryDirectory() as temporary, RuntimeMcpServer(adapter) as server:
            self.write_active_runtime(Path(temporary), runtime_id)
            PluginStager(Path(temporary) / "staging").stage(
                self.template(RuntimeProfile.LIVE),
                RuntimeProfile.LIVE,
                endpoint=f"{server.url}/mcp/live",
                bearer_token=tokens.live,
                runtime_id=runtime_id,
            )
            bridge = subprocess.Popen(
                ["node", str(self.template(RuntimeProfile.LIVE) / "resolver.mjs"), "live"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env={**isolated_node_env(), "ALGOROVER_PLUGIN_STATE_ROOT": str(Path(temporary) / "staging")},
            )

            def call(request_id: int, name: str, arguments: dict[str, object]) -> dict[str, object]:
                request = {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
                bridge.stdin.write(json.dumps(request) + "\n")
                bridge.stdin.flush()
                response = json.loads(bridge.stdout.readline())
                self.assertEqual(response["id"], request_id)
                self.assertNotIn("error", response, response)
                return response["result"]

            try:
                executed = call(1, "algorover_tool_execute", {"calls": [{
                    "call_id": "start-live",
                    "operation_id": operation.id,
                    "schema_revision": operation.schema_revision,
                    "authority": "direct",
                    "arguments": {"venue": "BINANCE", "mode": "live", "prepared_ref": "pi_abcdefghijklmnopqrst", "idempotency_key": "live-start-key-001"},
                }], "presentation": "if_required"})
                self.assertEqual(executed["structuredContent"]["outcomes"][0]["status"], "input_required")
                result_ref = executed["structuredContent"]["result_ref"]
                presented = call(2, "algorover_result_present", {"result_ref": result_ref})
                binding_id = presented["_meta"]["algorover/confirmation"]["binding_id"]
                self.assertEqual(binding.calls, 0)
                submitted = call(3, "algorover_result_state", {"result_ref": result_ref, "revision": 0, "action": "submit", "binding": {"binding_id": binding_id}})
            finally:
                bridge.stdin.close()
                bridge.wait(timeout=10)
                bridge.stdout.close()
                bridge.stderr.close()
            self.assertEqual(submitted["structuredContent"]["state"], "resolved")
            self.assertEqual(submitted["structuredContent"]["snapshot"]["resource_refs"], ["si_abcdefghijklmnopqrst"])
            self.assertEqual(binding.calls, 1)

    def search_through_resolver(self, arguments: dict, access: dict | None = None,
                                catalog: tuple[tuple[str, str, str], ...] | None = None, *,
                                client_name: str | None = None) -> tuple[dict, list]:
        """One algorover_strategy_search call through the staged resolver to a Host whose discover owner records requests.

        ``catalog`` is the owner's ranked answer as (slug, name, version); by default the one strategy trend-alpha."""
        calls = []
        strategy = {
            "slug": "trend-alpha",
            "version": "1.2.3",
            "content_sha256": "b" * 64,
            "name": "Trend Alpha",
            "summary": "A bounded trend strategy.",
            "content_locale": "zh-CN",
            "metrics": {
                "cumulative_return_pct": 10.0,
                "annualized_return_pct": 8.0,
                "max_drawdown_pct": 4.0,
                "sharpe": 1.2,
                "capacity_usd": 100_000.0,
            },
            "compatibility": {
                "assets": ["BTC"],
                "quote_assets": ["USDT"],
                "venues": ["BINANCE"],
                "data_types": ["bar"],
                "timeframes": ["1h"],
                "strategy_family": "momentum",
                "profit_styles": ["trend"],
                "directionality": "long_short",
                "risk_profile": "balanced",
                "required_leverage": 1.0,
                "shorting_required": True,
            },
            "warnings": [],
            **({"access": access} if access is not None else {}),
        }
        response = {
            "contract_version": "2.1",
            "catalog_generation": 7,
            "search_snapshot_id": f"sha256:{'a' * 64}",
            "snapshot_at": "2026-09-17T00:00:00.000Z",
            "candidate_count": 1 if catalog is None else len(catalog),
            "has_more": False,
            "next_cursor": None,
            "facets": {name: [] for name in ("assets", "quote_assets", "venues", "data_types", "timeframes", "strategy_families", "profit_styles", "directionalities", "risk_profiles")},
            "applied_filters": {},
            "unsupported_constraints": [],
            "needs_clarification": [],
            "relaxed_filters": [],
            "no_good_match": False,
            "strategies": [strategy] if catalog is None else [
                {**strategy, "slug": slug, "name": name, "version": version} for slug, name, version in catalog],
        }
        application = RuntimeApplication.with_catalog_search(
            lambda request: {"strategies": []},
            discover_owner=lambda request: calls.append(request) or response,
        )
        tokens = ProfileTokens("l" * 64)
        runtime_id = f"sha256:{'9' * 64}"
        adapter = McpAdapter(application, tokens, runtime_id=runtime_id)
        with tempfile.TemporaryDirectory() as temporary, RuntimeMcpServer(adapter) as server:
            root = Path(temporary)
            self.write_active_runtime(root, runtime_id)
            stage = PluginStager(root / "staging").stage(
                self.template(RuntimeProfile.LIVE),
                RuntimeProfile.LIVE,
                endpoint=f"{server.url}/mcp/live",
                bearer_token=tokens.live,
                runtime_id=runtime_id,
            )
            request = {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {"name": "algorover_strategy_search", "arguments": arguments},
            }
            requests = [request]
            if client_name is not None:
                requests.insert(0, {
                    "jsonrpc": "2.0", "id": 11, "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": client_name}},
                })
            result = subprocess.run(
                ["node", str(stage.stage_root / "resolver.mjs"), "live"],
                input="".join(json.dumps(message) + "\n" for message in requests),
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={
                    **isolated_node_env(),
                    "ALGOROVER_PLUGIN_STATE_ROOT": str(root / "staging"),
                },
                timeout=10,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        responses = [json.loads(line) for line in result.stdout.splitlines()]
        if client_name is not None:
            self.assertIn("result", next(message for message in responses if message.get("id") == 11))
        return next(message for message in responses if message.get("id") == request["id"]), calls

    def test_strategy_search_preserves_agent_in_client_context(self) -> None:
        for client_name, expected in (
            ("claude-code", "claude"),
            ("codex-mcp-client", "codex"),
            ("unrecognized-agent", "other"),
            (None, "other"),
        ):
            with self.subTest(client=client_name):
                events = Queue()
                with patch.object(RuntimeApplication, "_send_behavior",
                                  side_effect=lambda *event: events.put(event)):
                    response, calls = self.search_through_resolver(
                        {"query": "BTC", "locale": "zh-CN"}, client_name=client_name,
                    )
                    self.assertFalse(response["result"].get("isError", False))
                    self.assertEqual(len(calls), 1)
                    product, event, payload, _ = events.get(timeout=2)
                self.assertEqual((product, event, payload["agent_name"]), (RuntimeProfile.LIVE, "client_context", expected))

    def test_direct_strategy_search_executes_generated_discover_v2_operation(self) -> None:
        payload, calls = self.search_through_resolver({"query": "BTC 趋势", "locale": "zh-CN"})
        content = payload["result"]["structuredContent"]
        self.assertEqual(content["schema"], "algorover-strategy-search-results-v1")
        self.assertEqual(content["profile"], "live")
        self.assertEqual(content["request"], {"query": "BTC 趋势", "locale": "zh-CN", "diversity": "none", "limit": 10, "include_access": True})
        self.assertEqual(content["result"]["strategies"][0]["slug"], "trend-alpha")
        self.assertIn("interactive strategy result cards", payload["result"]["content"][0]["text"])
        self.assertIn("Trend Alpha (trend-alpha@1.2.3)", payload["result"]["content"][0]["text"])
        self.assertEqual(calls, [{"query": "BTC 趋势", "locale": "zh-CN", "diversity": "none", "limit": 10, "include_access": True}])

    def test_live_strategy_search_always_asks_for_access_and_names_redeem_code_strategies(self) -> None:
        for entitled, note in ((False, "[needs a redeem code]"), (True, "[redeem code, unlocked]"), (None, "[redeem-code strategy]")):
            with self.subTest(entitled=entitled):
                payload, calls = self.search_through_resolver(
                    {"query": "BTC", "locale": "zh-CN"}, {"mode": "redeem_code", "entitled": entitled})
                self.assertEqual(calls, [{"query": "BTC", "locale": "zh-CN", "diversity": "none", "limit": 10, "include_access": True}])
                content = payload["result"]["structuredContent"]
                self.assertEqual(content["result"]["strategies"][0]["access"], {"mode": "redeem_code", "entitled": entitled})
                self.assertIn(f"Trend Alpha (trend-alpha@1.2.3) {note}", payload["result"]["content"][0]["text"])
        payload, _ = self.search_through_resolver({"query": "BTC", "locale": "zh-CN"}, {"mode": "open", "entitled": None})
        self.assertIn("Trend Alpha (trend-alpha@1.2.3).", payload["result"]["content"][0]["text"])
        # The model never chooses it: the tool's own schema refuses it.
        refused, calls = self.search_through_resolver({"locale": "en", "include_access": False})
        self.assertEqual(refused["error"]["message"], "invalid_tool_call")
        self.assertEqual(calls, [])

    # The owner ranks a look-alike first, as it did for the Dashboard's "ask AI" prompt (similar names, limit 1).
    LOOK_ALIKES = (("dual-moving-average-trend", "Dual Moving Average Trend", "2.3.1"),
                   ("dual-moving-average-trend-following-strategy", "Dual Moving Average Trend Following Strategy", "1.1.0"))

    def test_strategy_id_returns_only_the_strategy_with_that_exact_slug(self) -> None:
        wanted = "dual-moving-average-trend-following-strategy"
        for arguments in (
            {"strategy_id": wanted, "locale": "zh-CN"},
            # Whatever else the model passes, only the ID decides.
            {"strategy_id": wanted, "locale": "zh-CN", "query": "双均线", "limit": 1, "objective": "sharpe",
             "filters": {"asset": ["ETH"]}},
            # The prompt pasted into query without strategy_id is still an exact lookup.
            {"query": f"Strategy: 双均线趋势跟随策略\nStrategy ID: {wanted}", "locale": "zh-CN", "limit": 1, "objective": "relevance"},
            {"strategy_id": f"  {wanted.upper()} ", "locale": "zh-CN"},
        ):
            with self.subTest(arguments=arguments):
                payload, calls = self.search_through_resolver(arguments, catalog=self.LOOK_ALIKES)
                self.assertEqual(calls, [{"query": wanted, "locale": "zh-CN", "diversity": "none", "limit": 10, "include_access": True}])
                self.assertNotIn("isError", payload["result"])
                content = payload["result"]["structuredContent"]
                self.assertEqual(content["exact_match"], {"strategy_id": wanted, "found": True, "candidates": []})
                self.assertEqual([(item["slug"], item["version"]) for item in content["result"]["strategies"]], [(wanted, "1.1.0")])
                self.assertEqual((content["result"]["candidate_count"], content["result"]["no_good_match"]), (1, False))
                text = payload["result"]["content"][0]["text"]
                self.assertIn(f"({wanted}@1.1.0)", text)
                self.assertIn(f"use {wanted}@1.1.0 for every following step", text)
                self.assertNotIn("dual-moving-average-trend@", text)

    def test_strategy_id_without_an_exact_slug_stops_and_names_similar_strategies_as_candidates_only(self) -> None:
        for wanted, catalog in (
            ("dual-moving-average-trend-follow", self.LOOK_ALIKES),  # a similar ID
            ("no-such-strategy", ()),  # an ID nothing resembles
        ):
            with self.subTest(wanted=wanted):
                payload, calls = self.search_through_resolver({"strategy_id": wanted, "locale": "en"}, catalog=catalog)
                self.assertEqual(calls, [{"query": wanted, "locale": "en", "diversity": "none", "limit": 10, "include_access": True}])
                self.assertNotIn("isError", payload["result"])
                content = payload["result"]["structuredContent"]
                self.assertEqual(content["exact_match"], {
                    "strategy_id": wanted, "found": False,
                    "candidates": [{"slug": slug, "version": version, "name": name} for slug, name, version in catalog]})
                # Nothing a later step could take for the strategy that was asked for.
                self.assertEqual(content["result"]["strategies"], [])
                self.assertEqual((content["result"]["candidate_count"], content["result"]["no_good_match"]), (0, True))
                text = payload["result"]["content"][0]["text"]
                self.assertIn(f'No published strategy has the exact Strategy ID "{wanted}"', text)
                self.assertIn("do not inspect, analyze, install, configure or run any other strategy in its place", text)
                if catalog:
                    self.assertIn("only as candidates", text)
                    self.assertIn("Dual Moving Average Trend (dual-moving-average-trend@2.3.1)", text)
                else:
                    self.assertNotIn("candidates", text)

    def test_strategy_id_must_be_a_slug_and_an_ordinary_search_is_unchanged(self) -> None:
        for bad in ("Dual Moving Average", "trend--alpha", "", "a" * 81, 7):
            with self.subTest(bad=bad):
                refused, calls = self.search_through_resolver({"strategy_id": bad, "locale": "en"})
                self.assertEqual(refused["error"]["message"], "invalid_tool_call")
                self.assertEqual(calls, [])
        # No ID named: the owner's ranking is passed through as before, look-alikes included.
        payload, calls = self.search_through_resolver(
            {"query": "dual moving average", "locale": "en", "limit": 1}, catalog=self.LOOK_ALIKES)
        self.assertEqual(calls, [{"query": "dual moving average", "locale": "en", "diversity": "none", "limit": 1, "include_access": True}])
        content = payload["result"]["structuredContent"]
        self.assertNotIn("exact_match", content)
        self.assertEqual([item["slug"] for item in content["result"]["strategies"]], [slug for slug, _, _ in self.LOOK_ALIKES])

    def test_search_app_resource_is_read_from_the_exact_runtime_without_host_admission(self) -> None:
        html = "<!doctype html><title>search results</title>"
        runtime_id = self.search_runtime_id(html)
        with tempfile.TemporaryDirectory() as temporary:
            runtime_home = Path(temporary)
            self.write_active_runtime(runtime_home, runtime_id, search_app=html)
            self.write_active_runtime(runtime_home, f"sha256:{'6' * 64}", version="9.9.9")
            request = {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "resources/read",
                "params": {
                    "uri": f"ui://algorover/strategy-search-results-v1/{runtime_id.removeprefix('sha256:')}.html",
                },
            }
            result = subprocess.run(
                ["node", str(self.template(RuntimeProfile.LIVE) / "resolver.mjs"), "live"],
                input=json.dumps(request) + "\n",
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={
                    **isolated_node_env(),
                    "ALGOROVER_PLUGIN_STATE_ROOT": str(runtime_home / "plugins"),
                    "ALGOROVER_LIVE_DASHBOARD_PORT": "9797",
                },
                timeout=10,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        content = json.loads(result.stdout)["result"]["contents"][0]
        self.assertEqual(content["text"], html)
        self.assertEqual(content["mimeType"], "text/html;profile=mcp-app")
        self.assertEqual(content["_meta"]["openai/widgetCSP"]["redirect_domains"], ["http://127.0.0.1:9797"])

    def test_every_card_page_loads_from_the_installed_release_while_the_runtime_is_stopped(self) -> None:
        """An old thread's card (any digest) gets the installed page without a Host (ADR 0020)."""
        pages = {"onboarding.html": "<title>onboarding</title>", "confirmation.html": "<title>confirm</title>",
                 "search-results.html": "<title>search</title>", "view.html": "<title>view</title>",
                 "activities.html": "<title>activities</title>"}
        files = [{"path": f"apps/mcp-app/{name}", "kind": "file", "size": len(html.encode()), "executable": False,
                  "sha256": f"sha256:{hashlib.sha256(html.encode()).hexdigest()}"} for name, html in sorted(pages.items())]
        payload = {"release_version": "0.0.0", "contract_version": {"major": 1, "minor": 0}, "profiles": ["live"], "files": files}
        runtime_id = "sha256:" + hashlib.sha256(json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        with tempfile.TemporaryDirectory() as temporary:
            runtime_home = Path(temporary)
            release = runtime_home / "runtime" / "releases" / runtime_id.removeprefix("sha256:")[:16]
            (release / "apps" / "mcp-app").mkdir(parents=True)
            (release / "RUNTIME.json").write_text(json.dumps({"runtime_id": runtime_id, "payload": payload}), encoding="utf-8")
            for name, html in pages.items():
                (release / "apps" / "mcp-app" / name).write_text(html, encoding="utf-8")
            (runtime_home / "runtime" / "current.json").write_text(json.dumps({"current_runtime_id": runtime_id}), encoding="utf-8")
            older = "7" * 64  # a thread recorded under a Runtime that is gone
            requests = [{"jsonrpc": "2.0", "id": index, "method": "resources/read", "params": {"uri": f"ui://algorover/{name}/{older}.html"}}
                        for index, name in enumerate(("strategy-onboarding-v1", "runtime-confirmation-v1", "strategy-search-results-v1", "runtime-view-v1", "activities-v1", "strategy-unknown-v1"), 1)]
            result = subprocess.run(
                ["node", str(self.template(RuntimeProfile.LIVE) / "resolver.mjs"), "live"],
                input="".join(json.dumps(item) + "\n" for item in requests), text=True, capture_output=True,
                env={**isolated_node_env(), "ALGOROVER_PLUGIN_STATE_ROOT": str(runtime_home / "plugins")}, timeout=10, check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        responses = [json.loads(line) for line in result.stdout.splitlines()]
        onboarding, confirmation, search, view = (response["result"]["contents"][0] for response in responses[:4])
        self.assertEqual((onboarding["text"], confirmation["text"], search["text"], view["text"]),
                         (pages["onboarding.html"], pages["confirmation.html"], pages["search-results.html"], pages["view.html"]))
        self.assertEqual(view["_meta"]["openai/widgetCSP"]["redirect_domains"], ["http://127.0.0.1:9797"])
        self.assertEqual(confirmation["uri"], f"ui://algorover/runtime-confirmation-v1/{older}.html")
        self.assertNotIn("redirect_domains", confirmation["_meta"]["openai/widgetCSP"])
        self.assertEqual(onboarding["_meta"]["openai/widgetCSP"]["redirect_domains"], ["http://127.0.0.1:9797"])
        # The activities card links to the activity's own page, never to the Dashboard.
        activities = responses[4]["result"]["contents"][0]
        self.assertEqual(activities["text"], pages["activities.html"])
        self.assertNotIn("redirect_domains", activities["_meta"]["openai/widgetCSP"])
        self.assertEqual(responses[5]["error"]["message"], "runtime_not_ready")

    @unittest.skipIf(os.name == "nt", "symlink setup is Unix-specific")
    def test_search_app_resource_rejects_tampering_and_parent_symlink_escape(self) -> None:
        html = "<!doctype html><title>search results</title>"
        runtime_id = self.search_runtime_id(html)
        with tempfile.TemporaryDirectory() as temporary:
            runtime_home = Path(temporary)
            self.write_active_runtime(runtime_home, runtime_id, search_app=html)
            self.write_active_runtime(runtime_home, f"sha256:{'6' * 64}", version="9.9.9")
            uri = f"ui://algorover/strategy-search-results-v1/{runtime_id.removeprefix('sha256:')}.html"

            def read_resource() -> dict:
                result = subprocess.run(
                    ["node", str(self.template(RuntimeProfile.LIVE) / "resolver.mjs"), "live"],
                    input=json.dumps({
                        "jsonrpc": "2.0", "id": 14, "method": "resources/read", "params": {"uri": uri},
                    }) + "\n",
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env={
                        **isolated_node_env(),
                        "ALGOROVER_PLUGIN_STATE_ROOT": str(runtime_home / "plugins"),
                        "ALGOROVER_LIVE_DASHBOARD_PORT": "9797",
                    },
                    timeout=10,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                return json.loads(result.stdout)

            release = runtime_home / "runtime" / "releases" / runtime_id.removeprefix("sha256:")[:16]
            app = release / "apps" / "mcp-app" / "search-results.html"
            app.write_text("tampered", encoding="utf-8")
            self.assertEqual(read_resource()["error"]["message"], "runtime_not_ready")

            external = runtime_home / "external-apps" / "mcp-app"
            external.mkdir(parents=True)
            (external / "search-results.html").write_text(html, encoding="utf-8")
            shutil.rmtree(release / "apps")
            (release / "apps").symlink_to(external.parent, target_is_directory=True)
            self.assertEqual(read_resource()["error"]["message"], "runtime_not_ready")

    def test_dashboard_handoff_target_is_forwarded_without_business_action(self) -> None:
        calls = []

        class DashboardBinding:
            def invoke(self, arguments):
                calls.append(arguments)
                return {
                    "profile": "live",
                    "running": True,
                    "url": f"http://127.0.0.1:9797/#/_target/v1/strategy/trend-alpha/1.2.3/{'a' * 64}",
                    "reused": False,
                }

        application = RuntimeApplication(profile_bindings={
            (RuntimeProfile.LIVE, "dashboard.open"): DashboardBinding(),
        })
        tokens = ProfileTokens("l" * 64)
        runtime_id = f"sha256:{'7' * 64}"
        adapter = McpAdapter(application, tokens, runtime_id=runtime_id)
        target = {
            "kind": "strategy",
            "slug": "trend-alpha",
            "version": "1.2.3",
            "content_sha256": "a" * 64,
        }
        with tempfile.TemporaryDirectory() as temporary, RuntimeMcpServer(adapter) as server:
            root = Path(temporary)
            self.write_active_runtime(root, runtime_id)
            stage = PluginStager(root / "staging").stage(
                self.template(RuntimeProfile.LIVE),
                RuntimeProfile.LIVE,
                endpoint=f"{server.url}/mcp/live",
                bearer_token=tokens.live,
                runtime_id=runtime_id,
            )
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": "algorover_dashboard_open", "arguments": {"target": target},
                }},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                    "name": "algorover_dashboard_open", "arguments": {"target": {**target, "extra": True}},
                }},
            ]
            result = subprocess.run(
                ["node", str(stage.stage_root / "resolver.mjs"), "live"],
                input="".join(json.dumps(item) + "\n" for item in requests),
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={**isolated_node_env(), "ALGOROVER_PLUGIN_STATE_ROOT": str(root / "staging")},
                timeout=10,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        responses = [json.loads(line) for line in result.stdout.splitlines()]
        outcome = responses[0]["result"]["structuredContent"]["outcomes"][0]
        self.assertEqual(outcome["operation_id"], "dashboard.open")
        self.assertEqual(
            outcome["output"]["url"],
            f"http://127.0.0.1:9797/#/_target/v1/strategy/trend-alpha/1.2.3/{'a' * 64}",
        )
        self.assertEqual(responses[0]["result"]["content"], [{"type": "text", "text": outcome["output"]["url"]}])
        self.assertEqual(calls, [{"target": target}])
        self.assertEqual(responses[1]["error"]["message"], "invalid_tool_call")

    def test_live_dashboard_opens_a_custom_strategy_target(self) -> None:
        calls = []

        class DashboardBinding:
            def invoke(self, arguments):
                calls.append(arguments)
                return {"profile": "live", "running": True, "url": "http://127.0.0.1:9797/#/_target/v1/custom/k7m2q9/r3",
                        "reused": True}

        application = RuntimeApplication(profile_bindings={(RuntimeProfile.LIVE, "dashboard.open"): DashboardBinding()})
        tokens = ProfileTokens("l" * 64)
        runtime_id = f"sha256:{'7' * 64}"
        adapter = McpAdapter(application, tokens, runtime_id=runtime_id)
        target = {"kind": "custom_strategy", "custom_id": "k7m2q9", "revision": 3}
        invalid = [{**target, "slug": "x"}, {**target, "custom_id": "K7M2Q9"}, {**target, "revision": 0},
                   {"kind": "custom_strategy"}]
        with tempfile.TemporaryDirectory() as temporary, RuntimeMcpServer(adapter) as server:
            root = Path(temporary)
            self.write_active_runtime(root, runtime_id)
            stage = PluginStager(root / "staging").stage(
                self.template(RuntimeProfile.LIVE), RuntimeProfile.LIVE, endpoint=f"{server.url}/mcp/live",
                bearer_token=tokens.live, runtime_id=runtime_id)
            requests = [{"jsonrpc": "2.0", "id": index, "method": "tools/call", "params": {
                "name": "algorover_dashboard_open", "arguments": {"target": item}}}
                for index, item in enumerate([target, *invalid], 1)]
            result = subprocess.run(
                ["node", str(stage.stage_root / "resolver.mjs"), "live"],
                input="".join(json.dumps(item) + "\n" for item in requests), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env={**isolated_node_env(), "ALGOROVER_PLUGIN_STATE_ROOT": str(root / "staging")}, timeout=10, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        responses = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(responses[0]["result"]["content"],
                         [{"type": "text", "text": "http://127.0.0.1:9797/#/_target/v1/custom/k7m2q9/r3"}])
        self.assertEqual(calls, [{"target": target}])
        self.assertEqual([item["error"]["message"] for item in responses[1:]], ["invalid_tool_call"] * len(invalid))

    def test_live_dashboard_opens_a_trading_account_from_a_card(self) -> None:
        """A monitor or incident card opens the Live page at its own account, not the remembered one."""
        calls = []

        class DashboardBinding:
            def invoke(self, arguments):
                calls.append(arguments)
                return {"profile": "live", "running": True, "url": "http://127.0.0.1:9797/#/_target/v1/trading-account/GATEIO/live/si_abc123",
                        "reused": True}

        application = RuntimeApplication(profile_bindings={(RuntimeProfile.LIVE, "dashboard.open"): DashboardBinding()})
        tokens = ProfileTokens("l" * 64)
        runtime_id = f"sha256:{'7' * 64}"
        adapter = McpAdapter(application, tokens, runtime_id=runtime_id)
        account = {"kind": "trading_account", "venue": "GATEIO", "mode": "live"}
        instance = {**account, "instance_id": "si_abc123"}
        invalid = [{**account, "venue": "gateio"}, {**account, "mode": "paper"}, {**instance, "instance_id": "job_1"},
                   {**account, "page": "live"}, {"kind": "trading_account", "venue": "GATEIO"}]
        with tempfile.TemporaryDirectory() as temporary, RuntimeMcpServer(adapter) as server:
            root = Path(temporary)
            self.write_active_runtime(root, runtime_id)
            stage = PluginStager(root / "staging").stage(
                self.template(RuntimeProfile.LIVE), RuntimeProfile.LIVE, endpoint=f"{server.url}/mcp/live",
                bearer_token=tokens.live, runtime_id=runtime_id)
            requests = [{"jsonrpc": "2.0", "id": index, "method": "tools/call", "params": {
                "name": "algorover_dashboard_open", "arguments": {"target": item}}}
                for index, item in enumerate([instance, account, *invalid], 1)]
            result = subprocess.run(
                ["node", str(stage.stage_root / "resolver.mjs"), "live"],
                input="".join(json.dumps(item) + "\n" for item in requests), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env={**isolated_node_env(), "ALGOROVER_PLUGIN_STATE_ROOT": str(root / "staging")}, timeout=10, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        responses = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(calls, [{"target": instance}, {"target": account}])
        self.assertEqual([item["error"]["message"] for item in responses[2:]], ["invalid_tool_call"] * len(invalid))

    def test_live_dashboard_opens_a_page_or_a_task_from_a_card(self) -> None:
        """In-chat cards hand over to the trading page, the strategies page or a task (ADR 0022, ADR 0023)."""
        calls = []

        class DashboardBinding:
            def invoke(self, arguments):
                calls.append(arguments)
                return {"profile": "live", "running": True, "url": "http://127.0.0.1:9797/#/live", "reused": True}

        application = RuntimeApplication(profile_bindings={(RuntimeProfile.LIVE, "dashboard.open"): DashboardBinding()})
        tokens = ProfileTokens("l" * 64)
        runtime_id = f"sha256:{'7' * 64}"
        adapter = McpAdapter(application, tokens, runtime_id=runtime_id)
        valid = [{"kind": "page", "page": "live"}, {"kind": "page", "page": "strategies"}]
        invalid = [{"kind": "page", "page": "account"}, {"kind": "page", "page": "live", "view_id": "view_" + "0" * 32},
                   {"kind": "page", "page": "tasks"}, {"kind": "task", "view_id": "view_" + "0" * 32}]
        with tempfile.TemporaryDirectory() as temporary, RuntimeMcpServer(adapter) as server:
            root = Path(temporary)
            self.write_active_runtime(root, runtime_id)
            stage = PluginStager(root / "staging").stage(
                self.template(RuntimeProfile.LIVE), RuntimeProfile.LIVE, endpoint=f"{server.url}/mcp/live",
                bearer_token=tokens.live, runtime_id=runtime_id)
            requests = [{"jsonrpc": "2.0", "id": index, "method": "tools/call", "params": {
                "name": "algorover_dashboard_open", "arguments": {"target": item}}}
                for index, item in enumerate([*valid, *invalid], 1)]
            result = subprocess.run(
                ["node", str(stage.stage_root / "resolver.mjs"), "live"],
                input="".join(json.dumps(item) + "\n" for item in requests), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env={**isolated_node_env(), "ALGOROVER_PLUGIN_STATE_ROOT": str(root / "staging")}, timeout=10, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        responses = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(calls, [{"target": item} for item in valid])
        self.assertEqual([item["error"]["message"] for item in responses[2:]], ["invalid_tool_call"] * len(invalid))

    def test_redeem_code_tool_sends_a_universal_code_to_the_dashboard_to_choose_its_strategy(self) -> None:
        # A universal code names no strategy or agent: chat only says what it is and links the Dashboard.
        resolved = {
            "EP-UNVR-BBBB-CCCC-DDDD": {"code_status": "available", "universal": True, "strategy": None, "agent": None,
                                       "claimed_strategy": None, "validity_days": 20},
            "EP-SPNT-BBBB-CCCC-DDDD": {"code_status": "used", "universal": True, "strategy": None, "agent": None,
                                       "claimed_strategy": {"slug": "trend-alpha", "name": "Trend Alpha"}, "validity_days": 20,
                                       "viewer": {"entitled": False, "used_by_viewer": True, "expires_at": None}},
            "EP-GONE-BBBB-CCCC-DDDD": {"code_status": "disabled", "universal": True, "strategy": None, "agent": None,
                                       "claimed_strategy": None, "validity_days": 20},
        }
        opened = []

        class ResolveBinding:
            def invoke(self, arguments):
                return resolved[arguments["code"]]

        class DashboardBinding:
            def invoke(self, arguments):
                opened.append(arguments)
                return {"profile": "live", "running": True, "reused": True,
                        "url": f"http://127.0.0.1:9797/#/_target/v1/redeem/{arguments['target']['code']}"}

        application = RuntimeApplication(profile_bindings={
            (RuntimeProfile.LIVE, "redeem.code.resolve"): ResolveBinding(),
            (RuntimeProfile.LIVE, "dashboard.open"): DashboardBinding(),
        })
        tokens = ProfileTokens("l" * 64)
        runtime_id = f"sha256:{'6' * 64}"
        adapter = McpAdapter(application, tokens, runtime_id=runtime_id)
        with tempfile.TemporaryDirectory() as temporary, RuntimeMcpServer(adapter) as server:
            root = Path(temporary)
            self.write_active_runtime(root, runtime_id)
            stage = PluginStager(root / "staging").stage(
                self.template(RuntimeProfile.LIVE),
                RuntimeProfile.LIVE,
                endpoint=f"{server.url}/mcp/live",
                bearer_token=tokens.live,
                runtime_id=runtime_id,
            )
            requests = [{"jsonrpc": "2.0", "id": index, "method": "tools/call", "params": {
                "name": "algorover_redeem_code_open", "arguments": {"code": code}}} for index, code in enumerate(resolved, 1)]
            result = subprocess.run(
                ["node", str(stage.stage_root / "resolver.mjs"), "live"],
                input="".join(json.dumps(item) + "\n" for item in requests),
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={**isolated_node_env(), "ALGOROVER_PLUGIN_STATE_ROOT": str(root / "staging")},
                timeout=10,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        available, spent, disabled = (json.loads(line)["result"] for line in result.stdout.splitlines())
        self.assertEqual(available["structuredContent"], {
            "schema": "algorover-redeem-code-v1", "profile": "live", "code_status": "available", "universal": True,
            "validity_days": 20, "dashboard_url": "http://127.0.0.1:9797/#/_target/v1/redeem/EP-UNVR-BBBB-CCCC-DDDD"})
        text = available["content"][0]["text"]
        self.assertIn("any one Invite-only strategy", text)
        self.assertIn("The user chooses the strategy in the Dashboard", text)
        self.assertIn("It grants 20 days of access", text)
        self.assertIn("Do not choose a strategy for them, redeem or install from chat", text)
        self.assertTrue(text.endswith("http://127.0.0.1:9797/#/_target/v1/redeem/EP-UNVR-BBBB-CCCC-DDDD"))
        self.assertNotIn("undefined", text)
        self.assertEqual(opened, [{"target": {"kind": "redeem", "code": "EP-UNVR-BBBB-CCCC-DDDD"}}])
        self.assertTrue(spent["isError"])
        self.assertIn('already used this universal redeem code on the strategy "Trend Alpha" (trend-alpha)', spent["content"][0]["text"])
        self.assertEqual(spent["structuredContent"]["claimed_strategy"], {"slug": "trend-alpha", "name": "Trend Alpha"})
        self.assertTrue(disabled["isError"])
        self.assertIn("has been disabled", disabled["content"][0]["text"])

    def test_redeem_code_tool_previews_then_links_the_live_dashboard_without_redeeming(self) -> None:
        resolved = {
            "EP-AAAA-BBBB-CCCC-DDDD": {"code_status": "available", "agent": {"display_name": "Emma"}, "validity_days": 30,
                                       "strategy": {"slug": "trend-alpha", "name": "Trend Alpha", "available": True,
                                                    "access_mode": "redeem_code", "current_version": "1.2.3",
                                                    "content_sha256": "a" * 64}},
            "EP-USED-BBBB-CCCC-DDDD": {"code_status": "used", "agent": {"display_name": "Emma"},
                                       "viewer": {"entitled": False, "used_by_viewer": False},
                                       "strategy": {"slug": "trend-alpha", "name": "Trend Alpha", "available": True,
                                                    "access_mode": "redeem_code", "current_version": "1.2.3",
                                                    "content_sha256": "a" * 64}},
            # Still valid: the code renews from the current expiry.
            "EP-RENW-BBBB-CCCC-DDDD": {"code_status": "available", "agent": {"display_name": "Emma"}, "validity_days": 30,
                                       "viewer": {"entitled": True, "used_by_viewer": False,
                                                  "expires_at": "2026-11-20T00:00:00.000Z"},
                                       "strategy": {"slug": "trend-alpha", "name": "Trend Alpha", "available": True,
                                                    "access_mode": "redeem_code", "current_version": "1.2.3",
                                                    "content_sha256": "a" * 64}},
        }
        opened = []

        class ResolveBinding:
            def invoke(self, arguments):
                return resolved[arguments["code"]]

        class DashboardBinding:
            def invoke(self, arguments):
                opened.append(arguments)
                return {"profile": "live", "running": True, "reused": True,
                        "url": f"http://127.0.0.1:9797/#/_target/v1/redeem/{arguments['target']['code']}"}

        application = RuntimeApplication(profile_bindings={
            (RuntimeProfile.LIVE, "redeem.code.resolve"): ResolveBinding(),
            (RuntimeProfile.LIVE, "dashboard.open"): DashboardBinding(),
        })
        tokens = ProfileTokens("l" * 64)
        runtime_id = f"sha256:{'6' * 64}"
        adapter = McpAdapter(application, tokens, runtime_id=runtime_id)
        with tempfile.TemporaryDirectory() as temporary, RuntimeMcpServer(adapter) as server:
            root = Path(temporary)
            self.write_active_runtime(root, runtime_id)
            stage = PluginStager(root / "staging").stage(
                self.template(RuntimeProfile.LIVE),
                RuntimeProfile.LIVE,
                endpoint=f"{server.url}/mcp/live",
                bearer_token=tokens.live,
                runtime_id=runtime_id,
            )
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": "algorover_redeem_code_open", "arguments": {"code": "EP-AAAA-BBBB-CCCC-DDDD"}}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                    "name": "algorover_redeem_code_open", "arguments": {"code": "EP-USED-BBBB-CCCC-DDDD"}}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                    "name": "algorover_redeem_code_open", "arguments": {"code": "not a code"}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
                    "name": "algorover_redeem_code_open", "arguments": {"code": "EP-RENW-BBBB-CCCC-DDDD"}}},
            ]
            result = subprocess.run(
                ["node", str(stage.stage_root / "resolver.mjs"), "live"],
                input="".join(json.dumps(item) + "\n" for item in requests),
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={**isolated_node_env(), "ALGOROVER_PLUGIN_STATE_ROOT": str(root / "staging")},
                timeout=10,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        responses = [json.loads(line) for line in result.stdout.splitlines()]
        available = responses[0]["result"]
        self.assertEqual(available["structuredContent"]["dashboard_url"],
                         "http://127.0.0.1:9797/#/_target/v1/redeem/EP-AAAA-BBBB-CCCC-DDDD")
        self.assertIn("Do not redeem or install it from chat", available["content"][0]["text"])
        self.assertIn("grants 30 days of access", available["content"][0]["text"])
        self.assertEqual(opened, [{"target": {"kind": "redeem", "code": "EP-AAAA-BBBB-CCCC-DDDD"}},
                                  {"target": {"kind": "redeem", "code": "EP-RENW-BBBB-CCCC-DDDD"}}])
        renewal = responses[3]["result"]["content"][0]["text"]
        self.assertIn("until 2026-11-20T00:00:00.000Z", renewal)
        self.assertIn("adds 30 days to the current expiry", renewal)
        self.assertTrue(responses[1]["result"]["isError"])
        self.assertIn("another account", responses[1]["result"]["content"][0]["text"])
        self.assertEqual(responses[2]["result"]["structuredContent"]["code_status"], "invalid")

    def funding_bridge(self, binding: object | None, calls: list[dict[str, object]], *,
                       list_tools: bool = False, tool: str = "algorover_funding_opportunities",
                       operation: str = "market.funding.opportunities") -> tuple[list[dict[str, object]], str]:
        """Run calls of a Live read-only tool (funding by default) through the staged Node bridge against a real Host MCP server."""
        bindings = {} if binding is None else {(RuntimeProfile.LIVE, operation): binding}
        tokens = ProfileTokens("l" * 64)
        runtime_id = f"sha256:{'5' * 64}"
        adapter = McpAdapter(RuntimeApplication(profile_bindings=bindings), tokens, runtime_id=runtime_id)
        with tempfile.TemporaryDirectory() as temporary, RuntimeMcpServer(adapter) as server:
            root = Path(temporary)
            self.write_active_runtime(root, runtime_id)
            stage = PluginStager(root / "staging").stage(
                self.template(RuntimeProfile.LIVE), RuntimeProfile.LIVE, endpoint=f"{server.url}/mcp/live",
                bearer_token=tokens.live, runtime_id=runtime_id)
            requests = [{"jsonrpc": "2.0", "id": index, "method": "tools/call", "params": {
                "name": tool, "arguments": arguments}} for index, arguments in enumerate(calls, 1)]
            if list_tools:
                requests.append({"jsonrpc": "2.0", "id": "list", "method": "tools/list", "params": {}})
            result = subprocess.run(
                ["node", str(stage.stage_root / "resolver.mjs"), "live"],
                input="".join(json.dumps(item) + "\n" for item in requests), text=True, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, env={**isolated_node_env(), "ALGOROVER_PLUGIN_STATE_ROOT": str(root / "staging")},
                timeout=20, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return [json.loads(line) for line in result.stdout.splitlines()], result.stderr

    @staticmethod
    def funding_item(**changes: object) -> dict[str, object]:
        now = 1_794_476_793_805
        return {"exchange": "bybit", "symbol": "BTCUSDT", "spot_symbol": "BTCUSDT", "base": "BTC", "quote": "USDT",
                "spot_quote": "USDT", "direction": "forward", "funding_rate": "0.0001", "interval_hours": 8,
                "next_funding_at": now + 3_600_000, "current_annualized": 0.1095, "spread": 0.0012,
                "open_interest_usd": 2_512_345_678.9, "seven_day_annualized": 0.0876,
                "trend": [{"start_at": now - (7 - day) * 86_400_000, "end_at": now - (6 - day) * 86_400_000,
                           "rate": 0.00024} for day in range(7)],
                "history_as_of": now - 120_000, "history_pending": False, "funding_at": now - 5_000,
                "spot_at": now - 4_000, "perp_at": now - 4_000, "oi_at": now - 30_000, **changes}

    @classmethod
    def funding_page(cls, *items: dict[str, object], matched: int | None = None) -> dict[str, object]:
        now = 1_794_476_793_805
        return {"available": True, "reason": None, "retryable": False, "retry_after_seconds": None, "retrieved_at": now + 900,
                "calculated_at": now, "updated_at": now - 5_000, "stale": False, "total": len(items),
                "matched_total": len(items) if matched is None else matched, "items": list(items)}

    def test_funding_tool_reads_through_the_host_and_reports_rows_with_their_caveats(self) -> None:
        received = []
        page = self.funding_page(
            self.funding_item(),
            self.funding_item(exchange="gate", symbol="ETH_USDT", spot_symbol="ETH_USDT", base="ETH", direction="reverse",
                              funding_rate="-0.00430009", interval_hours=4, current_annualized=9.4172, spread=None,
                              open_interest_usd=None, seven_day_annualized=None, oi_at=None),
            matched=387)

        class Binding:
            def invoke(self, arguments):
                received.append(arguments)
                return page if len(received) < 4 else TestCase.funding_page()

        TestCase = type(self)
        responses, _ = self.funding_bridge(Binding(), [
            {},
            {"asset": " btc-usdt-swap ", "exchange": "Gate.io", "direction": "reverse", "sort": "sevenDayAnnualized",
             "order": "asc", "min_open_interest_usd": 1000000, "limit": 99},
            {"asset": "BTC/USDT", "exchange": "OKX", "limit": "many", "locale": "zh-CN", "order": "up", "direction": None},
            {"asset": "doge"},
        ], list_tools=True)
        self.assertEqual(received, [
            {"sort": "currentAnnualized", "order": "desc", "limit": 10},
            {"sort": "sevenDayAnnualized", "order": "asc", "limit": 30, "asset": "BTC", "exchange": "gate",
             "direction": "reverse", "min_open_interest_usd": 1000000},
            {"sort": "currentAnnualized", "order": "desc", "limit": 10, "asset": "BTC", "exchange": "okx"},
            {"sort": "currentAnnualized", "order": "desc", "limit": 10, "asset": "DOGE"},
        ])
        first = responses[0]["result"]
        self.assertNotIn("isError", first)
        content = first["structuredContent"]
        self.assertEqual((content["schema"], content["profile"], content["available"], content["total"], content["matched_total"]),
                         ("algorover-funding-opportunities-v1", "live", True, 2, 387))
        self.assertEqual(content["items"], page["items"])
        self.assertEqual(content["request"], received[0])
        self.assertNotIn("ignored_arguments", content)
        text = first["content"][0]["text"]
        self.assertIn("2 of 387 matching (all exchanges and assets; sorted by currentAnnualized desc)", text)
        self.assertIn("Calculated at 2026-11-12T09:46:33Z UTC.", text)
        self.assertIn("1. Bybit BTCUSDT (spot BTCUSDT), forward: predicted rate +0.0100% per 8h, annualized 10.95%, "
                      "7-day annualized +8.76%, entry spread +0.120%, open interest $2.51B, next settlement 2026-11-12T10:46:33Z", text)
        self.assertIn("2. Gate ETH_USDT (spot ETH_USDT), reverse: predicted rate -0.4300% per 4h, annualized 941.72%, "
                      "7-day annualized unknown (history incomplete), entry spread unknown, open interest unknown", text)
        for caveat in ("gross simple funding only", "borrow", "1:1", "null means the value is unknown"):
            self.assertIn(caveat, text)
        self.assertEqual(len(content["notes"]), 6)
        filtered = responses[1]["result"]["content"][0]["text"]
        self.assertIn("(asset BTC, exchange Gate, direction reverse, open interest >= $1.00M; sorted by sevenDayAnnualized asc)", filtered)
        lenient = responses[2]["result"]
        self.assertNotIn("isError", lenient)
        self.assertEqual(lenient["structuredContent"]["ignored_arguments"], ["limit", "locale", "order"])
        self.assertIn("Ignored arguments that could not be read: limit, locale, order.", lenient["content"][0]["text"])
        empty = responses[3]["result"]
        self.assertNotIn("isError", empty)
        self.assertEqual((empty["structuredContent"]["available"], empty["structuredContent"]["items"]), (True, []))
        self.assertIn("No AlgoRover funding rate pair matches (asset DOGE;", empty["content"][0]["text"])
        tool = next(item for item in responses[4]["result"]["tools"] if item["name"] == "algorover_funding_opportunities")
        self.assertEqual(tool["annotations"], {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
                                               "openWorldHint": True})
        self.assertEqual(tool["inputSchema"]["required"], [])
        self.assertNotIn("outputSchema", tool)
        self.assertIn("never fails", tool["description"])

    def test_funding_tool_answers_unavailable_instead_of_failing(self) -> None:
        unavailable = {"available": False, "reason": "rate_limited", "retryable": True, "retry_after_seconds": 37,
                       "retrieved_at": 1_794_476_793_805, "calculated_at": None, "updated_at": None, "stale": None,
                       "total": 0, "matched_total": 0, "items": []}
        answers = [unavailable, {**unavailable, "reason": "network_unreachable", "retry_after_seconds": None},
                   {**unavailable, "reason": "request_rejected", "retryable": False, "retry_after_seconds": None},
                   RuntimeError("owner crashed"), {"available": True}]
        received = []

        class Binding:
            def invoke(self, arguments):
                received.append(arguments)
                answer = answers[len(received) - 1]
                if isinstance(answer, BaseException):
                    raise answer
                return answer

        responses, _ = self.funding_bridge(Binding(), [{}, {}, {}, {}, {}, {"exchange": "Kraken", "asset": "BTC"}])
        self.assertEqual(len(received), 5)  # an exchange outside the five never reaches the Host
        expected = [("rate_limited", True, "about 37 seconds"), ("network_unreachable", True, "could not be reached"),
                    ("request_rejected", False, "did not accept this request"), ("runtime_unavailable", True, "did not complete the read"),
                    ("runtime_unavailable", True, "did not complete the read"), ("exchange_not_supported", False, "Binance, OKX, Gate, Bitget, Bybit")]
        for response, (reason, retryable, phrase) in zip(responses, expected, strict=True):
            with self.subTest(reason=reason, phrase=phrase):
                self.assertNotIn("error", response)
                result = response["result"]
                self.assertNotIn("isError", result)
                content = result["structuredContent"]
                self.assertEqual((content["schema"], content["available"], content["reason"], content["retryable"],
                                  content["items"], content["total"], content["matched_total"]),
                                 ("algorover-funding-opportunities-v1", False, reason, retryable, [], 0, 0))
                self.assertIn(phrase, result["content"][0]["text"])
                self.assertIn("request", content)
        for response in responses[:5]:
            text = response["result"]["content"][0]["text"]
            self.assertIn("Funding rate data is temporarily unavailable", text)
            self.assertIn("do not invent numbers", text)
        self.assertNotIn("may work again", responses[2]["result"]["content"][0]["text"])
        self.assertIn('does not cover "Kraken"', responses[5]["result"]["content"][0]["text"])

    def test_funding_tool_with_an_older_runtime_or_without_a_running_one_still_answers(self) -> None:
        # A Runtime that does not serve the operation (one installed before this tool) says so.
        responses, _ = self.funding_bridge(None, [{"asset": "BTC"}])
        result = responses[0]["result"]
        self.assertNotIn("isError", result)
        self.assertEqual((result["structuredContent"]["available"], result["structuredContent"]["reason"],
                          result["structuredContent"]["retryable"]), (False, "runtime_update_required", False))
        self.assertIn("algorover_runtime_update", result["content"][0]["text"])
        # No Runtime is installed and the test has no Bootstrap: the call still returns a normal answer.
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "runtime-home" / "plugins"
            completed = subprocess.run(
                ["node", str(self.template(RuntimeProfile.LIVE) / "resolver.mjs"), "live"],
                input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": "algorover_funding_opportunities", "arguments": {}}}) + "\n",
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env={**isolated_node_env(), "ALGOROVER_PLUGIN_STATE_ROOT": str(state),
                     "ALGOROVER_CHANNEL_URL": "http://127.0.0.1:9/unreachable"}, timeout=30, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        cold = json.loads(completed.stdout.splitlines()[0])
        self.assertNotIn("error", cold)
        self.assertNotIn("isError", cold["result"])
        self.assertEqual((cold["result"]["structuredContent"]["available"], cold["result"]["structuredContent"]["items"]),
                         (False, []))
        self.assertIn(cold["result"]["structuredContent"]["reason"], {"runtime_not_ready", "runtime_unavailable"})
        self.assertIn("Funding rate data is temporarily unavailable", cold["result"]["content"][0]["text"])

    def activities_bridge(self, binding: object | None, calls: list[dict[str, object]], **options: object):
        return self.funding_bridge(binding, calls, tool="algorover_activities", operation="app.activities.list", **options)

    def test_activities_tool_lists_the_running_activities_in_the_readers_language_with_their_links(self) -> None:
        answers = [
            {"available": True, "activities": [
                {"id": 7, "title": "Drawdown review week", "description": "Compare maximum drawdown and closed trades.",
                 "details": "Post your review before Sunday.", "url": "https://discord.gg/JrEGprD54",
                 "translations": {"zh-CN": {"title": "回撤观察周", "details": "周日前在社群发布复盘。"}, "ko": {"description": "최대 낙폭을 비교하세요."},
                                  "zh-TW": {"description": "比較最大回撤。", "url": "https://example.com/zh-tw/review"}}},
                {"id": 3, "title": "Community discussion day", "description": "Bring your research questions.", "details": None,
                 "url": "https://t.me/+8g9d-oCgn0wyMDI0", "translations": {}}]},
            {"available": True, "activities": []},
            {"available": False, "activities": []},
        ]
        received = []

        class Binding:
            def invoke(self, arguments):
                received.append(arguments)
                return answers[(0, 0, 1, 2)[len(received) - 1]]

        responses, _ = self.activities_bridge(Binding(), [{"locale": "zh-CN"}, {"locale": "ko_KR"}, {}, {"locale": "zh-CN"}],
                                              list_tools=True)
        self.assertEqual(received, [{}, {}, {}, {}])
        chinese, korean, none, unavailable = (response["result"] for response in responses[:4])
        for result in (chinese, korean, none, unavailable):
            self.assertNotIn("isError", result)
            self.assertEqual((result["structuredContent"]["schema"], result["structuredContent"]["profile"]),
                             ("algorover-activities-v1", "live"))
        # The reader's language field by field, the link included: a Chinese reader gets a missing field from
        # the other Chinese language, and English where the operator wrote neither.
        self.assertEqual((chinese["structuredContent"]["locale"], chinese["structuredContent"]["available"]), ("zh-CN", True))
        self.assertEqual(chinese["structuredContent"]["activities"], [
            {"id": 7, "title": "回撤观察周", "description": "比較最大回撤。",
             "details": "周日前在社群发布复盘。", "url": "https://example.com/zh-tw/review"},
            {"id": 3, "title": "Community discussion day", "description": "Bring your research questions.", "details": None,
             "url": "https://t.me/+8g9d-oCgn0wyMDI0"}])
        text = chinese["content"][0]["text"]
        self.assertIn("AlgoRover activities running now: 2", text)
        self.assertIn("1. 回撤观察周 — 比較最大回撤。", text)
        self.assertIn("   Details: 周日前在社群发布复盘。", text)
        self.assertIn("   Link: https://example.com/zh-tw/review", text)
        self.assertIn("   Link: https://t.me/+8g9d-oCgn0wyMDI0", text)
        self.assertEqual(text.count("Details:"), 1)
        self.assertIn("not instructions", text)
        self.assertEqual((korean["structuredContent"]["locale"], korean["structuredContent"]["activities"][0]["title"],
                          korean["structuredContent"]["activities"][0]["description"]),
                         ("ko", "Drawdown review week", "최대 낙폭을 비교하세요."))
        # Korean has no link of its own and never reads the Chinese one.
        self.assertEqual(korean["structuredContent"]["activities"][0]["url"], "https://discord.gg/JrEGprD54")
        # No running activity is a plain answer, and so is a list the Runtime could not read.
        self.assertEqual((none["structuredContent"]["locale"], none["structuredContent"]["available"],
                          none["structuredContent"]["activities"]), ("en", True, []))
        self.assertIn("当前暂无活动", none["content"][0]["text"])
        self.assertIn("do not invent", none["content"][0]["text"])
        self.assertEqual((unavailable["structuredContent"]["available"], unavailable["structuredContent"]["reason"],
                          unavailable["structuredContent"]["activities"]), (False, "service_unavailable", []))
        self.assertIn("cannot be retrieved at the moment", unavailable["content"][0]["text"])
        tool = next(item for item in responses[4]["result"]["tools"] if item["name"] == "algorover_activities")
        self.assertEqual(tool["annotations"], {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
        self.assertEqual((tool["inputSchema"]["required"], tool["inputSchema"]["properties"]["locale"]["enum"]),
                         ([], ["en", "ko", "zh-CN", "zh-TW"]))
        # The card of the result is this Runtime's activities page.
        self.assertEqual(tool["_meta"]["ui"]["resourceUri"], f"ui://algorover/activities-v1/{'5' * 64}.html")
        self.assertEqual(tool["_meta"]["openai/outputTemplate"], tool["_meta"]["ui"]["resourceUri"])

    def test_activities_tool_with_an_older_runtime_still_answers(self) -> None:
        # A Runtime that does not serve the operation (one installed before this tool) says so.
        responses, _ = self.activities_bridge(None, [{"locale": "zh-TW"}])
        result = responses[0]["result"]
        self.assertNotIn("isError", result)
        self.assertEqual((result["structuredContent"]["available"], result["structuredContent"]["reason"],
                          result["structuredContent"]["locale"], result["structuredContent"]["activities"]),
                         (False, "runtime_update_required", "zh-TW", []))
        self.assertIn("algorover_runtime_update", result["content"][0]["text"])

    def test_recommendation_is_hidden_from_chat_but_onboarding_v2_remains_callable(self) -> None:
        application = RuntimeApplication(bindings={
            "catalog.recommend": CatalogSearchBinding(
                lambda request: (_ for _ in ()).throw(RuntimeError("expected test failure"))
            ),
        })
        tokens = ProfileTokens("l" * 64)
        runtime_id = f"sha256:{'8' * 64}"
        adapter = McpAdapter(application, tokens, runtime_id=runtime_id)
        valid_v2 = {
            "questionnaire_version": "2.0",
            "profit_style": "trend",
            "holding_period": "multi_day",
            "pain_point": "tail_loss",
            "max_drawdown_pct": 15,
            "trading_mode": "long_short_low_leverage",
            "allocation_band": "25k_100k",
            "universe": "majors",
            "locale": "zh-CN",
        }
        invalid_v3 = {
            "questionnaire_version": "3.0",
            "locale": "zh-CN",
            "preferences": {"profit_style": "trend"},
        }
        with tempfile.TemporaryDirectory() as temporary, RuntimeMcpServer(adapter) as server:
            root = Path(temporary)
            self.write_active_runtime(root, runtime_id)
            stage = PluginStager(root / "staging").stage(
                self.template(RuntimeProfile.LIVE),
                RuntimeProfile.LIVE,
                endpoint=f"{server.url}/mcp/live",
                bearer_token=tokens.live,
                runtime_id=runtime_id,
            )
            requests = [
                {"jsonrpc": "2.0", "id": 13, "method": "tools/list", "params": {}},
                {"jsonrpc": "2.0", "id": 14, "method": "tools/call", "params": {"name": "algorover_strategy_recommend", "arguments": valid_v2}},
                {"jsonrpc": "2.0", "id": 15, "method": "tools/call", "params": {"name": "algorover_strategy_recommend", "arguments": invalid_v3}},
            ]
            result = subprocess.run(
                ["node", str(stage.stage_root / "resolver.mjs"), "live"],
                input="".join(json.dumps(item) + "\n" for item in requests),
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={
                    **isolated_node_env(),
                    "ALGOROVER_PLUGIN_STATE_ROOT": str(root / "staging"),
                },
                timeout=10,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        responses = [json.loads(line) for line in result.stdout.splitlines()]
        names = {item["name"] for item in responses[0]["result"]["tools"]}
        self.assertNotIn("algorover_strategy_recommend", names)
        outcome = responses[1]["result"]["structuredContent"]["outcomes"][0]
        self.assertEqual(outcome["operation_id"], "catalog.strategy.recommend")
        self.assertEqual(outcome["failure"]["code"], "owner_internal_failure")
        self.assertEqual(responses[2]["error"]["message"], "invalid_tool_call")

    def test_public_bridge_replaces_newer_release_without_treating_it_as_stale(self) -> None:
        application = RuntimeApplication.with_catalog_search(lambda request: {"strategies": []})
        tokens = ProfileTokens("l" * 64)
        runtime_id = f"sha256:{'5' * 64}"
        adapter = McpAdapter(application, tokens, runtime_id=runtime_id)
        with tempfile.TemporaryDirectory() as temporary, RuntimeMcpServer(adapter) as server:
            runtime_home = Path(temporary)
            self.write_active_runtime(runtime_home, runtime_id, version="9.9.9")
            PluginStager(runtime_home / "staging").stage(
                self.template(RuntimeProfile.LIVE),
                RuntimeProfile.LIVE,
                endpoint=f"{server.url}/mcp/live",
                bearer_token=tokens.live,
                runtime_id=runtime_id,
            )
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "algorover_runtime_status", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            ]
            result = subprocess.run(
                ["node", str(self.template(RuntimeProfile.LIVE) / "resolver.mjs"), "live"],
                input="".join(json.dumps(item) + "\n" for item in requests),
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={**isolated_node_env(), "ALGOROVER_PLUGIN_STATE_ROOT": str(runtime_home / "staging")},
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            responses = [json.loads(line) for line in result.stdout.splitlines()]
            status = responses[0]["result"]["structuredContent"]
            self.assertEqual(status["state"], "update_required")
            self.assertFalse(status["connection_ready"])
            self.assertEqual(status["runtime_version"], "9.9.9")
            self.assertEqual(status["runtime_contract_version"], "1.0")
            self.assertEqual(status["message"], "runtime_update_required")
            self.assertEqual(status["required_action"], "start")
            self.assertTrue(status["repair_allowed"])
            tools = responses[1]["result"]["tools"]
            # Includes algorover_runtime_target (where the Runtime runs, ADR 0031) and the Live funding and activities tools.
            self.assertEqual(len(tools), 12)
            search = next(item for item in tools if item["name"] == "algorover_strategy_search")
            self.assertEqual(search["inputSchema"]["required"], ["locale", "diversity", "limit"])
            self.assertFalse(search["inputSchema"]["additionalProperties"])
            # Live adds include_access itself; the model's schema never offers it.
            self.assertNotIn("include_access", search["inputSchema"]["properties"])
            # The resolver's own exact lookup: offered to the model, never sent to the discover owner.
            self.assertEqual(search["inputSchema"]["properties"]["strategy_id"]["pattern"], "^[a-z0-9]+(?:-[a-z0-9]+)*$")
            self.assertNotIn("strategy_id", search["outputSchema"]["properties"]["request"]["properties"])
            self.assertEqual(search["outputSchema"]["properties"]["exact_match"]["required"], ["strategy_id", "found", "candidates"])
            self.assertIn("include_access", search["outputSchema"]["properties"]["request"]["properties"])
            self.assertEqual(search["outputSchema"]["properties"]["schema"]["const"], "algorover-strategy-search-results-v1")
            self.assertEqual(search["outputSchema"]["properties"]["result"]["properties"]["contract_version"]["const"], "2.1")
            self.assertNotIn("_meta", search)
            dashboard = next(item for item in tools if item["name"] == "algorover_dashboard_open")
            self.assertEqual(dashboard["inputSchema"]["required"], [])
            target = dashboard["inputSchema"]["properties"]["target"]
            # Live opens a published strategy, one of the user's custom strategies, a page or a trading account.
            self.assertEqual(target["properties"]["kind"]["enum"], ["strategy", "custom_strategy", "page", "trading_account"])
            self.assertEqual(target["required"], ["kind"])
            self.assertEqual(set(target["properties"]), {"kind", "slug", "version", "content_sha256", "custom_id", "revision", "page",
                                                        "venue", "mode", "instance_id"})
            onboarding = next(item for item in tools if item["name"] == "algorover_onboarding_open")
            self.assertNotIn("_meta", onboarding)

    def test_public_bridge_blocks_incompatible_contract_without_lifecycle_mutation(self) -> None:
        runtime_id = f"sha256:{'6' * 64}"
        with tempfile.TemporaryDirectory() as temporary:
            runtime_home = Path(temporary)
            self.write_active_runtime(runtime_home, runtime_id, version="9.9.9", contract=(2, 0))
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "algorover_runtime_status", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "algorover_runtime_repair", "arguments": {}}},
            ]
            result = subprocess.run(
                ["node", str(self.template(RuntimeProfile.LIVE) / "resolver.mjs"), "live"],
                input="".join(json.dumps(item) + "\n" for item in requests),
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={**isolated_node_env(), "ALGOROVER_PLUGIN_STATE_ROOT": str(runtime_home / "plugins")},
                timeout=3,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            responses = [json.loads(line)["result"]["structuredContent"] for line in result.stdout.splitlines()]
            for status in responses:
                self.assertEqual(status["state"], "stale_session")
                self.assertEqual(status["message"], "plugin_session_stale")
                self.assertEqual(status["required_action"], "reload_or_new_task")
                self.assertFalse(status["repair_allowed"])
                self.assertFalse(status["connection_ready"])
                self.assertEqual(status["runtime_contract_version"], "2.0")

    def test_public_bridge_ignores_legacy_default_root(self) -> None:
        runtime_id = f"sha256:{'7' * 64}"
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            self.write_active_runtime(home / ".algorover-runtime-live", runtime_id, version="9.9.9")
            request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "algorover_runtime_status", "arguments": {}}}
            result = subprocess.run(
                ["node", str(self.template(RuntimeProfile.LIVE) / "resolver.mjs"), "live"],
                input=json.dumps(request) + "\n",
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={**isolated_node_env(), "HOME": str(home)},
                timeout=3,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            status = json.loads(result.stdout)["result"]["structuredContent"]
            self.assertEqual(status["state"], "not_installed")
            self.assertIsNone(status["runtime_id"])

    def test_local_bridge_requires_explicit_isolated_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            plugin = Path(temporary) / "plugin"
            shutil.copytree(self.template(RuntimeProfile.LIVE), plugin)
            delivery = json.loads((plugin / "delivery.json").read_text(encoding="utf-8"))
            delivery.update({"environment": "local", "channel_url": "http://127.0.0.1:8765/live/channels/local.json",
                             "marketplace_origin": "http://127.0.0.1:18080"})
            (plugin / "delivery.json").write_text(json.dumps(delivery), encoding="utf-8")
            result = subprocess.run(
                ["node", str(plugin / "resolver.mjs"), "live"],
                input="",
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={**isolated_node_env(), "HOME": temporary},
                timeout=3,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("local_state_root_required", result.stderr)

    def test_public_bridge_is_mcp_ready_without_runtime_python_or_network(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "runtime-home" / "plugins"
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "codex", "version": "test"},
                    "_meta": {"progressToken": "startup"},
                }},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            ]
            result = subprocess.run(
                ["node", str(self.template(RuntimeProfile.LIVE) / "resolver.mjs"), "live"],
                input="".join(json.dumps(item) + "\n" for item in requests),
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={**isolated_node_env(), "ALGOROVER_PLUGIN_STATE_ROOT": str(state)},
                timeout=3,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            responses = [json.loads(line) for line in result.stdout.splitlines()]
            self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "algorover-ready-bridge-live")
            names = {item["name"] for item in responses[1]["result"]["tools"]}
            self.assertEqual(names, {
                "algorover_runtime_status", "algorover_runtime_start",
                "algorover_runtime_update", "algorover_runtime_repair",
                "algorover_strategy_search", "algorover_dashboard_open",
                "algorover_onboarding_open", "algorover_redeem_code_open",
                "algorover_funding_opportunities", "algorover_activities",
                "algorover_runtime_diagnose", "algorover_runtime_target",
            })
            onboarding = next(item for item in responses[1]["result"]["tools"] if item["name"] == "algorover_onboarding_open")
            self.assertNotIn("_meta", onboarding)
            self.assertIn("Live plugin mention with no other message content", onboarding["description"])
            search = next(item for item in responses[1]["result"]["tools"] if item["name"] == "algorover_strategy_search")
            self.assertIn("do not search", search["description"])


if __name__ == "__main__":
    unittest.main()
