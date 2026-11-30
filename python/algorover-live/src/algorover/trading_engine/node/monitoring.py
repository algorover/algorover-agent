"""What a running node watches every cycle: market data and its staleness, connections, exposure snapshots, strategies that stopped themselves, and saving strategy state."""

from __future__ import annotations

import asyncio
from decimal import Decimal
import time
from typing import Any
from nautilus_trader.model.enums import PositionSide, position_side_to_str
from nautilus_trader.model.identifiers import InstrumentId
from algorover_core.trading.states import now_iso
from algorover.trading_engine.node import strategy_state
from algorover.trading_engine.app import netting_resume
from algorover.trading_engine.node.gateway import booked_realized_pnl
from algorover.trading_engine.rules.reconcile import earlier_open_time, position_opened_at
from algorover.venues.credential_check import classify
from algorover.venues.quantity_units import quantity_unit
from algorover.trading_engine.store import fills as fills_store
from algorover.trading_engine.node import connect_diagnostics
from algorover.trading_engine.node import market_view
from algorover.trading_engine.node import platform_strategy
from algorover.trading_engine.node import session_common


class Monitoring:
    def __init__(self, session: Any) -> None:
        self.session = session
        self._quantity_units_recorded: set[str] = set()

    async def _check_self_stopped(self) -> None:
        """Fail a started instance whose strategy is no longer running although the platform did not stop it.

        A strategy may stop itself on a later bar (``log.error`` + ``stop()``). Nautilus only logs it, so the
        instance stayed ``running`` while nothing traded (V4.1 UP-08). Every platform stop suppresses the
        instance in the gateway first, so those are not taken for this. The reason is read from the log
        written since the previous cycle, at most a monitor period before the stop was seen.
        """
        stopped = [(instance_id, declared) for instance_id, declared in self.session._declared.items()
                   if instance_id in self.session._started and instance_id not in self.session._self_stopped
                   and not declared.strategy.is_running
                   and not (self.session.gateway is not None and self.session.gateway.stopping(instance_id))]
        mark = self.session._monitor_log_mark
        self.session._monitor_log_mark = connect_diagnostics._nautilus_log_mark(getattr(getattr(self.session, "runner", None), "log_directory", None))
        for instance_id, declared in stopped:
            self.session._self_stopped.add(instance_id)
            detail = await self.session.startup._strategy_refusal(declared.strategy, mark, "while running")
            session_common.LOGGER.warning("strategy stopped itself while running", extra={"instance_id": instance_id,
                                                                            "params": detail})
            self.session.engine.instances.instance_failed(instance_id, "strategy_error", detail)

    async def _account_watch(self) -> None:
        if session_common._venue(self.session).owns_account_reads(self.session):
            return
        failing = False
        while True:
            wait = self.session._account_tried_at + session_common.ACCOUNT_REFRESH_SECONDS - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
                continue  # checked again: a reconciliation may have read the account meanwhile
            self.session._account_tried_at = time.monotonic()
            try:
                rows = await asyncio.wait_for(self.session.blueprint.account_reader(self.session._exec_client()), session_common.SNAPSHOT_TIMEOUT)
            except Exception as error:  # noqa: BLE001 - the next reconciliation judges health; this only shows
                if not failing:
                    session_common.LOGGER.info("account refresh failed: %s", classify(self.session.blueprint.venue, error).code,
                                extra={"params": {"venue": self.session.blueprint.venue}})
                failing = True
                continue
            failing = False
            self.session.snapshots._account_read(rows)

    def on_platform_start(self, platform: platform_strategy.PlatformStrategy) -> None:
        now = time.monotonic()
        for bar_type, (instrument, _interval) in self.session._bar_intervals.items():
            self.session._last_bar[bar_type] = now
            if not self.session.blueprint.data_clients:
                continue
            try:
                from nautilus_trader.model.data import BarType
                platform.subscribe_bars(BarType.from_str(bar_type))
            except Exception:  # noqa: BLE001 - monitoring must not stop the node
                session_common.LOGGER.exception("bar subscription failed")
        # Mark prices keep the trading page's mark and unrealised P&L on the exchange mark.
        # Quote mids are only the fallback when a venue has no mark; a venue whose adapter
        # has no mark stream (Lighter, Kalshi) is not asked for one, which would only log an
        # error per market at every node start. Instrument status is always subscribed: a
        # pause from the venue raises instrument_not_trading, and a not-supported result
        # leaves the instrument tradable. All need a data client (the simulated venue in
        # tests has none).
        marks = bool(self.session.blueprint.data_clients) and self._mark_prices_supported()
        if self.session.blueprint.data_clients and not marks:
            session_common.LOGGER.info("%s has no mark price stream; quote mids stand in", self.session.blueprint.venue)
        for value in self.session.blueprint.instruments if self.session.blueprint.data_clients else ():
            instrument_id = InstrumentId.from_str(value)
            try:
                platform.subscribe_quote_ticks(instrument_id)
            except Exception:  # noqa: BLE001
                session_common.LOGGER.exception("quote subscription failed")
            if marks:
                try:
                    platform.subscribe_mark_prices(instrument_id)
                except Exception:  # noqa: BLE001
                    session_common.LOGGER.exception("mark price subscription failed")
            try:
                platform.subscribe_instrument_status(instrument_id)
            except Exception as error:  # noqa: BLE001 - the command failed before the client answered
                session_common.LOGGER.info("instrument status unavailable for %s: %s", value, type(error).__name__)

    def _mark_prices_supported(self) -> bool:
        """Whether a data client of the node implements mark price subscriptions: the live base class only
        raises NotImplementedError, so an adapter that does not override it has no mark stream."""
        from nautilus_trader.live.data_client import LiveMarketDataClient

        base = LiveMarketDataClient._subscribe_mark_prices
        return any(getattr(type(client), "_subscribe_mark_prices", base) is not base
                   for client in self.session.node.kernel.data_engine._clients.values())

    def on_bar(self, bar: Any) -> None:
        bar_type = str(bar.bar_type)
        watched = self.session._bar_intervals.get(bar_type)
        if watched is None:
            return
        instrument, interval = watched
        now_ns = self.session.node.kernel.clock.timestamp_ns()
        if market_view.bar_event_is_stale(int(getattr(bar, "ts_event", 0) or 0), now_ns, interval):
            # An old bar must not clear the stale flag or count as a fresh delivery.
            self.session._risk(None, "market_data_stale", instrument, True)
            return
        self.session._last_bar[bar_type] = time.monotonic()
        self.session._risk(None, "market_data_stale", instrument, False)

    def on_instrument_status(self, data: Any) -> None:
        """The venue paused or resumed an instrument (08 section 1, L3 instrument_not_trading)."""
        action = getattr(getattr(data, "action", None), "name", str(getattr(data, "action", "")))
        if action in market_view.NOT_TRADING_ACTIONS:
            self.session._risk(None, "instrument_not_trading", str(data.instrument_id), True)
        elif action in market_view.TRADING_ACTIONS:
            self.session._risk(None, "instrument_not_trading", str(data.instrument_id), False)

    async def _monitor(self) -> None:
        while True:
            await asyncio.sleep(session_common.MONITOR_SECONDS)
            try:
                await self._check_self_stopped()
                self._check_bars()
                self._check_connections()
                self._check_exposure_snapshots()
                self._publish_market()
                self._record_quantity_units()
                await self._save_states(force=False)
            except Exception:  # noqa: BLE001 - the monitor must keep running
                session_common.LOGGER.exception("node monitor cycle failed")

    def _publish_market(self) -> None:
        """Open positions with their mark price and P&L for the trading page (D53)."""
        cache = self.session.node.kernel.cache
        now_ns = self.session.node.kernel.clock.timestamp_ns()
        mark_reader = getattr(cache, "mark_price", None)
        positions = []
        for position in cache.positions_open():
            instrument = position.instrument_id
            # cache.price() falls back to the last closed bar. An hourly bar would stay on
            # screen as the live mark while the page's updated_at kept moving.
            chosen = market_view.select_mark_quote(
                mark_reader(instrument) if mark_reader is not None else None,
                cache.quote_tick(instrument),
                cache.trade_tick(instrument),
                now_ns,
            )
            stale = chosen is None or market_view.mark_quote_is_stale(chosen[1], now_ns)
            price = None if chosen is None or stale else chosen[0]
            binding = self.session.gateway.binding_for(position.strategy_id) if self.session.gateway is not None else None
            signed = position.quantity.as_decimal()
            if position.side == PositionSide.SHORT:
                signed = -signed
            elif position.side == PositionSide.FLAT:
                signed = Decimal(0)
            # A rebuilt node represents an unclaimed venue position with Nautilus'
            # EXTERNAL strategy id.  Its ``ts_opened`` is the time the recovery
            # engine synthesized the position, not evidence of when the venue
            # position was actually opened.  Only use that cache timestamp for
            # positions still owned by a live strategy; an external position must
            # have a matching journal fill history or its opening time is unknown.
            journal_opened = position_opened_at(self._fill_history(str(instrument)), signed)
            cache_opened = market_view._iso_ns(position.ts_opened)
            if str(position.strategy_id) == "EXTERNAL":
                cache_opened = None
            positions.append({
                "instrument_id": str(instrument), "instance_id": binding.instance_id if binding else None,
                "side": position_side_to_str(position.side), "quantity": str(position.quantity),
                "avg_px_open": market_view._decimal_text(position.avg_px_open),
                "mark_price": str(price) if price is not None else None,
                "unrealized_pnl": market_view._money(position.unrealized_pnl(price)) if price is not None else None,
                "mark_updated_at": market_view._iso_ns(chosen[1]) if chosen is not None else None,
                "mark_stale": stale,
                "realized_pnl": booked_realized_pnl(position),
                "currency": str(position.settlement_currency),
                "ts_opened": earlier_open_time(
                    cache_opened, journal_opened),
            })
        self.session.engine.market_updated({"updated_at": now_iso(), "positions": positions})

    def _record_quantity_units(self) -> None:
        """Tell the engine once per instrument what its quantities count (coins, contracts, shares), so
        the pages can label them. An instrument the cache does not hold yet is tried again next cycle."""
        try:
            cache = self.session.node.kernel.cache
            wanted = {str(value) for value in getattr(self.session.blueprint, "instruments", ())}
            wanted.update(str(position.instrument_id) for position in cache.positions_open())
            units: dict[str, dict[str, str]] = {}
            read: set[str] = set()
            for instrument_id in sorted(wanted - self._quantity_units_recorded):
                instrument = cache.instrument(InstrumentId.from_str(instrument_id))
                if instrument is None:
                    continue
                unit = quantity_unit(instrument)
                if unit is not None:
                    units[instrument_id] = unit
                read.add(instrument_id)
            self.session.engine.quantity_units_seen(units)
            self._quantity_units_recorded.update(read)
        except Exception:  # noqa: BLE001 - a label must not interrupt monitoring
            session_common.LOGGER.exception("quantity units not recorded")

    def _fill_history(self, instrument_id: str) -> list[dict[str, Any]]:
        """Real and stored fills for one instrument, oldest first. Empty when the journal cannot be read."""
        try:
            return fills_store.history_of_instrument(self.session.engine.journal, instrument_id)
        except Exception:  # noqa: BLE001 - a history read must not blank the open positions
            session_common.LOGGER.exception("fill history unavailable")
            return []

    def _check_bars(self) -> None:
        now = time.monotonic()
        for bar_type, (instrument, interval) in self.session._bar_intervals.items():
            if now - self.session._last_bar.get(bar_type, now) > 2 * interval:
                self.session._risk(None, "market_data_stale", instrument, True)

    def _check_connections(self) -> None:
        kernel = self.session.node.kernel
        exec_ok = kernel.exec_engine.check_connected()
        data_ok = kernel.data_engine.check_connected()
        if not exec_ok and "exec" not in self.session._disconnected:
            self.session._disconnected.add("exec")
            self.session.engine.node_degraded("execution_disconnected", "execution_disconnected")
        elif exec_ok and "exec" in self.session._disconnected:
            self.session._disconnected.discard("exec")
            asyncio.ensure_future(self._recover_after_reconnect())
        for instrument in self.session.blueprint.instruments:
            self.session._risk(None, "market_data_disconnected", instrument, not data_ok)

    async def _recover_after_reconnect(self) -> None:
        snapshot = await self.session.snapshots._snapshot()
        if snapshot.healthy:
            self.session.engine.reconciler.apply_snapshot(snapshot)
            self.session.engine.node_phase("ready")
        else:
            self.session._disconnected.add("exec")

    def _check_exposure_snapshots(self) -> None:
        from algorover_backtest_core.exposure_gate import account_exposure_snapshot

        kernel = self.session.node.kernel
        for instance_id, declared in self.session._declared.items():
            if declared.binding.exposure_guard is None or not declared.strategy.is_running:
                continue
            try:
                account_exposure_snapshot(kernel.portfolio, kernel.cache,
                                          [InstrumentId.from_str(i) for i in declared.binding.instruments])
                self._snapshot_problem(instance_id, "exposure", False)
            except Exception:  # noqa: BLE001 - any failure means the snapshot is unavailable
                self._snapshot_problem(instance_id, "exposure", True)

    def _snapshot_problem(self, instance_id: str, problem: str, active: bool) -> None:
        problems = self.session._problems.setdefault(instance_id, set())
        (problems.add if active else problems.discard)(problem)
        code = {"exposure": "snapshot_unavailable", "state": "strategy_state_unavailable"}[problem]
        self.session._risk(instance_id, code, "*", active)

    async def _save_states(self, *, force: bool) -> None:
        for declared in self.session._declared.values():
            if force or declared.strategy.is_running:
                self._save_one(declared)

    def _save_one(self, declared: session_common._Declared) -> None:
        """Persist the strategy's state when it changed (17 section 5)."""
        instance_id = declared.binding.instance_id
        if declared.resume == "none" or netting_resume.enabled(declared.instance.get("spec", {})):
            # The designated strategies save a trusted checkpoint only at the final keep-position confirmation
            # boundary; a snapshot taken while running must not overwrite it.
            return
        try:
            captured = strategy_state.capture(declared.strategy, declared.resume)
        except Exception:  # noqa: BLE001 - strategy on_save may raise
            session_common.LOGGER.exception("strategy state capture failed", extra={"instance_id": instance_id})
            self._snapshot_problem(instance_id, "state", True)
            return
        if captured is None:
            return
        kind, payload = captured
        if len(payload) > strategy_state.MAX_STATE_BYTES:
            if "state" not in self.session._problems.get(instance_id, set()):
                self.session.engine.note("strategy_state_too_large", instance_id, {"instance_id": instance_id, "bytes": len(payload)})
            self._snapshot_problem(instance_id, "state", True)
            return
        if payload != declared.last_saved:
            self.session.engine.save_strategy_state(instance_id, kind, payload, declared.instance["package_digest"])
            declared.last_saved = payload
        self._snapshot_problem(instance_id, "state", False)
