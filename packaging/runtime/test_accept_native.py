from __future__ import annotations

import argparse
from contextlib import nullcontext
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from typing import Any
from unittest.mock import patch
from urllib.request import build_opener, ProxyHandler
import zipfile

_ACCEPT_NATIVE_SPEC = importlib.util.spec_from_file_location("accept_native_under_test", Path(__file__).with_name("accept_native.py"))
assert _ACCEPT_NATIVE_SPEC is not None and _ACCEPT_NATIVE_SPEC.loader is not None
accept_native: Any = importlib.util.module_from_spec(_ACCEPT_NATIVE_SPEC)
_ACCEPT_NATIVE_SPEC.loader.exec_module(accept_native)


class NativeAcceptanceTests(unittest.TestCase):
    def test_timeout_during_cleanup_retains_owned_workspace_and_records_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "delivery"
            (output / "plugin-artifacts").mkdir(parents=True)
            archive = output / "plugin-artifacts/algorover-live-1.2.10.zip"
            with zipfile.ZipFile(archive, "w") as package:
                package.writestr("resolver.mjs", "fixture")
                package.writestr("bootstrap.mjs", "fixture")
            workspace = root / "owned-workspace"
            (workspace / "home/runtime").mkdir(parents=True)
            (workspace / "home/runtime/current.json").write_text("{}")
            (workspace / "home/runtime/host.lock").write_text("{}")
            (workspace / "home/bootstrap").mkdir()
            (workspace / "home/bootstrap/bootstrap.mjs").write_text("fixture")
            report = {"steps": []}
            args = argparse.Namespace(expected_target="macos-arm64-cp312", delivery_root=output, installed_plugin=None)
            build = {"product": "live", "release_version": "1.2.10"}
            channel = {"targets": [{"os": "macos", "arch": "arm64", "runtime_id": "fixture", "release_version": "1.2.10", "manifest_url": "https://example.test/live/RUNTIME.json"}]}
            manifest = {"payload": {"python": {"abi": "cp312"}}}
            with patch.object(accept_native.delivery_tools, "current_target_id", return_value=args.expected_target), patch.object(accept_native.delivery_tools, "validate_plugin_release"), patch.object(accept_native.delivery_tools, "load_json", side_effect=[build, channel, {"base_url": "https://example.test"}, manifest]), patch.object(accept_native.delivery_tools, "digest_file", return_value="digest"), patch.object(accept_native, "require_free_port"), patch.object(accept_native.shutil, "which", return_value="node"), patch.object(accept_native.tempfile, "mkdtemp", return_value=str(workspace)), patch.object(accept_native, "mirror", return_value=nullcontext("http://127.0.0.1/channel")), patch.object(accept_native.subprocess, "run", side_effect=subprocess.TimeoutExpired("fixture", 1)):
                with self.assertRaisesRegex(ValueError, "cleanup failed"):
                    accept_native.accept(args, report)
            self.assertEqual(report["cleanup"], "failed")
            self.assertEqual(report["cleanup_error"], "RuntimeError")
            self.assertEqual(report["cleanup_steps"], [
                {"command": "stop", "error": "TimeoutExpired"},
                {"command": "service stop tradingd", "error": "TimeoutExpired"},
            ])
            self.assertEqual(report["retained_workspace"], str(workspace))
            self.assertTrue(workspace.is_dir())

    def test_carried_or_absent_platform_is_not_accepted_from_this_release(self) -> None:
        args = argparse.Namespace(expected_target="macos-arm64-cp312", delivery_root=Path(__file__).parent, installed_plugin=None)
        build = {"product": "live", "release_version": "1.2.10"}
        for channel, message in (
            ({"targets": [{"os": "macos", "arch": "arm64", "runtime_id": "fixture", "release_version": "1.2.9"}]}, "earlier release"),
            ({"targets": [{"os": "linux", "arch": "amd64", "runtime_id": "fixture", "release_version": "1.2.10"}]}, "has no macos-arm64"),
        ):
            with self.subTest(message=message), patch.object(accept_native.delivery_tools, "current_target_id", return_value=args.expected_target), patch.object(accept_native.delivery_tools, "validate_plugin_release"), patch.object(accept_native.delivery_tools, "load_json", side_effect=[build, channel]), patch.object(accept_native.tempfile, "mkdtemp") as workspace:
                with self.assertRaisesRegex(accept_native.NativeEnvironmentError, message):
                    accept_native.accept(args, {"steps": []})
                workspace.assert_not_called()

    def test_wrong_platform_is_blocked_before_reading_or_installing(self) -> None:
        with patch.object(accept_native.delivery_tools, "current_target_id", return_value="macos-arm64-cp312"):
            with self.assertRaises(accept_native.NativeEnvironmentError):
                accept_native.accept(argparse.Namespace(expected_target="windows-amd64-cp312"), {"steps": []})

    def test_client_verification_rejects_stale_bindings_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "plugin.zip"
            with zipfile.ZipFile(archive, "w") as package:
                package.writestr("delivery.json", '{"expected_runtime_ids":["mac","windows"]}')
            installed = root / "installed"
            installed.mkdir()
            path = installed / "delivery.json"
            old = '{"expected_runtime_ids":["mac"]}'
            path.write_text(old)
            with self.assertRaisesRegex(ValueError, "update the plugin"):
                accept_native.verify_installed_plugin(installed, archive)
            self.assertEqual(path.read_text(), old)
            with zipfile.ZipFile(archive) as package:
                path.write_bytes(package.read("delivery.json"))
            accept_native.verify_installed_plugin(installed, archive)

    def test_occupied_port_is_not_terminated(self) -> None:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            with self.assertRaises(accept_native.NativeEnvironmentError):
                accept_native.require_free_port(port)
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                pass

    def test_cleanup_waits_for_transient_port_release(self) -> None:
        with patch.object(accept_native, "require_free_port", side_effect=[accept_native.NativeEnvironmentError("busy"), None]) as probe:
            accept_native.wait_for_free_port(19797, timeout_seconds=1)
        self.assertEqual(probe.call_count, 2)

    def test_mirror_changes_transport_urls_only_and_serves_original_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            channel = {"bootstrap": {"url": "https://example.com/bootstrap", "sha256": "original"}, "targets": [{"manifest_url": "https://example.com/manifest", "archive_url": "https://example.com/runtime.zip", "runtime_id": "same-id"}]}
            path = root / "channel.json"
            original = json.dumps(channel).encode()
            path.write_bytes(original)
            (root / "runtime.zip").write_bytes(b"immutable-runtime")
            opener = build_opener(ProxyHandler({}))
            with accept_native.mirror(root, "channel.json") as url:
                with opener.open(url, timeout=2) as response:
                    served = json.load(response)
                self.assertEqual(served["targets"][0]["runtime_id"], "same-id")
                self.assertEqual(served["bootstrap"]["sha256"], "original")
                with opener.open(served["targets"][0]["archive_url"], timeout=2) as response:
                    self.assertEqual(response.read(), b"immutable-runtime")
            self.assertEqual(path.read_bytes(), original)

    def test_mirror_strips_deployment_prefix_without_changing_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "live").mkdir()
            (root / "live/runtime.zip").write_bytes(b"exact-runtime")
            channel = {"bootstrap": {"url": "https://example.test/algorover/live/bootstrap.mjs"},
                       "targets": [{"manifest_url": "https://example.test/algorover/live/RUNTIME.json",
                                    "archive_url": "https://example.test/algorover/live/runtime.zip"}]}
            (root / "channel.json").write_text(json.dumps(channel))
            with accept_native.mirror(root, "channel.json", "https://example.test/algorover") as url:
                opener = build_opener(ProxyHandler({}))
                with opener.open(url) as response:
                    mirrored = json.load(response)
                with opener.open(mirrored["targets"][0]["archive_url"]) as response:
                    self.assertEqual(response.read(), b"exact-runtime")
            with self.assertRaisesRegex(ValueError, "outside"):
                accept_native.repository_url_path("https://example.test/other/file", "https://example.test/algorover")

    def test_isolated_environment_cannot_inherit_user_services_or_state(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {
            "ALGOROVER_SERVICE_MODE": "managed", "ALGOROVER_HOME": "/shared-user", "HOME": "/shared-home",
            "ALGOROVER_LIVE_STATE_ROOT": "/shared-live", "XDG_RUNTIME_DIR": "/shared-ipc",
        }):
            workspace = Path(temporary)
            env = accept_native.isolated_environment(workspace)
            if os.name != "nt":
                self.assertEqual(env["XDG_RUNTIME_DIR"], str(workspace / "xdg-runtime"))
                self.assertEqual((workspace / "xdg-runtime").stat().st_mode & 0o777, 0o700)
            else:
                self.assertNotIn("XDG_RUNTIME_DIR", env)
        self.assertEqual(env["ALGOROVER_SERVICE_MODE"], "detached")
        self.assertEqual(env["ALGOROVER_LIVE_STATE_ROOT"], str(workspace / "live"))
        self.assertNotIn("ALGOROVER_HOME", env)
        self.assertNotIn("HOME", env)

    @unittest.skipIf(os.name == "nt", "POSIX Unix socket 隔离")
    def test_two_workspaces_have_distinct_sockets_even_after_long_path_fallback(self) -> None:
        # Load the current core source explicitly to verify the real endpoint algorithm; only compute addresses, never bind a socket.
        core = accept_native.ROOT / "python/algorover-core/src"
        spec = importlib.util.spec_from_file_location("native_acceptance_endpoints", core / "algorover_core/trading/endpoints.py")
        assert spec is not None and spec.loader is not None
        endpoints = importlib.util.module_from_spec(spec)
        with patch.object(sys, "path", [str(core), *sys.path]):
            spec.loader.exec_module(endpoints)
        with tempfile.TemporaryDirectory(prefix="an-", dir="/tmp") as temporary:
            for long_path in (False, True):
                with self.subTest(long_path=long_path):
                    prefix = Path(temporary) / ("long-" + "x" * 100 if long_path else "short")
                    addresses = []
                    for name in ("first", "second"):
                        workspace = prefix / name
                        env = accept_native.isolated_environment(workspace)
                        with patch.dict(os.environ, env, clear=True), patch.object(endpoints, "transport_family", return_value="AF_UNIX"):
                            addresses.append((endpoints.supervisor_address("production", workspace / "live"),
                                              endpoints.engine_address("production", "ta_0123456789abcdef", workspace / "live")))
                    with patch.dict(os.environ, {}, clear=True), patch.object(endpoints, "transport_family", return_value="AF_UNIX"):
                        default = endpoints.supervisor_address("production")
                    self.assertNotEqual(addresses[0][0], addresses[1][0])
                    self.assertNotEqual(addresses[0][1], addresses[1][1])
                    for supervisor, engine in addresses:
                        self.assertNotEqual(supervisor, default)
                        self.assertLessEqual(len(os.fsencode(engine)), endpoints._UNIX_PATH_LIMIT)
                        if long_path:
                            self.assertIn("-xdg-", supervisor)

    def test_live_cleanup_attempts_tradingd_even_if_host_stop_fails(self) -> None:
        with patch.object(accept_native.subprocess, "run", side_effect=[
            subprocess.CompletedProcess([], 1), subprocess.CompletedProcess([], 0),
        ]) as run, self.assertRaisesRegex(RuntimeError, "stop:exit_1"):
            accept_native.stop_owned_runtime("node", Path("/owned/plugin/bootstrap.mjs"), Path("/owned"),
                                             "live", {"ALGOROVER_SERVICE_MODE": "detached"})
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[1].args[0][2:6], ["service", "stop", "--service", "tradingd"])
        for call in run.call_args_list:
            self.assertIn("/owned/home", call.args[0])
            self.assertEqual(call.kwargs["env"]["ALGOROVER_SERVICE_MODE"], "detached")

    def test_cleanup_records_only_stable_bootstrap_code_and_still_stops_tradingd(self) -> None:
        # Raw subcommand output may contain sensitive values; the report keeps only the command name, the exit code and a restricted error code.
        diagnostics = []
        with patch.object(accept_native.subprocess, "run", side_effect=[
            subprocess.CompletedProcess([], 1, "private payload", "AlgoRover bootstrap: host_stop_failed\nsecret=value\n"),
            subprocess.CompletedProcess([], 0),
        ]), self.assertRaisesRegex(RuntimeError, "stop:exit_1"):
            accept_native.stop_owned_runtime("node", Path("/owned/bootstrap.mjs"), Path("/owned"),
                                             "live", {}, diagnostics=diagnostics)
        self.assertEqual(diagnostics, [
            {"command": "stop", "returncode": 1, "code": "host_stop_failed"},
            {"command": "service stop tradingd", "returncode": 0},
        ])

    def test_cleanup_does_not_publish_unstructured_error_output(self) -> None:
        diagnostics = []
        with patch.object(accept_native.subprocess, "run", return_value=
                          subprocess.CompletedProcess([], 1, "", "token=private")), self.assertRaises(RuntimeError):
            accept_native.stop_owned_runtime("node", Path("/owned/bootstrap.mjs"), Path("/owned"),
                                             "live", {}, diagnostics=diagnostics)
        self.assertEqual(diagnostics, [
            {"command": "stop", "returncode": 1, "code": "bootstrap_error_unavailable"},
            {"command": "service stop tradingd", "returncode": 1, "code": "bootstrap_error_unavailable"},
        ])

    def test_platform_artifact_uses_verified_receipt_without_publication(self) -> None:
        tools = accept_native.delivery_tools
        receipt = {"product": "live", "version": "1.2.3", "target_id": "macos-arm64-cp312"}
        environment = tools.delivery_environment("production")
        with patch.object(tools, "load_json", return_value=receipt), patch.object(tools, "validate_artifact") as verify, \
                patch.object(tools, "build") as build, patch.object(tools, "release_delivery") as release, \
                patch.object(tools, "delivery_environment", return_value=environment):
            accept_native.assemble_artifact(Path("/artifact"), Path("/owned/delivery"), receipt["target_id"])
        verify.assert_called_once_with(Path("/artifact"), "live", "1.2.3")
        self.assertEqual(build.call_args.args[0].version, "1.2.3")
        self.assertEqual(build.call_args.args[0].archive, Path("/artifact/runtime.zip"))
        self.assertEqual(build.call_args.args[0].plugin_mode, "release")
        release.assert_not_called()
        with patch.object(tools, "load_json", return_value=receipt), \
                patch.object(tools, "validate_artifact", side_effect=SystemExit("bytes differ")), patch.object(tools, "build") as build:
            with self.assertRaisesRegex(SystemExit, "bytes differ"):
                accept_native.assemble_artifact(Path("/artifact"), Path("/owned"), receipt["target_id"])
        build.assert_not_called()

    def test_changed_platform_bytes_are_rejected_before_assembly(self) -> None:
        # Use the real receipt verifier; a mocked rejection must not stand in for digest protection.
        tools = accept_native.delivery_tools
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "RUNTIME.json").write_text("{}")
            (root / "runtime.zip").write_bytes(b"original")
            receipt = {"schema": "algorover-platform-artifact-v1", "product": "live", "version": "1.2.3",
                       "target_id": "macos-arm64-cp312", "platform": "macos-arm64", "runtime_id": "fixture",
                       "files": {name: {"size": (root / name).stat().st_size, "sha256": tools.digest_file(root / name)}
                                 for name in ("RUNTIME.json", "runtime.zip")}}
            (root / "build-receipt.json").write_text(json.dumps(receipt))
            (root / "runtime.zip").write_bytes(b"tampered")
            with patch.object(tools, "build") as build, self.assertRaisesRegex(SystemExit, "bytes differ"):
                accept_native.assemble_artifact(root, root / "delivery", "macos-arm64-cp312")
            build.assert_not_called()
            self.assertFalse((root / "delivery").exists())

    def test_occupied_acceptance_port_stops_before_workspace_or_process_creation(self) -> None:
        args = argparse.Namespace(expected_target="macos-arm64-cp312", delivery_root=Path(__file__).parent,
                                  installed_plugin=None, native_candidate=True)
        build = {"product": "live", "release_version": "1.2.3"}
        channel = {"targets": [{"os": "macos", "arch": "arm64", "runtime_id": "fixture", "release_version": "1.2.3",
                                 "manifest_url": "https://example.test/live/RUNTIME.json"}]}
        with patch.object(accept_native.delivery_tools, "current_target_id", return_value=args.expected_target), \
                patch.object(accept_native.delivery_tools, "validate_plugin_release"), \
                patch.object(accept_native.delivery_tools, "load_json", side_effect=[
                    build, channel, {"base_url": "https://example.test"}, {"payload": {"python": {"abi": "cp312"}}},
                ]), patch.object(accept_native.delivery_tools, "digest_file", return_value="digest"), \
                patch.object(accept_native.shutil, "which", return_value="node"), \
                patch.object(accept_native, "require_free_port", side_effect=accept_native.NativeEnvironmentError("occupied")), \
                patch.object(accept_native.tempfile, "mkdtemp") as workspace, \
                patch.object(accept_native.subprocess, "run") as run:
            with self.assertRaisesRegex(accept_native.NativeEnvironmentError, "occupied"):
                accept_native.accept(args, {"steps": []})
        workspace.assert_not_called()
        run.assert_not_called()

    def test_ready_checks_current_host_health_and_cleans_both_owned_services(self) -> None:
        # The protocol regression replaces only the transport; the real packaged Python/Host is still verified separately by the native acceptance command.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            delivery = root / "delivery"
            (delivery / "plugin-artifacts").mkdir(parents=True)
            with zipfile.ZipFile(delivery / "plugin-artifacts/algorover-live-1.2.3.zip", "w") as zipped:
                zipped.writestr("resolver.mjs", "fixture")
                zipped.writestr("bootstrap.mjs", "fixture")
            workspace = root / "owned"
            (workspace / "home/runtime").mkdir(parents=True)
            (workspace / "home/runtime/current.json").write_text("{}")
            args = argparse.Namespace(delivery_root=delivery, expected_target="macos-arm64-cp312",
                                      native_candidate=True, installed_plugin=None, visual_hold_seconds=0)
            build = {"product": "live", "release_version": "1.2.3"}
            channel = {"targets": [{"os": "macos", "arch": "arm64", "runtime_id": "id", "release_version": "1.2.3",
                                     "manifest_url": "https://example.test/algorover/live/RUNTIME.json"}]}
            states = ["not_installed", "ready", "ready", "ready", "ready"]
            responses = [subprocess.CompletedProcess([], 0, json.dumps({"id": 1, "result": {"structuredContent": {
                "state": state, "runtime_id": "id", "runtime_version": "1.2.3", "connection_ready": True}}})) for state in states]
            responses.extend([subprocess.CompletedProcess([], 0), subprocess.CompletedProcess([], 0)])
            urls = []

            def opened(url, **_kwargs):
                urls.append(url)
                return nullcontext(io.BytesIO(b'{"ok":true}' if url.endswith("/app/api/health") else b"<html></html>"))

            with patch.object(accept_native.delivery_tools, "current_target_id", return_value=args.expected_target), \
                    patch.object(accept_native.delivery_tools, "validate_plugin_release"), \
                    patch.object(accept_native.delivery_tools, "load_json", side_effect=[
                        build, channel, {"base_url": "https://example.test/algorover"}, {"payload": {"python": {"abi": "cp312"}}},
                        {"pid": 10}, {"pid": 10}, {"pid": 11}, {"pid": 11},
                    ]), patch.object(accept_native.delivery_tools, "digest_file", return_value="digest"), \
                    patch.object(accept_native, "require_free_port"), patch.object(accept_native, "wait_for_free_port"), \
                    patch.object(accept_native.shutil, "which", return_value="node"), \
                    patch.object(accept_native.tempfile, "mkdtemp", return_value=str(workspace)), \
                    patch.object(accept_native, "mirror", return_value=nullcontext("http://127.0.0.1/channel")), \
                    patch.object(accept_native.subprocess, "run", side_effect=responses) as run, \
                    patch.object(accept_native, "build_opener") as opener:
                opener.return_value.open.side_effect = opened
                report = {"steps": []}
                accept_native.accept(args, report)
            self.assertEqual(report["cleanup"], "passed")
            self.assertFalse(workspace.exists())
            self.assertIn("http://127.0.0.1:9797/app/api/health", urls)
            self.assertNotIn("http://127.0.0.1:9797/api/config", urls)
            self.assertEqual(run.call_count, 7)
            self.assertTrue(all(call.kwargs["env"]["ALGOROVER_SERVICE_MODE"] == "detached" for call in run.call_args_list))


if __name__ == "__main__":
    unittest.main()
