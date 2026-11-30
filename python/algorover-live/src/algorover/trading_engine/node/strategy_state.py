"""Strategy state across restarts (docs/architecture/design/17 sections 3 and 5).

``auto``: the platform snapshots simple instance attributes of the strategy object and
writes them back before the next start. ``stateful``: the strategy's own ``on_save`` /
``on_load`` through Nautilus ``Strategy.save()`` / ``load()``. ``none``: nothing is kept
(the engine refuses automatic resume instead).

Everything here runs on the node's event loop thread, the only thread that may touch
strategy objects.
"""

from __future__ import annotations

import base64
from decimal import Decimal
import json
from types import MappingProxyType
from typing import Any

MAX_STATE_BYTES = 1024 * 1024
CONTEXT_ATTRIBUTE = "algorover_context"
_SCALARS = (bool, int, float, str, type(None))


class StateError(ValueError):
    pass


def _encode_value(value: Any) -> Any:
    """JSON form of one attribute value; raises ``TypeError`` for anything not simple."""
    if isinstance(value, _SCALARS):
        return value
    if isinstance(value, Decimal):
        return {"$decimal": str(value)}
    kind = type(value).__name__
    if kind in {"Price", "Quantity"} and type(value).__module__.startswith("nautilus_trader"):
        return {"$" + kind.lower(): str(value)}
    if isinstance(value, list):
        return [_encode_value(item) for item in value]
    if isinstance(value, tuple):
        return {"$tuple": [_encode_value(item) for item in value]}
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise TypeError("dict keys must be strings")
        if any(key.startswith("$") for key in value):
            raise TypeError("dict keys must not start with $")
        return {key: _encode_value(item) for key, item in value.items()}
    raise TypeError(kind)


def _decode_value(value: Any) -> Any:
    if isinstance(value, list):
        return [_decode_value(item) for item in value]
    if not isinstance(value, dict):
        return value
    if len(value) == 1:
        (key, item), = value.items()
        if key == "$decimal":
            return Decimal(item)
        if key == "$price":
            from nautilus_trader.model.objects import Price
            return Price.from_str(item)
        if key == "$quantity":
            from nautilus_trader.model.objects import Quantity
            return Quantity.from_str(item)
        if key == "$tuple":
            return tuple(_decode_value(part) for part in item)
    return {key: _decode_value(item) for key, item in value.items()}


def snapshot_attributes(strategy: Any) -> tuple[bytes, list[str]]:
    """Serialize the simple instance attributes; returns (payload, ignored attribute names)."""
    attributes: dict[str, Any] = {}
    ignored: list[str] = []
    for name, value in vars(strategy).items():
        if name == CONTEXT_ATTRIBUTE:
            continue
        try:
            attributes[name] = _encode_value(value)
        except (TypeError, ValueError):
            ignored.append(name)
    payload = json.dumps({"attributes": attributes, "ignored": sorted(ignored)}, sort_keys=True,
                         separators=(",", ":")).encode()
    return payload, sorted(ignored)


def restore_attributes(strategy: Any, payload: bytes) -> None:
    try:
        attributes = json.loads(payload)["attributes"]
        decoded = {name: _decode_value(value) for name, value in attributes.items()}
        for name, value in decoded.items():
            setattr(strategy, name, value)
    except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError) as error:
        raise StateError(f"snapshot cannot be restored: {error}") from error


def save_stateful(strategy: Any) -> bytes:
    state = strategy.save()
    return json.dumps({key: base64.b64encode(bytes(value)).decode() for key, value in state.items()},
                      sort_keys=True).encode()


def load_stateful(strategy: Any, payload: bytes) -> None:
    try:
        state = {key: base64.b64decode(value) for key, value in json.loads(payload).items()}
        strategy.load(state)
    except Exception as error:  # noqa: BLE001 - strategy code decides what it raises
        raise StateError(f"on_load failed: {error}") from error


def capture(strategy: Any, resume: str) -> tuple[str, bytes] | None:
    """Current state of a strategy per its declaration; ``None`` for ``resume: none``."""
    if resume == "none":
        return None
    if resume == "stateful":
        return "stateful", save_stateful(strategy)
    payload, _ignored = snapshot_attributes(strategy)
    return "auto", payload


def restore(strategy: Any, kind: str, payload: bytes) -> None:
    if kind == "stateful":
        load_stateful(strategy, payload)
    else:
        restore_attributes(strategy, payload)


def set_context(strategy: Any, *, resumed: bool, segment_id: str, adopted_instruments: list[str],
                instance_id: str | None = None, package_digest: str | None = None,
                netting_checkpoint_sha256: str | None = None) -> None:
    """The read-only context a strategy may consult in ``on_start`` (17 section 3)."""
    context = {
        "resumed": resumed, "segment_id": segment_id, "adopted_instruments": tuple(adopted_instruments),
    }
    # A dYdX strategy snapshot must be bound to the instance and package; these two fields alone are not proof for
    # position recovery.
    if instance_id is not None and package_digest is not None:
        context.update(instance_id=instance_id, package_digest=package_digest)
    if netting_checkpoint_sha256 is not None:
        context["netting_checkpoint_sha256"] = netting_checkpoint_sha256
    setattr(strategy, CONTEXT_ATTRIBUTE, MappingProxyType(context))
