"""Cross-platform deterministic JSON identities for release contracts."""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from enum import Enum
import hashlib
import json
from typing import Any

from .errors import ContractError


def json_value(value: object) -> Any:
    """Convert owned contract values to plain JSON without implicit object encoding."""
    if is_dataclass(value) and not isinstance(value, type):
        # ``is_dataclass`` does not narrow ``object`` for static analyzers, but
        # the guard above guarantees that this is an instance accepted by
        # ``dataclasses.asdict`` (classes themselves were excluded explicitly).
        dataclass_instance: Any = value
        return json_value(asdict(dataclass_instance))
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise ContractError("invalid_json", "canonical JSON object keys must be strings")
        return {key: json_value(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_value(child) for child in value]
    if value is None or type(value) in {str, int, bool, float}:
        return value
    raise ContractError("invalid_json", f"unsupported canonical JSON type: {type(value).__name__}")


def canonical_json_bytes(value: object) -> bytes:
    try:
        return json.dumps(
            json_value(value),
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise ContractError("invalid_json", "contract is not canonical JSON") from error


def sha256_digest(value: object) -> str:
    return f"sha256:{hashlib.sha256(canonical_json_bytes(value)).hexdigest()}"


def pretty_json_bytes(value: object) -> bytes:
    try:
        text = json.dumps(
            json_value(value),
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            indent=2,
        )
    except (TypeError, ValueError) as error:
        raise ContractError("invalid_json", "contract is not JSON serializable") from error
    return f"{text}\n".encode("utf-8")
