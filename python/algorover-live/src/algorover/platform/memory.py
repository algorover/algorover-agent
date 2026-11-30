"""This computer's free memory, for the trading service's low-memory warning (ADR 0032).

Every trading account that trades holds one Nautilus node process; nothing limits how many
run at once, so the trading service says when memory runs short. Standard library only.
"""

from __future__ import annotations

import ctypes
import re
import subprocess
import sys

# Below this the warning is on; it stays on until memory is back above CLEAR_BYTES, so a value
# hovering at the line does not flip it on every sample.
LOW_BYTES = 1536 * 1024 ** 2
CLEAR_BYTES = 2048 * 1024 ** 2


def parse_meminfo(text: str) -> int | None:
    """``MemAvailable`` of Linux ``/proc/meminfo`` in bytes."""
    match = re.search(r"^MemAvailable:\s+(\d+)\s*kB", text, re.MULTILINE)
    return int(match.group(1)) * 1024 if match else None


def parse_vm_stat(text: str) -> int | None:
    """Memory macOS can hand out without swapping, from ``vm_stat``: free, inactive, speculative
    and purgeable pages (what Activity Monitor counts as not "used")."""
    size = re.search(r"page size of (\d+) bytes", text)
    pages = {name: int(count) for name, count in re.findall(r"^Pages ([a-z ]+):\s+(\d+)\.", text, re.MULTILINE)}
    if size is None or "free" not in pages:
        return None
    return int(size.group(1)) * sum(pages.get(name, 0) for name in ("free", "inactive", "speculative", "purgeable"))


def _windows_available() -> int | None:
    class MemoryStatus(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    status = MemoryStatus()
    status.dwLength = ctypes.sizeof(MemoryStatus)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
        return None
    return int(status.ullAvailPhys)


def available_memory_bytes() -> int | None:
    """Memory available to new processes right now; None where it cannot be read (no warning then)."""
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/meminfo", encoding="ascii", errors="replace") as handle:
                return parse_meminfo(handle.read())
        if sys.platform == "darwin":
            done = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True, timeout=2, check=False)
            return parse_vm_stat(done.stdout) if done.returncode == 0 else None
        if sys.platform == "win32":
            return _windows_available()
    except (OSError, ValueError, subprocess.SubprocessError, AttributeError):
        return None
    return None


def memory_low(available: int | None, was_low: bool) -> bool:
    """Whether the warning is on for this sample, given whether it was on before."""
    if available is None:
        return False
    return available < (CLEAR_BYTES if was_low else LOW_BYTES)
