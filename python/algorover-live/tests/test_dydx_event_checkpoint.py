"""Verify the capture boundary of the SQLite checkpoint with real Nautilus orders and fills."""

import asyncio
import base64
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import LiveClock, MessageBus, TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.config import LoggingConfig
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import SubmitOrder
from nautilus_trader.live.execution_engine import LiveExecutionEngine
from nautilus_trader.model.currencies import USDC
from nautilus_trader.model.enums import OmsType, OrderSide
from nautilus_trader.model.events import OrderDenied
from nautilus_trader.model.identifiers import AccountId, ClientOrderId, PositionId
from nautilus_trader.model.objects import Money, Price, Quantity
from nautilus_trader.model.position import Position
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs
from nautilus_trader.test_kit.stubs.identifiers import TestIdStubs

from algorover.trading_engine.venue_specific.dydx.checkpoint import capture_checkpoint
from algorover.trading_engine.venue_specific.dydx.demo_session import DydxDemoSession
from algorover.trading_engine.node.gateway import IntentGateway, StrategyBinding
from algorover.trading_engine.node.node_host import NodeSession
from test_trading_engine import EngineFixture


class DydxEventCheckpointTests(EngineFixture):
    def setUp(self):
        super().setUp()
        self.engine = self.make_engine(venue="DYDX", key="ta_" + "a" * 32)
        identity = {"wallet_address": "dydx1test", "subaccount": 0, "signer_address": "dydx1signer"}
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=identity):
            ref = self.command("instance.prepare", "prepare-" + "q" * 16, mode="demo", venue="DYDX",
                               preset="default")["result"]["prepared_ref"]
            self.instance = self.command("instance.start", "start-" + "q" * 16, prepared_ref=ref)["result"]["instance_id"]
        fingerprint = hashlib.sha256(b"dydx1test:0").hexdigest()
        self.assertTrue(self.engine.bind_venue_account(fingerprint))
        client = SimpleNamespace(account_id=AccountId("DYDX-001"), _account_refresh_pending=False,
                                 current_stream_cursor=lambda: (1, 2))
        self.session = DydxDemoSession(self.engine, fingerprint, client)
        self.session.committed = True

        instrument = TestInstrumentProvider.future(symbol="BTC-USD-PERP", venue="DYDX")
        factory = OrderFactory(trader_id=TestIdStubs.trader_id(), strategy_id=TestIdStubs.strategy_id(), clock=TestClock())
        order = factory.market(instrument.id, OrderSide.BUY, Quantity.from_int(1))
        order.apply(TestEventStubs.order_submitted(order, account_id=AccountId("DYDX-001")))
        order.apply(TestEventStubs.order_accepted(order))
        fill = TestEventStubs.order_filled(order, instrument=instrument, position_id=PositionId("P-1"),
                                           last_px=Price.from_str("100.00"), commission=Money("0", USDC))
        order.apply(fill)
        position = Position(instrument, fill)
        cache = Cache()
        cache.add_instrument(instrument)
        cache.add_order(order, position.id)
        cache.update_order(order)
        cache.add_position(position, OmsType.NETTING)
        self.engine.ledger.register_intent({"client_order_id": str(order.client_order_id), "instance_id": self.instance,
            "instrument_id": str(instrument.id), "side": "BUY", "order_type": "MARKET", "quantity": "1",
            "price": None, "reduce_only": False, "origin": "strategy"})
        self.engine.ledger.intent_event(str(order.client_order_id), "submitting")
        self.engine.ledger.intent_event(str(order.client_order_id), "accepted", venue_order_id=str(order.venue_order_id))
        self.engine.ledger.fill_recorded({"trade_id": str(fill.trade_id), "venue": "DYDX",
            "client_order_id": str(order.client_order_id), "venue_order_id": str(order.venue_order_id),
            "instance_id": self.instance, "instrument_id": str(instrument.id), "side": "BUY",
            "quantity": str(fill.last_qty), "price": str(fill.last_px), "commission": str(fill.commission),
            "order_type": "MARKET", "liquidity_side": "TAKER", "ts_event": "1970-01-01T00:00:00Z"})
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET reconciled_filled = filled_quantity")
            tx.execute("INSERT INTO exposures (instrument_id, state, instance_id, position_qty, open_orders, "
                       "unconfirmed_cycles, detail, updated_at) VALUES (?, 'owned', ?, '1', 0, 0, '{}', 'now')",
                       (str(instrument.id), self.instance))

        class Config:
            initial_capital = 100
            def json(self):
                return b"test-config"
        config = Config()
        instance = self.engine.journal.query_one("SELECT * FROM instances WHERE instance_id = ?", (self.instance,))
        state = {"package_digest": instance["package_digest"], "instrument_id": str(instrument.id),
                 "pending_key": None, "execution_uncertain": False, "awaiting_terminal": {}, "cancel_requested": [],
                 "configuration_contract": {"config_sha256": hashlib.sha256(config.json()).hexdigest(),
                   "price_precision": instrument.price_precision, "size_precision": instrument.size_precision},
                 "model": {"position": {"decimal": "1"}, "cost": {"decimal": "100"},
                           "peak_equity": {"decimal": "100"},
                           "funding": {"decimal": "0"}, "cycle_funding": {"decimal": "0"}, "funding_events": {"set": []},
                           "orders": {"dict": [["key", {"order": {"fills": {"set": [str(fill.trade_id)]}}}]]}}}
        self.state = state
        strategy = SimpleNamespace(id=order.strategy_id, is_running=True, is_stopped=False, config=config,
                                   save=lambda: {"netting_dca_test_v1": json.dumps(state).encode()})
        declared = SimpleNamespace(strategy=strategy, instance=instance, resume="stateful",
                                   binding=SimpleNamespace(instruments=(str(instrument.id),)))
        self.host = SimpleNamespace(_dydx_demo_session=self.session, _declared={self.instance: declared},
            blueprint=SimpleNamespace(venue="DYDX"),
            _starting_capital={self.instance: 100}, engine=self.engine,
            node=SimpleNamespace(kernel=SimpleNamespace(cache=cache,
                exec_engine=SimpleNamespace(cmd_qsize=lambda: 0, evt_qsize=lambda: 0))))

    def test_real_events_saved_and_conflicting_ledger_does_not_replace(self):
        strategy = self.host._declared[self.instance].strategy
        self.assertFalse(capture_checkpoint(self.host))
        strategy.is_running, strategy.is_stopped = False, True
        self.assertTrue(capture_checkpoint(self.host))
        saved = self.engine.journal.query_one("SELECT value FROM meta WHERE key = 'dydx_event_checkpoint'")["value"]
        record = json.loads(saved)
        self.assertIs(record["recovery_eligible"], False)
        self.assertIs(record["strategy_quiescent"], True)
        payload = dict(record)
        checkpoint_id = payload.pop("checkpoint_id")
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        self.assertEqual(checkpoint_id, "sha256:" + hashlib.sha256(canonical.encode()).hexdigest())
        self.assertEqual(len(record["orders"][0]["events"]), 4)
        self.assertEqual(len(record["position"]["events"]), 1)
        self.assertEqual(record["account_id"], "DYDX-001")
        self.session.client.account_id = AccountId("DYDX-OTHER")
        self.assertFalse(capture_checkpoint(self.host))
        self.session.client.account_id = AccountId("DYDX-001")
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE fills SET price = '101' WHERE venue = 'DYDX'")
        self.assertFalse(capture_checkpoint(self.host))
        self.assertEqual(self.engine.journal.query_one("SELECT value FROM meta WHERE key = 'dydx_event_checkpoint'")["value"], saved)

    def test_stop_captures_final_risk_state_after_last_bar_without_fill(self):
        declared = self.host._declared[self.instance]
        declared.strategy.is_running, declared.strategy.is_stopped = False, True
        self.assertTrue(capture_checkpoint(self.host))
        # Simulate the next start first clearing the quiesced marker, after which the strategy resumes running.
        with self.engine.journal.transaction() as tx:
            tx.set_meta("dydx_checkpoint_quiescent_id", "")
        declared.strategy.is_running, declared.strategy.is_stopped = True, False
        # Simulate the last bar before shutdown changing the peak, with no fill or journal change at all.
        self.state["model"]["peak_equity"] = {"decimal": "150"}
        node_session = object.__new__(NodeSession)
        node_session.__dict__.update(self.host.__dict__)
        node_session.monitoring._save_states = AsyncMock()
        node_session.gateway = SimpleNamespace(suppress_strategy=Mock())
        kernel = node_session.node.kernel
        kernel.is_running = lambda: True
        kernel.stop_async = AsyncMock()
        def stop_strategy(_strategy_id):
            self.assertTrue(node_session.gateway.suppress_strategy.called)
            declared.strategy.is_running = False
            declared.strategy.is_stopped = True
        kernel.trader = SimpleNamespace(stop_strategy=stop_strategy)
        asyncio.run(node_session._stop_kernel())
        record = json.loads(self.engine.journal.query_one(
            "SELECT value FROM meta WHERE key = 'dydx_event_checkpoint'")["value"])
        self.assertIs(record["strategy_quiescent"], True)
        self.assertIs(record["recovery_eligible"], False)
        marker = self.engine.journal.query_one("SELECT value FROM meta WHERE key = 'dydx_checkpoint_quiescent_id'")
        self.assertEqual(marker["value"], record["checkpoint_id"])
        stateful = json.loads(base64.b64decode(record["strategy_payload"]))
        strategy_state = json.loads(base64.b64decode(stateful["netting_dca_test_v1"]))
        self.assertEqual(strategy_state["model"]["peak_equity"], {"decimal": "150"})
        kernel.stop_async.assert_awaited_once()

    def test_stop_does_not_mark_final_while_event_queue_is_pending(self):
        declared = self.host._declared[self.instance]
        declared.strategy.is_running, declared.strategy.is_stopped = False, True
        self.assertTrue(capture_checkpoint(self.host))
        with self.engine.journal.transaction() as tx:
            tx.set_meta("dydx_checkpoint_quiescent_id", "")
        declared.strategy.is_running, declared.strategy.is_stopped = True, False
        node_session = object.__new__(NodeSession)
        node_session.__dict__.update(self.host.__dict__)
        node_session.monitoring._save_states = AsyncMock()
        node_session.gateway = SimpleNamespace(suppress_strategy=Mock())
        kernel = node_session.node.kernel
        kernel.is_running = lambda: True
        kernel.stop_async = AsyncMock()
        kernel.exec_engine.evt_qsize = lambda: 1
        def stop_strategy(_strategy_id):
            declared.strategy.is_running = False
            declared.strategy.is_stopped = True
        kernel.trader = SimpleNamespace(stop_strategy=stop_strategy)
        asyncio.run(node_session._stop_kernel())
        record = json.loads(self.engine.journal.query_one(
            "SELECT value FROM meta WHERE key = 'dydx_event_checkpoint'")["value"])
        self.assertIs(record["strategy_quiescent"], True)
        self.assertIs(record["recovery_eligible"], False)
        marker = self.engine.journal.query_one("SELECT value FROM meta WHERE key = 'dydx_checkpoint_quiescent_id'")
        self.assertEqual(marker["value"], "")
        kernel.stop_async.assert_awaited_once()

    def test_real_risk_gateway_denied_stop_order_is_not_a_venue_order(self):
        # A shutdown denial produced by the real risk engine must have a matching audit; unknown local orders cannot be ignored.
        backtest = BacktestEngine(BacktestEngineConfig(logging=LoggingConfig(bypass_logging=True)))
        self.addCleanup(backtest.dispose)
        kernel = backtest.kernel
        previous_cache = self.host.node.kernel.cache
        position = previous_cache.positions_open()[0]
        instrument = previous_cache.instrument(position.instrument_id)
        kernel.cache.add_instrument(instrument)
        for order in previous_cache.orders():
            kernel.cache.add_order(order, position.id)
            kernel.cache.update_order(order)
        kernel.cache.add_position(position, OmsType.NETTING)
        binding = StrategyBinding(self.instance, str(position.strategy_id), (str(position.instrument_id),))
        gateway = IntentGateway(kernel, self.engine, [binding])
        gateway.suppress_strategy(self.instance, True)
        factory = OrderFactory(trader_id=TestIdStubs.trader_id(), strategy_id=position.strategy_id, clock=TestClock())
        order = factory.market(instrument.id, OrderSide.SELL, Quantity.from_int(1),
                               client_order_id=ClientOrderId("STOP-LOCAL"))
        kernel.cache.add_order(order)
        gateway._on_risk_execute(SubmitOrder(order.trader_id, order.strategy_id, order, UUID4(), 0))
        self.assertEqual([type(event).__name__ for event in order.events], ["OrderInitialized", "OrderDenied"])
        self.host.node.kernel.cache = kernel.cache
        strategy = self.host._declared[self.instance].strategy
        strategy.is_running, strategy.is_stopped = False, True
        self.assertTrue(capture_checkpoint(self.host))
        with self.engine.journal.transaction() as tx:
            tx.execute("DELETE FROM events WHERE type = 'strategy.order_blocked'")
        self.assertFalse(capture_checkpoint(self.host))

    def test_live_async_denial_is_processed_before_final_checkpoint(self):
        async def scenario():
            cache = self.host.node.kernel.cache
            position = cache.positions_open()[0]
            instrument = cache.instrument(position.instrument_id)
            clock = LiveClock()
            bus = MessageBus(trader_id=TestIdStubs.trader_id(), clock=clock)
            execution = LiveExecutionEngine(loop=asyncio.get_running_loop(), msgbus=bus, cache=cache, clock=clock)
            consumer = asyncio.create_task(execution._run_evt_queue())
            factory = OrderFactory(trader_id=TestIdStubs.trader_id(), strategy_id=position.strategy_id, clock=clock)
            order = factory.market(instrument.id, OrderSide.SELL, Quantity.from_int(1),
                                   client_order_id=ClientOrderId("STOP-ASYNC"))
            cache.add_order(order)
            self.engine.note("strategy.order_blocked", self.instance, {"instance_id": self.instance,
                "instrument_id": str(instrument.id), "client_order_id": str(order.client_order_id),
                "initial_event_id": str(order.events[0].id), "reason": "stop_policy_suppressed", "operation": "submit"})
            denied = OrderDenied(order.trader_id, order.strategy_id, order.instrument_id, order.client_order_id,
                                 "stop_policy_suppressed", UUID4(), 0)
            declared = self.host._declared[self.instance]
            node_session = object.__new__(NodeSession)
            node_session.__dict__.update(self.host.__dict__)
            node_session.monitoring._save_states = AsyncMock()
            node_session.gateway = SimpleNamespace(suppress_strategy=Mock())
            kernel = node_session.node.kernel
            kernel.exec_engine = execution
            kernel.is_running = lambda: True
            kernel.stop_async = AsyncMock()
            def stop_strategy(_strategy_id):
                declared.strategy.is_running, declared.strategy.is_stopped = False, True
                asyncio.get_running_loop().call_later(0.03, execution.process, denied)
            kernel.trader = SimpleNamespace(stop_strategy=stop_strategy)
            try:
                await node_session._stop_kernel()
                record = json.loads(self.engine.journal.query_one(
                    "SELECT value FROM meta WHERE key = 'dydx_event_checkpoint'")["value"])
                self.assertTrue(record["strategy_quiescent"])
                self.assertEqual(type(order.events[-1]).__name__, "OrderDenied")
                self.assertFalse(record["recovery_eligible"])
            finally:
                await execution._evt_queue.put(execution._sentinel)
                await consumer
        asyncio.run(scenario())
