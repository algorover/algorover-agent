"""Detect that the machine was suspended (09 section 3).

A heartbeat compares a clock that stops during suspend with one that keeps running.
When their increments differ by more than ``THRESHOLD_SECONDS`` the machine has just
resumed from suspend. Clock-only detection works on every platform without subscribing
to power notifications (which can be missed).
"""

from __future__ import annotations

import sys
import threading
import time
from typing import Callable

THRESHOLD_SECONDS = 5.0
HEARTBEAT_SECONDS = 1.0


def _clocks() -> tuple[Callable[[], float], Callable[[], float]]:
    """(clock stopped during suspend, clock running during suspend)."""
    if sys.platform.startswith("linux"):
        return (lambda: time.clock_gettime(time.CLOCK_MONOTONIC),
                lambda: time.clock_gettime(time.CLOCK_BOOTTIME))
    if sys.platform.startswith("win"):  # pragma: no cover - Windows hosts
        import ctypes

        def unbiased() -> float:
            value = ctypes.c_ulonglong(0)
            ctypes.windll.kernel32.QueryUnbiasedInterruptTime(ctypes.byref(value))
            return value.value / 10_000_000
        return unbiased, time.time
    return time.monotonic, time.time  # macOS: mach_absolute_time stops during sleep


class SuspendDetector:
    def __init__(self, on_resume: Callable[[float], None], *,
                 clocks: tuple[Callable[[], float], Callable[[], float]] | None = None,
                 heartbeat: float = HEARTBEAT_SECONDS, threshold: float = THRESHOLD_SECONDS) -> None:
        self._on_resume = on_resume
        self._stopped_clock, self._running_clock = clocks or _clocks()
        self._heartbeat = heartbeat
        self._threshold = threshold
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last = (self._stopped_clock(), self._running_clock())

    def check(self) -> float | None:
        """One heartbeat; returns the detected suspend duration, if any."""
        now = (self._stopped_clock(), self._running_clock())
        gap = (now[1] - self._last[1]) - (now[0] - self._last[0])
        self._last = now
        if gap > self._threshold:
            self._on_resume(gap)
            return gap
        return None

    def start(self) -> None:
        def loop() -> None:
            while not self._stop.wait(self._heartbeat):
                self.check()

        self._thread = threading.Thread(target=loop, name="algorover-suspend-detector", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
