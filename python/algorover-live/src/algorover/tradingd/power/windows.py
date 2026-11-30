"""Windows: ``SetThreadExecutionState`` held by a dedicated thread (09 section 2).

The execution state belongs to the calling thread, so one thread sets it and keeps
running until release; the system drops the request when the thread or process ends.
"""

from __future__ import annotations

import threading

from algorover.tradingd.power.inhibitor import INACTIVE, PowerState

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


class WindowsInhibitor:  # pragma: no cover - exercised on Windows hosts
    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._release = threading.Event()
        self._ready = threading.Event()
        self._state = INACTIVE

    def acquire(self, reason: str) -> PowerState:
        if self._thread is not None and self._thread.is_alive():
            return self._state
        self._release.clear()
        self._ready.clear()
        result: dict[str, int] = {}

        def hold() -> None:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            result["previous"] = kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            self._ready.set()
            self._release.wait()
            kernel32.SetThreadExecutionState(ES_CONTINUOUS)

        self._thread = threading.Thread(target=hold, name="algorover-power", daemon=True)
        self._thread.start()
        self._ready.wait(5)
        self._state = PowerState("active") if result.get("previous") else PowerState("unavailable", "execution_state_failed")
        return self._state

    def release(self) -> PowerState:
        self._release.set()
        if self._thread is not None:
            self._thread.join(5)
        self._thread = None
        self._state = INACTIVE
        return self._state

    def state(self) -> PowerState:
        return self._state
