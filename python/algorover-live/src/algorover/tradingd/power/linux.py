"""Linux: hold a ``systemd-inhibit`` child (09 section 2; prototype Q11).

``idle:sleep`` block is tried first; polkit commonly refuses ``sleep`` in remote
sessions, then ``idle`` alone is held and the state is ``partial``. The child dies
with the supervisor (``PR_SET_PDEATHSIG``), so a killed supervisor never leaves an
inhibitor behind. After a refusal (or a child that exits soon after it started) the
next attempt waits 30 s, doubling up to 300 s; ``release`` clears the wait.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import signal
import subprocess
import time

from algorover.tradingd.power.inhibitor import INACTIVE, PowerState

STARTUP_CHECK_SECONDS = 0.5
RETRY_INITIAL_SECONDS = 30.0
RETRY_MAX_SECONDS = 300.0


def _die_with_parent() -> None:  # pragma: no cover - runs in the child
    try:
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except OSError:
        pass


class LinuxInhibitor:
    def __init__(self, executable: str | None = None) -> None:
        self._executable = executable or shutil.which("systemd-inhibit")
        self._process: subprocess.Popen | None = None
        self._state = INACTIVE
        self._started_at = 0.0
        self._retry_at = 0.0
        self._retry_delay = RETRY_INITIAL_SECONDS

    def acquire(self, reason: str) -> PowerState:
        if self._process is not None and self._process.poll() is None:
            return self._state
        if self._executable is None:
            self._state = PowerState("unavailable", "systemd_inhibit_missing")
            return self._state
        now = time.monotonic()
        if self._process is not None:
            # The held child exited on its own; one that did so quickly counts as a refusal.
            self._process = None
            if now - self._started_at < RETRY_INITIAL_SECONDS:
                self._state = PowerState("unavailable", "inhibitor_exited")
                self._back_off(now)
        if now < self._retry_at:
            return self._state  # backing off: the last unavailable state, nothing spawned
        for what, level in (("idle:sleep", "active"), ("idle", "partial")):
            process = self._spawn(what, reason)
            if process is None:
                continue
            self._process = process
            self._started_at = time.monotonic()
            self._state = PowerState(level, None if level == "active" else "sleep_block_refused", {"what": what})
            return self._state
        self._state = PowerState("unavailable", "inhibit_refused")
        self._back_off(now)
        return self._state

    def _back_off(self, now: float) -> None:
        self._retry_at = now + self._retry_delay
        self._retry_delay = min(self._retry_delay * 2, RETRY_MAX_SECONDS)

    def _spawn(self, what: str, reason: str) -> subprocess.Popen | None:
        try:
            process = subprocess.Popen(
                [self._executable, f"--what={what}", "--mode=block", "--who=AlgoRover", f"--why={reason}",
                 "sleep", "infinity"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                preexec_fn=_die_with_parent if os.name == "posix" else None)
        except OSError:
            return None
        deadline = time.monotonic() + STARTUP_CHECK_SECONDS
        while time.monotonic() < deadline:
            if process.poll() is not None:
                return None  # refused (polkit) or failed
            time.sleep(0.05)
        return process

    def release(self) -> PowerState:
        process, self._process = self._process, None
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(5)
        self._state = INACTIVE
        self._retry_at, self._retry_delay = 0.0, RETRY_INITIAL_SECONDS
        return self._state

    def state(self) -> PowerState:
        if self._state.inhibit in {"active", "partial"} and (self._process is None or self._process.poll() is not None):
            self._state = PowerState("unavailable", "inhibitor_exited")
        return self._state
