"""Exchange credentials of the signed-in account, and the connection summary.

Credential fields come from the adapter descriptor (inspection subprocess); values live
only in the account's credentials file, sealed (``platform/sealed_values.py``) so the file
does not show them. Nothing here reads or writes the process
environment (decision D18): "configured" means non-empty in that file, the same file
the trading engine loads.

A credential check (``test`` saved values, ``test_unsaved`` form values) runs in the
inspection subprocess (``venues/credential_check.py``). The last check of saved values is
kept per exchange and mode, without secrets, and shown only while the saved values are the
ones it checked (a fingerprint, next to the credentials file itself).
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from threading import Lock
import time
from typing import Any
from algorover_core.runtime_operations import OwnerFailure
from algorover_core.trading.accounts import MODES
from algorover_core.venue_catalog import credentials_delete_only, withheld
from algorover.platform.env_file import read_env
from algorover.platform.paths import account_credentials_path
from algorover.platform.sealed_values import is_sealed, seal
from algorover.services.identity import IdentityService
from algorover.inspection import Inspection
from algorover.venues import credential_store


# One check per exchange and mode at a time, and not more often than this: the exchange
# rate-limits (and may ban) repeated signed requests.
CHECK_INTERVAL_SECONDS = 5.0


class CredentialsService:
    def __init__(self, identity: IdentityService, inspection: Inspection) -> None:
        self.identity = identity
        self.inspection = inspection
        self._checks_lock = Lock()
        self._check_started: dict[tuple[str, str, str], float] = {}

    def list(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self.identity.require_account()
        _seal_saved_values()
        stored = read_env(account_credentials_path())
        checks = credential_store.read_checks()
        credentials = []
        for adapter in self.inspection.adapters():
            venue = str(adapter["venue"])
            modes = {mode: [{**field, "configured": bool(stored.get(field["environment_variable"]))}
                            for field in adapter["modes"].get(mode, [])] for mode in MODES}
            # Before the Dashboard filter, so a saved entry stays deletable.
            if credentials_delete_only(venue):
                if any(field["configured"] for fields in modes.values() for field in fields):
                    credentials.append({"venue": venue, "modes": modes, "checks": {}, "delete_only": True})
                continue
            # The adapter list is already the product's own (``discover_execution_adapters``); only a venue
            # held back from the pickers is left out.
            if withheld(venue).pickers:
                continue
            current = {}
            for mode in MODES:
                check = checks.get(credential_store.check_key(venue, mode))
                names = [field["environment_variable"] for field in modes[mode]]
                if check and check.get("fingerprint") == credential_store.values_fingerprint(stored, names):
                    current[mode] = {key: item for key, item in check.items() if key != "fingerprint"}
            credentials.append({"venue": venue, "modes": modes, "checks": current})
        return {"credentials": credentials}

    def test(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Check the saved credentials of one exchange and mode; the result is remembered."""
        account = self.identity.require_account()
        venue, mode, fields = self._fields(arguments)
        fingerprint = credential_store.saved_fingerprint(list(fields.values()))
        result = self._check(account, venue, mode, {})
        credential_store.remember_check(venue, mode, result, fingerprint=fingerprint)
        return result

    def test_unsaved(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Check form values before they are saved (saved values fill the fields left empty)."""
        account = self.identity.require_account()
        venue, mode, fields = self._fields(arguments)
        return self._check(account, venue, mode, self._values(arguments, fields, require=False))

    def save(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self.identity.require_account()
        venue, mode, fields = self._fields(arguments)
        submitted = arguments.get("values", {})
        updates = {fields[field]: value for field, value in self._values(arguments, fields, require=True).items()}
        path = _credentials_file()
        with credential_store.file_lock(path):  # concurrent saves must not drop each other's fields
            lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
            retained = [_sealed_line(line) for line in lines if _variable(line) not in updates]
            retained.extend(f"{name}={seal(name, value)}" for name, value in updates.items())
            credential_store.write_private(path, retained)
        return {"venue": venue, "mode": mode, "saved_fields": sorted(submitted)}

    def delete(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self.identity.require_account()
        venue, mode, fields = self._fields(arguments, deleting=True)
        names = set(fields.values())
        path = _credentials_file()
        retained, removed = [], set()
        with credential_store.file_lock(path):
            if not path.exists():
                return {"venue": venue, "mode": mode, "deleted_fields": []}
            for line in path.read_text(encoding="utf-8").splitlines():
                name = _variable(line)
                if name in names:
                    removed.add(name)
                else:
                    retained.append(_sealed_line(line))
            if removed:
                credential_store.write_private(path, retained)
        return {"venue": venue, "mode": mode, "deleted_fields": sorted(removed)}

    def connections(self, arguments: dict[str, Any]) -> dict[str, Any]:
        connections = [{"connection_ref": "conn_live_public_catalog", "toolkit": "catalog",
                        "label": "Public strategy catalog", "state": "ready"}]
        account = self.identity.current_account()
        if account is None:
            connections.append({"connection_ref": "conn_live_account_required", "toolkit": "identity",
                                "label": "AlgoRover Live account", "state": "attention"})
        else:
            digest = hashlib.sha256(account.encode("utf-8")).hexdigest()[:24]
            connections.append({"connection_ref": f"conn_live_account_{digest}", "toolkit": "identity",
                                "label": "Active AlgoRover Live account", "state": "ready"})
        return {"connections": connections}

    @staticmethod
    def _values(arguments: dict[str, Any], fields: dict[str, str], *, require: bool) -> dict[str, str]:
        """Submitted non-empty values of known fields; single-line strings, except a PEM kept on one line."""
        submitted = arguments.get("values", {})
        if not isinstance(submitted, dict):
            raise OwnerFailure("credential_value_invalid")
        values: dict[str, str] = {}
        for field, value in submitted.items():
            if field not in fields or not isinstance(value, str):
                raise OwnerFailure("credential_value_invalid")
            if fields[field] == "COINBASE_INTL_LIVE_API_KEY" and value:
                value = value.strip()
                if not value:
                    raise OwnerFailure("credential_value_invalid")
            if fields[field] in _ONE_LINE_PEM_VARIABLES:
                # The credentials file holds one value per line; the adapter reads the literal ``\\n`` back.
                value = "\\n".join(value.strip().splitlines())
            if "\n" in value or "\r" in value:
                raise OwnerFailure("credential_value_invalid")
            if value:
                values[field] = value
        if require and not values:
            raise OwnerFailure("credential_value_invalid")
        return values

    def _check(self, account: str, venue: str, mode: str, values: dict[str, str]) -> dict[str, Any]:
        key = (account, venue, mode)
        with self._checks_lock:
            started = self._check_started.get(key)
            if started is not None and (started < 0 or time.monotonic() - started < CHECK_INTERVAL_SECONDS):
                raise OwnerFailure("rate_limited", retry_safe=True)
            self._check_started[key] = -1.0  # running
        try:
            return self.inspection.check_credentials(venue, mode, values)
        finally:
            with self._checks_lock:
                self._check_started[key] = time.monotonic()

    def _fields(self, arguments: dict[str, Any], *, deleting: bool = False) -> tuple[str, str, dict[str, str]]:
        """``(venue, mode, {field: variable})`` for a known adapter and mode."""
        venue = str(arguments.get("venue", "")).strip().upper()
        mode = str(arguments.get("mode", "")).strip().lower()
        if mode not in MODES or (credentials_delete_only(venue) and not deleting):
            raise OwnerFailure("credential_venue_unknown")
        adapter = next((item for item in self.inspection.adapters() if item["venue"] == venue), None)
        if adapter is None:
            raise OwnerFailure("credential_venue_unknown")
        return venue, mode, {field["field"]: field["environment_variable"] for field in adapter["modes"].get(mode, [])}


def _variable(line: str) -> str | None:
    text = line.lstrip().removeprefix("export ").lstrip()
    return text.split("=", 1)[0].strip() if "=" in text else None


_ONE_LINE_PEM_VARIABLES = frozenset({"KALSHI_DEMO_API_SECRET", "KALSHI_LIVE_API_SECRET", "COINBASE_INTL_LIVE_API_SECRET"})


def _sealed_line(line: str) -> str:
    """``line`` with its value sealed. Comments, lines already sealed and AlgoRover's own
    settings (``ALGOROVER_*``: the account proxy, not a secret) are kept as written."""
    name = _variable(line)
    if not name or line.lstrip().startswith("#") or name.startswith("ALGOROVER_"):
        return line
    value = _line_value(line)
    return line if value is None or is_sealed(value) else f"{name}={seal(name, value)}"


def _line_value(line: str) -> str | None:
    """The raw value of one credentials file line (quotes removed), or None when it holds none."""
    raw = line.split("=", 1)[1].strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {"'", '"'}:
        raw = raw[1:-1]
    return raw or None


def _seal_saved_values() -> None:
    """Seal values an earlier version saved in the clear (the file is rewritten once)."""
    path = account_credentials_path()
    if path.is_symlink() or not path.exists():
        return
    with credential_store.file_lock(path):
        lines = path.read_text(encoding="utf-8").splitlines()
        sealed = [_sealed_line(line) for line in lines]
        if sealed != lines:
            credential_store.write_private(path, sealed)


def _credentials_file() -> Path:
    path = account_credentials_path()
    if path.is_symlink():
        raise OwnerFailure("credential_store_error")
    return path
