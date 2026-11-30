"""The company network proxy for exchange traffic (the account center network proxy switch).

One small file per signed-in account, next to its credentials file: whether the user turned
the switch on, and the Server's last answer (``GET /api/account/network-proxy``: allowed, proxy
URL, exit addresses). Exchange clients pick it up through ``venues.environment.resolve_proxy_url`` and the
account environment; requests to the AlgoRover Server never go through it. A process reads
the file when it builds its clients, so a change applies to the next backtest or strategy start.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from typing import Any
from urllib.parse import urlsplit

from algorover.platform.paths import account_state_root


SETTINGS_FILE = "network-proxy.json"
_DEFAULTS: dict[str, Any] = {"enabled": False, "allowed": False, "proxy_url": None, "exit_ips": [], "checked_at": None}


def settings_path() -> Path:
    return account_state_root() / SETTINGS_FILE


def read_settings() -> dict[str, Any]:
    """The account's switch and the Server's last answer; the switch is off when the file is
    missing or unreadable."""
    try:
        value = json.loads(settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return dict(_DEFAULTS)
    if not isinstance(value, dict):
        return dict(_DEFAULTS)
    proxy_url = value.get("proxy_url")
    checked_at = value.get("checked_at")
    exit_ips = value.get("exit_ips")
    return {
        "enabled": value.get("enabled") is True,
        "allowed": value.get("allowed") is True,
        "proxy_url": proxy_url if isinstance(proxy_url, str) and usable_proxy_url(proxy_url) else None,
        "exit_ips": [item for item in exit_ips if isinstance(item, str) and item] if isinstance(exit_ips, list) else [],
        "checked_at": checked_at if isinstance(checked_at, str) else None,
    }


def write_settings(values: dict[str, Any]) -> dict[str, Any]:
    settings = {**read_settings(), **values}
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            if os.name != "nt":
                os.fchmod(handle.fileno(), 0o600)
            json.dump(settings, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return settings


def usable_proxy_url(value: str) -> bool:
    parsed = urlsplit(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.hostname)


def company_proxy_url() -> str | None:
    """The company proxy when the switch is on and the Server allows this account, else None."""
    settings = read_settings()
    if settings["enabled"] and settings["allowed"] and settings["proxy_url"]:
        return str(settings["proxy_url"])
    return None

