"""Closed contract parsing and compatibility failures."""

from __future__ import annotations


class ContractError(ValueError):
    """A versioned contract is malformed or incompatible."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ViewParameterError(ContractError):
    """A card's params the model can correct: which field, what was not understood, what is accepted.

    ``algorover_view_present`` answers it as a tool result with ``isError`` (not a protocol error),
    so the model reads these details and asks again with valid params.
    """

    def __init__(self, field: str, message: str, *, allowed: tuple[str, ...] | list[str] | None = None,
                 unknown: list[object] | None = None, missing: list[str] | None = None) -> None:
        super().__init__("invalid_view", message)
        self.field = field
        self.allowed = list(allowed) if allowed is not None else None
        self.unknown = [str(item)[:80] for item in (unknown or [])][:20]
        self.missing = list(missing or [])

    def details(self) -> dict[str, object]:
        details: dict[str, object] = {"code": self.code, "field": self.field, "message": str(self)}
        if self.unknown:
            details["unknown"] = self.unknown
        if self.missing:
            details["missing"] = self.missing
        if self.allowed is not None:
            details["allowed"] = self.allowed
        return details

    def text(self) -> str:
        """What the model reads: the problem and, when the values are a closed set, the valid ones."""
        parts = [f"Card not shown: {self}."]
        if self.unknown:
            parts.append(f"Not accepted: {', '.join(self.unknown)}.")
        if self.missing:
            parts.append(f"Missing: {', '.join(self.missing)}.")
        if self.allowed is not None:
            parts.append(f"Valid {self.field}: {', '.join(self.allowed) if self.allowed else '(none)'}.")
        parts.append("Call algorover_view_present again with corrected params.")
        return " ".join(parts)


def require_mapping(value: object, context: str) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ContractError("invalid_type", f"{context} must be an object")
    return value


def require_exact_keys(
    value: object,
    *,
    required: set[str],
    optional: set[str] | frozenset[str] = frozenset(),
    context: str,
) -> dict[str, object]:
    mapping = require_mapping(value, context)
    keys = set(mapping)
    optional_keys = set(optional)
    missing = required - keys
    unknown = keys - required - optional_keys
    if missing:
        raise ContractError(
            "missing_field", f"{context} is missing fields: {', '.join(sorted(missing))}"
        )
    if unknown:
        raise ContractError(
            "unknown_field", f"{context} has unknown fields: {', '.join(sorted(unknown))}"
        )
    return mapping


def require_string(value: object, context: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        raise ContractError("invalid_type", f"{context} must be a string")
    return value


def require_bool(value: object, context: str) -> bool:
    if not isinstance(value, bool):
        raise ContractError("invalid_type", f"{context} must be a boolean")
    return value


def require_int(value: object, context: str, *, minimum: int = 0) -> int:
    if not isinstance(value, int):
        raise ContractError("invalid_type", f"{context} must be an integer >= {minimum}")
    if type(value) is not int or value < minimum:
        raise ContractError("invalid_type", f"{context} must be an integer >= {minimum}")
    return value


def require_list(value: object, context: str) -> list[object]:
    if not isinstance(value, list):
        raise ContractError("invalid_type", f"{context} must be an array")
    return value


def optional_string(value: object, context: str) -> str | None:
    if value is None:
        return None
    return require_string(value, context)
