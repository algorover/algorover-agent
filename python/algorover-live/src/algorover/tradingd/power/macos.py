"""macOS: IOKit power assertion, ``caffeinate`` as fallback (09 section 2).

``kIOPMAssertionPreventUserIdleSystemSleep`` blocks idle sleep only (not display sleep,
manual sleep or lid close). The assertion is released by the system when the process
exits; ``caffeinate -i -w <pid>`` ends with the supervisor.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import subprocess

from algorover.tradingd.power.inhibitor import INACTIVE, PowerState

_ASSERTION = "PreventUserIdleSystemSleep"
_LEVEL_ON = 255
_UTF8 = 0x08000100


class MacInhibitor:  # pragma: no cover - exercised on macOS hosts
    def __init__(self) -> None:
        self._assertion: ctypes.c_uint32 | None = None
        self._caffeinate: subprocess.Popen | None = None
        self._state = INACTIVE

    def acquire(self, reason: str) -> PowerState:
        if self._assertion is not None or (self._caffeinate is not None and self._caffeinate.poll() is None):
            return self._state
        try:
            self._assertion = self._create_assertion(reason)
            self._state = PowerState("active", None, {"mechanism": "iokit"})
            return self._state
        except (OSError, AttributeError, RuntimeError):
            self._assertion = None
        try:
            self._caffeinate = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())],
                                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                stderr=subprocess.DEVNULL)
            self._state = PowerState("active", None, {"mechanism": "caffeinate"})
        except OSError:
            self._state = PowerState("unavailable", "assertion_failed")
        return self._state

    @staticmethod
    def _create_assertion(reason: str) -> ctypes.c_uint32:
        iokit = ctypes.CDLL(ctypes.util.find_library("IOKit"))
        foundation = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))
        foundation.CFStringCreateWithCString.restype = ctypes.c_void_p
        foundation.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        foundation.CFRelease.argtypes = [ctypes.c_void_p]
        kind = foundation.CFStringCreateWithCString(None, _ASSERTION.encode(), _UTF8)
        name = foundation.CFStringCreateWithCString(None, f"AlgoRover: {reason}".encode(), _UTF8)
        assertion = ctypes.c_uint32(0)
        iokit.IOPMAssertionCreateWithName.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                                                     ctypes.POINTER(ctypes.c_uint32)]
        try:
            result = iokit.IOPMAssertionCreateWithName(kind, _LEVEL_ON, name, ctypes.byref(assertion))
        finally:
            foundation.CFRelease(kind)
            foundation.CFRelease(name)
        if result != 0:
            raise RuntimeError(f"IOPMAssertionCreateWithName returned {result}")
        return assertion

    def release(self) -> PowerState:
        if self._assertion is not None:
            try:
                iokit = ctypes.CDLL(ctypes.util.find_library("IOKit"))
                iokit.IOPMAssertionRelease(self._assertion)
            except OSError:
                pass
            self._assertion = None
        process, self._caffeinate = self._caffeinate, None
        if process is not None and process.poll() is None:
            process.terminate()
            process.wait(5)
        self._state = INACTIVE
        return self._state

    def state(self) -> PowerState:
        if self._state.platform_detail.get("mechanism") == "caffeinate" and (
                self._caffeinate is None or self._caffeinate.poll() is not None):
            self._state = PowerState("unavailable", "inhibitor_exited")
        return self._state
