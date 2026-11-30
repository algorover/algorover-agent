"""Startup reconciliation on a real Nautilus LiveExecutionEngine: what a newly declared instance
gets from the venue's order history (node_host ``_build``: filtered_client_order_ids, and
``_seed_reconciliation_owners``: only the instance's journaled orders are its own, 07 section 9)."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.common.providers import InstrumentProvider
from nautilus_trader.config import StrategyConfig
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.reports import FillReport, OrderStatusReport, PositionStatusReport
from nautilus_trader.live.config import LiveExecEngineConfig
from nautilus_trader.live.execution_engine import LiveExecutionEngine
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.enums import (
    AccountType, LiquiditySide, OrderSide, OrderStatus, OrderType, PositionSide, TimeInForce,
)
from nautilus_trader.model.identifiers import (
    AccountId, ClientId, ClientOrderId, StrategyId, TradeId, TraderId, Venue, VenueOrderId,
)
from nautilus_trader.model.objects import Money, Price, Quantity
from nautilus_trader.portfolio.portfolio import Portfolio
from nautilus_trader.test_kit.mocks.exec_clients import MockLiveExecutionClient
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.component import TestComponentStubs
from nautilus_trader.test_kit.stubs.events import TestEventStubs
from nautilus_trader.trading.strategy import Strategy
from algorover.trading_engine.node.startup import Startup
from algorover.trading_engine.node import build as node_build

INSTRUMENT = TestInstrumentProvider.btcusdt_perp_binance()
ACCOUNT = AccountId("BINANCE-001")
# The earlier instance r1: two round trips (+10, -2). The venue lists the newest order first.
R1_ORDERS = [("O-R1-1", OrderSide.BUY, "100", 1), ("O-R1-2", OrderSide.SELL, "110", 2),
             ("O-R1-3", OrderSide.BUY, "120", 3), ("O-R1-4", OrderSide.SELL, "118", 4)]
R1_IDS = [client_order_id for client_order_id, *_ in R1_ORDERS]


def _reconcile(orders: list[tuple], position: tuple[PositionSide, str, str | None], skipped: list[str],
               reduce_only: frozenset[str] = frozenset(), owned: frozenset[str] | None = None,
               holds_position: bool = False):
    """Reconcile the venue history into a node whose only strategy is r2.

    ``owned``: the client order ids the journal records as r2's (default: the ``O-R2-`` ones);
    ``holds_position``: the journal says r2 holds the instrument's position."""

    async def run():
        loop = asyncio.get_running_loop()
        clock, trader_id = LiveClock(), TraderId("TRADER-001")
        msgbus = MessageBus(trader_id=trader_id, clock=clock)
        cache = TestComponentStubs.cache()
        portfolio = Portfolio(msgbus=msgbus, cache=cache, clock=clock)
        engine = LiveExecutionEngine(loop=loop, msgbus=msgbus, cache=cache, clock=clock, config=LiveExecEngineConfig(
            filtered_client_order_ids=[ClientOrderId(value) for value in skipped] or None))
        client = MockLiveExecutionClient(loop=loop, client_id=ClientId("BINANCE"), venue=Venue("BINANCE"),
                                         account_type=AccountType.MARGIN, base_currency=USDT,
                                         instrument_provider=InstrumentProvider(), msgbus=msgbus, cache=cache, clock=clock)
        portfolio.update_account(TestEventStubs.margin_account_state(account_id=ACCOUNT))
        engine.register_client(client)
        cache.add_instrument(INSTRUMENT)
        strategy = Strategy(StrategyConfig(order_id_tag="R2", oms_type="NETTING"))
        strategy.register(trader_id=trader_id, portfolio=portfolio, msgbus=msgbus, cache=cache, clock=clock)
        engine.register_oms_type(strategy)
        mine = owned if owned is not None else frozenset(o[0] for o in orders if o[0].startswith("O-R2-"))
        engine.set_reconciliation_owners({ClientOrderId(value): strategy.id for value in mine}, {},
                                         {INSTRUMENT.id: strategy.id} if holds_position else {})
        events: list = []
        msgbus.subscribe("events.position.*", events.append)
        for index, (client_order_id, side, price, second) in reversed(list(enumerate(orders, start=1))):
            venue_order_id, ts = VenueOrderId(str(index)), second * 1_000_000_000
            client.add_order_status_report(OrderStatusReport(
                account_id=ACCOUNT, instrument_id=INSTRUMENT.id, client_order_id=ClientOrderId(client_order_id),
                venue_order_id=venue_order_id, order_side=side, order_type=OrderType.MARKET,
                time_in_force=TimeInForce.GTC, order_status=OrderStatus.FILLED, quantity=Quantity.from_str("1.000"),
                filled_qty=Quantity.from_str("1.000"), avg_px=Decimal(price),
                reduce_only=client_order_id in reduce_only, report_id=UUID4(),
                ts_accepted=ts, ts_last=ts, ts_init=ts))
            client.add_fill_reports(venue_order_id, [FillReport(
                account_id=ACCOUNT, instrument_id=INSTRUMENT.id, venue_order_id=venue_order_id,
                trade_id=TradeId(f"T-{index}"), order_side=side, last_qty=Quantity.from_str("1.000"),
                last_px=Price.from_str(price + ".0"), commission=Money(0, USDT), liquidity_side=LiquiditySide.TAKER,
                report_id=UUID4(), ts_event=ts, ts_init=ts, client_order_id=ClientOrderId(client_order_id))])
        side, quantity, avg_px = position
        client.add_position_status_report(PositionStatusReport(
            account_id=ACCOUNT, instrument_id=INSTRUMENT.id, position_side=side,
            quantity=Quantity.from_str(quantity), avg_px_open=Decimal(avg_px) if avg_px else None,
            report_id=UUID4(), ts_last=0, ts_init=0))
        healthy = await engine.reconcile_execution_state()
        return healthy, events, cache

    return asyncio.run(run())


FLAT = (PositionSide.FLAT, "0.000", None)


class StartupReconciliationTests(unittest.TestCase):
    def test_another_instances_history_is_never_the_new_instances(self) -> None:
        """r2 showed +6.95 USDT when Nautilus replayed r1's orders into it. Not journaled as r2's, they are
        EXTERNAL even when the skip list misses them, and skipped ones are not replayed at all."""
        healthy, events, cache = _reconcile(R1_ORDERS, FLAT, skipped=[])
        self.assertTrue(healthy)
        self.assertEqual({str(order.strategy_id) for order in cache.orders()}, {"EXTERNAL"})
        self.assertNotIn("Strategy-R2", {str(event.strategy_id) for event in events})

        healthy, events, cache = _reconcile(R1_ORDERS, FLAT, skipped=R1_IDS)
        self.assertTrue(healthy)
        self.assertEqual((cache.orders(), events), ([], []))

    def test_the_claiming_instances_own_position_is_still_reconciled(self) -> None:
        orders = [*R1_ORDERS, ("O-R2-1", OrderSide.BUY, "130", 5)]
        healthy, events, cache = _reconcile(orders, (PositionSide.LONG, "1.000", "130"), skipped=R1_IDS)
        self.assertTrue(healthy)
        self.assertEqual([str(order.client_order_id) for order in cache.orders()], ["O-R2-1"])
        self.assertEqual([type(event).__name__ for event in events], ["PositionOpened"])
        position = cache.positions_open()[0]
        self.assertEqual((str(position.strategy_id), position.signed_qty, position.avg_px_open),
                         ("Strategy-R2", 1.0, 130.0))

    def test_a_reduce_only_close_in_the_history_is_replayed_after_its_open(self) -> None:
        """The venue lists the close first: it must not hit the reduce-only guard and leave the open as a position."""
        orders = R1_ORDERS[:2]
        healthy, events, cache = _reconcile(orders, FLAT, skipped=[], reduce_only=frozenset({"O-R1-2"}),
                                            owned=frozenset({"O-R1-1", "O-R1-2"}))
        self.assertTrue(healthy)
        self.assertEqual({str(order.client_order_id) for order in cache.orders()}, {"O-R1-1", "O-R1-2"})  # no alignment order
        self.assertEqual([type(event).__name__ for event in events], ["PositionOpened", "PositionClosed"])
        self.assertEqual(events[-1].realized_pnl.as_decimal(), Decimal("10"))
        self.assertEqual(cache.positions_open(), [])
        self.assertEqual({str(order.strategy_id) for order in cache.orders()}, {"Strategy-R2"})

    def test_a_manual_order_that_filled_on_the_instrument_stays_external(self) -> None:
        """Bitget Demo 2026-11-21: a manual LIMIT BUY (UUID client id) was claimed and its 0.25 long shown as the probe's."""
        manual = ("817673a1-b5cc-4bc6-affa-e6f23ed4974f", OrderSide.BUY, "100", 1)
        healthy, events, cache = _reconcile([manual], (PositionSide.LONG, "1.000", "100"), skipped=[])
        self.assertTrue(healthy)
        self.assertEqual([str(position.strategy_id) for position in cache.positions_open()], ["EXTERNAL"])
        self.assertEqual(cache.positions_open(strategy_id=StrategyId("Strategy-R2")), [])

    def test_a_position_opened_before_the_window_stays_with_the_instance_holding_it(self) -> None:
        """EP-606: resumed after a keep stop, the journal still says r2 holds 1.0 but no fill is in the window."""
        for holds, owner in ((True, "Strategy-R2"), (False, "EXTERNAL")):
            with self.subTest(holds_position=holds):
                healthy, _, cache = _reconcile([], (PositionSide.LONG, "1.000", "100"), skipped=[], holds_position=holds)
                self.assertTrue(healthy)
                self.assertEqual([(str(p.strategy_id), p.signed_qty) for p in cache.positions_open()], [(owner, 1.0)])


class NodeBuildTests(unittest.TestCase):
    def test_the_node_reconciles_the_window_the_engine_asks_for(self) -> None:
        from algorover.trading_engine.node import node_host

        instrument = INSTRUMENT.id.value
        session = node_host.NodeSession.__new__(node_host.NodeSession)
        session._instances = [{"instance_id": "si_1", "spec": {"instruments": [instrument]}}]
        session.instance_ids = frozenset({"si_1"})
        session.engine = Mock()
        session.engine.node_instruments.return_value = []
        session.engine.reconciliation_skipped_orders.return_value = []
        session.engine.reconciliation_lookback_mins.return_value = 15
        blueprint = SimpleNamespace(venue="BINANCE", instruments=[instrument], data_clients={}, exec_clients={})
        session.runner = SimpleNamespace(
            _blueprint_factory=lambda _instances, _extra: blueprint,
            timeouts={**dict.fromkeys(("open_check", "check_startup_delay", "connection", "reconciliation", "portfolio",
                                       "disconnection", "post_stop"), 1), "position_check": 30})

        class Built(Exception):
            pass

        with patch.object(node_build, "TradingNode", side_effect=Built) as node, self.assertRaises(Built):
            session.build._build(None)
        self.assertEqual(node.call_args.kwargs["config"].exec_engine.reconciliation_lookback_mins, 15)
        # The periodic position check nets the cache against the venue (a platform close of a
        # position it does not own leaves the cache stale under NETTING).
        self.assertEqual(node.call_args.kwargs["config"].exec_engine.position_check_interval_secs, 30)
        session.engine.reconciliation_lookback_mins.assert_called_once_with(frozenset({"si_1"}), {instrument: "si_1"})


if __name__ == "__main__":
    unittest.main()
