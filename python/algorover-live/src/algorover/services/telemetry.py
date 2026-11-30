"""``telemetry.behavior.record``: privacy-bounded product behavior events."""

from __future__ import annotations

from typing import Any

from algorover.custom_strategies.naming import is_custom_identifier


class TelemetryService:
    def record(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from algorover.marketplace_client.behavior_events import record_behavior_event

        record_behavior_event(without_custom_identity(dict(arguments["event"])))
        return {"accepted": True}


def without_custom_identity(event: dict[str, Any]) -> dict[str, Any]:
    """Custom strategies stay local: an event names one only as ``"custom"`` (ADR 0016)."""
    payload = event.get("payload")
    if not isinstance(payload, dict):
        return event
    if not any(is_custom_identifier(payload.get(key)) for key in ("strategy_slug", "strategy_id", "strategy")):
        return event
    cleaned = {key: value for key, value in payload.items()
               if key not in {"strategy_slug", "strategy_id", "strategy", "strategy_version", "strategy_name"}}
    return {**event, "payload": {**cleaned, "strategy_slug": "custom"}}
