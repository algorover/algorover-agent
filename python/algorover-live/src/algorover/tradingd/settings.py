"""Trading service settings (``tradingd/settings.json``)."""

from __future__ import annotations

import json
from pathlib import Path
from threading import Lock
from typing import Any

from algorover_core.trading.protocol import ProtocolError

DEFAULTS: dict[str, Any] = {"prevent_sleep": True}
_TYPES: dict[str, type] = {"prevent_sleep": bool}


class Settings:
    def __init__(self, state_root: Path) -> None:
        self.path = state_root / "tradingd" / "settings.json"
        self._lock = Lock()

    def get(self) -> dict[str, Any]:
        with self._lock:
            return self._read()

    def _read(self) -> dict[str, Any]:
        values = dict(DEFAULTS)
        try:
            stored = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return values
        if isinstance(stored, dict):
            values.update({key: value for key, value in stored.items()
                           if key in _TYPES and isinstance(value, _TYPES[key])})
        return values

    def update(self, changes: dict[str, Any]) -> dict[str, Any]:
        unknown = set(changes) - set(_TYPES)
        if unknown:
            raise ProtocolError("arguments_invalid", f"unknown settings: {', '.join(sorted(unknown))}")
        for key, value in changes.items():
            if not isinstance(value, _TYPES[key]):
                raise ProtocolError("arguments_invalid", f"{key} must be {_TYPES[key].__name__}")
        with self._lock:
            values = self._read()
            values.update(changes)
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(values, sort_keys=True), encoding="utf-8")
            temporary.replace(self.path)
            return values
