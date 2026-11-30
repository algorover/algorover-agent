"""Intent gateway on a real Nautilus kernel (BacktestEngine): emulated orders and gated modifies."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig, StrategyConfig
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import ModifyOrder, SubmitOrder, SubmitOrderList
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.enums import AccountType, OmsType, OrderSide, OrderStatus, TimeInForce, TriggerType
from nautilus_trader.model.identifiers import OrderListId, Venue
from nautilus_trader.model.objects import Money, Price, Quantity
from nautilus_trader.model.orders import OrderList
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.trading.strategy import Strategy

from algorover.trading_engine.node.gateway import IntentGateway, StrategyBinding
from algorover.trading_engine.rules.risk import RiskReasons
from algorover_backtest_core.order_sizing import ExposureGuard
from algorover.trading_engine.venue_specific.dydx import gateway as dydx_gateway

INSTRUMENT = TestInstrumentProvider.btcusdt_perp_binance()


class _Engine:
    """The trading engine surface the gateway calls; nothing is risk-limited."""

    def __init__(self) -> None:
        self.intents: dict[str, str] = {}
        self.intent_payloads: list[dict] = []
        self.risk_events: list[tuple] = []
        self.recorded: list[tuple[str, dict]] = []
        self.opening_block_reason: str | None = None
        self.venue_echoes: dict[tuple[str | None, str | None], str] = {}
        self.ledger = self   # this fake answers the calls to the engine's parts itself
        self.reconciler = self
        self.instances = self

    def risk_for(self, instance_id: str) -> RiskReasons:
        return RiskReasons()

    def register_intent(self, intent: dict) -> None:
        self.intents[intent["client_order_id"]] = "registered"
        self.intent_payloads.append(dict(intent))

    def intent_event(self, client_order_id: str, state: str, **values) -> None:
        if client_order_id in self.intents:
            self.intents[client_order_id] = state

    def intent_client_order_id(self, client_order_id: str | None, venue_order_id: str | None) -> str | None:
        return self.venue_echoes.get((client_order_id, venue_order_id), client_order_id)

    def risk_event(self, *args) -> None:
        self.risk_events.append(args)

    def platform_blocked(self) -> None:
        return None

    def opening_block(self, instance_id: str, instrument_id: str) -> str | None:
        return self.opening_block_reason

    def note(self, *args) -> None:
        pass

    def journal_failed(self) -> None:
        raise AssertionError("journal failed")

    def fill_recorded(self, fill: dict) -> None:
        self.recorded.append(("fill", fill))

    def position_closed(self, position: dict) -> None:
        self.recorded.append(("closed", position))


class _Scripted(Strategy):
    """Runs one scripted step per quote tick and records order events."""

    def __init__(self, order_id_tag: str, steps: list) -> None:
        super().__init__(StrategyConfig(order_id_tag=order_id_tag))
        self.steps = list(steps)
        self.events: list = []
        self.orders: dict[str, object] = {}

    def on_start(self) -> None:
        self.subscribe_quote_ticks(INSTRUMENT.id)

    def on_quote_tick(self, tick: QuoteTick) -> None:
        if self.steps:
            self.steps.pop(0)(self)

    def on_order_event(self, event) -> None:
        self.events.append(event)

    def limit(self, name: str, quantity: str, price: str, **kwargs) -> None:
        order = self.order_factory.limit(INSTRUMENT.id, OrderSide.BUY, Quantity.from_str(quantity),
                                         Price.from_str(price), **kwargs)
        self.orders[name] = order
        self.submit_order(order)

    def market(self, side: OrderSide, quantity: str) -> None:
        self.submit_order(self.order_factory.market(INSTRUMENT.id, side, Quantity.from_str(quantity)))

    def reasons(self, kind: str) -> list[str]:
        return [event.reason for event in self.events if type(event).__name__ == kind]


def _quotes(count: int) -> list[QuoteTick]:
    return [QuoteTick(INSTRUMENT.id, Price.from_str("10000.0"), Price.from_str("10000.1"),
                      Quantity.from_str("10.000"), Quantity.from_str("10.000"), (i + 1) * 1_000_000_000,
                      (i + 1) * 1_000_000_000) for i in range(count)]


class _Journal:
    """The exposure row and intents the EP-606 restore check reads."""

    def __init__(self, exposure: dict | None, intents: list[dict] | None = None) -> None:
        self.exposure, self.intents = exposure, list(intents or [])

    def query_one(self, sql: str, parameters: tuple = ()) -> dict | None:
        return self.exposure if "FROM exposures" in sql else None

    def query_all(self, sql: str, parameters: tuple = ()) -> list[dict]:
        return self.intents if "FROM intents" in sql and "filled_quantity" in sql else []


def _run(bound: _Scripted, *others: _Scripted, guard: ExposureGuard | None = None,
         opening_block: str | None = None, opening_allowed=None,
         journal: _Journal | None = None) -> tuple[_Engine, IntentGateway]:
    engine = BacktestEngine(BacktestEngineConfig(logging=LoggingConfig(bypass_logging=True)))
    engine.add_venue(Venue("BINANCE"), oms_type=OmsType.NETTING, account_type=AccountType.MARGIN,
                     base_currency=USDT, starting_balances=[Money(10_000, USDT)], default_leverage=Decimal(1))
    engine.add_instrument(INSTRUMENT)
    engine.add_data(_quotes(max(len(bound.steps), *(len(o.steps) for o in others), 0) + 2))
    engine.add_strategy(bound)
    for other in others:
        engine.add_strategy(other)
    trading = _Engine()
    trading.opening_block_reason = opening_block
    if journal is not None:
        trading.journal = journal
    gateway = IntentGateway(engine.kernel, trading, [StrategyBinding("inst-1", str(bound.id), (str(INSTRUMENT.id),),
                                                                     guard)],
                            opening_allowed=opening_allowed)
    gateway.install()
    try:
        engine.run()
    finally:
        engine.dispose()
    return trading, gateway


def _guard() -> ExposureGuard:
    return ExposureGuard(leverage=1.0, max_total_exposure_fraction=1.0, max_equivalent_leverage=1.0)


class DydxPendingOperationTests(unittest.TestCase):
    def test_dequeue_guard_is_installed_only_for_demo(self) -> None:
        from unittest.mock import Mock

        for mode in ("live", "demo"):
            with self.subTest(mode=mode):
                execution = SimpleNamespace(execute=Mock(), _cmd_queue=object(), _execute_command=Mock())
                original = execution._execute_command
                kernel = SimpleNamespace(cache=None, exec_engine=execution,
                    risk_engine=SimpleNamespace(execute=Mock()), trader=SimpleNamespace(strategies=lambda: []),
                    msgbus=SimpleNamespace(deregister=Mock(), register=Mock(), subscribe=Mock()))
                engine = SimpleNamespace(config=SimpleNamespace(venue="DYDX", mode=mode), risk_event=Mock())
                gateway = IntentGateway(kernel, engine, [])
                gateway.install()
                if mode == "demo":
                    self.assertIs(execution._execute_command, gateway._dequeue_guard)
                    self.assertIs(gateway._original_dequeue, original)
                else:
                    self.assertIs(execution._execute_command, original)
                    self.assertIsNone(gateway._original_dequeue)

    def test_one_shot_freeze_denies_new_order_before_creating_intent(self) -> None:
        bound = _Scripted("001", [lambda s: s.market(OrderSide.BUY, "0.100")])
        trading, _ = _run(bound, opening_allowed=lambda: False)
        self.assertEqual(trading.intent_payloads, [])
        self.assertTrue(bound.reasons("OrderDenied"))

    def test_live_execution_dequeue_rechecks_risk_after_command_was_queued(self) -> None:
        import asyncio
        import threading
        from unittest.mock import Mock
        from nautilus_trader.common.component import LiveClock, MessageBus
        from nautilus_trader.live.execution_engine import LiveExecutionEngine
        from nautilus_trader.model.enums import order_side_to_str, order_type_to_str, time_in_force_to_str
        from nautilus_trader.test_kit.stubs.component import TestComponentStubs
        from nautilus_trader.test_kit.stubs.identifiers import TestIdStubs

        bound = _Scripted("001", [lambda s: s.limit("entry", "0.100", "9000.0")])
        _run(bound)
        order = bound.orders["entry"]
        command = SubmitOrder(order.trader_id, order.strategy_id, order, UUID4(), 0)

        async def scenario(origin, *, bind=True, changes=None, unresolved=True):
            clock = LiveClock()
            bus = MessageBus(trader_id=TestIdStubs.trader_id(), clock=clock)
            cache = TestComponentStubs.cache()
            execution = LiveExecutionEngine(loop=asyncio.get_running_loop(), msgbus=bus, cache=cache, clock=clock)
            reasons = RiskReasons()
            record = {"origin": origin, "instance_id": "inst-1", "instrument_id": str(order.instrument_id),
                      "side": order_side_to_str(order.side), "order_type": order_type_to_str(order.order_type),
                      "quantity": str(order.quantity), "price": str(order.price) if order.has_price else None,
                      "time_in_force": time_in_force_to_str(order.time_in_force), "post_only": order.is_post_only,
                      "reduce_only": order.is_reduce_only, "state": "submitting"}
            record.update(changes or {})
            engine = SimpleNamespace(config=SimpleNamespace(venue="DYDX"), _dydx_order_gate=threading.RLock(), note=Mock(), journal=SimpleNamespace(query_one=lambda *_: record if origin else None),
                instances=SimpleNamespace(risk_for=lambda _: reasons))
            deny, adapter = Mock(), Mock()
            kernel = SimpleNamespace(cache=cache, exec_engine=execution, risk_engine=SimpleNamespace(_deny_command=deny))
            bindings = [StrategyBinding("inst-1", str(order.strategy_id), (str(order.instrument_id),))] if bind else []
            gateway = IntentGateway(kernel, engine, bindings)
            dydx_gateway.install_dequeue_guard(gateway)
            gateway._original_dequeue = adapter  # The offline test replaces only the final adapter call and starts no trading.
            execution.execute(command)
            await asyncio.sleep(0)
            self.assertEqual(execution.cmd_qsize(), 1)
            # Only after the order is in the real execution queue does the other order become unresolved.
            if unresolved:
                reasons.add("order_unresolved", str(order.instrument_id))
            task = asyncio.create_task(execution._run_cmd_queue())
            await execution._cmd_queue.put(execution._sentinel)
            await task
            return deny, adapter

        deny, adapter = asyncio.run(scenario("strategy"))
        deny.assert_called_once_with(command, "order_unresolved")
        adapter.assert_not_called()
        deny, adapter = asyncio.run(scenario("platform"))
        deny.assert_not_called()
        adapter.assert_called_once_with(command)
        for origin in ("strategy", None):
            deny, adapter = asyncio.run(scenario(origin, bind=False))
            deny.assert_called_once_with(command, "order_unresolved")
            adapter.assert_not_called()
        deny, adapter = asyncio.run(scenario("platform", bind=False))
        deny.assert_not_called()
        adapter.assert_called_once_with(command)
        deny, adapter = asyncio.run(scenario("strategy", unresolved=False))
        deny.assert_not_called()
        adapter.assert_called_once_with(command)
        for changes in ({"instrument_id": "ETH-USD-PERP.DYDX"}, {"price": "1234"}, {"state": "filled"},
                        {"time_in_force": "IOC"}, {"post_only": None}):
            deny, adapter = asyncio.run(scenario("platform", bind=False, changes=changes))
            deny.assert_called_once_with(command, "order_unresolved")
            adapter.assert_not_called()
        from nautilus_trader.common.factories import OrderFactory
        factory = OrderFactory(trader_id=order.trader_id, strategy_id=order.strategy_id, clock=LiveClock())
        order = factory.market(instrument_id=INSTRUMENT.id, order_side=OrderSide.SELL, quantity=Quantity.from_str("0.100"), reduce_only=True)
        command = SubmitOrder(order.trader_id, order.strategy_id, order, UUID4(), 0)
        deny, adapter = asyncio.run(scenario("platform", bind=False))
        deny.assert_not_called()
        adapter.assert_called_once_with(command)
        order = factory.market(instrument_id=INSTRUMENT.id, order_side=OrderSide.BUY, quantity=Quantity.from_str("0.100"))
        command = SubmitOrder(order.trader_id, order.strategy_id, order, UUID4(), 0)
        deny, adapter = asyncio.run(scenario("strategy", unresolved=False))
        deny.assert_not_called()
        adapter.assert_called_once_with(command)

    def test_queued_opening_is_rechecked_immediately_before_execution(self) -> None:
        import threading
        from unittest.mock import Mock

        bound = _Scripted("001", [lambda s: s.limit("entry", "0.100", "9000.0")])
        _run(bound)
        order = bound.orders["entry"]
        command = SubmitOrder(order.trader_id, order.strategy_id, order, UUID4(), 0)
        reasons = RiskReasons()
        reasons.add("order_unresolved", str(order.instrument_id))
        engine = SimpleNamespace(config=SimpleNamespace(venue="DYDX", mode="demo"), _dydx_order_gate=threading.RLock(), note=Mock(), ledger=SimpleNamespace(intent_event=Mock()),
            instances=SimpleNamespace(risk_for=lambda _instance: reasons))
        deny, send = Mock(), Mock()
        kernel = SimpleNamespace(cache=None, risk_engine=SimpleNamespace(_deny_command=deny))
        gateway = IntentGateway(kernel, engine, [StrategyBinding("inst-1", str(order.strategy_id), (str(order.instrument_id),))])
        gateway._original_exec = send
        gateway._on_exec_execute(command)
        deny.assert_called_once_with(command, "order_unresolved")
        send.assert_not_called()
        reasons.clear("order_unresolved", str(order.instrument_id))
        gateway._on_exec_execute(command)
        send.assert_called_once_with(command)

    def test_only_local_pending_events_mark_order_unresolved(self) -> None:
        from unittest.mock import Mock

        engine = SimpleNamespace(config=SimpleNamespace(venue="DYDX", mode="demo"),
            ledger=SimpleNamespace(intent_event=Mock(), intent_client_order_id=lambda client_order_id, _venue_order_id: client_order_id))
        gateway = IntentGateway(SimpleNamespace(cache=None), engine, [])
        for name, operation in (("OrderPendingCancel", "cancel"), ("OrderPendingUpdate", "update")):
            event = type(name, (), {"client_order_id": "O-1"})()
            gateway._on_order_event(event)
            args, kwargs = engine.ledger.intent_event.call_args
            self.assertEqual(args, ("O-1", "unresolved"))
            self.assertTrue(kwargs["pending_operation"].startswith(operation + ":"))
        engine.ledger.intent_event.reset_mock()
        gateway._on_order_event(type("OrderTriggered", (), {"client_order_id": "O-1"})())
        engine.ledger.intent_event.assert_not_called()
        engine.config.venue = "BINANCE"
        gateway._on_order_event(type("OrderPendingCancel", (), {"client_order_id": "O-1"})())
        engine.ledger.intent_event.assert_not_called()

    def test_repeated_pending_events_have_distinct_local_rejection_tokens(self) -> None:
        from unittest.mock import Mock

        engine = SimpleNamespace(config=SimpleNamespace(venue="DYDX", mode="demo"),
            ledger=SimpleNamespace(intent_event=Mock(), intent_client_order_id=lambda client_order_id, _venue_order_id: client_order_id))
        gateway = IntentGateway(SimpleNamespace(cache=None), engine, [])
        event = type("OrderPendingCancel", (), {"client_order_id": "O-1"})()
        gateway._on_order_event(event)
        first = engine.ledger.intent_event.call_args.kwargs["pending_operation"]
        # The token of an already forwarded action must not be handed to a later local rejection.
        gateway._pending_operation_tokens.pop("O-1")
        gateway._on_order_event(event)
        second = engine.ledger.intent_event.call_args.kwargs["pending_operation"]
        self.assertNotEqual(first, second)
        order = SimpleNamespace(client_order_id="O-1", filled_qty=SimpleNamespace(as_decimal=lambda: Decimal(0), __str__=lambda: "0"))
        gateway._operation_not_sent(order)
        self.assertEqual(engine.ledger.intent_event.call_args.kwargs["operation_not_sent"], second)


class EmulatedOrderTests(unittest.TestCase):
    def test_bound_strategy_emulated_submit_is_denied_and_never_journaled(self) -> None:
        bound = _Scripted("001", [lambda s: s.limit("emulated", "0.100", "9000.0",
                                                    emulation_trigger=TriggerType.BID_ASK)])
        trading, _ = _run(bound)
        order = bound.orders["emulated"]
        self.assertEqual(order.status, OrderStatus.DENIED)
        self.assertEqual(bound.reasons("OrderDenied"), ["emulation_unsupported"])
        self.assertNotIn(str(order.client_order_id), trading.intents)

    def test_an_unconfirmed_order_blocks_another_open_but_not_a_reduce(self) -> None:
        bound = _Scripted("001", [lambda s: s.market(OrderSide.BUY, "0.100")])
        trading, _ = _run(bound, opening_block="order_unconfirmed")
        self.assertEqual(bound.reasons("OrderDenied"), ["order_unconfirmed"])
        self.assertEqual(trading.intents, {})

        closing = _Scripted("002", [lambda s: s.submit_order(s.order_factory.market(
            INSTRUMENT.id, OrderSide.SELL, Quantity.from_str("0.100"), reduce_only=True))])
        trading, _ = _run(closing, opening_block="order_unconfirmed")
        self.assertEqual(closing.reasons("OrderDenied"), [])
        self.assertEqual(len(trading.intents), 1)

    def test_emulated_submit_sent_to_the_risk_engine_is_denied(self) -> None:
        def submit_via_risk(s: _Scripted) -> None:
            order = s.order_factory.limit(INSTRUMENT.id, OrderSide.BUY, Quantity.from_str("0.100"),
                                          Price.from_str("9000.0"), emulation_trigger=TriggerType.BID_ASK)
            s.orders["emulated"] = order
            s.cache.add_order(order)
            s.msgbus.send("RiskEngine.execute", SubmitOrder(s.trader_id, s.id, order, UUID4(), s.clock.timestamp_ns()))

        bound = _Scripted("001", [submit_via_risk])
        trading, _ = _run(bound)
        self.assertEqual(bound.orders["emulated"].status, OrderStatus.DENIED)
        self.assertEqual(bound.reasons("OrderDenied"), ["emulation_unsupported"])
        self.assertEqual(trading.intents, {})

    def test_unbound_strategy_still_reaches_the_emulator(self) -> None:
        bound = _Scripted("001", [])
        other = _Scripted("002", [lambda s: s.limit("emulated", "0.100", "9000.0",
                                                    emulation_trigger=TriggerType.BID_ASK)])
        _run(bound, other)
        self.assertEqual(other.orders["emulated"].status, OrderStatus.EMULATED)
        self.assertEqual(other.reasons("OrderDenied"), [])

    def test_modify_sent_to_the_emulator_is_rejected(self) -> None:
        def modify_via_emulator(s: _Scripted) -> None:
            order = s.orders["resting"]
            s.msgbus.send("OrderEmulator.execute", ModifyOrder(
                s.trader_id, s.id, order.instrument_id, order.client_order_id, order.venue_order_id,
                Quantity.from_str("0.200"), None, None, UUID4(), s.clock.timestamp_ns()))

        bound = _Scripted("001", [lambda s: s.limit("resting", "0.100", "9000.0"), modify_via_emulator])
        _run(bound)
        self.assertEqual(bound.reasons("OrderModifyRejected"), ["emulation_unsupported"])
        self.assertEqual(bound.orders["resting"].quantity, Quantity.from_str("0.100"))


class ModifyExposureTests(unittest.TestCase):
    """Equity 10 000 USDT and a 1x cap: the remaining notional of all openings stays <= 10 000."""

    def _modify(self, name: str, quantity: str | None = None, price: str | None = None):
        def step(s: _Scripted) -> None:
            s.modify_order(s.orders[name], quantity=Quantity.from_str(quantity) if quantity else None,
                           price=Price.from_str(price) if price else None)
        return step

    def test_growing_modify_is_gated_shrinking_and_excluded_self_pass(self) -> None:
        bound = _Scripted("001", [
            lambda s: s.limit("entry", "0.500", "5000.0"),     # 2 500
            self._modify("entry", quantity="3.000"),           # 15 000 > cap -> rejected
            self._modify("entry", quantity="1.800"),           # 9 000 (own 2 500 excluded) -> updated
            self._modify("entry", price="6000.0"),             # buy price raised: 10 800 -> rejected
            self._modify("entry", quantity="1.000", price="6000.0"),  # 6 000 <= 9 000 -> updated
        ])
        _run(bound, guard=_guard())
        order = bound.orders["entry"]
        self.assertEqual(bound.reasons("OrderModifyRejected"), ["exposure_limit", "exposure_limit"])
        self.assertEqual(order.quantity, Quantity.from_str("1.000"))
        self.assertEqual(order.price, Price.from_str("6000.0"))

    def test_reduce_only_modify_is_not_exposure_gated(self) -> None:
        def entry(s: _Scripted) -> None:
            s.submit_order(s.order_factory.market(INSTRUMENT.id, OrderSide.BUY, Quantity.from_str("0.900")))

        def exit_order(s: _Scripted) -> None:
            order = s.order_factory.limit(INSTRUMENT.id, OrderSide.SELL, Quantity.from_str("0.100"),
                                          Price.from_str("20000.0"), reduce_only=True)
            s.orders["exit"] = order
            s.submit_order(order)

        bound = _Scripted("001", [entry, exit_order, self._modify("exit", quantity="0.900")])
        _run(bound, guard=_guard())
        self.assertNotIn("exposure_limit", bound.reasons("OrderModifyRejected"))
        self.assertEqual(bound.orders["exit"].quantity, Quantity.from_str("0.900"))


class _ClosesOnStop(_Scripted):
    """Like most library strategies: on_stop closes everything at market."""

    def on_stop(self) -> None:
        self.stop_order = self.order_factory.market(INSTRUMENT.id, OrderSide.SELL, Quantity.from_str("0.001"),
                                                    reduce_only=True)
        self.submit_order(self.stop_order)


class StoppedStrategyTests(unittest.TestCase):
    def test_on_stop_orders_are_never_sent_whoever_stops_the_kernel(self) -> None:
        """The kernel stopping on its own (here: the backtest ending; live: Nautilus' graceful
        shutdown on an exception) ran on_stop with no platform suppression and its market
        close reached the venue."""
        bound = _ClosesOnStop("001", [])
        trading, _gateway = _run(bound)
        self.assertEqual(bound.stop_order.status, OrderStatus.DENIED)
        self.assertNotIn(str(bound.stop_order.client_order_id), trading.intents)


class FillCommissionTests(unittest.TestCase):
    def test_a_reported_fee_is_recorded_as_the_venue_sent_it(self) -> None:
        """A zero stays zero. A BNB fee stays in BNB. The instrument rate is not applied."""
        from types import SimpleNamespace as NS

        from nautilus_trader.model.enums import LiquiditySide, OrderType
        from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue

        gateway = object.__new__(IntentGateway)
        gateway.cache = NS(instrument=lambda instrument_id: INSTRUMENT, order=lambda _client_order_id: None)
        gateway.engine = _Engine()
        gateway.binding_for = lambda _strategy_id: None

        def fill(trade_id: str, instrument_id, commission) -> None:
            gateway._fill(NS(commission=commission, instrument_id=instrument_id, client_order_id="O-1",
                             strategy_id="S-1", trade_id=trade_id, order_side=OrderSide.BUY,
                             last_qty=Quantity.from_str("0.020"), last_px=Price.from_str("116.8"),
                             order_type=OrderType.MARKET, liquidity_side=LiquiditySide.TAKER, ts_event=1_000_000_000),
                          "O-1")

        fill("T-zero", INSTRUMENT.id, Money(0, USDT))
        fill("T-bnb", INSTRUMENT.id, Money.from_str("0.00001234 BNB"))
        fill("T-spot", InstrumentId(Symbol("ETHUSDT"), Venue("BINANCE")), Money(0, USDT))
        recorded = {item[1]["trade_id"]: item[1]["commission"] for item in gateway.engine.recorded}
        self.assertEqual(Decimal(recorded["T-zero"].split()[0]), 0)
        self.assertEqual(recorded["T-bnb"], str(Money.from_str("0.00001234 BNB")))
        self.assertEqual(Decimal(recorded["T-spot"].split()[0]), 0)


class VenueEchoTests(unittest.TestCase):
    """Gate.io echoes the first 28 bytes of our client order id, so Nautilus reports the fill under
    an id no intent has. The engine resolves the intent by venue order id; the fill and the
    intent state are written under the intent's own id (QA 2026-11-03)."""

    def test_a_fill_under_the_venues_echo_of_our_id_is_written_to_the_intent(self) -> None:
        from types import SimpleNamespace as NS

        from nautilus_trader.model.enums import LiquiditySide, OrderType

        class OrderFilled(NS):
            pass

        order = NS(is_closed=True, leaves_qty=Quantity.from_str("0"), filled_qty=Quantity.from_str("1"),
                   venue_order_id="123456")
        gateway = object.__new__(IntentGateway)
        gateway.cache = NS(instrument=lambda instrument_id: INSTRUMENT, order=lambda _client_order_id: order)
        gateway.engine = _Engine()
        gateway.engine.intents["O-20261103-115501-001-abcdef-1"] = "accepted"
        gateway.engine.venue_echoes[("O-20261103-115501-001-abcdef", "123456")] = "O-20261103-115501-001-abcdef-1"
        gateway.binding_for = lambda _strategy_id: StrategyBinding("inst-1", "S-1", (str(INSTRUMENT.id),))
        gateway._pending_operation_tokens, gateway._strict_journal = {}, False

        gateway._on_order_event(OrderFilled(
            commission=Money(0, USDT), instrument_id=INSTRUMENT.id, client_order_id="O-20261103-115501-001-abcdef",
            venue_order_id="123456", strategy_id="S-1", trade_id="T-1", order_side=OrderSide.BUY,
            last_qty=Quantity.from_str("1"), last_px=Price.from_str("116.8"), order_type=OrderType.MARKET,
            liquidity_side=LiquiditySide.TAKER, ts_event=1_000_000_000))

        recorded = gateway.engine.recorded[0][1]
        self.assertEqual((recorded["client_order_id"], recorded["instance_id"]), ("O-20261103-115501-001-abcdef-1", "inst-1"))
        self.assertEqual(gateway.engine.intents["O-20261103-115501-001-abcdef-1"], "filled")

    def test_a_position_snapshot_does_not_become_a_fill_or_change_the_intent(self) -> None:
        """The alignment fill reuses the real venue order id. It must not add 81.65 onto that intent."""
        from types import SimpleNamespace as NS

        from nautilus_trader.model.enums import LiquiditySide, OrderType

        class OrderFilled(NS):
            pass

        order = NS(is_closed=True, leaves_qty=Quantity.from_str("0"), filled_qty=Quantity.from_str("81.65"),
                   venue_order_id="99", tags=["RECONCILIATION"])
        gateway = object.__new__(IntentGateway)
        gateway.cache = NS(order=lambda _client_order_id: order)
        gateway.engine = _Engine()
        gateway.engine.intents["O-ENTRY"] = "filled"
        gateway.engine.venue_echoes[("O-SYN", "99")] = "O-ENTRY"
        gateway.engine.intent_calls = []
        gateway.engine.ledger.intent_event = lambda client_order_id, state, **values: gateway.engine.intent_calls.append(
            (client_order_id, state, values))
        gateway.binding_for = lambda _strategy_id: StrategyBinding("inst-1", "S-1", (str(INSTRUMENT.id),))

        gateway._on_order_event(OrderFilled(
            commission=Money(0, USDT), instrument_id=INSTRUMENT.id, client_order_id="O-SYN",
            venue_order_id="99", strategy_id="S-1", trade_id="S-pos", order_side=OrderSide.BUY,
            last_qty=Quantity.from_str("81.65"), last_px=Price.from_str("76.437"), order_type=OrderType.MARKET,
            liquidity_side=LiquiditySide.NO_LIQUIDITY_SIDE, ts_event=1_000_000_000, reconciliation=True))

        self.assertEqual((gateway.engine.recorded, gateway.engine.intent_calls), ([], []))


if __name__ == "__main__":
    unittest.main()


class ClosedPositionTests(unittest.TestCase):
    def test_a_closed_position_names_the_fill_that_closed_it(self) -> None:
        """The fills list shows a position's realized P&L on its closing fill; a reversal's
        single fill closes the old position and opens the next one. Nautilus reports the close
        after the fill, which is why the engine announces it (position.closed)."""
        bound = _Scripted("001", [lambda s: s.market(OrderSide.BUY, "0.100"),
                                  lambda s: s.market(OrderSide.SELL, "0.100"),
                                  lambda s: s.market(OrderSide.BUY, "0.100"),
                                  lambda s: s.market(OrderSide.SELL, "0.300")])
        trading, _ = _run(bound)
        fills = [value["trade_id"] for kind, value in trading.recorded if kind == "fill"]
        closed = [value for kind, value in trading.recorded if kind == "closed"]
        self.assertEqual(len(fills), 4)
        self.assertEqual([position["closing_trade_id"] for position in closed], [fills[1], fills[3]])
        for position in closed:
            order = [kind == "fill" and value["trade_id"] == position["closing_trade_id"] for kind, value in trading.recorded]
            self.assertGreater(trading.recorded.index(("closed", position)), order.index(True))
        self.assertEqual({position["currency"] for position in closed}, {"USDT"})
        # When the venue's fills were backfilled first, the inferred closing fill is not journaled; the engine
        # finds the close through its order (EP-516).
        orders = {value["trade_id"]: value["client_order_id"] for kind, value in trading.recorded if kind == "fill"}
        self.assertEqual([position["closing_client_order_id"] for position in closed],
                         [orders[position["closing_trade_id"]] for position in closed])
        # Every fill of these positions is a journaled fill, the reversal's split parts too, so the engine
        # keeps Nautilus's P&L; the contract terms are only for recomputing it (EP-498).
        for position in closed:
            self.assertTrue(set(position["trade_ids"]) <= set(fills))
            self.assertEqual((position["multiplier"], position["inverse"], position["precision"]), ("1", False, 8))
        # The position is read when Nautilus reports the close, before the reversal's rest reopens it.
        self.assertEqual(set(closed[0]["trade_ids"]), set(fills[:2]))
        self.assertEqual(set(closed[1]["trade_ids"]), set(fills[2:]))

    @staticmethod
    def _fee_position(steps, *, settlement="USD", inverse=False):
        """Build fills with a real Nautilus Position, keeping Money's early rounding behavior under USD."""
        from nautilus_trader.model.identifiers import PositionId, TradeId
        from nautilus_trader.model.instruments import CryptoPerpetual
        from nautilus_trader.model.position import Position
        from nautilus_trader.test_kit.stubs.events import TestEventStubs
        from nautilus_trader.test_kit.stubs.execution import TestExecStubs

        if inverse:
            instrument = TestInstrumentProvider.xbtusd_bitmex()
        else:
            original = TestInstrumentProvider.ethusdt_perp_binance()
            values = original.to_dict(original)
            values.update(quote_currency=settlement, settlement_currency=settlement,
                          price_precision=4, price_increment="0.0001")
            instrument = CryptoPerpetual.from_dict(values)
        position = None
        for index, (side, quantity, price, commission) in enumerate(steps):
            order = TestExecStubs.market_order(instrument=instrument, order_side=OrderSide[side],
                                               quantity=Quantity.from_str(quantity))
            fill = TestEventStubs.order_filled(
                order, instrument, trade_id=TradeId(f"T-{index}"), position_id=PositionId("P-FEES"),
                last_px=Price.from_str(price), commission=Money.from_str(commission), ts_event=index + 1)
            if position is None:
                position = Position(instrument, fill)
            else:
                position.apply(fill)
        return position

    def test_cross_currency_fees_round_only_after_the_full_precision_price_move(self) -> None:
        """Both a loss and a profit cover the rounding boundary, guarding against rounding the price move before deducting the USDC commission."""
        from algorover.trading_engine.node.gateway import booked_realized_pnl

        cases = [
            ([("SELL", "30.000", "0.9905", "0.013 USDC"),
              ("BUY", "30.000", "0.9931", "0.013 USDC")], "-0.08", "-0.1"),
            ([("BUY", "10.000", "1.0000", "0.004 USDC"),
              ("SELL", "10.000", "1.0014", "0.004 USDC")], "0.01", "0.01"),
            ([("SELL", "30.000", "0.9905", "0.014858 USDC"),
              ("BUY", "30.000", "0.9931", "0.014897 USDC")], "-0.08", "-0.11"),
            ([("BUY", "30.000", "1.0000", "0.014858 USDC"),
              ("SELL", "30.000", "1.0010", "0.014897 USDC")], "0.03", "0"),
        ]
        for steps, rounded_gross, expected in cases:
            with self.subTest(steps=steps):
                position = self._fee_position(steps)
                self.assertEqual(str(position.realized_pnl.as_decimal()), rounded_gross)
                self.assertEqual(booked_realized_pnl(position), expected)

    def test_cross_currency_fees_cover_open_partial_close_add_and_reversal(self) -> None:
        """The market view and the close booking share the same calculation; adds, partial closes and the reversal remainder are all charged at full precision."""
        from algorover.trading_engine.node.gateway import booked_realized_pnl

        steps = [("SELL", "30.000", "0.9905", "0.013 USDC"),
                 ("BUY", "10.000", "0.9931", "0.005 USDC"),
                 ("BUY", "20.000", "0.9931", "0.008 USDC")]
        for count, expected in [(1, "-0.01"), (2, "-0.04"), (3, "-0.1")]:
            with self.subTest(count=count):
                self.assertEqual(booked_realized_pnl(self._fee_position(steps[:count])), expected)
        added = [("BUY", "1.000", "1.0000", "0.001 USDC"),
                 ("BUY", "1.000", "1.0020", "0.001 USDC"),
                 ("SELL", "2.000", "1.0080", "0.004 USDC")]
        self.assertEqual(booked_realized_pnl(self._fee_position(added)), "0.01")
        # Nautilus has already split the reversing order into closing the old position and opening the new
        # one; verify the fills of the two snapshots separately here.
        closing = [("BUY", "1.000", "1.0000", "0.002 USDC"),
                   ("SELL", "1.000", "1.0140", "0.004 USDC")]
        reopened = [("SELL", "2.000", "1.0140", "0.008 USDC"),
                    ("BUY", "2.000", "1.0000", "0.002 USDC")]
        self.assertEqual(booked_realized_pnl(self._fee_position(closing)), "0.01")
        self.assertEqual(booked_realized_pnl(self._fee_position(reopened)), "0.02")

    def test_cross_currency_recalculation_keeps_funding_adjustments(self) -> None:
        """Recalculating the fill price move must not drop the funding Nautilus has already booked."""
        from nautilus_trader.model.enums import PositionAdjustmentType
        from nautilus_trader.model.events import PositionAdjusted
        from algorover.trading_engine.node.gateway import booked_realized_pnl

        position = self._fee_position([("SELL", "30.000", "0.9905", "0.013 USDC"),
                                       ("BUY", "10.000", "0.9931", "0.005 USDC")])
        position.apply_adjustment(PositionAdjusted(
            position.trader_id, position.strategy_id, position.instrument_id, position.id, position.account_id,
            PositionAdjustmentType.FUNDING, None, Money.from_str("-0.02 USD"), "funding", UUID4(), 3, 3))
        self.assertEqual(booked_realized_pnl(position), "-0.06")

    def test_other_usd_equivalent_fee_pairs_and_rebates(self) -> None:
        """Other USD-equivalent currency pairs, mixed-currency commissions and negative commissions are also rounded only at the end."""
        from algorover.trading_engine.node.gateway import booked_realized_pnl

        for settlement, fee, expected in [("USD", "0.013 USDT", "-0.1"),
                                           ("USDC", "0.013 USDT", "-0.104"),
                                           ("USDT", "-0.013 USDC", "-0.052")]:
            with self.subTest(settlement=settlement, fee=fee):
                position = self._fee_position([("SELL", "30.000", "0.9905", fee),
                                               ("BUY", "30.000", "0.9931", fee)], settlement=settlement)
                self.assertEqual(booked_realized_pnl(position), expected)
        mixed = self._fee_position([("SELL", "30.000", "0.9905", "0.013 USD"),
                                    ("BUY", "30.000", "0.9931", "0.013 USDC")])
        self.assertEqual(booked_realized_pnl(mixed), "-0.1")

    def test_other_fee_currencies_keep_nautilus_values_without_replaying_fills(self) -> None:
        """Same-currency and non-USD-equivalent commissions are not deducted again and the fill list is not read, keeping the original behavior of other venues."""
        from algorover.trading_engine.node.gateway import booked_realized_pnl

        for settlement, fee in [("USDT", "0.013 USDT"), ("USDC", "0.013 USDC"),
                                ("USD", "0.013 USD"), ("USD", "0 USDC"),
                                ("USDT", "0.00001234 BNB")]:
            with self.subTest(settlement=settlement, fee=fee):
                position = self._fee_position([("SELL", "30.000", "0.9905", fee),
                                               ("BUY", "30.000", "0.9931", fee)], settlement=settlement)
                unchanged = SimpleNamespace(realized_pnl=position.realized_pnl, commissions=position.commissions)
                self.assertEqual(booked_realized_pnl(unchanged), str(position.realized_pnl.as_decimal()))
        inverse = self._fee_position([("SELL", "100", "50000.0", "0.00000100 BTC"),
                                       ("BUY", "100", "48000.0", "0.00000100 BTC")], inverse=True)
        self.assertEqual(booked_realized_pnl(inverse), str(inverse.realized_pnl.as_decimal()))
        self.assertIsNone(booked_realized_pnl(None))
        self.assertIsNone(booked_realized_pnl(SimpleNamespace(realized_pnl=None)))


class UnrestoredPositionTests(unittest.TestCase):
    """EP-606: after a keep-position resume the strategy's cache is flat while the journal holds 0.05."""

    def run_steps(self, journal: _Journal, *steps) -> _Scripted:
        strategy = _Scripted("001", list(steps))
        _run(strategy, journal=journal)
        return strategy

    def test_an_opening_is_refused_while_the_strategy_does_not_see_its_position(self) -> None:
        strategy = self.run_steps(_Journal({"position_qty": "0.05"}), lambda s: s.market(OrderSide.BUY, "0.010"))
        self.assertEqual(strategy.reasons("OrderDenied"), ["position_not_restored"])

    def test_a_reduce_only_order_still_passes(self) -> None:
        def close(s: _Scripted) -> None:
            s.submit_order(s.order_factory.market(INSTRUMENT.id, OrderSide.SELL, Quantity.from_str("0.010"),
                                                  reduce_only=True))
        strategy = self.run_steps(_Journal({"position_qty": "0.05"}), close)
        self.assertNotIn("position_not_restored", strategy.reasons("OrderDenied"))

    def test_a_close_filled_since_the_last_accounting_lets_a_reversal_open(self) -> None:
        sold = {"instance_id": "inst-1", "side": "SELL", "filled_quantity": "0.05", "reconciled_filled": "0"}
        strategy = self.run_steps(_Journal({"position_qty": "0.05"}, [sold]), lambda s: s.market(OrderSide.SELL, "0.010"))
        self.assertEqual(strategy.reasons("OrderDenied"), [])

    def test_no_journaled_position_does_not_block(self) -> None:
        strategy = self.run_steps(_Journal(None), lambda s: s.market(OrderSide.BUY, "0.010"))
        self.assertEqual(strategy.reasons("OrderDenied"), [])

    def test_a_strategy_that_sees_its_position_may_add_to_it(self) -> None:
        journal = _Journal(None)

        def add(s: _Scripted) -> None:
            journal.exposure = {"position_qty": "0.010"}  # reconciled after the first fill
            s.market(OrderSide.BUY, "0.010")
        strategy = _Scripted("001", [lambda s: s.market(OrderSide.BUY, "0.010"), add])
        _run(strategy, journal=journal)
        self.assertEqual(strategy.reasons("OrderDenied"), [])
