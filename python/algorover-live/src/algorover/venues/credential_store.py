"""The account's saved credential file helpers and the remembered credential check results.

Shared by the Dashboard's credential test and the engine's prepare preflight; imports no venue adapter."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any
from algorover.platform.env_file import read_env
from algorover.platform.file_lock import FileLock
from algorover.platform.paths import account_credentials_path


CHECKS_FILE = "credential-checks.json"


def check_key(venue: str, mode: str) -> str:
    return f"{venue}:{mode}"


# What a remembered check keeps: the outcome and its evidence, never a secret.
_REMEMBERED_KEYS = ("result", "checked_at", "steps", "via_company_proxy", "warnings", "account_mode", "key_page")


def saved_fingerprint(variables: list[str]) -> str:
    """Identifies the saved values of ``variables`` now (taken before a check, so a save during it is noticed)."""
    return values_fingerprint(read_env(account_credentials_path()), variables)


def stored_check(venue: str, mode: str, variables: list[str]) -> dict[str, Any] | None:
    """The remembered check of the values saved for ``venue``/``mode``, or None when none was made of them."""
    check = read_checks().get(check_key(venue, mode))
    if not isinstance(check, dict) or check.get("fingerprint") != saved_fingerprint(variables):
        return None
    return {key: item for key, item in check.items() if key != "fingerprint"}


def remember_check(venue: str, mode: str, result: dict[str, Any], *, fingerprint: str) -> None:
    """Keep ``result`` as the last check of the saved values ``fingerprint`` identifies (the engine's
    prepare preflight and the Dashboard's test share it)."""
    path = _checks_file()
    with file_lock(path):
        checks = read_checks()
        checks[check_key(venue, mode)] = {**{key: result.get(key) for key in _REMEMBERED_KEYS}, "fingerprint": fingerprint}
        write_private(path, [json.dumps(checks, sort_keys=True)])


def _checks_file() -> Path:
    return account_credentials_path().with_name(CHECKS_FILE)


def read_checks() -> dict[str, Any]:
    try:
        value = json.loads(_checks_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def values_fingerprint(stored: dict[str, str], names: list[str]) -> str:
    """Identifies the saved values a check used; a check of other values is not shown."""
    material = "\n".join(f"{name}={stored.get(name, '')}" for name in sorted(names))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def file_lock(path: Path) -> FileLock:
    """Serializes read-modify-write of one credentials file across threads and processes."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return FileLock(str(path.with_name(f"{path.name}.lock")))


def write_private(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            if os.name != "nt":
                os.fchmod(handle.fileno(), 0o600)
            handle.write("\n".join(lines).rstrip() + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
