"""Native candidate acceptance without weakening multi-platform publication gates."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
from threading import Thread
import time
from urllib.request import ProxyHandler, build_opener
import zipfile

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "apps/algorover-host/src"), str(ROOT / "python/algorover-core/src")]
_spec = importlib.util.spec_from_file_location("candidate_delivery", ROOT / "packaging/build_delivery.py")
delivery = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(delivery)
from algorover_core.contracts.runtime_manifest import RuntimeProfile
from algorover_runtime_host.plugin_staging import PluginArchiveBuilder


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass


def isolated_environment(workspace: Path) -> dict[str, str]:
    """Isolate the acceptance run's environment and IPC; it must not connect to or stop the current user's Local tradingd."""
    environment = {key: value for key, value in os.environ.items()
                   if key.upper() in {"SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "LANG", "LC_ALL"}}
    environment.update(PATH=str(workspace / "no-system-python"), ALGOROVER_ENV="local", ALGOROVER_SERVICE_MODE="detached",
        ALGOROVER_PLUGIN_STATE_ROOT=str(workspace / "home/plugins"), ALGOROVER_LIVE_STATE_ROOT=str(workspace / "live"),
        ALGOROVER_LIVE_DASHBOARD_PORT="19797")
    if os.name != "nt":
        ipc_root = workspace / "xdg-runtime"
        ipc_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        ipc_root.chmod(0o700)
        environment["XDG_RUNTIME_DIR"] = str(ipc_root)
    return environment


def stop_candidate_command(node: str, bootstrap: Path, command: list[str], environment: dict,
                           report: dict) -> subprocess.CompletedProcess:
    """Stopping the same isolated instance can be safely re-checked; return the last result and keep the evidence of every failure."""
    for attempt in range(3):
        stopped = subprocess.run([node, str(bootstrap), *command], capture_output=True, text=True,
                                 env=environment, timeout=240)
        report.setdefault("cleanup_steps", []).append({"command": command[:4], "attempt": attempt + 1,
            "returncode": stopped.returncode, "stdout": stopped.stdout[-12000:], "stderr": stopped.stderr[-12000:]})
        if stopped.returncode == 0:
            return stopped
        time.sleep(2)
    return stopped


def accept(candidate: Path, report: dict, *, hold_seconds: int = 0, previous_manifest: Path | None = None,
           previous_archive: Path | None = None, previous_bootstrap: Path | None = None) -> None:
    request = delivery.load_json(candidate / "manifest-request.json")
    payload = request["payload"]
    if len(payload["profiles"]) != 1:
        raise ValueError("candidate must contain exactly one product")
    product = payload["profiles"][0]
    version = payload["release_version"]
    expected_platform = f"{payload['target']['os']}-{payload['target']['arch']}"
    if delivery.TARGET_IDS[delivery.current_target_id()] != expected_platform:
        raise ValueError("candidate requires its native platform")
    archive = Path(request["archive_path"]).resolve(strict=True)
    if archive.parent != candidate.resolve():
        raise ValueError("candidate archive must belong to the supplied build")
    manifest = delivery.functional_manifest({"payload": payload}, version)
    if delivery.digest_file(archive) != payload["archive_sha256"]:
        raise ValueError("candidate archive digest differs")
    node = shutil.which("node")
    if node is None:
        raise ValueError("Node is required by the plugin")
    port = 19797
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("127.0.0.1", port))  # Never stop or replace an existing user's listener.
    workspace = Path(tempfile.mkdtemp(prefix="acceptance-", dir=candidate.parent)).resolve()
    repository, plugin, home = workspace / "repository", workspace / "plugin", workspace / "home"
    installed = workspace / "installed"
    server = thread = None
    environment = {}
    report["workspace"] = str(workspace)
    bootstrap_common = ["--product", product, "--environment", "local", "--runtime-home", str(home),
                        "--live-state-root", str(workspace / "live"), "--marketplace-origin", "http://127.0.0.1:18080"]
    try:
        directory = repository / product / "releases" / version / expected_platform
        directory.mkdir(parents=True)
        shutil.copyfile(archive, directory / "runtime.zip")
        delivery.atomic_json(directory / "RUNTIME.json", manifest)
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(repository)))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        channel = f"http://127.0.0.1:{server.server_port}/{product}/channels/local.json"
        # No channel file is served: a successful start proves fixed-release resolution.
        delivery._versioning.stage_plugin(
            ROOT / "plugins" / f"algorover-{product}", plugin, product=product, version=version,
            channel_url=channel, marketplace_origin="http://127.0.0.1:18080",
            environment="local", plugin_name="algorover-local",
            mcp_server=f"algorover-{product}-local", mcp_environment={
                "ALGOROVER_ENV": "local", "ALGOROVER_PLUGIN_STATE_ROOT": str(home / "plugins"),
                "ALGOROVER_LIVE_STATE_ROOT": str(workspace / "live"),
                "ALGOROVER_LIVE_DASHBOARD_PORT": "19797",
                "ALGOROVER_MARKETPLACE_ORIGIN": "http://127.0.0.1:18080",
            },
            runtime_bindings=[{"os": manifest["payload"]["target"]["os"], "arch": manifest["payload"]["target"]["arch"],
                               "release_version": version, "runtime_id": manifest["runtime_id"]}],
        )
        package = PluginArchiveBuilder().build(plugin, workspace / "plugin.zip", RuntimeProfile(product))
        installed = workspace / "installed"
        with zipfile.ZipFile(package.archive_path) as zipped:
            zipped.extractall(installed)
        environment = isolated_environment(workspace)
        report.update(product=product, runtime_id=manifest["runtime_id"], version=version,
                      target=expected_platform, workspace=str(workspace), publication_acceptance=False,
                      plugin_sha256=package.archive_sha256, steps=[])
        previous_pid = None
        if previous_manifest is not None:
            if previous_archive is None or previous_bootstrap is None:
                raise ValueError("previous installation requires manifest, archive and baseline Bootstrap")
            old = delivery.load_json(previous_manifest)
            previous_args = [node, str(previous_bootstrap), "install-start", "--product", product,
                "--environment", "local", "--runtime-home", str(home), "--manifest", str(previous_manifest),
                "--archive", str(previous_archive), "--live-state-root", str(workspace / "live"),
                "--marketplace-origin", "http://127.0.0.1:18080"]
            old_started = time.monotonic()
            previous = subprocess.run(previous_args, capture_output=True, text=True, env=environment, timeout=300)
            (workspace / "previous-install.log").write_text(previous.stderr, encoding="utf-8")
            if previous.returncode:
                raise ValueError("previous installation failed: " + previous.stderr[-2000:])
            if not (home / "plugins/connections" / f"{product}.json").is_file():
                raise ValueError("previous Host did not register its connection")
            report["previous"] = {"version": old["payload"]["release_version"], "runtime_id": old["runtime_id"],
                                  "seconds": time.monotonic() - old_started, "pid": delivery.load_json(home / "runtime/host.lock")["pid"]}
            print(json.dumps({"previous_installation": report["previous"]}), flush=True)
        # Trading acceptance (service, engines, recovery) is part of the v2 service checks
        # (docs/architecture/design/15); the retired process-job probes are gone with the job store.
        operations = ["algorover_runtime_status", "algorover_runtime_start",
                      "algorover_runtime_start", "algorover_runtime_repair", "algorover_runtime_status"]
        for tool in operations:
            started = time.monotonic()
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {}}}
            completed = subprocess.run([node, str(installed / "resolver.mjs"), product], input=json.dumps(body) + "\n",
                                       capture_output=True, text=True, encoding="utf-8", timeout=300, env=environment)
            if completed.returncode:
                raise ValueError("candidate resolver exited: " + completed.stderr[-2000:])
            response = next(json.loads(line) for line in completed.stdout.splitlines() if json.loads(line).get("id") == 1)
            value = response.get("result", {}).get("structuredContent", {})
            expected = ("update_required" if previous_manifest is not None else "not_installed") if not report["steps"] else "ready"
            if value.get("state") != expected:
                # Keep the failure and the read-only diagnostics before cleaning the isolated workspace; the outer state must not hide the Bootstrap root cause.
                report["failed_step"] = {"tool": tool, "response": response,
                                         "stderr": completed.stderr[-12000:]}
                diagnosis = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                             "params": {"name": "algorover_runtime_diagnose", "arguments": {}}}
                diagnosed = subprocess.run([node, str(installed / "resolver.mjs"), product],
                    input=json.dumps(diagnosis) + "\n", capture_output=True, text=True,
                    encoding="utf-8", timeout=90, env=environment)
                report["failure_diagnosis"] = {"returncode": diagnosed.returncode,
                    "stdout": diagnosed.stdout[-24000:], "stderr": diagnosed.stderr[-12000:]}
                raise ValueError(f"{tool}: {value.get('message') or response.get('error')}")
            if expected == "ready":
                owner = delivery.load_json(home / "runtime/host.lock")
                if tool == "algorover_runtime_repair" and owner["pid"] == previous_pid:
                    raise ValueError("repair did not replace the Host")
                if tool == "algorover_runtime_start" and previous_pid is not None and owner["pid"] != previous_pid:
                    raise ValueError("repeated start did not reuse the Host")
                if previous_pid is None and "previous" in report and owner["pid"] == report["previous"]["pid"]:
                    raise ValueError("upgrade reused the previous Host")
                previous_pid = owner["pid"]
                # The Host serves the product page itself; the resolver already verified
                # the Runtime ID of the Host that answered.
                opener = build_opener(ProxyHandler({}))
                with opener.open(f"http://127.0.0.1:{port}/app/api/health", timeout=5) as result:
                    if json.load(result) != {"ok": True}:
                        raise ValueError("Host page is not healthy")
                with opener.open(f"http://127.0.0.1:{port}/", timeout=5) as result:
                    if b"<html" not in result.read(1024 * 1024).lower():
                        raise ValueError("Dashboard HTML is unavailable")
                service = subprocess.run([node, str(installed / "bootstrap.mjs"), "service", "status", "--service", "tradingd",
                                          *bootstrap_common], capture_output=True, text=True, env=environment, timeout=60)
                if service.returncode or not json.loads(service.stdout).get("service", {}).get("tradingd", {}).get("running"):
                    raise ValueError("trading service is not running: " + (service.stderr or service.stdout)[-2000:])
            report["steps"].append({"tool": tool, "seconds": time.monotonic() - started, "state": value.get("state", "inspected")})
            print(json.dumps(report["steps"][-1]), flush=True)
        if hold_seconds:
            print(f"Candidate Dashboard: http://127.0.0.1:{port}; bounded visual hold {hold_seconds}s", flush=True)
            time.sleep(hold_seconds)
    finally:
        primary_error = sys.exc_info()[1]
        if primary_error is not None:
            report["primary_error"] = str(primary_error)
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(2)
        needs_stop = (home / "runtime/current.json").exists() or (home / "plugins/connections" / f"{product}.json").exists()
        if needs_stop:
            commands = [["stop", *bootstrap_common], ["service", "stop", "--service", "tradingd", *bootstrap_common]]
            for command in commands:
                # After accepting the exit the Host may still be reaping threads; stopping the same isolated instance can be safely re-checked, and a live process's directory must not be deleted by mistake.
                stopped = stop_candidate_command(node, installed / "bootstrap.mjs", command, environment, report)
                if stopped.returncode:
                    report["cleanup"] = "failed"
                    raise ValueError("candidate cleanup failed; retained " + str(workspace))
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", port))
        shutil.rmtree(workspace)
        report["cleanup"] = "passed"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--previous-manifest", type=Path)
    parser.add_argument("--previous-archive", type=Path)
    parser.add_argument("--previous-bootstrap", type=Path)
    parser.add_argument("--visual-hold-seconds", type=int, default=0, choices=range(0, 121))
    args = parser.parse_args()
    report = {"schema": "algorover-native-candidate-acceptance-v1", "started_at": datetime.now(timezone.utc).isoformat(), "status": "failed"}
    started = time.monotonic()
    try:
        accept(args.candidate.resolve(strict=True), report, hold_seconds=args.visual_hold_seconds,
               previous_manifest=args.previous_manifest.resolve() if args.previous_manifest else None,
               previous_archive=args.previous_archive.resolve() if args.previous_archive else None,
               previous_bootstrap=args.previous_bootstrap.resolve() if args.previous_bootstrap else None)
        report["status"] = "passed"
    except (Exception, SystemExit) as error:
        report["error"] = str(error)
    finally:
        report.update(finished_at=datetime.now(timezone.utc).isoformat(), seconds=time.monotonic() - started)
        delivery.atomic_json(args.report.resolve(), report)
    print(json.dumps({"status": report["status"], "report": str(args.report.resolve())}))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
