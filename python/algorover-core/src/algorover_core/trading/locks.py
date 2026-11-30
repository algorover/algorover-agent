"""Operating-system file locks shared by the supervisor and the account engines.

Locks are held by an open file and released by the operating system when the holding
process dies, so liveness is judged without process ids (docs/architecture/design/07
section 2.1).
"""

from __future__ import annotations

import os
from pathlib import Path


class FileLock:
    """Non-blocking exclusive lock on ``path``."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._handle = None

    @property
    def held(self) -> bool:
        return self._handle is not None

    def acquire(self) -> bool:
        if self._handle is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        handle = open(self.path, "a+b")
        try:
            _lock(handle)
        except BlockingIOError:
            handle.close()
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        if self._handle is None:
            return
        _unlock(self._handle)
        self._handle.close()
        self._handle = None


def account_lock_path(account_directory: Path) -> Path:
    return Path(account_directory) / "instance.lock"


def lock_is_free(path: Path) -> bool:
    """Probe a lock without keeping it."""
    probe = FileLock(path)
    if not probe.acquire():
        return False
    probe.release()
    return True


if os.name == "nt":  # pragma: no cover - exercised on Windows hosts
    import msvcrt

    def _lock(handle) -> None:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise BlockingIOError from error

    def _unlock(handle) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
