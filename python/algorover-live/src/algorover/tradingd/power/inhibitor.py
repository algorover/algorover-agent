"""Idle-sleep prevention while trading work is open (docs/architecture/design/09).

Every platform implementation reports a ``PowerState``:
``active`` (idle sleep blocked), ``partial`` (only part of idle sleep blocked, e.g. Linux
without permission to block sleep), ``inactive`` (not requested), ``unavailable``
(the platform mechanism failed). ``partial`` and ``unavailable`` degrade the service.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import sys
from typing import Any, Protocol


@dataclass(frozen=True)
class PowerState:
    inhibit: str                      # active | partial | inactive | unavailable
    reason: str | None = None
    platform_detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"inhibit": self.inhibit, "reason": self.reason, "platform_detail": dict(self.platform_detail)}


INACTIVE = PowerState("inactive")


class SleepInhibitor(Protocol):
    def acquire(self, reason: str) -> PowerState: ...

    def release(self) -> PowerState: ...

    def state(self) -> PowerState: ...


class UnavailableInhibitor:
    def __init__(self, detail: str) -> None:
        self._detail = detail
        self._requested = False

    def acquire(self, reason: str) -> PowerState:
        self._requested = True
        return self.state()

    def release(self) -> PowerState:
        self._requested = False
        return self.state()

    def state(self) -> PowerState:
        if not self._requested:
            return INACTIVE
        return PowerState("unavailable", "platform_unsupported", {"detail": self._detail})


def create_inhibitor() -> SleepInhibitor:
    if sys.platform == "darwin":
        from algorover.tradingd.power.macos import MacInhibitor
        return MacInhibitor()
    if sys.platform.startswith("win"):
        from algorover.tradingd.power.windows import WindowsInhibitor
        return WindowsInhibitor()
    if sys.platform.startswith("linux"):
        from algorover.tradingd.power.linux import LinuxInhibitor
        return LinuxInhibitor()
    return UnavailableInhibitor(sys.platform)
