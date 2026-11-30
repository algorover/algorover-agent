"""Trading service control from outside the service (docs/architecture/design/11 sections 1.3, 3).

Run as ``python -m algorover.tradingd --environment <env> --status | --drain [--hold-upgrade]
| --resume-after-upgrade [--wait <seconds>]`` by the service manager (``ExecStop``) and by
bootstrap, which does not speak the trading protocol itself. Each command prints one JSON
object on stdout.
"""

from __future__ import annotations

from pathlib import Path
import time
from typing import Any

from algorover_core.trading.accounts import service_directory
from algorover_core.trading.endpoints import read_auth_token, supervisor_address, transport_family
from algorover_core.trading.locks import FileLock
from algorover_core.trading.protocol import ProtocolError
from algorover_core.trading.transport import TradingClient

from algorover.tradingd.supervisor import _key

STATUS_SCHEMA = "algorover-tradingd-status-v1"
CONTROL_SCHEMA = "algorover-tradingd-control-v1"


def _client(state_root: Path, environment: str, runtime_id: str, name: str) -> TradingClient:
    return TradingClient(supervisor_address(environment, state_root), transport_family(), read_auth_token(state_root),
                         environment=environment, client_name=name, runtime_id=runtime_id)


def _service_status(state_root: Path, environment: str, runtime_id: str) -> dict[str, Any] | None:
    try:
        client = _client(state_root, environment, runtime_id, "tradingd-control")
    except (FileNotFoundError, PermissionError):
        return None  # never started: no auth token yet
    try:
        return client.request("service.status", timeout=10)
    except ProtocolError:
        return None
    finally:
        client.close()


def status(state_root: Path, environment: str, runtime_id: str) -> dict[str, Any]:
    """Whether the service runs and whether any trading account has unfinished work (04 section 2.3)."""
    value = _service_status(state_root, environment, runtime_id)
    if value is None:
        return {"schema": STATUS_SCHEMA, "running": False, "state": None, "work_open": False,
                "upgrade_pending": None, "engines": []}
    return {"schema": STATUS_SCHEMA, "running": True, "state": value["state"], "work_open": value["work_open"],
            "upgrade_pending": value["upgrade_pending"],
            "engines": [{"trading_account_key": engine["trading_account_key"], "process": engine["process"],
                         "engine": (engine.get("engine") or {}).get("state"),
                         "reason": ((engine.get("engine") or {}).get("reason") or {}).get("code")}
                        for engine in value["engines"]]}


def drain(state_root: Path, environment: str, runtime_id: str, *, hold_upgrade: bool = False,
          timeout: float = 150.0) -> dict[str, Any]:
    """Drain the running service and wait until the supervisor has exited.

    With ``hold_upgrade`` the engines stay parked after the next start until
    ``resume_after_upgrade`` (the upgrade's readiness gate, 11 section 3 steps 4-8).
    """
    try:
        client = _client(state_root, environment, runtime_id, "tradingd-stop")
    except (FileNotFoundError, PermissionError):
        return {"schema": CONTROL_SCHEMA, "result": "not_running"}
    try:
        client.request("service.drain", arguments={"hold": "upgrade"} if hold_upgrade else {},
                       idempotency_key=_key(), timeout=10)
    except ProtocolError:
        return {"schema": CONTROL_SCHEMA, "result": "not_running"}
    finally:
        client.close()
    lock = FileLock(service_directory(state_root) / "supervisor.lock")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if lock.acquire():
            lock.release()
            return {"schema": CONTROL_SCHEMA, "result": "drained"}
        time.sleep(0.5)
    return {"schema": CONTROL_SCHEMA, "result": "failed", "error": {"code": "trading_service_drain_timeout"}}


def resume_after_upgrade(state_root: Path, environment: str, runtime_id: str, *, wait: float = 300.0,
                         poll: float = 1.0) -> dict[str, Any]:
    """Release the upgrade hold once every engine has opened (and migrated) its journal.

    Ready means: the service runs and every engine process runs and reports
    ``standby(upgrade_pending)``. A failed or unresponsive engine keeps the hold, so
    trading stays paused on the new version until it is repaired (11 section 3).
    """
    deadline = time.monotonic() + wait
    blocking: dict[str, Any] | None = {"code": "trading_service_unavailable"}
    while True:
        value = status(state_root, environment, runtime_id)
        if value["running"] and value["state"] == "running":
            if not value["upgrade_pending"]:
                return {"schema": CONTROL_SCHEMA, "result": "not_held"}
            blocking = _not_ready(value["engines"])
            if blocking is None:
                break
            if blocking["code"] in {"engine_failed", "engine_crash_loop", "engine_unresponsive"}:
                return {"schema": CONTROL_SCHEMA, "result": "failed", "error": blocking}
        if time.monotonic() >= deadline:
            return {"schema": CONTROL_SCHEMA, "result": "failed", "error": {**blocking, "timed_out": True}}
        time.sleep(poll)
    client = _client(state_root, environment, runtime_id, "tradingd-control")
    try:
        client.request("service.resume_after_upgrade", idempotency_key=_key(), timeout=10)
    finally:
        client.close()
    return {"schema": CONTROL_SCHEMA, "result": "resumed"}


def _not_ready(engines: list[dict[str, Any]]) -> dict[str, Any] | None:
    for engine in engines:
        key = engine["trading_account_key"]
        if engine["process"] == "crash_loop":
            return {"code": "engine_crash_loop", "trading_account_key": key}
        if engine["process"] == "unresponsive":
            return {"code": "engine_unresponsive", "trading_account_key": key}
        if engine["engine"] == "failed":
            return {"code": "engine_failed", "trading_account_key": key, "reason": engine["reason"]}
        if engine["process"] != "running" or (engine["engine"], engine["reason"]) != ("standby", "upgrade_pending"):
            return {"code": "engine_not_ready", "trading_account_key": key}
    return None
