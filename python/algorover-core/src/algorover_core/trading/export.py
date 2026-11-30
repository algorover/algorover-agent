"""Machine-readable description of the trading protocol for other languages.

The committed file ``contracts/trading/v1/trading-protocol.json`` is generated from this
function (Host ``contracts.generate``); front-end types are derived from that file, so the
Python modules here stay the single definition.
"""

from __future__ import annotations

from typing import Any

from algorover_core.trading import protocol, states


def protocol_description() -> dict[str, Any]:
    return {
        "protocol": protocol.PROTOCOL,
        "major": protocol.PROTOCOL_MAJOR,
        "minor": protocol.PROTOCOL_MINOR,
        "max_message_bytes": protocol.MAX_MESSAGE_BYTES,
        "environments": list(protocol.ENVIRONMENTS),
        "commands": {
            "service": sorted(protocol.SERVICE_COMMANDS),
            "account": sorted(protocol.ACCOUNT_COMMANDS),
        },
        "queries": {
            "service": sorted(protocol.SERVICE_QUERIES),
            "account": sorted(protocol.ACCOUNT_QUERIES),
        },
        "read_only_allowed": sorted(protocol.READ_ONLY_ALLOWED),
        "event_types": sorted(protocol.EVENT_TYPES),
        "service_event_types": sorted(protocol.SERVICE_EVENT_TYPES),
        "errors": {code: {"retry_safe": retry} for code, retry in sorted(protocol.ERRORS.items())},
        "states": {
            "service": list(states.SERVICE_STATES),
            "engine": list(states.ENGINE_STATES),
            "instance_desired": list(states.INSTANCE_DESIRED),
            "stop_policy": list(states.STOP_POLICIES),
            "instance_actual": list(states.INSTANCE_ACTUAL),
            "risk_mode": list(states.RISK_MODES),
            "intent": list(states.INTENT_STATES),
            "exposure": list(states.EXPOSURE_STATES),
            "command": list(states.COMMAND_STATES),
            "power_inhibit": list(states.POWER_INHIBIT),
        },
        "state_object": {
            "required": ["state", "reason", "since", "actions"],
            "reason": {"required": ["code", "parameters"], "nullable": True},
            "action": {"required": ["action", "operation", "arguments", "requires_confirmation", "danger", "blocked"],
                       "danger": list(states.DANGER_LEVELS),
                       "blocked": {"required": ["code", "parameters"], "nullable": True}},
        },
    }
