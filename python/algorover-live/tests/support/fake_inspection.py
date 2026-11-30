"""Descriptors without the inspection subprocess, for product service tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from algorover_core.runtime_operations import OwnerFailure


def _fields(venue: str, mode: str, names: tuple[str, ...]) -> list[dict[str, Any]]:
    labels = {"api_key": "API key", "api_secret": "API secret", "passphrase": "passphrase"}
    return [{"field": name, "label": labels[name], "environment_variable": f"{venue}_{mode.upper()}_{name.upper()}",
             "required": True} for name in names]


class FakeInspection:
    """``TEST`` adapter with an API key and secret; every installed strategy has ``schema``."""

    timeout_seconds = 1.0

    def __init__(self, schema: dict[str, Any] | None = None) -> None:
        self.schema = schema or {"type": "object", "additionalProperties": True}
        self.described: list[str] = []

    def adapters(self, *, wait: float | None = None) -> list[dict[str, Any]]:
        return [{"venue": "TEST", "modes": {mode: _fields("TEST", mode, ("api_key", "api_secret"))
                                            for mode in ("demo", "live")}}]

    def strategy(self, strategies: Path, name: str, *, wait: float | None = None) -> dict[str, Any]:
        if not (strategies / name).is_dir():
            raise OwnerFailure("strategy_not_installed")
        self.described.append(name)
        return {"strategy": name, "strategy_path": f"strategies.{name}:Strategy",
                "config_path": f"strategies.{name}:Config", "config_schema": self.schema}

    def prewarm_adapters(self) -> None:
        pass

    def check_credentials(self, venue: str, mode: str, values: dict[str, str]) -> dict[str, Any]:
        self.checked = [*getattr(self, "checked", []), (venue, mode, dict(values))]
        return {"venue": venue, "mode": mode, "result": getattr(self, "check_result", "ok"),
                "checked_at": "2026-09-30T08:00:00Z", "balances": [],
                "steps": [{"step": "fields", "status": "passed"}]}
