"""Internal orchestration of dYdX demo historical fill recovery; stays pending until the account is recovered."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import logging
import math
import os
import time
import traceback
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from algorover.trading_engine.venue_specific.dydx.client_ids import (
    DydxClientIdError,
    DydxClientIdStore,
    default_store_root,
)
from algorover.trading_engine.venue_specific.dydx.recovery_commit import _commit_verified_order_fills
from algorover.trading_engine.venue_specific.dydx.recovery_preview import _capture_round, _local_snapshot
from algorover.trading_engine.venue_specific.dydx.recovery_quarantine import close_confirmed, quarantine
from algorover.trading_engine.venue_specific.dydx.recovery_thaw import thaw_after_recovery
from algorover.trading_engine.venue_specific.dydx.recovery_guard import recovery_journal_access
from algorover.trading_engine.store.journal import JournalUnavailable
from algorover_core.trading.accounts import DEMO

LOGGER = logging.getLogger(__name__)
# A native close may include the connection shutdown and actor teardown; leave enough time to wait for full confirmation.
_OBSERVER_CLOSE_TIMEOUT = 40.0
# The first barrier waits at most about 5 seconds (10 attempts x 0.5 seconds) for the subscription snapshot to be delivered.
_INITIAL_BARRIER_ATTEMPTS = 10
_INITIAL_BARRIER_INTERVAL = 0.5


def _load_native() -> Any:
    """Load native lazily so that a missing new interface safely returns pending."""
    from nautilus_trader.core import nautilus_pyo3
    return nautilus_pyo3


def _strict_recovery_proxy() -> str | None:
    """The recovery path must not silently downgrade an unsupported or unselected proxy configuration to a direct connection."""
    from algorover.venues.environment import resolve_proxy_url
    try:
        selected = resolve_proxy_url()
    except (TypeError, ValueError):
        # The underlying parse error may contain proxy credentials; do not propagate it upstream.
        raise ValueError("dYdX recovery proxy unsupported") from None
    if selected is None and any(os.environ.get(name, "").strip() for name in ("ALL_PROXY", "all_proxy")):
        raise ValueError("dYdX recovery proxy unavailable")
    if selected is None and any(os.environ.get(name, "").strip() for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")):
        raise ValueError("dYdX recovery proxy unavailable")
    if (selected is None and os.environ.get("ALGOROVER_PROXY_MODE", "").strip().lower() != "direct"
            and os.environ.get("ALGOROVER_SYSTEM_PROXY_URL", "").strip()):
        raise ValueError("dYdX recovery proxy unavailable")
    if selected is not None:
        _validate_recovery_proxy(selected)
    return selected


def _validate_recovery_proxy(value: str) -> None:
    """Accept only an HTTP(S) URL usable as a complete proxy endpoint; never expose the configuration in the error."""
    try:
        if not isinstance(value, str) or len(value) > 4096 or any(ord(c) <= 32 or ord(c) == 127 for c in value):
            raise ValueError
        parsed = urlsplit(value)
        port = parsed.port  # Accessing port rejects non-numeric ports and ports above 65535.
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.netloc.endswith(":")
                or port is not None and port == 0 or parsed.path not in {"", "/"}
                or "?" in value or "#" in value):
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("dYdX recovery proxy unsupported") from None


class _NativeRecoverySources:
    """Creates only testnet read-only data sources; the chain head and the Indexer use the same proxy configuration."""

    def __init__(self, proxy_url: str | None) -> None:
        if proxy_url is not None:
            _validate_recovery_proxy(proxy_url)
        native = _load_native()
        required = ("DydxNetwork", "DydxHttpClient", "DydxRecoveryConnectAttempt", "get_dydx_ws_url")
        if any(not hasattr(native, name) for name in required):
            raise ValueError("dYdX recovery native interfaces unavailable")
        if not callable(getattr(native.DydxHttpClient, "request_testnet_chain_header", None)):
            raise ValueError("dYdX recovery header interface unavailable")
        self.native = native
        self.network = native.DydxNetwork.TESTNET
        self.proxy_url = proxy_url
        self.http = None
        self.address: str | None = None
        self.subaccount: int | None = None
        self._observer_creation_started = False
        self._connection_owner: Any = None

    async def observer(self, address: str, subaccount: int) -> Any:
        """Connect after the account lock is held, using only the venue's fixed testnet addresses."""
        native = self.native
        self.http = native.DydxHttpClient(network=self.network, proxy_url=self.proxy_url)
        await asyncio.wait_for(self.http.fetch_and_cache_instruments(), timeout=30)
        # Constructing the owner synchronously starts no network activity; it must be stored first so that a cancellation during start/wait can be handled.
        owner = native.DydxRecoveryConnectAttempt(native.get_dydx_ws_url(self.network), address, subaccount,
                                                  "dydx-testnet-4", self.proxy_url)
        self._connection_owner = owner
        self._observer_creation_started = True
        owner.start()
        status = await asyncio.wait_for(owner.wait(), timeout=30)
        if status != "connected":
            raise ValueError("dYdX recovery observer unavailable")
        self.address, self.subaccount = address, subaccount
        return owner

    async def capture(self) -> dict[str, Any]:
        if self.http is None or self.address is None or self.subaccount is None:
            raise ValueError("dYdX recovery sources unavailable")
        return await _capture_round(self.http, self.address, self.subaccount, fill_only=True)

    async def chain_head(self) -> tuple[str, int, int]:
        if self.http is None:
            raise ValueError("dYdX recovery chain source unavailable")
        return await self.http.request_testnet_chain_header()

    async def capture_account(self) -> dict[str, Any]:
        """Full account sample for the thaw: includes positions, order statuses and funding."""
        if self.http is None or self.address is None or self.subaccount is None:
            raise ValueError("dYdX recovery sources unavailable")
        return await _capture_round(self.http, self.address, self.subaccount, include_funding=True)


async def _recover_with_native_sources(engine: Any, fingerprint: str) -> dict[str, str]:
    """Run the recovery with the fixed network and the account lock; stays pending when the real native module or the proxy is missing."""
    if engine.config.venue.upper() != "DYDX" or engine.config.mode != DEMO or engine.node is not None:
        return {"status": "pending", "reason": "account_unavailable"}
    try:
        sources = _NativeRecoverySources(_strict_recovery_proxy())
    except (AttributeError, ImportError, OSError, TypeError, ValueError):
        return {"status": "pending", "reason": "recovery_dependencies_unavailable"}
    return await _recover_with_owned_lock(engine, fingerprint, sources.observer, sources.capture, sources.chain_head,
                                          capture_account=sources.capture_account)


async def _coordinate_recovery(engine: Any, fingerprint: str, store: DydxClientIdStore, observer: Any,
                               capture: Callable[[], Awaitable[dict[str, Any]]],
                               chain_head: Callable[[], Awaitable[tuple[str, int, int]]], *,
                               clock: Callable[[], float] = time.monotonic,
                               wall_clock_ns: Callable[[], int] = time.time_ns,
                               sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> dict[str, str]:
    """Sample while holding the existing account lock; even when the backfill succeeds, the account and strategy stay pending.

    Returns for example {"status": "pending", "reason": "stream_changed"} or
    {"status": "account_pending", "reason": "fills_recorded"}. The caller is responsible for using an
    identity-verified testnet read-only Indexer, an independent chain RPC and the native observer;
    test doubles cannot serve as production data sources. The control loop schedules this only after
    a persisted pending marker or a read-only terminal-state candidate hit; it never restores trading
    permission directly.
    """
    pending = lambda reason: {"status": "pending", "reason": reason}
    if engine.config.venue.upper() != "DYDX" or engine.config.mode != DEMO or engine.node is not None:
        return pending("account_unavailable")
    try:
        with recovery_journal_access(engine):
            local = _local_snapshot(engine)
        if local is None or local["fingerprint"] != fingerprint:
            return pending("local_snapshot_unavailable")
        scope = hashlib.sha256(f"dydx-testnet-4\0{fingerprint}".encode()).hexdigest()
        if not isinstance(store, DydxClientIdStore) or store._scope != scope:
            return pending("account_lock_unavailable")
        mapping, intent = local["mapping"], local["intent"]
        if not store.verify_reserved_mapping(intent["intent_id"], intent["client_order_id"],
                                             mapping["numeric_id"], mapping["metadata"]):
            return pending("reserved_identity_mismatch")
        # Right after connecting the subscription snapshot is not delivered yet and the barrier returns None; wait a bounded time for the first cursor, after which any change is still rejected by the original rule.
        cursor = None
        for _ in range(_INITIAL_BARRIER_ATTEMPTS):
            cursor = await asyncio.wait_for(observer.barrier(), timeout=5)
            if cursor is not None:
                break
            await asyncio.sleep(_INITIAL_BARRIER_INTERVAL)
        if (not isinstance(cursor, tuple) or len(cursor) != 2
                or any(type(value) is not int or value < 0 for value in cursor)):
            return pending("stream_unavailable")
        rounds = []
        last_at = None
        for index in range(3):
            if index:
                await sleep(60)
            at = clock()
            if not isinstance(at, (int, float)) or isinstance(at, bool) or not math.isfinite(at):
                return pending("sampling_clock_invalid")
            if last_at is not None and at - last_at < 60:
                return pending("sampling_interval_short")
            if await asyncio.wait_for(observer.barrier(), timeout=5) != cursor:
                return pending("stream_changed")
            sample = await asyncio.wait_for(capture(), timeout=30)
            # Read the chain head after the REST sample, so that a slow sample does not invalidate the freshness of an earlier chain head.
            requested_ns = wall_clock_ns()
            try:
                head = await asyncio.wait_for(chain_head(), timeout=30)
            except Exception as error:
                # Do not log the raw exception (it may contain proxy credentials); keep a diagnosable category for certificate and proxy failures.
                detail = str(error).lower()
                if "connection or tls validation failed" in detail:
                    return pending("chain_connection_or_tls_unverified")
                if "certificate" in detail or "cert verify" in detail or "unknown issuer" in detail:
                    return pending("chain_tls_unverified")
                if "proxy" in detail:
                    return pending("chain_proxy_unavailable")
                return pending("chain_header_unavailable")
            received_ns = wall_clock_ns()
            if (not isinstance(head, (tuple, list)) or len(head) != 3
                    or head[0] != "dydx-testnet-4" or type(head[1]) is not int or type(head[2]) is not int or head[2] <= 0
                    or type(requested_ns) is not int or type(received_ns) is not int
                    or not 0 <= received_ns - requested_ns <= 30_000_000_000
                    # The age can only be derived from the actual block time; neither a future time nor a stale chain head may pass.
                    or not 0 <= received_ns - head[2] <= 60_000_000_000
                    or type(sample["indexer_height"]) is not int
                    or not 0 <= head[1] - sample["indexer_height"] <= 10
                    or sample["indexer_height"] <= local["prepared"]["details"]["good_til_block"]):
                return pending("chain_or_indexer_unverified")
            if await asyncio.wait_for(observer.barrier(), timeout=5) != cursor:
                return pending("stream_changed")
            rounds.append(deepcopy(sample))
            last_at = at
        if await asyncio.wait_for(observer.barrier(), timeout=5) != cursor:
            return pending("stream_changed")
        inserted = _commit_verified_order_fills(engine, fingerprint, store, local, rounds)
        # The network and SQLite cannot commit atomically across systems; a later event keeps the result pending and never thaws.
        try:
            post_cursor = await asyncio.wait_for(observer.barrier(), timeout=5)
        except asyncio.TimeoutError:
            return pending("stream_unavailable_after_commit")
        if post_cursor != cursor:
            return pending("stream_changed_after_commit")
        return {"status": "account_pending", "reason": "fills_recorded" if inserted else "already_recorded"}
    except (DydxClientIdError, JournalUnavailable, KeyError, TypeError, ValueError, asyncio.TimeoutError) as error:
        # Log the exception type and the innermost source location; only exceptions with this repo's fixed wording carry their text, the original text of network exceptions is not output.
        frame = traceback.extract_tb(error.__traceback__)[-1] if error.__traceback__ else None
        where = f" at {os.path.basename(frame.filename)}:{frame.lineno}" if frame else ""
        detail = (f": {error}" if isinstance(error, (DydxClientIdError, JournalUnavailable, ValueError, KeyError))
                  else "")
        LOGGER.warning("dYdX recovery evidence rejected: %s%s%s", type(error).__name__, where, detail)
        return pending("evidence_or_journal_unavailable")


async def _recover_with_owned_lock(engine: Any, fingerprint: str,
                                   observer_factory: Callable[[str, int], Awaitable[Any]],
                                   capture: Callable[[], Awaitable[dict[str, Any]]],
                                   chain_head: Callable[[], Awaitable[tuple[str, int, int]]], *,
                                   clock: Callable[[], float] = time.monotonic,
                                   wall_clock_ns: Callable[[], int] = time.time_ns,
                                   sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                                   capture_account: Callable[[], Awaitable[dict[str, Any]]] | None = None) -> dict[str, str]:
    """Acquire the existing account lock independently and take responsibility for releasing it; when an
    old node holds the lock or the old database is missing, nothing is created.

    The caller must provide real read-only data sources; test doubles cannot be used in production.
    """
    if engine.config.venue.upper() != "DYDX" or engine.config.mode != DEMO or engine.node is not None:
        return {"status": "pending", "reason": "account_unavailable"}
    store = observer = None
    factory_started = False
    close_failed = False
    try:
        with recovery_journal_access(engine):
            local = _local_snapshot(engine)
            if local is None or local["fingerprint"] != fingerprint:
                return {"status": "pending", "reason": "local_snapshot_unavailable"}
            details = local["prepared"]["details"]
            address, subaccount = details["account_address"], details["subaccount_number"]
            bound = engine.journal.query_one("SELECT value FROM meta WHERE key='venue_account_id'")
        if (not isinstance(address, str) or not address or type(subaccount) is not int or not 0 <= subaccount <= 127
                or hashlib.sha256(f"{address}:{subaccount}".encode("ascii")).hexdigest() != fingerprint
                or bound is None or bound["value"] != fingerprint):
            return {"status": "pending", "reason": "account_identity_mismatch"}
        # The independent flock refuses an old node that is still tearing down and still holds the account lock.
        # Use the same system-level directory as the trading node; the caller cannot pick another directory to bypass the exclusive account lock.
        store = DydxClientIdStore.acquire(default_store_root(), "dydx-testnet-4", fingerprint, existing_only=True)
        store.open_existing_readonly()
        if engine.node is not None:
            return {"status": "pending", "reason": "node_started"}
        intent, mapping = local["intent"], local["mapping"]
        if not store.verify_reserved_mapping(intent["intent_id"], intent["client_order_id"],
                                             mapping["numeric_id"], mapping["metadata"]):
            return {"status": "pending", "reason": "reserved_identity_mismatch"}
        # A cancellation or error during connect may still have created a socket; without the handle its closure cannot be proven.
        factory_started = True
        observer = await asyncio.wait_for(observer_factory(address, subaccount), timeout=30)
        if not callable(getattr(observer, "barrier", None)) or not callable(getattr(observer, "close", None)):
            raise ValueError("invalid recovery observer")
        result = await _coordinate_recovery(engine, fingerprint, store, observer, capture, chain_head,
                                            clock=clock, wall_clock_ns=wall_clock_ns, sleep=sleep)
        # After the fills are recorded, still holding the same account lock and private-stream barrier, verify the account is flat; thaw only if that passes.
        if result.get("status") == "account_pending" and capture_account is not None:
            result = await thaw_after_recovery(engine, fingerprint, observer, capture_account,
                                               clock=clock, sleep=sleep)
    except (AttributeError, DydxClientIdError, JournalUnavailable, OSError, KeyError, TypeError, ValueError,
            RuntimeError, asyncio.TimeoutError) as error:
        # Log only the exception type so that no proxy URL, account information or credential reaches the log; ID store errors use fixed wording and are safe to attach.
        detail = f": {error}" if isinstance(error, DydxClientIdError) else ""
        LOGGER.warning("dYdX recovery dependency unavailable: %s%s", type(error).__name__, detail)
        result = {"status": "pending", "reason": "recovery_dependencies_unavailable"}
    finally:
        repeated_cancel = False
        closing = None
        source = getattr(observer_factory, "__self__", None)
        # The native owner is stored before the first await; even when no observer was returned, the same owner must do the cleanup.
        closer = source._connection_owner if isinstance(source, _NativeRecoverySources) else observer
        try:
            if closer is not None:
                # On a second cancellation still wait for the independent close task; a timeout only returns pending and does not claim the connection is closed.
                closing = asyncio.ensure_future(closer.close())
                deadline = asyncio.get_running_loop().time() + _OBSERVER_CLOSE_TIMEOUT
                while not closing.done():
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        closing.cancel()
                        close_failed = True
                        break
                    try:
                        await asyncio.wait_for(asyncio.shield(closing), timeout=remaining)
                    except asyncio.CancelledError:
                        repeated_cancel = True
                    except asyncio.TimeoutError:
                        closing.cancel()
                        close_failed = True
                        break
                if closing.done() and not close_failed:
                    if closing.cancelled():
                        close_failed = True
                    elif not close_confirmed(closing.result()):
                        close_failed = True
        except Exception:
            close_failed = True
        finally:
            if store is not None:
                definitely_unstarted = (isinstance(source, _NativeRecoverySources)
                                        and source._observer_creation_started is False)
                if close_failed or (factory_started and closer is None and not definitely_unstarted):
                    quarantine(store, closer, closing)
                else:
                    store.close()
        if repeated_cancel:
            raise asyncio.CancelledError
    if close_failed:
        return {"status": "pending", "reason": "observer_close_failed"}
    return result
