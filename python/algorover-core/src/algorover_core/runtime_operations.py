"""Safe product-operation response types of the Live operation table."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class OwnerResult:
    status: str
    effect: str
    retry_safe: bool
    output: dict[str, Any] | None = None
    job_ref: str | None = None

    def __post_init__(self) -> None:
        if self.status not in {"completed", "accepted"}:
            raise ValueError("owner result status is invalid")
        if self.effect not in {"known_no_effect", "applied"}:
            raise ValueError("owner result effect is invalid")
        if self.status == "accepted":
            if self.effect != "known_no_effect" or self.output is not None or not self.job_ref:
                raise ValueError("accepted owner result must carry only a job reference")
        elif self.job_ref is not None or self.output is None:
            raise ValueError("completed owner result must carry inline output")

    @classmethod
    def read(cls, output: dict[str, Any]) -> "OwnerResult":
        return cls("completed", "known_no_effect", True, output=output)

    @classmethod
    def applied(cls, output: dict[str, Any]) -> "OwnerResult":
        return cls("completed", "applied", False, output=output)

    @classmethod
    def accepted(cls, job_ref: str) -> "OwnerResult":
        return cls("accepted", "known_no_effect", False, job_ref=job_ref)


class OwnerFailure(Exception):
    def __init__(
        self,
        code: str,
        *,
        effect: str = "known_no_effect",
        retry_safe: bool = False,
        recovery: dict[str, Any] | None = None,
        parameters: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code)
        if not code or effect not in {"known_no_effect", "applied", "unknown"}:
            raise ValueError("owner failure is invalid")
        if effect == "unknown" and retry_safe:
            raise ValueError("unknown owner effect cannot be retried")
        self.code = code
        self.effect = effect
        self.retry_safe = retry_safe
        self.recovery = recovery
        # What the owner can say about the failure beyond its code (for example which stage of a
        # proxy probe failed). The browser gateway passes them to the page; the MCP contract has no
        # field for them. Never secrets.
        self.parameters = dict(parameters or {})
