"""The Nautilus node of one trading account (docs/architecture/design/07 sections 1 and 9).

Decision D11: the node runs on the engine process's **main thread**
(``runner.py::NodeRunner``). Nautilus installs signal handlers when a node is constructed,
which is only possible on the main thread, and the runner holds the process's single
logging guard so nodes can be rebuilt in the same process. The controller and protocol threads talk to the running session through
``asyncio.run_coroutine_threadsafe``; strategy and cache objects are only touched on the
node loop.

A session is one build of the node:

    connecting → (Nautilus connect + reconciliation) → syncing → account read, account
    binding, claiming and admission → strategy state restore → strategies start → ready

Every step reports its outcome to the engine; a failed step ends the session with a
reason and the controller rebuilds with backoff. The session never pretends to run.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import threading
import time
from typing import TYPE_CHECKING, Any, Callable
from nautilus_trader.live.node import TradingNode
from algorover.trading_engine.errors import NodeUnavailable
from algorover.trading_engine.node.gateway import IntentGateway
from algorover.venues.node_blueprint import NodeBlueprint
from algorover.trading_engine.rules.reconcile import Snapshot
from algorover.trading_engine.node import connect_diagnostics
from algorover.trading_engine.node import market_view
from algorover.trading_engine.node import platform_strategy
from algorover.trading_engine.node import session_common
from functools import cached_property
from algorover.trading_engine.node.build import Build
from algorover.trading_engine.node.startup import Startup
from algorover.trading_engine.node.snapshots import Snapshots
from algorover.trading_engine.node.closing import Closing
from algorover.trading_engine.node.monitoring import Monitoring


if TYPE_CHECKING:
    from algorover.trading_engine.node.runner import NodeRunner


class NodeSession:
    """One build of the node; implements the engine's ``NodeHost`` protocol."""

    @cached_property
    def build(self) -> Build:
        return Build(self)

    @cached_property
    def startup(self) -> Startup:
        return Startup(self)

    @cached_property
    def snapshots(self) -> Snapshots:
        return Snapshots(self)

    @cached_property
    def closing(self) -> Closing:
        return Closing(self)

    @cached_property
    def monitoring(self) -> Monitoring:
        return Monitoring(self)

    def __init__(self, runner: "NodeRunner", engine: Any) -> None:
        self.runner = runner
        self.engine = engine
        self.instance_ids: frozenset[str] = frozenset()
        self._instances: list[dict[str, Any]] = []
        self._state = "new"                 # new | requested | building | running | ended
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event: asyncio.Event | None = None
        self._ended = threading.Event()
        self._cancelled = False
        self.node: TradingNode | None = None
        self.gateway: IntentGateway | None = None
        self.blueprint: NodeBlueprint | None = None
        self.platform: platform_strategy.PlatformStrategy | None = None
        self._declared: dict[str, session_common._Declared] = {}
        self._starting_capital: dict[str, float] = {}
        self._trader_start_requested = False
        # Demo abnormal recovery can take over only before the real trader starts; both paths share the engine
        # gate.
        self._recovery_stop_requested = False
        self._recovery_trader_start_begun = False
        self._reconcile_started = False
        self._last_bar: dict[str, float] = {}
        self._bar_intervals: dict[str, tuple[str, float]] = {}
        self._disconnected: set[str] = set()
        self._end_reason: str | None = None
        self._reported: dict[tuple[str | None, str, str], bool] = {}
        self._problems: dict[str, set[str]] = {}
        self._connects: list[tuple[Any, connect_diagnostics._ConnectRecord]] = []
        self._via_company_proxy = False
        self._health_detail = ""
        self._hedged: set[str] = set()  # instruments last seen with long and short legs (noted once)
        self._commission_history_checked = False  # one history pass per session replaces stored fees
        self._account_tried_at = 0.0  # monotonic time of the latest account read attempt, whoever made it
        self._started: set[str] = set()       # instances whose strategy started running in this session
        self._self_stopped: set[str] = set()  # started instances failed because their strategy stopped itself
        self._monitor_log_mark: tuple[Path, int] | None = None  # the Nautilus log end at the last monitor cycle

    @property
    def running(self) -> bool:
        return self._state in {"requested", "building", "running"}

    def start(self, instances: list[dict[str, Any]]) -> None:
        self._instances = list(instances)
        self.instance_ids = frozenset(row["instance_id"] for row in instances)
        self._state = "requested"
        self.runner.submit(self)

    def stop(self, *, timeout: float = 60.0) -> None:
        if self._state in {"new", "ended"}:
            return
        if self._state == "requested":
            self._cancelled = True
        loop, event = self._loop, self._stop_event
        if loop is not None and event is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass
        if threading.current_thread() is not threading.main_thread():
            self._ended.wait(timeout)

    def stop_strategy(self, instance_id: str) -> bool:
        return bool(self._call(self.closing._stop_strategy(instance_id), session_common.STEP_TIMEOUT))

    def finalize_keep(self, instance_id: str) -> bool:
        """The designated strategies produce their final checkpoint after the keep-position confirmation; other strategies do not call this."""
        return bool(self._call(self.closing._finalize_keep(instance_id), session_common.STEP_TIMEOUT))

    def cancel_orders(self, client_order_ids: list[str], instance_id: str | None, command_id: str | None) -> bool:
        return bool(self._call(self.closing._cancel_orders(client_order_ids, instance_id, command_id), session_common.CANCEL_WAIT + session_common.CANCEL_VERIFY + session_common.STEP_SLACK))

    def cancel_instrument_orders(self, instruments: list[str], instance_id: str | None,
                                 command_id: str | None, keep: frozenset[str] = frozenset()) -> bool:
        return bool(self._call(self.closing._cancel_instrument_orders(instruments, instance_id, command_id, keep),
                               session_common.CANCEL_WAIT + session_common.CANCEL_VERIFY + session_common.STEP_SLACK))

    def close_positions(self, instruments: list[str], instance_id: str | None, command_id: str | None) -> bool:
        return bool(self._call(self.closing._close_positions(instruments, instance_id, command_id),
                               session_common.SNAPSHOT_TIMEOUT + session_common.LEGS_TIMEOUT + session_common.CLOSE_WAIT + session_common.STEP_SLACK))

    def reconcile_snapshot(self) -> Snapshot:
        return self._call(self.snapshots._snapshot())

    def query_order(self, client_order_id: str, instrument_id: str) -> dict[str, Any] | None:
        return self._call(self.snapshots._query_order(client_order_id, instrument_id))

    def order_absence_authoritative(self) -> bool:
        """Whether an order query returning None only means the venue explicitly found no such order (declared by the
        execution client itself, EP-601).

        Adapters that do not declare it also report a network failure as None, so their not-found cannot be evidence
        that an accepted order is absent."""
        try:
            client = self._exec_client()
        except (AttributeError, StopIteration):
            return False
        return getattr(client, "order_absence_authoritative", False) is True

    def save_all_strategy_states(self) -> None:
        self._call(self.monitoring._save_states(force=True))

    def _call(self, coroutine: Any, timeout: float = session_common.CALL_TIMEOUT) -> Any:
        loop = self._loop
        if self._state != "running" or loop is None or loop.is_closed():
            coroutine.close()
            raise NodeUnavailable("node is not running")
        future = asyncio.run_coroutine_threadsafe(coroutine, loop)
        try:
            return future.result(timeout)
        except TimeoutError as error:
            future.cancel()
            raise NodeUnavailable("node call timed out") from error

    def run_blocking(self) -> None:
        if self._cancelled:
            self._finish(None)
            return
        self._state = "building"
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        loop.set_exception_handler(lambda _loop, context: session_common.LOGGER.error(
            "node loop error: %s", context.get("message"), exc_info=context.get("exception")))
        self._stop_event = asyncio.Event()
        reason: str | None = None
        try:
            self.build._build(loop)
            reason = loop.run_until_complete(self._main())
        except Exception:  # noqa: BLE001 - every failure ends the session with a reason
            session_common.LOGGER.exception("node session failed")
            reason = self._end_reason or "node_failed"
            self.engine.node_phase("connecting", reason)
        finally:
            self._teardown(loop)
            self._finish(reason)

    def _finish(self, reason: str | None) -> None:
        self._state = "ended"
        self._ended.set()
        self.engine.node_stopped(reason)

    async def _main(self) -> str | None:
        refused = await session_common._venue(self).ownership_refusal(self)
        if refused is not None:
            return refused
        startup = asyncio.ensure_future(self.node.kernel.start_async())
        stop = asyncio.ensure_future(self._stop_event.wait())
        await asyncio.wait({startup, stop}, return_when=asyncio.FIRST_COMPLETED)
        if not startup.done():
            startup.cancel()
            await asyncio.gather(startup, return_exceptions=True)
            return None
        stop.cancel()
        startup.result()
        if not self._trader_start_requested:
            return self.startup._startup_failed()
        inline = session_common._venue(self).startup_snapshot_instruments(self)
        if inline is not None:
            snapshot = await self.snapshots._snapshot(instruments=inline)
        else:
            # The first snapshot can take very long (EP-448: about 10 minutes for Lighter's two hundred plus
            # markets), and a stop request must not wait for it to finish: whichever comes first wins; on a
            # stop this snapshot is abandoned and no strategy has started.
            reading = asyncio.ensure_future(self.snapshots._snapshot())
            stop = asyncio.ensure_future(self._stop_event.wait())
            await asyncio.wait({reading, stop}, return_when=asyncio.FIRST_COMPLETED)
            if not reading.done():
                reading.cancel()
                await asyncio.gather(reading, return_exceptions=True)
                return None
            stop.cancel()
            snapshot = reading.result()
        if not snapshot.healthy:
            # An empty account was read: nothing is wrong with reading it, so it has its own reason.
            reason = "account_empty" if (snapshot.problem or {}).get("code") == "account_empty" else "account_unavailable"
            session_common.LOGGER.warning("node startup failed: %s", reason, extra={"params": {"detail": self._health_detail}})
            self.engine.node_phase("syncing", reason, {"detail": self._health_detail})
            return reason
        opening_probe = self.startup._opening_probe()
        if opening_probe is not None:
            if not await self._wait(lambda: opening_probe(require_running=False), 15):
                cause = session_common._venue(self).startup_incomplete_cause(self)
                if cause is not None:
                    self.engine.node_phase("syncing", "startup_incomplete", {"cause": cause})
                    return "startup_incomplete"
                return "account_unavailable"
        if session_common._venue(self).binds_on_verified_snapshot:
            bound = self.engine.bind_venue_account(self.blueprint.venue_account_id, verified_snapshot=True)
        else:
            bound = self.engine.bind_venue_account(self.blueprint.venue_account_id)
        if not bound:
            return "venue_account_mismatch"
        refused = session_common._venue(self).finalize_startup(self)
        if refused is not None:
            return refused
        admitted = set(self.engine.node_admission(snapshot))
        self.startup._verify_leverage()
        equity = market_view._equity(snapshot, self.startup._base_currency())
        refused = session_common._venue(self).trader_start_refusal(self)
        if refused is not None:
            return refused
        await self.startup._start_trader(admitted, equity)
        self._state = "running"
        self.engine.node_phase("ready")
        return await self._serve()

    async def _serve(self) -> str | None:
        kernel = self.node.kernel
        queues = [
            kernel.data_engine.get_cmd_queue_task(), kernel.data_engine.get_req_queue_task(),
            kernel.data_engine.get_res_queue_task(), kernel.data_engine.get_data_queue_task(),
            kernel.risk_engine.get_cmd_queue_task(), kernel.risk_engine.get_evt_queue_task(),
            kernel.exec_engine.get_cmd_queue_task(), kernel.exec_engine.get_evt_queue_task(),
        ]
        engines = asyncio.ensure_future(asyncio.gather(*[q for q in queues if q is not None], return_exceptions=True))
        stop = asyncio.ensure_future(self._stop_event.wait())
        monitor = asyncio.ensure_future(self.monitoring._monitor())
        account = asyncio.ensure_future(self.monitoring._account_watch())
        done, _ = await asyncio.wait({engines, stop}, return_when=asyncio.FIRST_COMPLETED)
        monitor.cancel()
        account.cancel()
        reason = None if stop in done else "node_stopped_unexpectedly"
        await self._stop_kernel()
        engines.cancel()
        stop.cancel()
        await asyncio.gather(engines, stop, monitor, account, return_exceptions=True)
        return reason

    async def _stop_kernel(self) -> None:
        kernel = self.node.kernel
        await self.monitoring._save_states(force=True)
        if self.gateway is not None:
            # Leaving the node (rebuild, idle release, drain) keeps orders and positions:
            # the strategies' on_stop commands are suppressed (17 section 4).
            for instance_id in self._declared:
                self.gateway.suppress_strategy(instance_id, True)
        await session_common._venue(self).before_kernel_stop(self, kernel)
        if kernel.is_running():
            await kernel.stop_async()

    def _teardown(self, loop: asyncio.AbstractEventLoop) -> None:
        try:
            if self.node is not None:
                if self.node.kernel.is_running() and not loop.is_closed():
                    loop.run_until_complete(self.node.kernel.stop_async())
                # Cancel leftover tasks (adapters, reconnect recovery) while the loop still runs:
                # node.dispose() closes the loop, after which nothing can be cancelled (P32).
                self._cancel_pending(loop)
                if self.gateway is not None:
                    # The exposure reservations keep the session's Cache alive otherwise (P33).
                    from algorover_backtest_core.exposure_gate import release_exposure_hard_gate

                    release_exposure_hard_gate(self.node.kernel.risk_engine, self.node.kernel.cache)
                self.node.dispose()
        except Exception:  # noqa: BLE001
            session_common.LOGGER.exception("node disposal failed")
        finally:
            self._cancel_pending(loop)
            if not loop.is_closed():
                loop.close()
            session_common._venue(self).session_closed(self)
            asyncio.set_event_loop(None)
            handler = self.runner._signal_handler
            if handler is not None:
                self.runner.on_signal(handler)

    @staticmethod
    def _cancel_pending(loop: asyncio.AbstractEventLoop) -> None:
        if loop.is_closed():
            return
        pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))

    def _risk(self, instance_id: str | None, code: str, scope: str, active: bool) -> None:
        """Report a risk condition to the engine only when it changes."""
        key = (instance_id, code, scope)
        if self._reported.get(key) == active:
            return
        self._reported[key] = active
        self.engine.risk_event(instance_id, code, scope, active)

    async def _wait(self, condition: Callable[[], bool], timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return True
            await asyncio.sleep(0.1)
        return condition()

    def _exec_client(self) -> Any:
        return next(iter(self.node.kernel.exec_engine._clients.values()))
