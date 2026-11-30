"""Explicit major/minor reader compatibility."""

from __future__ import annotations

from dataclasses import dataclass

from .errors import ContractError, require_exact_keys, require_int


@dataclass(frozen=True, order=True)
class ContractVersion:
    major: int
    minor: int

    @classmethod
    def from_dict(cls, value: object) -> "ContractVersion":
        mapping = require_exact_keys(
            value, required={"major", "minor"}, context="contract_version"
        )
        return cls(
            require_int(mapping["major"], "contract_version.major"),
            require_int(mapping["minor"], "contract_version.minor"),
        )

    def require_supported_by(self, reader: "ContractVersion") -> None:
        if self.major != reader.major:
            raise ContractError(
                "unsupported_major",
                f"contract major {self.major} is unsupported by reader major {reader.major}",
            )
        if self.minor > reader.minor:
            raise ContractError(
                "unsupported_minor",
                f"contract minor {self.minor} is newer than reader minor {reader.minor}",
            )


def contract_version_schema(*, major: int, maximum_minor: int) -> dict[str, object]:
    return {
        "type": "object",
        "properties": {
            "major": {"type": "integer", "const": major},
            "minor": {"type": "integer", "minimum": 0, "maximum": maximum_minor},
        },
        "required": ["major", "minor"],
        "additionalProperties": False,
    }
