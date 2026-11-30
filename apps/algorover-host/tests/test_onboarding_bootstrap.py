"""Cold MCP discovery remains usable when the client caches its first tools/list."""

from __future__ import annotations

import json
import os
from pathlib import Path
import platform
from queue import Empty, Queue
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
import unittest

from algorover_runtime_host.application.service import RuntimeApplication
from algorover_runtime_host.mcp import McpAdapter, ProfileTokens, RuntimeMcpServer
from algorover_runtime_host.presentation import (
    AppResource,
    ONBOARDING_RESOURCE,
    SEARCH_RESULTS_RESOURCE,
    content_addressed_uri,
)


def host_platform() -> tuple[str, str]:
    """The resolver's platform name for this machine (process.platform/process.arch)."""
    operating_system = {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")
    architecture = "arm64" if platform.machine().lower() in {"arm64", "aarch64"} else "amd64"
    return operating_system, architecture


def runtime_bindings(runtime_ids: list[str], version: str) -> list[dict[str, str]]:
    """Bind the first ID to this machine and the others to other platforms."""
    here = host_platform()
    others = [item for item in (("linux", "amd64"), ("macos", "arm64"), ("windows", "amd64")) if item != here]
    bindings = [{"os": os_name, "arch": arch, "release_version": version, "runtime_id": runtime_id}
                for (os_name, arch), runtime_id in zip([here, *others], runtime_ids)]
    return sorted(bindings, key=lambda item: (item["os"], item["arch"]))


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


class OnboardingBootstrapTests(unittest.TestCase):
    repository = Path(__file__).resolve().parents[3]

    def copy_plugin(self, directory: Path, profile: str, runtime_ids: list[str]) -> Path:
        plugin = directory / "plugin"
        shutil.copytree(self.repository / "plugins" / f"algorover-{profile}", plugin)
        delivery_path = plugin / "delivery.json"
        delivery = json.loads(delivery_path.read_text(encoding="utf-8"))
        delivery["runtime_bindings"] = runtime_bindings(runtime_ids, "1.2.12")
        delivery["product_version"] = "1.2.12"
        for name in (".codex-plugin", ".claude-plugin"):
            manifest_path = plugin / name / "plugin.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["version"] = "1.2.12"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        delivery_path.write_text(json.dumps(delivery), encoding="utf-8")
        return plugin

    def test_first_install_and_upgrade_keep_the_cached_onboarding_uri(self) -> None:
        runtime_id = "sha256:" + "4" * 64
        uri = content_addressed_uri(ONBOARDING_RESOURCE, runtime_id)
        search_uri = content_addressed_uri(SEARCH_RESULTS_RESOURCE, runtime_id)
        html = "<!doctype html><title>Actual Runtime onboarding</title>"
        search_html = "<!doctype html><title>Actual Runtime search results</title>"
        tokens = ProfileTokens("l" * 64)
        adapter = McpAdapter(
            RuntimeApplication.with_catalog_search(lambda request: {"strategies": []}),
            tokens,
            app_resources=(
                AppResource(uri, "Onboarding", html),
                AppResource(search_uri, "Search results", search_html),
            ),
            runtime_id=runtime_id,
        )
        with RuntimeMcpServer(adapter) as server:
            for profile, upgrading in (("live", False), ("live", True)):
                with self.subTest(profile=profile, upgrading=upgrading), tempfile.TemporaryDirectory() as temporary:
                    directory = Path(temporary)
                    home = directory / "runtime-home"
                    plugin = self.copy_plugin(directory, profile, [runtime_id])
                    if upgrading:
                        old_id = "sha256:" + "3" * 64
                        old_release = home / "runtime" / "releases" / old_id.removeprefix("sha256:")[:16]
                        old_release.mkdir(parents=True)
                        (old_release / "RUNTIME.json").write_text(json.dumps({"runtime_id": old_id, "payload": {
                            "release_version": "1.2.11", "contract_version": {"major": 1, "minor": 0},
                        }}), encoding="utf-8")
                        (home / "runtime" / "current.json").write_text(
                            json.dumps({"current_runtime_id": old_id}), encoding="utf-8",
                        )
                    # Only lifecycle installation is a fixture. The same persistent resolver
                    # and actual authenticated MCP resource server handle all client requests.
                    connection = {
                        "schema": "algorover-loopback-connection-v1",
                        "profile": profile,
                        "endpoint": f"{server.url}/mcp/{profile}",
                        "bearer_token": tokens.live,
                        "runtime_id": runtime_id,
                    }
                    bootstrap = plugin / "bootstrap.mjs"
                    bootstrap.write_text(
                        'import { mkdirSync, writeFileSync } from "node:fs";\n'
                        'import { join } from "node:path";\n'
                        'const home = process.argv[process.argv.indexOf("--runtime-home") + 1];\n'
                        f'const connection = {json.dumps(connection)};\n'
                        'const release = join(home, "runtime", "releases", connection.runtime_id.slice(7, 23));\n'
                        'mkdirSync(release, { recursive: true });\n'
                        'writeFileSync(join(release, "RUNTIME.json"), JSON.stringify({runtime_id: connection.runtime_id, payload: '
                        '{release_version: "1.2.12", contract_version: {major: 1, minor: 0}}}));\n'
                        'writeFileSync(join(home, "runtime", "current.json"), '
                        'JSON.stringify({current_runtime_id: connection.runtime_id}));\n'
                        'const connections = join(home, "plugins", "connections");\n'
                        'mkdirSync(connections, { recursive: true });\n'
                        'writeFileSync(join(connections, connection.profile + ".json"), '
                        'JSON.stringify(connection), {mode: 0o600});\n',
                        encoding="utf-8",
                    )
                    with subprocess.Popen(
                        ["node", str(plugin / "resolver.mjs"), profile],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        text=True,
                        env={**isolated_node_env(),
                             "ALGOROVER_PLUGIN_STATE_ROOT": str(home / "plugins")},
                    ) as process:
                        self.assertIsNotNone(process.stdin)
                        self.assertIsNotNone(process.stdout)
                        assert process.stdin is not None and process.stdout is not None
                        responses: Queue[str] = Queue()
                        def read_responses() -> None:
                            assert process.stdout is not None
                            for line in process.stdout:
                                responses.put(line)

                        reader = Thread(target=read_responses, daemon=True)
                        reader.start()
                        notifications: set[str] = set()
                        request_id = 0

                        def request(method: str, params: dict[str, object]) -> dict:
                            nonlocal request_id
                            request_id += 1
                            assert process.stdin is not None
                            process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": request_id,
                                                           "method": method, "params": params}) + "\n")
                            process.stdin.flush()
                            while True:
                                try:
                                    response = json.loads(responses.get(timeout=15))
                                except Empty:
                                    self.fail(f"No MCP response for {method}")
                                if "id" not in response:
                                    notifications.add(response["method"])
                                    continue
                                self.assertEqual(response["id"], request_id)
                                return response

                        try:
                            request("initialize", {})
                            discovery = request("tools/list", {})["result"]["tools"]
                            cached = next(tool for tool in discovery if tool["name"] == "algorover_onboarding_open")
                            self.assertEqual(cached.get("_meta", {}).get("ui", {}).get("resourceUri"), uri)
                            self.assertEqual(cached["_meta"]["openai/outputTemplate"], uri)
                            cached_search = next(tool for tool in discovery if tool["name"] == "algorover_strategy_search")
                            self.assertEqual(cached_search.get("_meta", {}).get("ui", {}).get("resourceUri"), search_uri)
                            self.assertEqual(cached_search["_meta"]["openai/outputTemplate"], search_uri)
                            early = request("resources/read", {"uri": uri})
                            self.assertEqual(early["error"]["message"], "runtime_not_ready")
                            if upgrading:
                                current = json.loads((home / "runtime" / "current.json").read_text(encoding="utf-8"))
                                self.assertEqual(current["current_runtime_id"], old_id)
                                self.assertFalse((home / "runtime" / "releases" / runtime_id.removeprefix("sha256:")[:16]).exists())
                            else:
                                self.assertFalse(home.exists(), "discovery/prefetch must not install Runtime")
                            started = request("tools/call", {"name": "algorover_runtime_start", "arguments": {}})
                            self.assertEqual(started["result"]["structuredContent"]["state"], "ready")
                            # Deliberately never refresh tools/list after installation.
                            opened = request("tools/call", {"name": "algorover_onboarding_open",
                                                            "arguments": {"locale": "zh-CN"}})
                            self.assertNotIn("isError", opened["result"])
                            self.assertEqual(opened["result"]["structuredContent"]["profile"], profile)
                            opened_content = dict(opened["result"]["structuredContent"])
                            self.assertRegex(opened_content.pop("view_id"), r"^view_[0-9a-f]{32}$")
                            self.assertEqual(opened_content, {
                                "schema": "algorover-strategy-onboarding-v1", "profile": profile,
                                "locale": "zh-CN", "questionnaire_version": "2.0",
                            })
                            resource = request("resources/read", {"uri": cached["_meta"]["ui"]["resourceUri"]})
                            self.assertEqual(resource["result"]["contents"][0]["text"], html)
                            self.assertEqual(resource["result"]["contents"][0]["uri"], uri)
                            search_resource = request("resources/read", {"uri": cached_search["_meta"]["ui"]["resourceUri"]})
                            self.assertEqual(search_resource["result"]["contents"][0]["text"], search_html)
                            self.assertEqual(search_resource["result"]["contents"][0]["uri"], search_uri)
                            self.assertIn("notifications/tools/list_changed", notifications)
                            self.assertIn("notifications/resources/list_changed", notifications)
                            # A card from another Runtime (an older thread) gets the current page (ADR 0020).
                            older_uri = uri.replace("4" * 64, "5" * 64)
                            older = request("resources/read", {"uri": older_uri})
                            self.assertEqual(older["result"]["contents"][0]["text"], html)
                            self.assertEqual(older["result"]["contents"][0]["uri"], older_uri)
                            unknown = request("resources/read", {"uri": uri.replace("strategy-onboarding-v1", "strategy-unknown-v1")})
                            self.assertIn("error", unknown)
                        finally:
                            process.stdin.close()
                            try:
                                process.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                process.kill()
                                process.wait(timeout=5)
                            reader.join(timeout=5)
                        self.assertEqual(process.returncode, 0)

    def test_stopped_and_incompatible_runtime_metadata(self) -> None:
        runtime_id = "sha256:" + "4" * 64
        cases = (
            ("compatible_stopped", runtime_id, "1.2.12", 1, True),
            ("replacement", "sha256:" + "5" * 64, "1.2.12", 1, True),
            ("older_release", "sha256:" + "5" * 64, "1.2.11", 1, True),
            ("newer_release", runtime_id, "9.9.9", 1, False),
            ("unsupported_contract", runtime_id, "1.2.12", 2, False),
        )
        profile = "live"
        for name, installed_id, version, major, has_uri in cases:
            with self.subTest(profile=profile, case=name), tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary)
                plugin = self.copy_plugin(directory, profile, [runtime_id])
                home = directory / "runtime-home"
                release = home / "runtime" / "releases" / installed_id.removeprefix("sha256:")[:16]
                release.mkdir(parents=True)
                (release / "RUNTIME.json").write_text(json.dumps({"runtime_id": installed_id, "payload": {
                    "release_version": version, "contract_version": {"major": major, "minor": 0},
                }}), encoding="utf-8")
                (home / "runtime" / "current.json").write_text(
                    json.dumps({"current_runtime_id": installed_id}), encoding="utf-8",
                )
                result = subprocess.run(
                    ["node", str(plugin / "resolver.mjs"), profile],
                    input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n",
                    text=True, capture_output=True, timeout=5,
                    env={**isolated_node_env(),
                         "ALGOROVER_PLUGIN_STATE_ROOT": str(home / "plugins")},
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                tools = json.loads(result.stdout)["result"]["tools"]
                onboarding = next(tool for tool in tools if tool["name"] == "algorover_onboarding_open")
                search = next(tool for tool in tools if tool["name"] == "algorover_strategy_search")
                self.assertEqual("_meta" in onboarding, has_uri)
                self.assertEqual("_meta" in search, has_uri)
                if has_uri:
                    self.assertEqual(onboarding["_meta"]["ui"]["resourceUri"],
                                     content_addressed_uri(ONBOARDING_RESOURCE, runtime_id))
                    self.assertEqual(search["_meta"]["ui"]["resourceUri"],
                                     content_addressed_uri(SEARCH_RESULTS_RESOURCE, runtime_id))

    def test_card_tools_are_listed_app_only_only_where_the_assistant_needs_them(self) -> None:
        card_tools = {"algorover_result_state", "algorover_view_open", "algorover_view_get", "algorover_view_act"}
        for flag, expected in ((None, set()), ("1", card_tools)):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary)
                plugin = self.copy_plugin(directory, "live", ["sha256:" + "4" * 64])
                # No Runtime is installed or running: a card in an old thread must still reach the
                # plugin (runtime_not_ready) instead of being refused by the assistant.
                result = subprocess.run(
                    ["node", str(plugin / "resolver.mjs"), "live"],
                    input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n"
                    + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                        "name": "algorover_view_get", "arguments": {"view_id": "view_" + "0" * 32, "kind": "onboarding"}}}) + "\n",
                    text=True, capture_output=True, timeout=5,
                    env={**isolated_node_env(), **({} if flag is None else {"ALGOROVER_LIST_CARD_TOOLS": flag}),
                         "ALGOROVER_PLUGIN_STATE_ROOT": str(directory / "runtime-home" / "plugins")},
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                responses = [json.loads(line) for line in result.stdout.splitlines()]
                listed = {tool["name"]: tool for tool in responses[0]["result"]["tools"] if tool["name"] in card_tools}
                self.assertEqual(set(listed), expected)
                for tool in listed.values():
                    # Exactly ["app"]: that is what keeps the tool out of the model's tools.
                    self.assertEqual(tool["_meta"], {"ui": {"visibility": ["app"]}})
                self.assertEqual(responses[1]["result"]["structuredContent"]["message"], "runtime_not_ready")

    def test_cold_binding_uses_only_this_platforms_runtime(self) -> None:
        here, other = "sha256:" + "4" * 64, "sha256:" + "5" * 64
        profile = "live"
        for runtime_ids, expected in (([here, other], here), ([other], None)):
            with self.subTest(profile=profile, expected=expected), tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary)
                plugin = self.copy_plugin(directory, profile, runtime_ids)
                if expected is None:
                    # Bind the only Runtime to a platform other than this one.
                    delivery_path = plugin / "delivery.json"
                    delivery = json.loads(delivery_path.read_text(encoding="utf-8"))
                    os_name, arch = next(item for item in (("linux", "amd64"), ("macos", "arm64")) if item != host_platform())
                    delivery["runtime_bindings"] = [{"os": os_name, "arch": arch, "release_version": "1.2.12", "runtime_id": other}]
                    delivery_path.write_text(json.dumps(delivery), encoding="utf-8")
                result = subprocess.run(
                    ["node", str(plugin / "resolver.mjs"), profile],
                    input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n"
                    + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "algorover_runtime_status", "arguments": {}}}) + "\n",
                    text=True, capture_output=True, timeout=5,
                    env={**isolated_node_env(),
                         "ALGOROVER_PLUGIN_STATE_ROOT": str(directory / "runtime-home" / "plugins")},
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                responses = [json.loads(line) for line in result.stdout.splitlines()]
                tools = responses[0]["result"]["tools"]
                onboarding = next(tool for tool in tools if tool["name"] == "algorover_onboarding_open")
                search = next(tool for tool in tools if tool["name"] == "algorover_strategy_search")
                status = responses[1]["result"]["structuredContent"]
                if expected is None:
                    self.assertNotIn("_meta", onboarding)
                    self.assertNotIn("_meta", search)
                    self.assertEqual((status["state"], status["message"], status["required_action"]),
                                     ("stale_session", "runtime_platform_unsupported", "update_plugin_and_reload"))
                else:
                    self.assertEqual(onboarding["_meta"]["ui"]["resourceUri"], content_addressed_uri(ONBOARDING_RESOURCE, expected))
                    self.assertEqual(search["_meta"]["ui"]["resourceUri"], content_addressed_uri(SEARCH_RESULTS_RESOURCE, expected))
                    self.assertEqual(status["state"], "not_installed")


if __name__ == "__main__":
    unittest.main()
