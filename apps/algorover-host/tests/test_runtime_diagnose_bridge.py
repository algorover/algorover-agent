"""The Ready Bridge diagnoses install/startup failures without a running Host."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


PLUGINS = Path(__file__).resolve().parents[3] / "plugins"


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


@unittest.skipIf(shutil.which("node") is None, "node is required")
class RuntimeDiagnoseBridgeTests(unittest.TestCase):
    def call(self, profile: str, home: Path, request: dict[str, object], **environment: str) -> dict[str, object]:
        result = subprocess.run(
            ["node", str(PLUGINS / f"algorover-{profile}" / "resolver.mjs"), profile],
            input=json.dumps(request) + "\n",
            text=True, capture_output=True, timeout=20,
            env={**isolated_node_env(), "ALGOROVER_PLUGIN_STATE_ROOT": str(home / "plugins"), **environment},
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_diagnose_reports_redacted_host_and_operation_evidence_when_not_installed(self) -> None:
        profile = "live"
        with self.subTest(profile=profile), tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "runtime-home"
            logs = home / "runtime" / "logs"
            logs.mkdir(parents=True)
            (logs / "host.log").write_text(
                "Host starting\nOSError: [Errno 28] No space left on device token=abcdef\nAuthorization: Bearer sk.live.123\n",
                encoding="utf-8",
            )
            operation = "operation-0f8fad5b-d9cb-469f-a165-70867728950e"
            (logs / f"{operation}.err").write_text("AlgoRover bootstrap: runtime_download_failed\n", encoding="utf-8")
            (logs / f"{operation}.out").write_text("", encoding="utf-8")
            (logs / "last-failed-operation.json").write_text(json.dumps({
                "schema": "algorover-failed-lifecycle-operation-v1", "command": "ensure-start", "exit_status": 1,
                "stderr": ["AlgoRover bootstrap: runtime_signature_invalid"], "stdout": [],
            }), encoding="utf-8")

            tools = self.call(profile, home, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
            diagnose = next(tool for tool in tools if tool["name"] == "algorover_runtime_diagnose")
            self.assertTrue(diagnose["annotations"]["readOnlyHint"])

            response = self.call(profile, home, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                 "params": {"name": "algorover_runtime_diagnose", "arguments": {}}})
            value = response["result"]["structuredContent"]
            self.assertEqual(value["schema"], "algorover-runtime-diagnostics-v1")
            self.assertEqual(value["status"]["state"], "not_installed")
            self.assertIn("AlgoRover bootstrap: runtime_download_failed", value["last_operation"]["stderr"])
            self.assertEqual(value["last_failed_operation"]["command"], "ensure-start")
            text = response["result"]["content"][0]["text"]
            self.assertIn("runtime_download_failed", text)
            self.assertIn("Do not start", text)
            encoded = json.dumps(value) + text
            self.assertIn("No space left on device", encoded)
            self.assertNotIn("abcdef", encoded)
            self.assertNotIn("sk.live.123", encoded)
            self.assertNotIn(str(Path.home()) + "/", encoded)

    def test_failed_lifecycle_operation_leaves_redacted_record(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "runtime-home"
            bootstrap = Path(temporary) / "bootstrap.mjs"
            bootstrap.write_text(
                'process.stderr.write("Authorization: Bearer leaked.token\\nAlgoRover bootstrap: runtime_download_failed\\n"); process.exit(1);\n',
                encoding="utf-8",
            )
            start = self.call("live", home, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                             "params": {"name": "algorover_runtime_start", "arguments": {}}},
                              ALGOROVER_BOOTSTRAP_PATH=str(bootstrap))
            self.assertEqual(start["result"]["structuredContent"]["message"], "runtime_download_failed")
            value = self.call("live", home, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                             "params": {"name": "algorover_runtime_diagnose", "arguments": {}}})["result"]["structuredContent"]
            record = value["last_failed_operation"]
            self.assertEqual((record["command"], record["exit_status"]), ("ensure-start", 1))
            self.assertIn("AlgoRover bootstrap: runtime_download_failed", record["stderr"])
            self.assertNotIn("leaked.token", json.dumps(value))
            self.assertEqual(list((home / "runtime" / "logs").glob("operation-*")), [])

    def test_diagnose_rejects_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            response = self.call("live", Path(temporary), {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                           "params": {"name": "algorover_runtime_diagnose", "arguments": {"x": 1}}})
            self.assertNotIn("structuredContent", response.get("result", {}))

    def test_status_and_diagnose_text_include_live_progress_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "runtime-home"
            runtime = home / "runtime"
            logs = runtime / "logs"
            logs.mkdir(parents=True)
            (runtime / "lifecycle.json").write_text(json.dumps({
                "phase": "prepare", "updated_at": "2026-10-09T16:00:00.000Z",
                "download_received": 8, "download_total": 158, "last_error": None,
            }), encoding="utf-8")
            (logs / "operation-0f8fad5b-d9cb-469f-a165-70867728950e.err").write_text(
                "AlgoRover bootstrap: download_progress 8/158\nAlgoRover bootstrap: download_retry 2/3 download_interrupted\n",
                encoding="utf-8",
            )
            status = self.call("live", home, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                               "params": {"name": "algorover_runtime_status", "arguments": {}}})
            text = status["result"]["content"][0]["text"]
            self.assertIn("phase=prepare", text)
            self.assertIn("download=8/158", text)
            self.assertIn("updated_at=2026-10-09T16:00:00.000Z", text)
            self.assertIn("download_retry 2/3 download_interrupted", text)
            self.assertEqual(status["result"]["structuredContent"]["lifecycle"]["download_received"], 8)
            diagnose = self.call("live", home, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                 "params": {"name": "algorover_runtime_diagnose", "arguments": {}}})
            diagnosis = diagnose["result"]["content"][0]["text"]
            self.assertIn("phase=prepare", diagnosis)
            self.assertIn("download=8/158", diagnosis)
            self.assertIn("download_retry 2/3 download_interrupted", diagnosis)
            self.assertIn("Do not start", diagnosis)

    def test_unsupported_node_reports_install_node_before_any_lifecycle(self) -> None:
        profile = "live"
        with self.subTest(profile=profile), tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "runtime-home"
            shim = Path(temporary) / "old-node.cjs"
            shim.write_text("Object.defineProperty(process.versions, 'node', { value: '16.20.2' });\n", encoding="utf-8")
            # A missing Bootstrap would report bootstrap_missing if any lifecycle ran.
            environment = {"NODE_OPTIONS": f'--require "{shim}"', "ALGOROVER_BOOTSTRAP_PATH": str(Path(temporary) / "missing-bootstrap.mjs")}
            status = self.call(profile, home, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "algorover_runtime_status", "arguments": {}}}, **environment)
            content = status["result"]["structuredContent"]
            self.assertEqual(
                (content["state"], content["message"], content["required_action"], content["node_version"], content["node_required"], content["connection_ready"], content["repair_allowed"]),
                ("error", "node_version_unsupported", "install_node", "16.20.2", ">=18", False, False),
            )
            self.assertTrue(status["result"]["isError"])
            self.assertIn("message=node_version_unsupported required_action=install_node node_version=16.20.2 node_required=>=18", status["result"]["content"][0]["text"])
            started = self.call(profile, home, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "algorover_runtime_start", "arguments": {}}}, **environment)
            self.assertEqual(started["result"]["structuredContent"]["message"], "node_version_unsupported")
            self.assertFalse((home / "runtime" / "logs").exists())


if __name__ == "__main__":
    unittest.main()
