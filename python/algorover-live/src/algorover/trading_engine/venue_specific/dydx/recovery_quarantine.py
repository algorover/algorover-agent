"""For the isolated recovery prototype only: keeps the account lock when the observer's exit cannot be proven."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any

# Strong references keep the flock across Engine lifecycles; the operating system closes the file descriptor when the process exits.
_lock = threading.Lock()
_entries: dict[int, tuple[Any, Any, Any]] = {}
# When different observers show up for the same store, full ownership cannot be determined; keep every reference and hold the lock until the process exits.
_conflicts: dict[int, list[tuple[Any, Any]]] = {}
_RETRY_SECONDS = 30.0
_CLOSE_TIMEOUT = 40.0
LOGGER = logging.getLogger(__name__)


def close_confirmed(value: Any) -> bool:
    """A successful native close returns the Rust unit value; PyO3 converts it to an empty tuple, and test doubles return None."""
    return value is None or value == ()


def quarantine(store: Any, observer: Any | None, closing: Any | None = None) -> None:
    """Take over the lock synchronously; the background releases it only after confirming the observer has fully exited; must not touch the journal."""
    key = id(store)
    with _lock:
        existing = _entries.get(key)
        if existing is not None:
            if existing[1] is not observer or existing[2] is not closing:
                _conflicts.setdefault(key, []).append((observer, closing))
            return
        if getattr(store, "_closed", True):
            raise ValueError("dYdX recovery store is already closed")
        _entries[key] = (store, observer, closing)
    # Without an observer it cannot be proven that no connection was made; keep the lock until the process exits.
    if observer is None:
        return

    def retry() -> None:
        async def close_once() -> Any:
            return await asyncio.wait_for(observer.close(), timeout=_CLOSE_TIMEOUT)
        while True:
            try:
                confirmed = close_confirmed(asyncio.run(close_once()))
            except BaseException:
                confirmed = False
            # While the close task on the original event loop is still alive, it cannot be inferred that all local operations have ended.
            if confirmed and (closing is None or closing.done()):
                # Serialize conflict registration with the final lock release; a second observer must not slip in after the check.
                with _lock:
                    if key in _conflicts:
                        return
                    try:
                        store.close()
                    except Exception:
                        # The observer's exit is confirmed, but store.close may already have released the flock; do not claim the lock is still held.
                        LOGGER.warning("dYdX recovery store cleanup failed")
                    finally:
                        _entries.pop(key, None)
                return
            try:
                status = getattr(observer, "status", None)
                if callable(status) and status() == "failed_uncertain":
                    # When the native state cannot be proven, stay quarantined rather than retry pointlessly forever within this process.
                    return
            except Exception:
                # If the status cannot be read, confirming the close can still be attempted; the lock cannot be released on that basis.
                pass
            time.sleep(_RETRY_SECONDS)

    try:
        threading.Thread(target=retry, name="algorover-dydx-quarantine", daemon=True).start()
    except RuntimeError:
        # Without thread resources the lock is still kept; the UI and other accounts are not affected.
        pass
