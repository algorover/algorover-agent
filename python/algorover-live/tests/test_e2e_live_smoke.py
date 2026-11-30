"""End-to-end smoke test of the Live product as the browser page uses it.

Real processes and real code on every seam the unit tests stub out:

    page HTTP calls -> Runtime Host (host_main, browser gateway, product services)
                    -> task subprocesses (install, backtest with Nautilus)
                    -> trading service (supervisor + account engine with the real
                       EnginePreparer and a Nautilus node)

Only the outside world is replaced: the Marketplace by ``support.fake_marketplace``
(on the fixed Local origin 127.0.0.1:18080 the Host insists on), the exchange by the
simulated venue, and market data by a synthetic catalog. Nothing is registered with a
service manager.

    pytest_live.sh test_e2e_live_smoke
"""

from __future__ import annotations

import http.client
import importlib.util
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any
import unittest
from urllib.parse import urlsplit
import zipfile

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
MARKETPLACE_PORT = 18080
SLUG, VERSION, NAME = "e2e-trend", "1.0.0", "e2e_trend"


def _nautilus_available() -> bool:
    return importlib.util.find_spec("nautilus_trader") is not None


def _port_free(port: int) -> bool:
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


class Failure(AssertionError):
    pass


@unittest.skipUnless(sys.platform.startswith("linux"), "the smoke test runs the Linux process layout")
@unittest.skipUnless(_nautilus_available(), "nautilus_trader is required")
class LiveEndToEndSmokeTest(unittest.TestCase):
    def setUp(self) -> None:
        if not _port_free(MARKETPLACE_PORT):
            self.skipTest(f"port {MARKETPLACE_PORT} (Local Marketplace origin) is in use")
        if os.environ.get("ALGOROVER_E2E_KEEP") == "1":  # keep the directory to inspect a failure
            self.root = Path(tempfile.mkdtemp(prefix="ep-e2e-"))
        else:
            temporary = tempfile.TemporaryDirectory(prefix="ep-e2e-")
            self.addCleanup(temporary.cleanup)
            self.root = Path(temporary.name)
        for name in ("run", "home", "logs"):
            (self.root / name).mkdir()
        self.runtime_state = self.root / "runtime-live"
        self.plugin_state = self.runtime_state / "plugins"
        self.live_state = self.root / "state" / "live"
        for path in (self.plugin_state, self.live_state):
            path.mkdir(parents=True)
        python_path = [str(HERE), os.environ.get("PYTHONPATH", "")]
        self.env = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join(item for item in python_path if item),
            "HOME": str(self.root / "home"),
            "XDG_RUNTIME_DIR": str(self.root / "run"),
            "ALGOROVER_SERVICE_MODE": "detached",
            "ALGOROVER_PROXY_MODE": "direct",
            "MPLCONFIGDIR": str(self.root / "mpl"),
        }
        for name in ("ALGOROVER_HOME", "ALGOROVER_ACCOUNT_KEY", "ALGOROVER_SKIP_AUTH", "ALGOROVER_RUNTIME_ROOT",
                     "ALGOROVER_RUNTIME_PROFILE", "ALGOROVER_PLUGIN_STATE_ROOT", "SUPER_ADMIN_TOKEN"):
            self.env.pop(name, None)
        self.processes: list[subprocess.Popen] = []
        self.addCleanup(self._stop_processes)

    def _spawn(self, name: str, command: list[str], env: dict[str, str]) -> subprocess.Popen:
        log = open(self.root / "logs" / f"{name}.log", "ab")
        try:
            process = subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT, cwd=self.root,
                                       start_new_session=True)
        finally:
            log.close()
        self.processes.append(process)
        return process

    def _stop_processes(self) -> None:
        for process in reversed(self.processes):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(60)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(10)
        # Engines run in their own sessions; stop any left behind.
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit():
                try:
                    command = (entry / "cmdline").read_bytes().decode(errors="replace")
                except OSError:
                    continue
                if "sim_engine.py" in command and str(self.root) in (entry / "environ").read_bytes().decode(errors="replace"):
                    try:
                        os.kill(int(entry.name), 9)
                    except OSError:
                        pass

    def logs(self) -> str:
        parts = []
        for path in sorted({*self.root.glob("logs/*.log"), *self.root.rglob("*.log")}):
            text = path.read_text(errors="replace")
            parts.append(f"===== {path.relative_to(self.root)}\n{text[-6000:]}")
        return "\n".join(parts)

    def fail_with_logs(self, message: str) -> None:
        raise Failure(f"{message}\n{self.logs()}")

    def wait_for(self, predicate, timeout: float, what: str, interval: float = 0.5):
        deadline = time.monotonic() + timeout
        last: Any = None
        while time.monotonic() < deadline:
            last = predicate()
            if last:
                return last
            time.sleep(interval)
        self.fail_with_logs(f"timed out waiting for {what}; last value: {json.dumps(last, default=str)[:2000]}")

    def install_runtime(self) -> str:
        """A minimal installed Runtime: the Host verifies its manifest and file inventory;
        the product code itself comes from the repository sources."""
        from algorover_core.contracts.runtime_manifest import (
            ArchiveFormat, CapabilityAvailability, PythonRuntime, RuntimeComponent, RuntimeProfile,
            RuntimeTarget,
        )
        from algorover_runtime_host.release import RuntimePlatform
        from algorover_runtime_host.release.builder import RuntimeArchiveBuilder, RuntimeBuildInput

        source = self.root / "runtime-source"
        python = source / "runtime" / "python" / "bin" / "python3"
        python.parent.mkdir(parents=True)
        python.write_text("#!/bin/sh\nexit 0\n")
        python.chmod(0o755)
        (source / "SBOM.spdx.json").write_text(json.dumps({"spdxVersion": "SPDX-2.3", "name": "e2e"}))
        platform = RuntimePlatform.current()
        build = RuntimeBuildInput(
            release_version="0.0.1",
            target=RuntimeTarget(platform.os, platform.arch, "ubuntu-22.04", "glibc", "2.35", ArchiveFormat.ZIP),
            python=PythonRuntime("cpython", "3.12.14", "cp312", "runtime/python/bin/python3", True, False),
            profiles=(RuntimeProfile.LIVE,),
            components=(RuntimeComponent("algorover-host", "1.0.0", f"sha256:{'a' * 64}"),),
            capabilities={"longbridge": CapabilityAvailability(False, "e2e"), "nautilus": CapabilityAvailability(True, None)},
        )
        result = RuntimeArchiveBuilder().build(source, self.root / "runtime.zip", self.root / "RUNTIME.json", build)
        runtime_id = result.manifest.runtime_id
        release = self.runtime_state / "releases" / runtime_id.removeprefix("sha256:")[:16]
        with zipfile.ZipFile(result.archive_path) as archive:
            archive.extractall(release)
        for info in zipfile.ZipFile(result.archive_path).infolist():
            mode = info.external_attr >> 16
            if mode:
                (release / info.filename).chmod(mode & 0o777)
        shutil.copyfile(result.manifest_path, release / "RUNTIME.json")
        (self.runtime_state / "current.json").write_text(json.dumps(
            {"schema": "algorover-runtime-pointer-v1", "current_runtime_id": runtime_id, "previous_runtime_id": None}))
        return runtime_id

    def start_trading_service(self) -> None:
        from support.sim_venue import SimVenueState

        venue = SimVenueState(self.root / "venue.json")
        venue.reset()
        env = {**self.env, "ALGOROVER_HOME": str(self.live_state), "ALGOROVER_ENV": "local",
               "ALGOROVER_SIM_OBSERVE": str(self.root / "observe.jsonl")}
        self._spawn("tradingd", [sys.executable, "-B", str(HERE / "support" / "sim_tradingd.py"),
                                 "--venue-state", str(venue.path), "--real-preparer"], env)

    def start_host(self, runtime_id: str) -> None:
        process = self._spawn("host", [
            sys.executable, "-B", "-m", "algorover_runtime_host.host_main",
            "--runtime-state-root", str(self.runtime_state), "--runtime-id", runtime_id,
            "--plugin-state-root", str(self.plugin_state),
            "--live-state-root", str(self.live_state),
            "--live-plugin-template", str(REPO / "plugins" / "algorover-live"),
            "--environment", "local", "--marketplace-origin", f"http://127.0.0.1:{MARKETPLACE_PORT}",
            "--live-dashboard-port", "19797",
        ], self.env)

        def ready():
            if process.poll() is not None:
                self.fail_with_logs(f"Host exited with {process.returncode}")
            return "algorover-runtime-host-ready-v1" in (self.root / "logs" / "host.log").read_text(errors="replace")

        self.wait_for(ready, 90, "Host ready")

    def open_page(self, runtime_id: str) -> None:
        """``dashboard.open`` as the assistant (here: the CLI peer) calls it, then the
        page reads the gateway's page token."""
        from algorover_core.peer_client import RuntimePeerClient
        from algorover.runtime_peer_cli import _execute

        client = RuntimePeerClient(self.plugin_state / "peers" / "live.json", "live", expected_runtime_id=runtime_id)
        url = str(_execute(client, "dashboard.open", {})["url"])
        parts = urlsplit(url)
        self.port = parts.port
        self.origin = f"http://127.0.0.1:{self.port}"
        status, body, _headers = self.http("POST", "/app/api/session", {"open": True}, session=False)
        self.assertEqual(status, 200, body)
        self.csrf = body["csrf"]

    def http(self, method: str, path: str, body: dict[str, Any] | None = None, *,
             session: bool = True) -> tuple[int, dict[str, Any], dict[str, str]]:
        headers = {"Host": f"127.0.0.1:{self.port}", "Origin": self.origin, "Content-Type": "application/json"}
        if session:
            headers["X-AlgoRover-CSRF"] = self.csrf
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=180)
        try:
            connection.request(method, path, body=json.dumps(body or {}), headers=headers)
            response = connection.getresponse()
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}, dict(response.getheaders())
        finally:
            connection.close()

    def open_events(self, cursor: dict[str, int]) -> list[dict[str, Any]]:
        """The page's event stream (``/app/api/events``) read on a thread; frames are appended."""
        import threading
        from urllib.parse import quote

        frames: list[dict[str, Any]] = []
        value = quote(",".join(f"{key}:{seq}" for key, seq in cursor.items()))
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=180)
        connection.request("GET", f"/app/api/events?csrf={quote(self.csrf)}&cursor={value}",
                           headers={"Host": f"127.0.0.1:{self.port}", "Origin": self.origin})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.addCleanup(connection.close)

        def read() -> None:
            kind = ""
            try:
                for raw in response:
                    line = raw.decode("utf-8").rstrip("\n")
                    if line.startswith("event: "):
                        kind = line[7:]
                    elif line.startswith("data: "):
                        frames.append({"kind": kind, **json.loads(line[6:])})
            except (OSError, ValueError):
                pass

        threading.Thread(target=read, daemon=True).start()
        return frames

    def op(self, operation: str, arguments: dict[str, Any] | None = None, *, confirm: bool = True) -> Any:
        """``callOperation`` of the page: completed -> output, accepted -> job_ref, a
        confirmation -> confirmed like the user would, anything else -> failure."""
        status, body, _ = self.http("POST", f"/app/api/operations/{operation}", arguments or {})
        if status == 200 and body.get("status") == "confirmation_required" and confirm:
            record = body["confirmation"]
            status, body, _ = self.http("POST", f"/app/api/confirmations/{record['result_ref']}",
                                        {"revision": record["revision"], "binding_id": record["binding_id"]})
        if status != 200:
            self.fail_with_logs(f"{operation}: HTTP {status} {json.dumps(body)}")
        if body.get("status") == "completed":
            return body.get("output")
        if body.get("status") == "accepted":
            return {"job_ref": body["job_ref"]}
        self.fail_with_logs(f"{operation} did not complete: {json.dumps(body)}")

    def job(self, job_ref: str, timeout: float = 300) -> dict[str, Any]:
        def finished():
            value = self.op("job.status.get", {"job_ref": job_ref})
            return value if value["state"] in {"completed", "failed", "cancelled", "unknown"} else None

        value = self.wait_for(finished, timeout, f"job {job_ref}", interval=1.0)
        if value["state"] != "completed":
            self.fail_with_logs(f"job {job_ref} ended {value['state']}: {json.dumps(value)}")
        return value

    @staticmethod
    def key(label: str) -> str:
        return f"{label}-{secrets.token_hex(12)}"

    def test_sign_in_install_backtest_deploy_and_stop(self) -> None:
        from support.fake_marketplace import EMAIL_CODE, FakeMarketplace, strategy_archive
        from support.synthetic_bars import write_catalog

        write_catalog(self.live_state / "catalog", days=40)
        runtime_id = self.install_runtime()
        with FakeMarketplace(slug=SLUG, version=VERSION, archive=strategy_archive(NAME), port=MARKETPLACE_PORT) as market:
            self.start_trading_service()
            self.start_host(runtime_id)
            self.open_page(runtime_id)

            # Sign in (useDashboardAuth: start -> email request -> confirm -> status).
            login = self.op("identity.login.start")
            self.assertTrue(self.op("identity.login.email.request", {"login_id": login["login_id"],
                                                                     "email": "e2e@example.test"})["accepted"])
            self.op("identity.login.email.confirm", {"login_id": login["login_id"], "code": EMAIL_CODE})
            status = self.op("identity.status.get")
            self.assertTrue(status["authenticated"], status)
            account_ref = status["account_ref"]

            # Marketplace page: browse, install through a job.
            page = self.op("catalog.strategy.browse", {"query": "", "venue": "", "locale": "en", "page": 1, "page_size": 15})
            self.assertEqual([item["slug"] for item in page["strategies"]], [SLUG])
            started = self.op("strategy.install", {"strategy_slug": SLUG, "strategy_version": VERSION,
                                                   "idempotency_key": self.key("install")})
            self.job(started["job_ref"])
            installed = self.op("strategy.installed.view", {"locale": "en"})["strategies"]
            strategy = next((item for item in installed if (item.get("marketplace") or {}).get("slug") == SLUG), None)
            self.assertIsNotNone(strategy, installed)

            # Strategy workspace: the saved configuration and its identity.
            workspace = self.op("workspace.configuration.get", {"strategy": strategy["name"], "configuration": "default",
                                                                 "locale": "en", "period_days": None})
            active = workspace["workspace"]["active_configuration"]
            revision, base = active["revision"], active["base_config_sha256"]

            def overrides(period_days):
                projected = self.op("workspace.configuration.get", {"strategy": strategy["name"], "configuration": "default",
                                                                     "locale": "en", "period_days": period_days})
                return {"workspace": {"configuration": "default", "revision": revision, "base_config_sha256": base,
                                      "workspace_digest": projected["workspace_digest"], "period_days": period_days}}

            # Backtest (useDashboardData.startBacktest), then its result.
            backtest_overrides = overrides(30)
            resolved = self.op("strategy.configuration.resolve", {"strategy_slug": SLUG, "strategy_version": VERSION,
                                                                  "preset": "default", "overrides": backtest_overrides})
            started = self.op("backtest.run.start", {
                "strategy_slug": SLUG, "strategy_version": VERSION, "package_digest": resolved["package_digest"],
                "config_schema_digest": resolved["config_schema_digest"], "preset": "default",
                "overrides": backtest_overrides, "idempotency_key": self.key("backtest")})
            finished = self.job(started["job_ref"], timeout=600)
            # The page shows the stage while it runs and 100% once finished (feature parity J1–J2).
            progress = finished["progress"]
            self.assertEqual(progress["completed_units"], progress["total_units"], progress)
            self.assertEqual(progress.get("stage"), "writing_report", progress)
            run_id = (finished.get("result") or {}).get("run_id")
            self.assertTrue(run_id, finished)
            runs = self.op("backtest.result.browse", {"limit": 200})["runs"]
            self.assertIn(run_id, [run.get("run_id") for run in runs])
            detail = self.op("backtest.result.view", {"run_ref": run_id})
            self.assertEqual(detail["run"]["run_id"], run_id)

            # Demo credentials (Credentials page), then deploy (useDashboardData.deploy).
            venues = self.op("credentials.list")["credentials"]
            binance = next(item for item in venues if item["venue"] == "BINANCE")
            fields = binance["modes"]["demo"]
            self.op("credentials.save", {"venue": "BINANCE", "mode": "demo", "values": {
                field["field"]: f"e2e-{field['field']}" for field in fields if field["required"]}})
            deploy_overrides = overrides(None)
            prepared = self.op("trading.instance.prepare", {
                "venue": "BINANCE", "mode": "demo", "strategy_slug": SLUG, "strategy_version": VERSION,
                "preset": "default", "overrides": deploy_overrides, "idempotency_key": self.key("prepare")})
            # A trading command answers {command, result, snapshot_seq}; the page reads
            # result.prepared_ref (the coordinator's page fix for the flat read).
            self.op("trading.instance.start", {"venue": "BINANCE", "mode": "demo", "prepared_ref": prepared["result"]["prepared_ref"],
                                               "idempotency_key": self.key("start")})

            def instance(state: str | None = None):
                snapshot = self.op("trading.state.get", {"venue": "BINANCE", "mode": "demo"})
                items = snapshot.get("instances") or []
                if state is None:
                    return items[0] if items else None
                return next((item for item in items if item["actual"]["state"] == state), None)

            running = self.wait_for(lambda: instance("running"), 180, "a running instance", interval=1.0)
            service = self.op("trading.service.status")
            self.assertIn(account_ref, [engine.get("account_ref") for engine in service["engines"]], service)
            # The page's money view and activity (D53): prices/P&L from the running node, balances
            # from the last reconciliation, recent journal events.
            money = self.wait_for(lambda: (lambda value: value if value["node_running"] and value["account"]["read_at"] else None)(
                self.op("trading.market.get", {"venue": "BINANCE", "mode": "demo"})), 60, "the money view", interval=1.0)
            self.assertIsInstance(money["positions"], list)
            self.assertIsInstance(money["realized_pnl"], list)
            self.assertTrue(money["account"]["rows"], money)
            self.assertIn("instruments", running)
            recent = self.op("trading.events.list", {"venue": "BINANCE", "mode": "demo", "since_seq": 0, "limit": 50})
            self.assertIn("instance.state_changed", {event["type"] for event in recent["events"]})
            actions = running["actual"]["actions"]  # TradingPage renders instance.actual.actions
            stop = next((action for action in actions if action["action"] == "stop"), None)
            self.assertIsNotNone(stop, actions)
            # The page subscribes with the loaded account's cursor; the stop must arrive as an event.
            snapshot = self.op("trading.state.get", {"venue": "BINANCE", "mode": "demo"})
            frames = self.open_events({snapshot["trading_account_key"]: snapshot["seq"]})
            arguments = {name: value for name, value in stop["arguments"].items() if name != "trading_account_key"}
            self.op(stop["operation"], {**arguments, "venue": "BINANCE", "mode": "demo",
                                        "idempotency_key": self.key("stop")})
            self.wait_for(lambda: instance("stopped"), 180, "the stopped instance", interval=1.0)
            self.wait_for(lambda: any(frame.get("event_type") == "instance.state_changed"
                                      and frame["payload"]["actual"]["state"] == "stopped" for frame in list(frames)),
                          30, "the stop relayed on the page's event stream", interval=0.5)

            self.assertEqual(market.unexpected, [], "the product called Marketplace endpoints the fake does not serve")
            self.assertTrue(market.installations, "the installation was not recorded with the Marketplace")


if __name__ == "__main__":
    unittest.main()
