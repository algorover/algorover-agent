"""State vocabularies of the trading state machines (docs/architecture/design/04).

Only the values and the shared state-object shape live here; the transitions are
owned by the trading engine and the supervisor. Front ends render these objects as
given and never derive state from combinations of fields.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable

SERVICE_STATES = ("stopped", "starting", "running", "degraded", "stopping")
ENGINE_STATES = (
    "starting", "standby", "connecting", "syncing", "ready", "degraded", "draining", "failed",
)
INSTANCE_DESIRED = ("running", "stopped")
STOP_POLICIES = ("keep", "flatten")
INSTANCE_ACTUAL = ("pending", "starting", "running", "stopping", "flattening", "stopped", "failed")
RISK_MODES = ("normal", "reduce_only", "halted")
INTENT_STATES = (
    "new", "submitting", "accepted", "partially_filled", "filled", "cancelled", "rejected", "expired", "unresolved",
)
INTENT_TERMINAL = frozenset({"filled", "cancelled", "rejected", "expired"})
EXPOSURE_STATES = ("syncing", "flat", "owned", "unattributed")
COMMAND_STATES = ("accepted", "executing", "applied", "rejected", "failed")
COMMAND_OPEN = frozenset({"accepted", "executing"})
POWER_INHIBIT = ("active", "partial", "inactive", "unavailable")
DANGER_LEVELS = ("normal", "danger")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def action(name: str, operation: str, arguments: dict[str, Any] | None = None, *,
           requires_confirmation: bool = False, danger: str = "normal",
           blocked: dict[str, Any] | None = None) -> dict[str, Any]:
    """One entry of a state object's ``actions`` list (04 section 8).

    ``blocked`` ({code, parameters}) marks an action the engine would refuse right now and
    says why; front ends show it disabled with that reason instead of hiding it."""
    if danger not in DANGER_LEVELS:
        raise ValueError(f"unknown danger level {danger!r}")
    return {
        "action": name,
        "operation": operation,
        "arguments": dict(arguments or {}),
        "requires_confirmation": requires_confirmation,
        "danger": danger,
        "blocked": None if blocked is None else {"code": blocked["code"], "parameters": dict(blocked.get("parameters") or {})},
    }


def state_object(state: str, vocabulary: Iterable[str], *, reason: str | None = None,
                 parameters: dict[str, Any] | None = None, since: str | None = None,
                 actions: Iterable[dict[str, Any]] = ()) -> dict[str, Any]:
    """The uniform ``{state, reason, since, actions}`` shape used by every state machine."""
    if state not in tuple(vocabulary):
        raise ValueError(f"state {state!r} is not in its vocabulary")
    return {
        "state": state,
        "reason": None if reason is None else {"code": reason, "parameters": dict(parameters or {})},
        "since": since or now_iso(),
        "actions": list(actions),
    }
