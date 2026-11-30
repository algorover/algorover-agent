#!/usr/bin/env python3
"""Stop the local Live runtime left by ./build.sh local.

The installed bootstrap is asked to drain the trading service and stop the Host.
``--force`` is only the fallback: after that request fails, trading processes are
ended by their command line, then any Host that still ignores /host/stop.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[2]
BOOTSTRAP = ROOT / "apps" / "algorover-bootstrap" / "bootstrap.mjs"
ROLE_MARKERS = (
    "-m algorover_runtime_host.host_main",
    "-m algorover_worker.worker_main",
    "-m algorover.tradingd",
    "-m algorover.trading_engine",
    "algorover.dashboard.http import",
)
INHIBIT_MARKER = "AlgoRover trading is running"
USER_UNITS = ("algorover-local-host-live.service", "algorover-local-tradingd.service")


def matching_pids(entries: list[tuple[int, str]], runtime_home: Path) -> list[int]:
    """Return this user's runtime processes for one installed home, and the trading sleep inhibitor."""
    home = str(runtime_home)
    selected: list[int] = []
    for pid, command in entries:
        if pid == os.getpid():
            continue
        if INHIBIT_MARKER in command:
            selected.append(pid)
            continue
        if home in command and any(marker in command for marker in ROLE_MARKERS):
            selected.append(pid)
    return selected


def list_processes() -> list[tuple[int, str]]:
    if os.name == "nt":
        completed = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "Get-CimInstance Win32_Process | ForEach-Object { '{0}`t{1}' -f $_.ProcessId, $_.CommandLine }"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
        )
        if completed.returncode != 0:
            raise SystemExit(completed.stderr.strip() or "Could not list local runtime processes")
        entries: list[tuple[int, str]] = []
        for line in completed.stdout.splitlines():
            pid_text, separator, command = line.partition("\t")
            if separator and pid_text.strip().isdigit():
                entries.append((int(pid_text.strip()), command))
        return entries
    completed = subprocess.run(
        ["/bin/ps", "-u", str(os.getuid()), "-o", "pid=,command="],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5, check=False,
    )
    if completed.returncode != 0:
        raise SystemExit(completed.stderr.strip() or "Could not list local runtime processes")
    entries = []
    for line in completed.stdout.splitlines():
        pid_text, separator, command = line.strip().partition(" ")
        if separator and pid_text.isdigit():
            entries.append((int(pid_text), command.strip()))
    return entries


def _runtime_home() -> Path:
    sys.path.insert(0, str(ROOT / "packaging"))
    from local_runtime_home import local_runtime_home

    return local_runtime_home("live", ROOT / ".local" / "algorover-delivery" / "live")


def _bootstrap(runtime_home: Path, *args: str, timeout: float) -> bool:
    command = [
        shutil.which("node") or "node", str(BOOTSTRAP), *args,
        "--product", "live", "--environment", "local", "--runtime-home", str(runtime_home),
        "--live-state-root", str(ROOT / ".local" / "algorover" / "local" / "state" / "live"),
        "--marketplace-origin", "http://127.0.0.1:18080",
    ]
    completed = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False,
        env={**os.environ, "ALGOROVER_ENV": "local", "ALGOROVER_LIVE_DASHBOARD_PORT": "19797"},
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        if detail:
            print(detail, file=sys.stderr)
        return False
    return True


def _end(pids: list[int]) -> None:
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            continue
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and any(_alive(pid) for pid in pids):
        time.sleep(0.1)
    for pid in pids:
        if _alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                continue
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and any(_alive(pid) for pid in pids):
        time.sleep(0.1)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _stop_user_units(units: tuple[str, ...]) -> None:
    if shutil.which("systemctl") is None:
        return
    try:
        subprocess.run(["systemctl", "--user", "stop", *units], timeout=20, check=False)
    except subprocess.TimeoutExpired:
        return


def stop_runtime(*, force: bool) -> bool:
    runtime_home = _runtime_home()
    if not runtime_home.is_dir():
        print("live: no local runtime to stop")
        return True
    print("live: requesting a safe stop")
    trading_args = ["service", "stop", "--service", "tradingd"]
    if force:
        trading_args += ["--force", "yes"]
    trading_stopped = _bootstrap(runtime_home, *trading_args, timeout=300)
    host_stopped = _bootstrap(runtime_home, "stop", timeout=30)
    if trading_stopped and host_stopped:
        print("live: stopped")
        return True
    if not force:
        print(
            "live: safe stop failed. Re-run with --force to end the remaining processes.",
            file=sys.stderr,
        )
        return False
    print("live: safe stop failed; ending the remaining processes")
    for _ in range(2):
        pids = matching_pids(list_processes(), runtime_home)
        if pids:
            _end(pids)
        _stop_user_units(USER_UNITS)
    remaining = matching_pids(list_processes(), runtime_home)
    if remaining:
        print(f"live: processes still running: {remaining}", file=sys.stderr)
        return False
    print("live: forced stop completed")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stop the local Live runtime.")
    parser.add_argument("--force", action="store_true", help="end processes that do not exit after a safe stop")
    args = parser.parse_args(argv)
    if not BOOTSTRAP.is_file():
        raise SystemExit(f"Bootstrap is missing: {BOOTSTRAP}")
    return 0 if stop_runtime(force=args.force) else 1


if __name__ == "__main__":
    raise SystemExit(main())
