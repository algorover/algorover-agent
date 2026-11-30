"""A DCA stop goes through the real gateway; verifies other instances' orders and pending checkpoints offline."""

import sys
import base64
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

# Import the real DCA strategy from the current workspace without installing or starting the Runtime.
sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'strategies'))

from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.model.currencies import BTC, USD, USDC
from nautilus_trader.model.data import BarType
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.execution.messages import CancelAllOrders, SubmitOrder
from nautilus_trader.model.enums import OmsType, OrderSide
from nautilus_trader.model.identifiers import AccountId, ClientOrderId, InstrumentId, PositionId, StrategyId, Symbol, TradeId
from nautilus_trader.model.objects import Money, Price, Quantity
from nautilus_trader.model.position import Position
from nautilus_trader.test_kit.stubs.events import TestEventStubs
from nautilus_trader.test_kit.stubs.execution import TestExecStubs

from algorover.trading_engine.venue_specific.dydx.checkpoint import capture_checkpoint
from algorover.trading_engine.node.gateway import IntentGateway, StrategyBinding
from algorover.trading_engine.node.strategy_state import set_context
from strategies.netting_dca_test.strategy import NettingDcaTest, NettingDcaTestConfig
from strategies.netting_dca_test.model import D, Frame
from test_dydx_event_checkpoint import DydxEventCheckpointTests


def _native_strategy():
    # Build the test kernel from Nautilus and the strategy runtime dependencies only, without the pytest test package.
    instrument_id = InstrumentId.from_str('BTC-USD-PERP.DYDX')
    config = NettingDcaTestConfig(instrument_id=instrument_id,
        bar_type=BarType.from_str('BTC-USD-PERP.DYDX-1-MINUTE-LAST-EXTERNAL'), oms_type='NETTING',
        initial_capital=10000, leverage=1, order_fraction=0.01, max_equivalent_leverage=1)
    backtest = BacktestEngine()
    strategy = NettingDcaTest(config)
    backtest.add_strategy(strategy)
    backtest.cache.add_instrument(CryptoPerpetual(
        instrument_id=instrument_id, raw_symbol=Symbol('BTC-USD'), base_currency=BTC, quote_currency=USD,
        settlement_currency=USDC, is_inverse=False, price_precision=2, size_precision=3,
        price_increment=Price.from_str('0.01'), size_increment=Quantity.from_str('0.001'),
        min_quantity=Quantity.from_str('0.001'), max_quantity=None, min_notional=None, max_notional=None,
        min_price=None, max_price=None, margin_init=Decimal('0.05'), margin_maint=Decimal('0.025'),
        maker_fee=Decimal('0.0002'), taker_fee=Decimal('0.0005'), ts_event=0, ts_init=0))
    return backtest, strategy


class DcaStopGatewayIntegration(DydxEventCheckpointTests):
    def test_real_dca_stop_is_suppressed_and_open_order_blocks_checkpoint(self):
        backtest, strategy = _native_strategy()
        self.addCleanup(backtest.dispose)
        set_context(strategy, resumed=False, segment_id='segment', adopted_instruments=[], instance_id=self.instance,
                    package_digest=self.host._declared[self.instance].instance['package_digest'])
        strategy.start()
        self.assertTrue(strategy.is_running)
        kernel = backtest.kernel
        instrument = kernel.cache.instrument(strategy.instrument_id)
        # Build a real position and keep another instance's real open order, avoiding any venue connection.
        entry = TestExecStubs.market_order(instrument=instrument, order_side=OrderSide.BUY,
                                           quantity=Quantity.from_str('1.000'), strategy_id=strategy.id)
        entry.apply(TestEventStubs.order_submitted(entry, account_id=AccountId('DYDX-001')))
        entry.apply(TestEventStubs.order_accepted(entry))
        fill = TestEventStubs.order_filled(entry, instrument=instrument, position_id=PositionId('P-1'),
                                          last_px=Price.from_str('100.00'))
        entry.apply(fill)
        kernel.cache.add_order(entry, PositionId('P-1'))
        kernel.cache.update_order(entry)
        kernel.cache.add_position(Position(instrument, fill), OmsType.NETTING)
        other = TestExecStubs.market_order(instrument=instrument, order_side=OrderSide.BUY,
                                           quantity=Quantity.from_str('1.000'), strategy_id=StrategyId('OTHER-002'),
                                           client_order_id=ClientOrderId('OTHER-ORDER'))
        other.apply(TestEventStubs.order_submitted(other, account_id=AccountId('DYDX-001')))
        other.apply(TestEventStubs.order_accepted(other))
        kernel.cache.add_order(other)
        kernel.cache.update_order(other)
        own = TestExecStubs.market_order(instrument=instrument, order_side=OrderSide.BUY,
                                         quantity=Quantity.from_str('1.000'), strategy_id=strategy.id,
                                         client_order_id=ClientOrderId('OWN-ORDER'))
        own.apply(TestEventStubs.order_submitted(own, account_id=AccountId('DYDX-001')))
        own.apply(TestEventStubs.order_accepted(own))
        kernel.cache.add_order(own)
        kernel.cache.update_order(own)
        binding = StrategyBinding(self.instance, str(strategy.id), (str(instrument.id),))
        gateway = IntentGateway(kernel, self.engine, [binding])
        # Take over the two real message bus endpoints the same way install does; the offline kernel has no live dequeue queue.
        gateway._original_risk, gateway._original_exec = Mock(), Mock()
        kernel.msgbus.deregister('RiskEngine.execute', kernel.risk_engine.execute)
        kernel.msgbus.deregister('ExecEngine.execute', kernel.exec_engine.execute)
        risk_commands, exec_commands = [], []
        def risk_handler(command):
            risk_commands.append(command)
            gateway._on_risk_execute(command)
        def exec_handler(command):
            exec_commands.append(command)
            gateway._on_exec_execute(command)
        kernel.msgbus.register('RiskEngine.execute', risk_handler)
        kernel.msgbus.register('ExecEngine.execute', exec_handler)
        gateway.suppress_strategy(self.instance, True)
        strategy.stop()
        self.assertTrue(strategy.is_stopped)
        self.assertTrue(any(isinstance(c, SubmitOrder) and c.order.is_reduce_only for c in risk_commands))
        self.assertTrue(any(isinstance(c, CancelAllOrders) for c in exec_commands))
        gateway._original_risk.assert_not_called()
        gateway._original_exec.assert_not_called()
        self.assertTrue(other.is_open)
        self.assertTrue(own.is_open)
        self.assertEqual(str(kernel.cache.positions_open()[0].quantity), '1.000')
        blocked = self.engine.journal.query_all("SELECT payload FROM events WHERE type = 'strategy.order_blocked'")
        self.assertTrue(any(row['payload'].get('reason') == 'stop_policy_suppressed' for row in blocked))
        # An open order is an explicit, real blocker: the final checkpoint must not overwrite the old record.
        declared = self.host._declared[self.instance]
        declared.strategy = strategy
        declared.binding = binding
        self.host.node = SimpleNamespace(kernel=SimpleNamespace(cache=kernel.cache,
            exec_engine=SimpleNamespace(cmd_qsize=lambda: 0, evt_qsize=lambda: 0)))
        self.assertTrue(kernel.cache.orders_open())
        # Explicitly satisfy the local session precondition inside the lock so this case is refused at the open-order check.
        self.session._local_ready = lambda tx, require_bound: True
        self.assertTrue(self.session.allows_new_order())
        self.assertIsNotNone(self.session.client.current_stream_cursor())
        self.assertFalse(capture_checkpoint(self.host))

    def test_real_dca_stopped_checkpoint_keeps_real_fill_and_ignores_audited_local_denial(self):
        backtest, strategy = _native_strategy()
        self.addCleanup(backtest.dispose)
        declared = self.host._declared[self.instance]
        set_context(strategy, resumed=False, segment_id='segment', adopted_instruments=[], instance_id=self.instance,
                    package_digest=declared.instance['package_digest'])
        strategy.start()
        kernel = backtest.kernel
        instrument = kernel.cache.instrument(strategy.instrument_id)
        plan = strategy.model.advance(Frame(60, D('100'), D('100'), D('10000')))
        order = TestExecStubs.market_order(instrument=instrument, order_side=OrderSide.BUY,
            quantity=instrument.make_qty(plan.quantity), strategy_id=strategy.id,
            client_order_id=ClientOrderId('DCA-ENTRY'))
        order.apply(TestEventStubs.order_submitted(order, account_id=AccountId('DYDX-001')))
        order.apply(TestEventStubs.order_accepted(order))
        fill = TestEventStubs.order_filled(order, instrument=instrument, position_id=PositionId('P-DCA'),
            trade_id=TradeId('DCA-TRADE'), last_qty=instrument.make_qty(plan.quantity),
            last_px=Price.from_str('100.00'), commission=Money('0.050000', USDC))
        order.apply(fill)
        kernel.cache.add_order(order, PositionId('P-DCA'))
        kernel.cache.update_order(order)
        kernel.cache.add_position(Position(instrument, fill), OmsType.NETTING)
        strategy.model_ids[str(order.client_order_id)] = plan.key
        strategy.native_ids[plan.key] = order.client_order_id
        strategy.on_order_filled(fill)
        # Delete the other offline record that comes with the fixture, keeping only the current strategy's real events and journal.
        with self.engine.journal.transaction() as tx:
            tx.execute('DELETE FROM fills')
            tx.execute('DELETE FROM intents')
            tx.execute('DELETE FROM exposures')
        self.engine.ledger.register_intent({'client_order_id': str(order.client_order_id), 'instance_id': self.instance,
            'instrument_id': str(instrument.id), 'side': 'BUY', 'order_type': 'MARKET',
            'quantity': str(order.quantity), 'price': None, 'reduce_only': False, 'origin': 'strategy'})
        self.engine.ledger.intent_event(str(order.client_order_id), 'submitting')
        self.engine.ledger.intent_event(str(order.client_order_id), 'accepted', venue_order_id=str(order.venue_order_id))
        self.engine.ledger.fill_recorded({'trade_id': str(fill.trade_id), 'venue': 'DYDX',
            'client_order_id': str(order.client_order_id), 'venue_order_id': str(order.venue_order_id),
            'instance_id': self.instance, 'instrument_id': str(instrument.id), 'side': 'BUY',
            'quantity': str(fill.last_qty), 'price': str(fill.last_px), 'commission': str(fill.commission),
            'order_type': 'MARKET', 'liquidity_side': 'TAKER', 'ts_event': '1970-01-01T00:00:00Z'})
        with self.engine.journal.transaction() as tx:
            tx.execute('UPDATE intents SET reconciled_filled = filled_quantity')
            tx.execute("INSERT INTO exposures (instrument_id, state, instance_id, position_qty, open_orders, "
                       "unconfirmed_cycles, detail, updated_at) VALUES (?, 'owned', ?, ?, 0, 0, '{}', 'now')",
                       (str(instrument.id), self.instance, str(fill.last_qty)))
        binding = StrategyBinding(self.instance, str(strategy.id), (str(instrument.id),))
        gateway = IntentGateway(kernel, self.engine, [binding])
        gateway._original_risk, gateway._original_exec = Mock(), Mock()
        kernel.msgbus.deregister('RiskEngine.execute', kernel.risk_engine.execute)
        kernel.msgbus.deregister('ExecEngine.execute', kernel.exec_engine.execute)
        kernel.msgbus.register('RiskEngine.execute', gateway._on_risk_execute)
        kernel.msgbus.register('ExecEngine.execute', gateway._on_exec_execute)
        gateway.suppress_strategy(self.instance, True)
        strategy.stop()
        gateway._original_risk.assert_not_called()
        gateway._original_exec.assert_not_called()
        self.assertTrue(strategy.is_stopped)
        self.assertFalse(kernel.cache.orders_open())
        self.assertFalse(kernel.cache.orders_inflight())
        self.assertEqual(len(kernel.cache.positions_open()), 1)
        denied = [item for item in kernel.cache.orders() if item.client_order_id != order.client_order_id]
        self.assertEqual(len(denied), 1)
        self.assertEqual([type(event).__name__ for event in denied[0].events], ['OrderInitialized', 'OrderDenied'])
        self.assertEqual(denied[0].events[-1].reason, 'stop_policy_suppressed')
        notes = self.engine.journal.query_all("SELECT payload FROM events WHERE type = 'strategy.order_blocked'")
        self.assertTrue(any(note['payload'].get('client_order_id') == str(denied[0].client_order_id)
                            and note['payload'].get('reason') == 'stop_policy_suppressed' for note in notes))
        declared.strategy, declared.binding = strategy, binding
        self.host._starting_capital[self.instance] = strategy.config.initial_capital
        self.host.node = SimpleNamespace(kernel=SimpleNamespace(cache=kernel.cache,
            exec_engine=SimpleNamespace(cmd_qsize=lambda: 0, evt_qsize=lambda: 0)))
        self.assertTrue(capture_checkpoint(self.host))
        record = json.loads(self.engine.journal.query_one(
            "SELECT value FROM meta WHERE key = 'dydx_event_checkpoint'")['value'])
        state = json.loads(base64.b64decode(json.loads(base64.b64decode(record['strategy_payload']))['netting_dca_test_v1']))
        self.assertIsNone(state['pending_key'])
        self.assertEqual(state['awaiting_terminal'], {})
        self.assertEqual(state['cancel_requested'], [])
        self.assertEqual(Decimal(state['model']['position']['decimal']), fill.last_qty.as_decimal())
        self.assertEqual(Decimal(state['model']['fees']['decimal']), fill.commission.as_decimal())
        self.assertEqual([item['client_order_id'] for item in record['orders']], [str(order.client_order_id)])
        self.assertEqual(record['fills'][0]['trade_id'], str(fill.trade_id))
        self.assertEqual(record['fills'][0]['commission'], str(fill.commission))
        self.assertEqual(record['fills'][0]['client_order_id'], str(order.client_order_id))
        self.assertEqual(record['intents'][0]['client_order_id'], str(order.client_order_id))
        self.assertEqual(record['intents'][0]['venue_order_id'], str(order.venue_order_id))
        self.assertEqual([trade for _, value in state['model']['orders']['dict']
                          for trade in value['order']['fills']['set']], [str(fill.trade_id)])
        saved_checkpoint = record['checkpoint_id']
        # Without that denial audit the local order may no longer be ignored, and the saved snapshot must not be overwritten.
        with self.engine.journal.transaction() as tx:
            tx.execute("DELETE FROM events WHERE type = 'strategy.order_blocked'")
        self.assertFalse(capture_checkpoint(self.host))
        self.assertEqual(json.loads(self.engine.journal.query_one(
            "SELECT value FROM meta WHERE key = 'dydx_event_checkpoint'")['value'])['checkpoint_id'], saved_checkpoint)
