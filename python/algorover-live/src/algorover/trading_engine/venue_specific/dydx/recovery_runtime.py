"""Background lifecycle of dYdX demo abnormal-order recovery."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any

from algorover.trading_engine.venue_specific.dydx.recovery_coordinator import _recover_with_native_sources
from algorover.trading_engine.venue_specific.dydx.recovery_preview import _local_snapshot_state
from algorover.trading_engine.venue_specific.dydx.client_ids import DydxClientIdError, acquire_evidence_lease
from algorover.trading_engine.venue_specific.dydx.recovery_guard import recovery_journal_access
from algorover_core.trading.accounts import DEMO

LOGGER = logging.getLogger(__name__)
# Leave more time for the internal observer to close; a timeout does not prove the background thread has exited.
_STOP_TIMEOUT = 45.0


class RecoveryRuntime:
    """Coordinates independent background sampling; returning True means the account still has to wait for recovery and the trading node must not start."""

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._next_attempt = 0.0
        self._last_preview_check: float | None = None
        self._preview_unresolved_key: tuple[str, str] | None = None
        self._closed = False
        self._account_pending = False

    def tick(self) -> bool:
        engine = self.engine
        preview = None
        if engine.config.venue.upper() != "DYDX" or engine.config.mode != DEMO or engine._stopping.is_set():
            return False
        with self._lock:
            # Even if the local candidate was modified concurrently during sampling, the node must not start before the old worker exits.
            if self._thread is not None and self._thread.is_alive():
                return True
        try:
            with recovery_journal_access(engine):
                # Each tick only checks whether the marker exists; full orders and fills are read only when a re-check is really needed.
                with engine.journal.reading() as db:
                    count = len(db.execute("SELECT 1 FROM meta WHERE key LIKE 'dydx_recovery_pending:%' LIMIT 2").fetchall())
                    unresolved = ([] if count else db.execute(
                        "SELECT intent_id, updated_at FROM intents WHERE state='unresolved' LIMIT 2").fetchall())
        except Exception:
            # When the local identity or the ledger cannot be read, do not start the node and do not guess recovery data.
            return True
        local = None
        if count:
            if count > 1:
                return True
            with self._lock:
                if (self._closed or engine.node is not None or self._account_pending
                        or self._thread is not None and self._thread.is_alive()
                        or time.monotonic() < self._next_attempt):
                    return True
            try:
                with recovery_journal_access(engine):
                    count, local = _local_snapshot_state(engine, require_pending=True)
            except Exception:
                return True
            # A vanished marker or incomplete content both wait for the next cycle; never start from a stale snapshot.
            if local is None:
                return True
        if local is None:
            with self._lock:
                self._account_pending = False
            # Neither several candidates nor a single candidate with incomplete evidence may be treated as a safe empty set.
            if count > 0:
                return True
            # Re-query at once when the unresolved set changes; the idle phase must not use up a new incident's first sampling chance.
            key = (unresolved[0][0], unresolved[0][1]) if len(unresolved) == 1 else None
            if key != self._preview_unresolved_key:
                self._preview_unresolved_key = key
                self._last_preview_check = None
            if key is None:
                return False
            # After the node exits, look for a read-only candidate in the background; without a hit, ordinary node reconciliation is not blocked.
            with engine._lock:
                preview = getattr(engine, "_dydx_recovery_preview", None)
                if preview is None:
                    from algorover.trading_engine.venue_specific.dydx.recovery_preview import RecoveryPreview
                    preview = engine._dydx_recovery_preview = RecoveryPreview()
            now = time.monotonic()
            # An ordinary unresolved order should not read all fills every control cycle; a finished candidate can still be consumed at once.
            available = preview.has_candidate()
            if available and now < self._next_attempt:
                return True
            if self._last_preview_check is not None and 0 <= now - self._last_preview_check < 300 and not available:
                return False
            self._last_preview_check = now
            fingerprint = preview.poll_candidate(engine)
            if fingerprint is None:
                return False
            local = {"fingerprint": fingerprint}
        with self._lock:
            if self._closed or engine.node is not None:
                return True
            # Once the fills are booked there is currently no account thaw flow yet; this process does not fetch the same evidence again.
            if self._account_pending:
                return True
            if self._thread is not None and self._thread.is_alive():
                return True
            now = time.monotonic()
            if now < self._next_attempt:
                return True
            # If preview sampling has already started, do not overlap requests this round; try again on the next tick.
            if not engine._dydx_evidence_lock.acquire(blocking=False):
                self._next_attempt = now + 5
                return True
            try:
                lease = acquire_evidence_lease(local["fingerprint"])
            except (DydxClientIdError, OSError, TypeError, ValueError):
                engine._dydx_evidence_lock.release()
                self._next_attempt = now + 5
                return True
            if preview is not None and not preview.consume_candidate(local["fingerprint"]):
                # A candidate can be consumed only once; when it has expired or changed concurrently, hand the lock back and continue normal reconciliation.
                lease.close()
                engine._dydx_evidence_lock.release()
                return False
            self._next_attempt = now + 300
            self._thread = threading.Thread(target=self._run, args=(local["fingerprint"], lease),
                                            name="algorover-dydx-recovery", daemon=True)
            try:
                self._thread.start()
            except RuntimeError:
                lease.close()
                engine._dydx_evidence_lock.release()
                self._thread = None
            return True

    def _run(self, fingerprint: str, lease: Any) -> None:
        async def run() -> None:
            loop = asyncio.get_running_loop()
            with self._lock:
                if self._closed or self.engine._stopping.is_set():
                    return
                self._loop = loop
                self._task = asyncio.create_task(_recover_with_native_sources(self.engine, fingerprint))
                task = self._task
            try:
                result = await task
                # A thaw that did not pass (e.g. not flat yet) retries at the normal rate limit; it no longer stops for good within this process.
                # Output only the fixed category, not the raw network error, which may carry a proxy address or credentials.
                LOGGER.warning("dYdX recovery %s: %s", result.get("status"), result.get("reason"))
            except asyncio.CancelledError:
                pass
            finally:
                with self._lock:
                    self._loop = self._task = None
                    # The rate limit counts from the end of the network task, to avoid retrying right after sampling.
                    self._next_attempt = time.monotonic() + 300
        try:
            asyncio.run(run())
        finally:
            try:
                lease.close()
            finally:
                self.engine._dydx_evidence_lock.release()

    def close(self) -> None:
        """Cancel the background task on stop; the fill transaction stays protected by the Engine stop flag and the journal lock."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            loop, task, thread = self._loop, self._task, self._thread
            if loop is not None and task is not None:
                try:
                    loop.call_soon_threadsafe(task.cancel)
                except RuntimeError:
                    # Even with the loop already gone, the thread and the journal barrier must still be checked; do not treat the resources as cleaned up.
                    pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=_STOP_TIMEOUT)

    def wait_closed(self) -> None:
        """Wait only during the engine's background drain phase; the journal must not be closed while the thread has not exited."""
        with self._lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()
