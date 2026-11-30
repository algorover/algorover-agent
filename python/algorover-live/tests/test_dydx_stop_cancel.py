"""A stopping strategy must not pass an untargeted cancel through to other instances."""

from types import SimpleNamespace
from threading import RLock
from unittest import TestCase
from unittest.mock import Mock

from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import BatchCancelOrders, CancelAllOrders, CancelOrder
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import StrategyId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs
from nautilus_trader.test_kit.stubs.identifiers import TestIdStubs

from algorover.trading_engine.node.gateway import IntentGateway, StrategyBinding


class DydxStopCancelTests(TestCase):
    def test_stopping_inflight_empty_targets_cannot_cancel_another_strategy(self):
        instrument = TestInstrumentProvider.future(symbol="BTC-USD-PERP", venue="DYDX")
        cache, clock = Cache(), TestClock()
        cache.add_instrument(instrument)
        trader_id = TestIdStubs.trader_id()
        strategy_a, strategy_b = StrategyId("TEST-001"), StrategyId("TEST-002")
        def make_order(strategy):
            return OrderFactory(trader_id=trader_id, strategy_id=strategy, clock=clock).limit(
                instrument.id, OrderSide.BUY, Quantity.from_int(1), Price.from_str("100.00"))
        order_a, order_b = make_order(strategy_a), make_order(strategy_b)
        order_a.apply(TestEventStubs.order_submitted(order_a))
        order_b.apply(TestEventStubs.order_submitted(order_b))
        order_b.apply(TestEventStubs.order_accepted(order_b))
        for order in (order_a, order_b):
            cache.add_order(order)
            cache.update_order(order)
        self.assertEqual(cache.orders_open(instrument_id=instrument.id, strategy_id=strategy_a), [])
        self.assertEqual(cache.orders_open(instrument_id=instrument.id, strategy_id=strategy_b), [order_b])
        self.assertEqual(cache.orders_inflight(instrument_id=instrument.id, strategy_id=strategy_a), [order_a])
        engine = SimpleNamespace(config=SimpleNamespace(venue="DYDX", mode="demo"),
                                 journal=SimpleNamespace(write_lock=RLock()))
        kernel = SimpleNamespace(cache=cache, clock=clock, msgbus=SimpleNamespace(send=Mock()))
        gateway = IntentGateway(kernel, engine, [StrategyBinding("instance-a", str(strategy_a), (str(instrument.id),))])
        gateway._original_exec = Mock()
        gateway.suppress_strategy("instance-a", True)
        one = CancelOrder(trader_id, strategy_a, instrument.id, order_a.client_order_id, None, UUID4(), 0)
        commands = [CancelAllOrders(trader_id, strategy_a, instrument.id, OrderSide.NO_ORDER_SIDE, UUID4(), 0),
                    one, BatchCancelOrders(trader_id, strategy_a, instrument.id, [one], UUID4(), 0)]
        for command in commands:
            gateway._on_exec_execute(command)
        gateway._original_exec.assert_not_called()
        # The platform emergency cancel keeps its original path.
        with gateway.platform("instance-a"):
            gateway._on_exec_execute(commands[0])
        gateway._original_exec.assert_called_once_with(commands[0])
