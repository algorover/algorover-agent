"""``trading.service.start`` / ``trading.service.restart`` (docs/architecture/design/11 section 1.3; D43).

Starting, stopping and force-stopping the trading service belong to bootstrap and the
user-level service manager. Bootstrap records the exact commands in
``<runtime state root>/services.json`` on every start; the Host only runs the recorded
command and never builds one itself.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import subprocess
from typing import Any

from algorover_runtime_host.application.service import BindingFailure, BindingResult
from algorover_runtime_host.contracts.operation import EffectCertainty, RecoveryDirective

LOGGER = logging.getLogger("algorover_runtime_host.service_control")
SERVICES_SCHEMA = "algorover-services-v1"
# Restart drains first (the trading service allows engines 150 seconds), then starts.
CONTROL_TIMEOUT = 240.0
_ACTIONS = {"trading.service.start": "start_tradingd", "trading.service.restart": "restart_tradingd"}
_BOOTSTRAP_CODE = re.compile(r"^AlgoRover bootstrap: ([a-z0-9_]{1,100})$", re.MULTILINE)
# What bootstrap needs from the Host's environment. The launcher pinned the proxy, socket
# root, port and service-mode variables; bootstrap rewrites the launcher from them, so they
# must pass through unchanged (apps/algorover-bootstrap/services.mjs CAPTURED).
_ENVIRONMENT = ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP",
                "PATH", "USERNAME", "USERDOMAIN", "DBUS_SESSION_BUS_ADDRESS",
                "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "ALGOROVER_PROXY_URL", "ALGOROVER_PROXY_MODE",
                "XDG_RUNTIME_DIR", "TMPDIR", "LANG", "LC_ALL", "ALGOROVER_LIVE_DASHBOARD_PORT",
                "ALGOROVER_SERVICE_MODE", "ALGOROVER_RUNTIME_PLACEMENT")


def service_control_bindings(runtime_state_root: Path) -> dict:
    from algorover_core.contracts.runtime_manifest import RuntimeProfile

    services = runtime_state_root / "services.json"
    return {(RuntimeProfile.LIVE, binding): TradingServiceControlBinding(binding, services) for binding in _ACTIONS}


class TradingServiceControlBinding:
    def __init__(self, binding: str, services: Path) -> None:
        self._command = _ACTIONS[binding]
        self._services = services

    def invoke(self, arguments: object) -> BindingResult:
        if not isinstance(arguments, dict):
            raise BindingFailure.known_no_effect("invalid_input", retry_safe=False,
                                                 recovery=RecoveryDirective.from_dict({"kind": "correct_input"}))
        argv = self._recorded_command()
        environment = {name: os.environ[name] for name in _ENVIRONMENT if name in os.environ}
        try:
            completed = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                       timeout=CONTROL_TIMEOUT, env=environment, check=False,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired) as error:
            LOGGER.error("trading service control did not finish", extra={
                "event": "trading.service.control_failed", "params": {"command": self._command, "error": type(error).__name__}})
            raise _outcome_unknown() from error
        if completed.returncode != 0:
            match = _BOOTSTRAP_CODE.search(completed.stderr[-4096:])
            LOGGER.error("trading service control failed", extra={
                "event": "trading.service.control_failed",
                "params": {"command": self._command, "code": match.group(1) if match else "bootstrap_failed"}})
            raise _outcome_unknown()
        try:
            output = json.loads(completed.stdout.strip().splitlines()[-1])
        except (IndexError, ValueError) as error:
            raise _outcome_unknown() from error
        return BindingResult.completed({"service": output.get("service", {})}, EffectCertainty.APPLIED, retry_safe=False)

    def _recorded_command(self) -> list[str]:
        try:
            if self._services.is_symlink() or self._services.stat().st_size > 64 * 1024:
                raise ValueError("services record is not a regular small file")
            value: Any = json.loads(self._services.read_text(encoding="utf-8"))
            argv = value["control"][self._command]
            if value.get("schema") != SERVICES_SCHEMA or not isinstance(argv, list) or len(argv) < 2 \
                    or not all(isinstance(item, str) and item for item in argv) or not Path(argv[0]).is_absolute():
                raise ValueError("services record is invalid")
            if not Path(argv[0]).is_file() or not Path(argv[1]).is_file():
                raise FileNotFoundError(argv[0])
        except (OSError, KeyError, TypeError, ValueError) as error:
            # Bootstrap refreshes the record whenever the assistant opens AlgoRover.
            raise BindingFailure.known_no_effect("trading_service_control_unavailable", retry_safe=False,
                                                 recovery=None) from error
        return argv


def _outcome_unknown() -> BindingFailure:
    return BindingFailure.unknown("trading_service_control_failed",
                                  recovery=RecoveryDirective.from_dict({"kind": "reconnect"}))
