"""How the cancel step handles orders that have ended at the venue but not locally (node/closing.py, Closing._cancel).

Real scenario: an OKX spot market buy is placed by coin quantity, the filled amount is slightly below the
order quantity, OKX marks the order filled while Nautilus stays at partially filled; a cancel only gets
"order has ended" back, and the local order never closes.
"""

from __future__ import annotations

import asyncio
import unittest
from contextlib import contextmanager
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from nautilus_trader.model.enums import OrderStatus
from nautilus_trader.model.events import OrderCancelRejected
from nautilus_trader.model.identifiers import AccountId, ClientOrderId, InstrumentId, StrategyId, TraderId, VenueOrderId
from nautilus_trader.core.uuid import UUID4

from algorover.trading_engine.node import node_host
from algorover.trading_engine.node.node_host import NodeSession
from algorover.trading_engine.node import session_common as node_session_common


class _Order:
    """An order Nautilus still holds open: 0.00146662 of 0.00146690 filled, PARTIALLY_FILLED."""

    def __init__(self, name: str) -> None:
        self.client_order_id = ClientOrderId(name)
        self.venue_order_id = VenueOrderId(f"V-{name}")
        self.instrument_id = InstrumentId.from_str("BTC-USDT.OKX")
        self.quantity = "0.00146690"
        self.is_closed = False
        self.is_pending_cancel = False
        self.events: list = []

    @property
    def event_count(self) -> int:
        return len(self.events)

    @property
    def last_event(self):
        return self.events[-1] if self.events else None


def _rejected(order: _Order) -> OrderCancelRejected:
    return OrderCancelRejected(
        trader_id=TraderId("T-1"), strategy_id=StrategyId("S-1"), instrument_id=order.instrument_id,
        client_order_id=order.client_order_id, venue_order_id=order.venue_order_id, account_id=AccountId("OKX-1"),
        reason="Order cancellation failed as the order has been filled, canceled or does not exist",
        event_id=UUID4(), ts_event=0, ts_init=0)


def _session(orders: list[_Order], reports: dict, *, on_cancel) -> tuple[NodeSession, AsyncMock]:
    async def answer(command):
        value = reports.get(command.client_order_id.value)
        if isinstance(value, Exception):
            raise value
        return value

    query = AsyncMock(side_effect=answer)

    @contextmanager
    def platform(instance_id, command_id):
        yield

    session = object.__new__(NodeSession)
    session.node = NS(kernel=NS(exec_engine=NS(_clients={"OKX": NS(generate_order_status_report=query)}),
                                clock=NS(timestamp_ns=lambda: 0)))
    session.gateway = NS(platform=platform)
    session._declared = {}
    session.platform = NS(cancel_order=on_cancel)
    return session, query


def _report(status: OrderStatus, filled: str = "0.00146662"):
    return NS(order_status=status, filled_qty=filled)


def _reject(order: _Order) -> None:
    order.events.append(_rejected(order))


class CancelVenueEndedTests(unittest.TestCase):
    def run_cancel(self, orders, reports, on_cancel=_reject):
        session, query = _session(orders, reports, on_cancel=on_cancel)
        with patch.object(node_session_common, "CANCEL_WAIT", 0.3):
            return asyncio.run(session.closing._cancel(orders, None, None)), query

    def test_orders_the_venue_reports_filled_do_not_block_the_step(self) -> None:
        orders = [_Order("O-1"), _Order("O-2"), _Order("O-3")]
        done, query = self.run_cancel(orders, {order.client_order_id.value: _report(OrderStatus.FILLED) for order in orders})
        self.assertTrue(done)
        self.assertEqual(query.await_count, 3)
        # the query names the venue order id: some venues cannot find a finished order by client id alone
        self.assertEqual(query.await_args_list[0].args[0].venue_order_id, orders[0].venue_order_id)

    def test_cancelled_and_expired_at_the_venue_count_as_ended(self) -> None:
        for status in (OrderStatus.CANCELED, OrderStatus.EXPIRED, OrderStatus.REJECTED):
            with self.subTest(status=status):
                done, _ = self.run_cancel([_Order("O-1")], {"O-1": _report(status)})
                self.assertTrue(done)

    def test_an_order_the_venue_still_has_open_fails_the_step(self) -> None:
        for status in (OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED, OrderStatus.PENDING_CANCEL):
            with self.subTest(status=status):
                orders = [_Order("O-1"), _Order("O-2")]
                done, _ = self.run_cancel(orders, {"O-1": _report(OrderStatus.FILLED), "O-2": _report(status)})
                self.assertFalse(done)

    def test_an_order_the_venue_does_not_find_or_cannot_answer_fails_the_step(self) -> None:
        for answer in (None, RuntimeError("timeout")):
            with self.subTest(answer=answer):
                done, _ = self.run_cancel([_Order("O-1")], {"O-1": answer})
                self.assertFalse(done)

    def test_orders_that_close_locally_are_not_queried(self) -> None:
        def close(order: _Order) -> None:
            order.is_closed = True

        done, query = self.run_cancel([_Order("O-1")], {}, on_cancel=close)
        self.assertTrue(done)
        query.assert_not_awaited()

    def test_no_reply_to_the_cancel_still_asks_the_venue_after_the_wait(self) -> None:
        done, query = self.run_cancel([_Order("O-1")], {"O-1": _report(OrderStatus.FILLED)}, on_cancel=lambda order: None)
        self.assertTrue(done)
        self.assertEqual(query.await_count, 1)

    def test_a_venue_that_does_not_answer_in_time_fails_the_step(self) -> None:
        async def never(command):
            await asyncio.sleep(5)

        orders = [_Order("O-1")]
        session, _ = _session(orders, {}, on_cancel=_reject)
        session.node.kernel.exec_engine._clients["OKX"].generate_order_status_report = never
        with patch.object(node_session_common, "CANCEL_WAIT", 0.2), patch.object(node_session_common, "CANCEL_VERIFY", 0.2):
            self.assertFalse(asyncio.run(session.closing._cancel(orders, None, None)))


if __name__ == "__main__":
    unittest.main()
