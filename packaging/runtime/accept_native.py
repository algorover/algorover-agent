"""Real release ZIP → HTTP Bootstrap → bundled Host → Dashboard native acceptance.

No mock Host or Python replacement; no installed-user state or remote write. Run each
product separately. Windows evidence requires execution on Windows amd64, not WSL.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from threading import Thread
import time
from typing import Any, cast
from urllib.parse import urlsplit
from urllib.request import build_opener, ProxyHandler
import zipfile

ROOT = Path(__file__).resolve().parents[2]
# Locate the repository's packaging modules explicitly, so the third-party package named packaging in the environment does not shadow them.
sys.path.insert(0, str(ROOT / "packaging"))
SPEC = importlib.util.spec_from_file_location("native_delivery", ROOT / "packaging/build_delivery.py")
assert SPEC is not None and SPEC.loader is not None
delivery_tools: Any = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(delivery_tools)


class NativeEnvironmentError(RuntimeError):
    """Native acceptance cannot run; this is not a product pass or failure."""


def require_free_port(port: int) -> None:
    # Refuse before invoking the production Live listener-retirement policy.
    with socket.socket() as probe:
        if sys.platform == "win32":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError as error:
            raise NativeEnvironmentError(f"native acceptance requires free port {port}; existing listener was not touched") from error


def wait_for_free_port(port: int, *, timeout_seconds: float = 60.0) -> None:
    """Wait briefly for a just-stopped Host listener to leave the port."""
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            require_free_port(port)
            return
        except NativeEnvironmentError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.25)


def verify_installed_plugin(installed: Path, archive: Path) -> None:
    """Read the supplied client cache without changing it; compare public ZIP files."""
    with zipfile.ZipFile(archive) as package:
        for item in package.infolist():
            if item.is_dir():
                continue
            target = installed / item.filename
            if target.is_symlink() or not target.is_file() or target.read_bytes() != package.read(item):
                raise ValueError("installed plugin differs from release ZIP; update the plugin and reload before acceptance")


def repository_url_path(url: str, base_url: str) -> str:
    """The remote deployment prefix is not a subdirectory of the local repository; mirroring keeps only the relative path."""
    prefix = urlsplit(base_url).path.rstrip("/") + "/"
    path = urlsplit(url).path
    if not path.startswith(prefix):
        raise ValueError("delivery URL is outside its deployment prefix")
    return path[len(prefix):]


@contextmanager
def mirror(repository: Path, channel_path: str, base_url: str = ""):
    """Only transport URLs change in memory; immutable package bytes stay unchanged."""
    channel = json.loads((repository / channel_path).read_text())

    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            if self.path == "/" + channel_path:
                value = json.loads(json.dumps(channel))
                server = cast(ThreadingHTTPServer, self.server)
                origin = f"http://127.0.0.1:{server.server_port}"
                value["bootstrap"]["url"] = origin + "/" + repository_url_path(value["bootstrap"]["url"], base_url)
                for target in value["targets"]:
                    for field in ("manifest_url", "archive_url"):
                        target[field] = origin + "/" + repository_url_path(target[field], base_url)
                body = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                super().do_GET()

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(repository)))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/{channel_path}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def assemble_artifact(artifact: Path, output: Path, expected_target: str) -> None:
    """Assemble the local candidate from the three platform files; never query the online version, publish, or modify the original bytes."""
    receipt = delivery_tools.load_json(artifact / "build-receipt.json")
    product, version = receipt["product"], receipt["version"]
    if product != "live" or receipt["target_id"] != expected_target:
        raise NativeEnvironmentError("platform artifact differs from requested product/target")
    delivery_tools.validate_artifact(artifact, product, version)
    environment = delivery_tools.delivery_environment("production")
    delivery_tools.build(argparse.Namespace(
        product=product, version=version, target_id=expected_target, output=output,
        manifest=artifact / "RUNTIME.json", archive=artifact / "runtime.zip",
        base_url=environment["base_url"], channel=environment["channel"], plugin_mode="release",
        marketplace_name="algorover", marketplace_origin=environment["marketplace_origin"],
        plugin_cachebuster=None, managed_python=None, uv_cache=None, reuse_dashboard_deps=False,
    ))


def isolated_environment(workspace: Path) -> dict[str, str]:
    """Acceptance runs only detached child processes; it must not register or replace the current user's system services."""
    env = {key: value for key, value in os.environ.items()
           if key.upper() in {"SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "LANG", "LC_ALL"}}
    env.update(PATH=str(workspace / "no-system-python"), ALGOROVER_ENV="production", ALGOROVER_SERVICE_MODE="detached",
               ALGOROVER_PLUGIN_STATE_ROOT=str(workspace / "home/plugins"),
               ALGOROVER_LIVE_STATE_ROOT=str(workspace / "live"))
    if os.name != "nt":
        # POSIX sockets are not named after the product state directory, so this acceptance run needs its own IPC root.
        ipc_root = workspace / "xdg-runtime"
        ipc_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        ipc_root.chmod(0o700)
        env["XDG_RUNTIME_DIR"] = str(ipc_root)
    return env


def stop_owned_runtime(node: str, bootstrap: Path, workspace: Path, product: str, env: dict[str, str],
                       *, diagnostics: list[dict[str, object]] | None = None) -> None:
    """Stop this run's Host first, then drain this run's Live tradingd; if one fails, still try to clean up the other."""
    common = ["--product", product, "--environment", "production", "--runtime-home", str(workspace / "home"),
              "--live-state-root", str(workspace / "live")]
    commands = [["stop", *common], ["service", "stop", "--service", "tradingd", *common]]
    errors = []
    for command in commands:
        step: dict[str, object] = {"command": "stop" if command[0] == "stop" else "service stop tradingd"}
        try:
            result = subprocess.run([node, str(bootstrap), *command], capture_output=True, text=True, encoding="utf-8",
                                    env=env, timeout=240, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            step["returncode"] = result.returncode
            if result.returncode:
                errors.append(f"{command[0]}:exit_{result.returncode}")
                # Keep only the stable Bootstrap error code; never write raw stderr, paths or credentials.
                code = re.search(r"AlgoRover bootstrap: ([a-z][a-z0-9_]{0,100})(?:\r?\n|$)", result.stderr or "")
                step["code"] = code[1] if code else "bootstrap_error_unavailable"
        except (OSError, subprocess.TimeoutExpired) as error:
            errors.append(type(error).__name__)
            step["error"] = type(error).__name__
        finally:
            if diagnostics is not None:
                diagnostics.append(step)
    if errors:
        raise RuntimeError(", ".join(errors))


def accept(args: argparse.Namespace, report: dict[str, object]) -> None:
    actual_target = delivery_tools.current_target_id()
    report["target"] = args.expected_target
    if delivery_tools.target_platform(actual_target) != delivery_tools.target_platform(args.expected_target):
        raise NativeEnvironmentError(f"native target required: {args.expected_target}; actual: {actual_target}")
    root = args.delivery_root.resolve(strict=True)
    build = delivery_tools.load_json(root / "build-report.json")
    product = build["product"]
    archive = root / "plugin-artifacts" / f"algorover-{product}-{build['release_version']}.zip"
    candidate_only = getattr(args, "native_candidate", False)
    if candidate_only and args.installed_plugin:
        raise NativeEnvironmentError("native candidate acceptance cannot use an installed client plugin")
    delivery_tools.validate_plugin_release(
        archive, product, native_candidate_target=args.expected_target if candidate_only else None,
    )
    report["scope"] = "native_candidate_only_not_release_readiness" if candidate_only else "reviewed_release"
    channel_path = f"{product}/channels/production.json"
    channel = delivery_tools.load_json(root / "repository" / channel_path)
    os_name, arch = delivery_tools.target_platform(args.expected_target).split("-", 1)
    target = next((item for item in channel["targets"] if (item["os"], item["arch"]) == (os_name, arch)), None)
    if target is None:
        raise NativeEnvironmentError(f"this release has no {os_name}-{arch} Runtime")
    if target["release_version"] != build["release_version"]:
        # A carried platform's Runtime was accepted with the release that built it.
        raise NativeEnvironmentError(f"{os_name}-{arch} keeps Runtime {target['release_version']} from an earlier release; accept it with that release")
    base_url = delivery_tools.load_json(root / "deployment.json")["base_url"]
    manifest_path = root / "repository" / repository_url_path(target["manifest_url"], base_url)
    manifest = delivery_tools.load_json(manifest_path)
    if manifest["payload"]["python"]["abi"] != args.expected_target.rsplit("-", 1)[1]:
        raise NativeEnvironmentError("Runtime ABI differs from requested acceptance target")
    report.update(product=product, version=build["release_version"], runtime_id=target["runtime_id"],
                  plugin_sha256=delivery_tools.digest_file(archive), channel_sha256=delivery_tools.digest_file(root / "repository" / channel_path),
                  transport="isolated HTTP mirror of reviewed release", visual_acceptance="not_run",
                  installed_client="verified" if args.installed_plugin else "isolated ZIP installation")
    if args.installed_plugin:
        verify_installed_plugin(args.installed_plugin.resolve(strict=True), archive)
    node = shutil.which("node")
    if node is None:
        raise NativeEnvironmentError("Node.js is required by the plugin")
    node_path: str = node
    port = 9797
    require_free_port(port)
    workspace = Path(tempfile.mkdtemp(prefix="algorover-native-"))
    home = workspace / "home"
    plugin = workspace / "plugin"
    cleanup_ok = False
    env = isolated_environment(workspace)
    try:
        with zipfile.ZipFile(archive) as package:
            package.extractall(plugin)  # validate_plugin_release already audited this ZIP.
        verify_installed_plugin(plugin, archive)
        resolver = (args.installed_plugin.resolve() if args.installed_plugin else plugin) / "resolver.mjs"
        with mirror(root / "repository", channel_path, base_url) as channel_url:
            env["ALGOROVER_CHANNEL_URL"] = channel_url
            previous_pid = None
            for tool in ("algorover_runtime_status", "algorover_runtime_start", "algorover_runtime_start", "algorover_runtime_repair", "algorover_runtime_status"):
                started = time.monotonic()
                report["active_step"] = tool
                request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {}}}
                result = subprocess.run([node_path, str(resolver), product], input=json.dumps(request) + "\n", text=True,
                                        capture_output=True, encoding="utf-8", env=env, timeout=1260, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
                messages = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
                reply = next((item for item in messages if item.get("id") == 1), {})
                status = reply.get("result", {}).get("structuredContent", {})
                expected_state = "not_installed" if not report["steps"] else "ready"
                report["steps"].append({"tool": tool, "duration_seconds": time.monotonic() - started, "state": status.get("state"), "code": status.get("message")})
                if result.returncode != 0 or reply.get("error") or reply.get("result", {}).get("isError") or status.get("state") != expected_state:
                    raise ValueError(f"{tool} failed: {status.get('message') or reply.get('error', {}).get('message') or 'invalid_lifecycle_result'}")
                if expected_state == "ready":
                    pid = delivery_tools.load_json(home / "runtime/host.lock")["pid"]
                    if tool == "algorover_runtime_repair" and pid == previous_pid:
                        raise ValueError("repair did not restart the Host")
                    if tool == "algorover_runtime_start" and previous_pid is not None and pid != previous_pid:
                        raise ValueError("repeated startup did not reuse the Host")
                    previous_pid = pid
                    if status.get("runtime_id") != target["runtime_id"] or status.get("runtime_version") != build["release_version"] or not status.get("connection_ready"):
                        raise ValueError("installed Runtime identity differs from release")
                    opener = build_opener(ProxyHandler({}))
                    # Identity is checked by the authenticated MCP result above; the browser health endpoint only proves the page service is available.
                    with opener.open(f"http://127.0.0.1:{port}/app/api/health", timeout=5) as response:
                        if json.load(response).get("ok") is not True:
                            raise ValueError("Dashboard health is unavailable")
                    with opener.open(f"http://127.0.0.1:{port}/", timeout=5) as response:
                        if b"<html" not in response.read(1024 * 1024).lower():
                            raise ValueError("Dashboard HTML is unavailable")
                print(json.dumps(report["steps"][-1]), flush=True)
                report["active_step"] = None
            if args.visual_hold_seconds:
                print(f"Dashboard ready at http://127.0.0.1:{port}; observe console windows and page during the bounded hold.", flush=True)
                time.sleep(args.visual_hold_seconds)
    finally:
        bootstrap = (args.installed_plugin.resolve() if args.installed_plugin else plugin) / "bootstrap.mjs"
        cleanup_steps: list[dict[str, object]] = []
        report["cleanup_steps"] = cleanup_steps
        try:
            if (home / "runtime/current.json").exists() and bootstrap.is_file():
                stop_owned_runtime(node_path, bootstrap, workspace, product, env, diagnostics=cleanup_steps)
                wait_for_free_port(port)
                cleanup_ok = True
            else:
                cleanup_ok = not (home / "runtime/host.lock").exists()
        except (OSError, subprocess.TimeoutExpired, RuntimeError) as error:
            cleanup_ok = False
            report["cleanup_error"] = type(error).__name__
        diagnostic_root = home / "runtime/logs"
        report["startup_diagnostics"] = []
        for path in diagnostic_root.glob("dashboard-*-startup.json"):
            try:
                report["startup_diagnostics"].append(json.loads(path.read_text()))
            except (OSError, ValueError):
                report["diagnostic_read_error"] = "startup_diagnostic_unavailable"
        report["cleanup"] = "passed" if cleanup_ok else "failed"
        if cleanup_ok:
            shutil.rmtree(workspace)
        else:
            report["retained_workspace"] = str(workspace)
            # The launching terminal and the persisted report use the same redacted evidence, so more than the outer RuntimeError is left.
            print(json.dumps({"cleanup": "failed", "cleanup_steps": cleanup_steps,
                              "cleanup_error": report.get("cleanup_error")}), flush=True)
            raise ValueError("native cleanup failed; retained task workspace for recovery")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--delivery-root", type=Path)
    source.add_argument("--artifact-root", type=Path, help="platform RUNTIME.json/runtime.zip/build-receipt.json directory; native candidate only")
    parser.add_argument("--expected-target", default="windows-amd64-cp312")
    parser.add_argument("--native-candidate", action="store_true", help="accept one local native candidate; does not satisfy the multi-platform publication gate")
    parser.add_argument("--installed-plugin", type=Path, help="read-only verification and execution of the updated client cache")
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--visual-hold-seconds", type=int, default=0, choices=range(0, 301))
    args = parser.parse_args()
    if args.artifact_root and args.installed_plugin:
        parser.error("--artifact-root cannot operate an installed client plugin")
    started = time.monotonic()
    report: dict[str, object] = {"schema": "algorover-native-startup-acceptance-v1", "started_at": datetime.now(timezone.utc).isoformat(), "steps": [], "status": "failed"}
    try:
        if args.artifact_root:
            # The candidate deliverables exist only in this run's temporary directory; neither existing artifacts nor the user's installation are overwritten.
            with tempfile.TemporaryDirectory(prefix="algorover-native-delivery-") as temporary:
                args.delivery_root = Path(temporary)
                args.native_candidate = True
                assemble_artifact(args.artifact_root.resolve(strict=True), args.delivery_root, args.expected_target)
                accept(args, report)
        else:
            accept(args, report)
        report["status"] = "passed"
    except NativeEnvironmentError as error:
        report.update(status="blocked", error=str(error))
    except (Exception, SystemExit) as error:
        report["error"] = str(error)
    finally:
        report.update(finished_at=datetime.now(timezone.utc).isoformat(), duration_seconds=time.monotonic() - started)
        delivery_tools.atomic_json(args.report.resolve(), report)
    print(json.dumps({"status": report["status"], "report": str(args.report.resolve())}), flush=True)
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
