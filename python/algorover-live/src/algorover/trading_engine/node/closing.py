"""Winding an instance down on the node: cancelling its orders, closing its positions, and the two ways of stopping its strategy."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import GenerateOrderStatusReport
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import OrderCancelRejected
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId
from nautilus_trader.trading.strategy import Strategy
from algorover.venues.capabilities import no_position_report_venues
from algorover.trading_engine.app import netting_resume
from algorover_core.trading.footprint import EMPTY, spot_base_currency
from algorover.trading_engine.app.operations import StepFailed
from algorover.trading_engine.node import session_common


class Closing:
    def __init__(self, session: Any) -> None:
        self.session = session

    async def _finalize_keep(self, instance_id: str) -> bool:
        declared = self.session._declared.get(instance_id)
        if (declared is None or not netting_resume.enabled(declared.instance.get("spec", {}))
                or not declared.strategy.is_stopped):
            return False
        try:
            snapshot = await self.session.snapshots._snapshot([])
            self.session.engine.reconciler.apply_snapshot(snapshot)
            payload = netting_resume.capture(self.session, declared, snapshot)
            self.session.engine.save_strategy_state(instance_id, netting_resume.KIND, payload, declared.instance["package_digest"])
            return True
        except Exception as error:  # noqa: BLE001 - an unproven stopped state is not marked resumable
            session_common.LOGGER.warning("netting keep checkpoint unavailable", extra={"instance_id": instance_id,
                                                                         "error_type": type(error).__name__})
            return False

    async def _stop_strategy(self, instance_id: str) -> bool:
        declared = self.session._declared.get(instance_id)
        if declared is None:
            return True  # not declared in this node: nothing runs
        self.session.gateway.suppress_strategy(instance_id, True)
        if declared.strategy.is_running:
            self.session.monitoring._save_one(declared)
            self.session.node.kernel.trader.stop_strategy(declared.strategy.id)
        return not declared.strategy.is_running

    def _actor(self, instance_id: str | None) -> Strategy:
        declared = self.session._declared.get(instance_id) if instance_id else None
        return declared.strategy if declared is not None else self.session.platform

    async def _cancel_orders(self, client_order_ids: list[str], instance_id: str | None, command_id: str | None) -> bool:
        cache = self.session.node.kernel.cache
        orders = [order for value in client_order_ids
                  if (order := cache.order(ClientOrderId(value))) is not None and not order.is_closed]
        return await self._cancel(orders, instance_id, command_id)

    async def _cancel_instrument_orders(self, instruments: list[str], instance_id: str | None,
                                        command_id: str | None, keep: frozenset[str] = frozenset()) -> bool:
        cache = self.session.node.kernel.cache
        instrument_ids = [InstrumentId.from_str(value) for value in instruments]
        orders = [order for instrument_id in instrument_ids for order in cache.orders_open(instrument_id=instrument_id)
                  if order.client_order_id.value not in keep]
        if not await self._cancel(orders, instance_id, command_id):
            return False
        return await session_common._venue(self.session).cancel_uncached_orders(self.session, instrument_ids, keep)

    async def _cancel(self, orders: list[Any], instance_id: str | None, command_id: str | None) -> bool:
        actor = self._actor(instance_id)
        sent = {}
        with self.session.gateway.platform(instance_id, command_id):
            for order in orders:
                if not order.is_pending_cancel:
                    sent[order.client_order_id] = order.event_count
                    actor.cancel_order(order)

        def settled(order: Any) -> bool:
            return order.is_closed or (order.client_order_id in sent and order.event_count > sent[order.client_order_id]
                                       and isinstance(order.last_event, OrderCancelRejected))

        await self.session._wait(lambda: all(settled(order) for order in orders), session_common.CANCEL_WAIT)
        remaining = [order for order in orders if not order.is_closed]
        if not remaining:
            return True
        try:
            return await asyncio.wait_for(self._ended_at_venue(remaining), session_common.CANCEL_VERIFY)
        except TimeoutError:
            return False

    async def _ended_at_venue(self, orders: list[Any]) -> bool:
        """True when the venue reports every one of ``orders`` as ended (a local order that never closes)."""
        client = self.session._exec_client()
        ended = True
        for order in orders:
            try:
                report = await client.generate_order_status_report(GenerateOrderStatusReport(
                    instrument_id=order.instrument_id, client_order_id=order.client_order_id,
                    venue_order_id=order.venue_order_id, command_id=UUID4(),
                    ts_init=self.session.node.kernel.clock.timestamp_ns()))
            except Exception as error:  # noqa: BLE001 - an unanswered query proves nothing about the order
                session_common.LOGGER.warning("order %s could not be queried after its cancel: %s", order.client_order_id,
                               type(error).__name__)
                ended = False
                continue
            status = getattr(report, "order_status", None)
            if order.is_closed:
                continue
            if status in session_common._ENDED_STATUSES:
                session_common.LOGGER.warning("order %s is %s at the venue but still open locally (filled %s of %s); "
                               "not waiting for it", order.client_order_id, session_common._REPORT_STATES[status],
                               report.filled_qty, order.quantity)
            else:
                ended = False
        return ended

    async def _close_positions(self, instruments: list[str], instance_id: str | None, command_id: str | None) -> bool:
        """Close the venue position of each instrument reduce-only at market (04 section 3.4).

        Every market gets its order before any is waited for, so one market that does not fill
        cannot keep the others from being sent (EP-410). A venue may hold an accepted market order
        until its session opens; that is sent, not failed. A refused, unloaded or never acknowledged
        market fails the step, and the error names each such market."""
        actor = self._actor(instance_id)
        cache = self.session.node.kernel.cache
        snapshot = await self.session.snapshots._snapshot(instruments)
        if not snapshot.healthy:
            return False
        held = {value: quantity for value in instruments
                if (quantity := Decimal(snapshot.positions.get(value, "0"))) != 0}
        failures: list[str] = []
        spot = self.session.blueprint.venue.upper() in no_position_report_venues()
        if spot:
            # The venue reports no spot positions (EP-557): sell what this instance bought and still holds,
            # never more than the wallet has free. Coins that were already in the wallet are no instance's
            # and stay (ADR 0024); without an instance (an instrument flatten) nothing is sold.
            own = self.session.engine.footprints().get(instance_id, EMPTY).positions if instance_id else {}
            free = {str(row.get("currency") or "").upper(): Decimal(str(row.get("free") if row.get("free") is not None
                                                                          else row.get("total") or "0"))
                    for row in snapshot.account}
            held = {value: quantity for value in instruments
                    if (quantity := min(Decimal(own.get(value, "0")),
                                        free.get(spot_base_currency(value), Decimal(0)))) > 0}
        orders: list[tuple[str, Any]] = []
        for value, quantity, params in await self._close_legs(held, failures):
            instrument_id = InstrumentId.from_str(value)
            instrument = cache.instrument(instrument_id)
            if instrument is None:
                session_common.LOGGER.warning("cannot flatten %s: instrument not loaded", value)
                failures.append(f"{value}: instrument not loaded")
                continue
            try:
                if spot:
                    size = instrument.make_qty(quantity, round_down=True)
                    if Decimal(str(size)) == 0:
                        continue
                    # A plain sell: a cash wallet cannot go short, and Bithumb refuses reduce-only orders.
                    order = actor.order_factory.market(instrument_id, OrderSide.SELL, size)
                else:
                    # The venue quantity is authoritative; a position id would make Nautilus deny the
                    # order when its local position drifted.
                    order = actor.order_factory.market(
                        instrument_id, OrderSide.SELL if quantity > 0 else OrderSide.BUY,
                        instrument.make_qty(abs(quantity)), reduce_only=True)
                with self.session.gateway.platform(instance_id, command_id):
                    if params is None:
                        actor.submit_order(order)
                    else:
                        actor.submit_order(order, params=params)
            except Exception as error:  # noqa: BLE001 - one market must not keep the others from closing
                session_common.LOGGER.warning("close order for %s was not sent: %s", value, type(error).__name__)
                failures.append(f"{value}: {type(error).__name__}")
                continue
            orders.append((value, order))
        if orders:
            await self.session._wait(lambda: all(order.is_closed for _value, order in orders), session_common.CLOSE_WAIT)
        for value, order in orders:
            reason = session_common._close_failure(order)
            if reason is not None:
                failures.append(f"{value}: {reason}")
            elif not order.is_closed:
                session_common.LOGGER.info("close order for %s is held by the venue", value)
        if failures:
            raise StepFailed("positions were not closed: " + "; ".join(failures))
        return True

    async def _close_legs(self, held: dict[str, Decimal],
                          failures: list[str]) -> list[tuple[str, Decimal, dict[str, Any] | None]]:
        """The close orders to send for ``held`` (instrument -> signed venue quantity).

        One order per instrument, except where the venue keeps a position per margin mode: there
        each position gets its own order in its own mode (``NodeBlueprint.position_legs_reader``)."""
        reader = self.session.blueprint.position_legs_reader
        if reader is None or not held:
            return [(value, quantity, None) for value, quantity in held.items()]
        symbols = {value: InstrumentId.from_str(value).symbol.value for value in held}
        try:
            venue_legs = await asyncio.wait_for(reader(self.session._exec_client(), sorted(set(symbols.values()))),
                                                session_common.LEGS_TIMEOUT)
        except Exception as error:  # noqa: BLE001 - no mode, no order
            session_common.LOGGER.warning("margin modes were not read before the close: %s", type(error).__name__)
            raise StepFailed(f"positions were not closed: margin modes not read ({type(error).__name__})") from None
        legs: list[tuple[str, Decimal, dict[str, Any] | None]] = []
        for value, quantity in held.items():
            rows = venue_legs.get(symbols[value])
            if rows is None:
                # Not a contract position (a spot holding): one order in the adapter's own mode.
                legs.append((value, quantity, None))
                continue
            sized = [(Decimal(row["quantity"]), row["margin_mode"]) for row in rows]
            if sum((size for size, _mode in sized), Decimal(0)) != quantity:
                session_common.LOGGER.warning("cannot flatten %s: venue positions %s do not add up to %s",
                               value, [(str(size), mode) for size, mode in sized], quantity)
                failures.append(f"{value}: position changed")
                continue
            for size, mode in sized:
                session_common.LOGGER.info("closing %s %s in %s margin", value, size, mode)
                legs.append((value, size, {"td_mode": mode}))
        return legs
