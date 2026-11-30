"""The real Engine outbound barrier for Aster and recovery of orders not found; a temporary journal and fake requests keep it away from live."""

from datetime import datetime, timedelta, timezone
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from nautilus_trader.common.component import TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import SubmitOrder
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId, StrategyId, TraderId, VenueOrderId, TradeId
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import Money, Price, Quantity
from nautilus_trader.model.currencies import USDT
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs
from nautilus_trader.adapters.aster.http import AsterError

from algorover.trading_engine.node.gateway import IntentGateway
from algorover.trading_engine.store.journal import JournalUnavailable
from algorover.trading_engine.errors import NodeUnavailable
from algorover.trading_engine.node.node_host import NodeSession
from algorover.trading_engine.rules import reconcile
from test_trading_engine import EngineFixture
from algorover.trading_engine.venue_specific.aster import engine as aster_engine

ETH = "ETHUSDT-PERP.ASTER"
UTC = timezone.utc


class AsterDispatchTests(EngineFixture):
    def gateway_and_command(self, register=True):
        engine = self.make_engine(venue="ASTER", mode="live", key="ta_" + "3" * 32)
        clock = TestClock()
        factory = OrderFactory(TraderId("TEST-001"), StrategyId("TEST-001"), clock)
        order = factory.limit(InstrumentId.from_str(ETH), OrderSide.BUY,
                              Quantity.from_str("0.003"), Price.from_str("1726.61"))
        if register:
            engine.ledger.register_intent({"client_order_id": str(order.client_order_id), "instance_id": None,
                "instrument_id": ETH, "side": "BUY", "order_type": "LIMIT", "quantity": "0.003",
                "price": "1726.61", "reduce_only": False, "origin": "platform"})
        gateway = object.__new__(IntentGateway)
        gateway.engine, gateway._strict_journal = engine, True
        gateway._opening_health, gateway._platform = None, None
        gateway.kernel = SimpleNamespace(risk_engine=SimpleNamespace(_deny_command=Mock()))
        forwarded = []
        # The delegate endpoint only collects journal state and connects to no real execution client; the
        # Engine itself must not be replaced by a **kwargs mock.
        gateway._original_exec = lambda command: forwarded.append(engine.journal.query_one(
            "SELECT state FROM intents WHERE client_order_id=?", (str(order.client_order_id),))["state"])
        command = SubmitOrder(trader_id=TraderId("TEST-001"), strategy_id=order.strategy_id,
            order=order, position_id=None, command_id=UUID4(), ts_init=0)
        return engine, gateway, command, forwarded

    def test_real_engine_accepts_strict_and_commits_before_forward(self):
        engine, gateway, command, forwarded = self.gateway_and_command()
        gateway._on_exec_execute_checked(command)
        self.assertEqual(forwarded, ["submitting"])

    def test_native_submission_acceptance_fill_and_replay_keep_engine_healthy(self):
        engine, gateway, command, forwarded = self.gateway_and_command()
        order = command.order
        gateway.cache = SimpleNamespace(order=lambda _: order)
        gateway._by_strategy, gateway._pending_operation_tokens = {}, {}
        data = TestInstrumentProvider.btcusdt_perp_binance().to_dict(
            TestInstrumentProvider.btcusdt_perp_binance())
        data.update(id=ETH, raw_symbol="ETHUSDT", base_currency="ETH")
        instrument = CryptoPerpetual.from_dict(data)
        submitted = TestEventStubs.order_submitted(order)
        accepted = TestEventStubs.order_accepted(order, venue_order_id=VenueOrderId("ETHUSDT:101"))
        filled = TestEventStubs.order_filled(order, instrument, venue_order_id=VenueOrderId("ETHUSDT:101"),
            trade_id=TradeId("ETHUSDT:201"), last_qty=Quantity.from_str("0.003"),
            last_px=Price.from_str("1726.61"), commission=Money(0.002, USDT))
        gateway._on_exec_execute_checked(command)
        # Real Nautilus events go through the real gateway into a real temporary journal; duplicate and
        # late callbacks must not be misjudged as duplicate outbound sends.
        for event in (submitted, submitted, accepted, filled, filled, submitted, accepted):
            gateway._on_order_event(event)
            self.assertFalse(engine._journal_broken, type(event).__name__)
        self.assertEqual(forwarded, ["submitting"])
        row = engine.journal.query_one("SELECT * FROM intents")
        self.assertEqual((row["state"], row["filled_quantity"], row["venue_order_id"]),
                         ("filled", "0.003", "ETHUSDT:101"))
        self.assertEqual(len(engine.journal.query_all("SELECT * FROM fills")), 1)

    def test_strict_order_callback_requires_existing_intent(self):
        engine, gateway, command, _ = self.gateway_and_command(register=False)
        gateway._on_order_event(TestEventStubs.order_submitted(command.order))
        self.assertTrue(engine._journal_broken)

    def test_order_callback_write_failure_still_halts_engine(self):
        engine, gateway, command, _ = self.gateway_and_command()
        with patch.object(engine.ledger, "_apply_intent_state", side_effect=JournalUnavailable("offline callback failure")):
            gateway._on_order_event(TestEventStubs.order_submitted(command.order))
        self.assertTrue(engine._journal_broken)

    def test_partial_ioc_then_actual_quantity_reduce_only_close(self):
        engine, gateway, command, forwarded = self.gateway_and_command()
        factory = OrderFactory(TraderId("TEST-001"), command.strategy_id, TestClock())
        closing = factory.market(InstrumentId.from_str(ETH), OrderSide.SELL, Quantity.from_str("0.001"),
                                 reduce_only=True, client_order_id=ClientOrderId("close-once"))
        engine.ledger.register_intent({"client_order_id": "close-once", "instance_id": None,
            "instrument_id": ETH, "side": "SELL", "order_type": "MARKET", "quantity": "0.001",
            "price": None, "reduce_only": True, "origin": "platform"})
        orders = {command.order.client_order_id: command.order, closing.client_order_id: closing}
        gateway.cache = SimpleNamespace(order=orders.get)
        gateway._by_strategy, gateway._pending_operation_tokens = {}, {}
        source = TestInstrumentProvider.btcusdt_perp_binance()
        data = source.to_dict(source)
        data.update(id=ETH, raw_symbol="ETHUSDT", base_currency="ETH")
        instrument = CryptoPerpetual.from_dict(data)
        gateway._original_exec = lambda cmd: forwarded.append(str(cmd.order.client_order_id))
        # The IOC expires after a partial fill; the exit quantity is strictly the actual fill, and duplicate
        # reports must not add fills or pass a second close through.
        for index, order in enumerate((command.order, closing), start=1):
            cmd = command if index == 1 else SubmitOrder(trader_id=TraderId("TEST-001"),
                strategy_id=closing.strategy_id, order=closing, position_id=None, command_id=UUID4(), ts_init=0)
            gateway._on_exec_execute_checked(cmd)
            venue_id = VenueOrderId(f"ETHUSDT:{index}")
            for event in (TestEventStubs.order_submitted(order),
                          TestEventStubs.order_accepted(order, venue_order_id=venue_id)):
                gateway._on_order_event(event)
            fill = TestEventStubs.order_filled(order, instrument, venue_order_id=venue_id,
                trade_id=TradeId(f"ETHUSDT:{index}"), last_qty=Quantity.from_str("0.001"),
                last_px=Price.from_str("1726.61"), commission=Money(0.0007, USDT))
            gateway._on_order_event(fill)
            if index == 1:
                gateway._on_order_event(TestEventStubs.order_expired(order))
            gateway._on_order_event(fill)
            self.assertFalse(engine._journal_broken)
        rows = engine.journal.query_all("SELECT * FROM intents ORDER BY reduce_only")
        self.assertEqual([(row["state"], row["filled_quantity"]) for row in rows],
                         [("expired", "0.001"), ("filled", "0.001")])
        self.assertEqual(rows[1]["reduce_only"], 1)
        self.assertEqual(len(engine.journal.query_all("SELECT * FROM fills")), 2)
        self.assertEqual(forwarded, [str(command.order.client_order_id), "close-once"])
        gateway._on_exec_execute_checked(cmd)
        self.assertEqual(len(forwarded), 2)

    def test_missing_intent_never_reaches_execution(self):
        engine, gateway, command, forwarded = self.gateway_and_command(register=False)
        gateway._on_exec_execute_checked(command)
        self.assertEqual(forwarded, [])
        self.assertTrue(engine._journal_broken)
        gateway.kernel.risk_engine._deny_command.assert_called_once()

    def test_journal_failure_never_reaches_execution(self):
        engine, gateway, command, forwarded = self.gateway_and_command()
        with patch.object(engine.ledger, "_intent_event_locked", side_effect=JournalUnavailable("offline disk failure")):
            gateway._on_exec_execute_checked(command)
        self.assertEqual(forwarded, [])
        self.assertTrue(engine._journal_broken)

    def test_duplicate_dispatch_is_not_sent_again(self):
        engine, gateway, command, forwarded = self.gateway_and_command()
        gateway._on_exec_execute_checked(command)
        gateway._on_exec_execute_checked(command)
        self.assertEqual(forwarded, ["submitting"])

    def test_partial_journal_update_rolls_back_before_forward(self):
        engine, gateway, command, forwarded = self.gateway_and_command()
        original = engine.ledger._apply_intent_state
        def update_then_fail(*args, **kwargs):
            original(*args, **kwargs)
            raise JournalUnavailable("offline commit failure")
        with patch.object(engine.ledger, "_apply_intent_state", side_effect=update_then_fail):
            gateway._on_exec_execute_checked(command)
        self.assertEqual(forwarded, [])
        row = engine.journal.query_one("SELECT state FROM intents WHERE client_order_id=?",
                                      (str(command.order.client_order_id),))
        self.assertEqual(row["state"], "new")

    def test_default_event_preserves_existing_missing_intent_behavior(self):
        engine, _, _, _ = self.gateway_and_command(register=False)
        engine.ledger.intent_event("missing-client", "accepted")
        self.assertEqual(engine.journal.query_all("SELECT * FROM intents"), [])


class AsterQueryTests(unittest.IsolatedAsyncioTestCase):
    def session(self, error=None, report=None, venue="ASTER"):
        client = SimpleNamespace(generate_order_status_report=AsyncMock(side_effect=error, return_value=report))
        session = NodeSession.__new__(NodeSession)
        session._exec_client = lambda: client
        session.blueprint = SimpleNamespace(venue=venue)
        session.node = SimpleNamespace(kernel=SimpleNamespace(clock=SimpleNamespace(timestamp_ns=lambda: 0)))
        return session

    async def test_explicit_not_found_becomes_absence_candidate(self):
        session = self.session(AsterError("-2013"))
        self.assertIsNone(await session.snapshots._query_order("original-client", ETH))

    async def test_transport_and_unknown_effect_never_become_absence(self):
        for error in (AsterError("transport_unavailable", unknown=True), AsterError("-2013", unknown=True),
                      AsterError("-2015"), TimeoutError("offline timeout")):
            with self.subTest(error=str(error)), self.assertRaises(type(error)):
                await self.session(error).snapshots._query_order("original-client", ETH)

    async def test_empty_adapter_response_is_not_an_authoritative_absence(self):
        with self.assertRaises(NodeUnavailable):
            await self.session().snapshots._query_order("original-client", ETH)


class AsterAbsenceTests(EngineFixture):
    def intent_and_snapshot(self):
        now = datetime(2026, 11, 15, 2, tzinfo=UTC)
        intent = {"client_order_id": "original-client", "instrument_id": ETH,
                  "created_at": (now-timedelta(minutes=10)).isoformat(), "filled_quantity": "0",
                  "reconciled_filled": "0", "venue_order_id": None}
        snapshot = reconcile.Snapshot((), {ETH: "0"}, frozenset(), True, (ETH,), account_clear=True)
        return now, intent, snapshot

    def test_only_complete_recent_unfilled_flat_evidence_is_eligible(self):
        now, intent, snapshot = self.intent_and_snapshot()
        self.assertTrue(aster_engine.absence_confirmable(intent, snapshot, now=now))
        from dataclasses import replace
        for altered in (replace(snapshot, healthy=False), replace(snapshot, account_clear=None),
                        replace(snapshot, instruments=()), replace(snapshot, positions={}),
                        replace(snapshot, positions={ETH: "0.001"}), replace(snapshot, positions={ETH: "NaN"}),
                        replace(snapshot, fills_client_order_ids=frozenset({"original-client"}))):
            self.assertFalse(aster_engine.absence_confirmable(intent, altered, now=now))
        for fields in ({"filled_quantity": "0.001"}, {"reconciled_filled": "0.001"}, {"venue_order_id": "ETHUSDT:1"},
                       {"created_at": (now-timedelta(days=8)).isoformat()}):
            self.assertFalse(aster_engine.absence_confirmable({**intent, **fields}, snapshot, now=now))
        for missing in ("filled_quantity", "reconciled_filled"):
            self.assertFalse(aster_engine.absence_confirmable(
                {key: value for key, value in intent.items() if key != missing}, snapshot, now=now))

    def test_three_separated_healthy_cycles_converge_without_resubmission(self):
        engine = self.make_engine(venue="ASTER", mode="live", key="ta_" + "4" * 32)
        now, intent, snapshot = self.intent_and_snapshot()
        engine.ledger.register_intent({**intent, "instance_id": None, "side": "BUY", "order_type": "LIMIT",
            "quantity": "0.003", "price": "1726.61", "reduce_only": False, "origin": "platform"})
        engine.ledger.intent_event("original-client", "unresolved")
        with engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET created_at=? WHERE client_order_id=?", (intent["created_at"], "original-client"))
        session = NodeSession.__new__(NodeSession)
        session.blueprint = SimpleNamespace(venue="ASTER")
        session.node = SimpleNamespace(kernel=SimpleNamespace(clock=SimpleNamespace(timestamp_ns=lambda: 0)))
        client = SimpleNamespace(generate_order_status_report=AsyncMock(side_effect=AsterError("-2013")))
        session._exec_client = lambda: client
        # Real NodeSession classification plus real Engine reconciliation, so a lenient fake does not hide interface errors.
        engine.node = SimpleNamespace(reconcile_snapshot=lambda: snapshot, query_order=Mock(side_effect=
            lambda client_id, instrument: asyncio.run(session.snapshots._query_order(client_id, instrument))))
        self.addCleanup(lambda: setattr(engine, "node", None))
        observations = ((0, 1), (1, 1), (59, 1), (61, 2), (122, 3))
        for seconds, cycles in observations:
            engine.clock = lambda seconds=seconds: now+timedelta(seconds=seconds)
            engine.reconciler.reconcile_cycle()
            row = engine.journal.query_one("SELECT * FROM intents WHERE client_order_id='original-client'")
            self.assertEqual(row["state"], "rejected" if cycles==3 else "unresolved")
            if cycles<3:
                self.assertEqual(row["absent_cycles"], cycles)
        self.assertEqual(engine.node.query_order.call_count, 5)
        self.assertEqual(len(engine.journal.query_all("SELECT * FROM intents")), 1)
        self.assertEqual(engine.journal.query_all("SELECT * FROM fills"), [])


class AsterStopSettlementTests(EngineFixture):
    def stopped_confirmation(self, engine, step="confirm"):
        # Reproduce exactly the persisted state where the user has stopped the strategy and only confirm
        # is exhausted because of the old order-lookup error.
        now = datetime.now(UTC).isoformat()
        instance_id = "si_stopproof"
        with engine.journal.transaction() as tx:
            tx.insert("instances", {"instance_id": instance_id, "short_code": "proof1", "mode": "live",
                "strategy_slug": "trend", "strategy_version": "1.0.0", "package_digest": "sha256:pkg",
                "spec": {"instruments": [ETH]}, "desired": "stopped", "stop_policy": "keep",
                "actual": "stopping", "actual_reason": "stop_retry_exhausted", "actual_parameters": {},
                "risk_mode": "halted", "risk_reasons": [], "failure_count": 0, "last_failure_at": None,
                "created_at": now, "updated_at": now, "deleted_at": None})
            op = engine.operations.begin(tx, "stop_keep", instance_id=instance_id)
            tx.update("operations", "operation_id", op["operation_id"],
                      {"state": "exhausted", "step": step, "attempts": 3, "last_error": "AsterError"})
        return instance_id

    def test_final_confirmation_can_finish_without_new_market_commands(self):
        engine = self.make_engine(venue="ASTER", mode="live", key="ta_" + "5" * 32)
        instance_id = self.stopped_confirmation(engine)
        snapshot = reconcile.Snapshot((), {ETH: "0"}, frozenset(), True, (ETH,), account_clear=True)
        engine.operations.confirm_exhausted_stops(snapshot)
        self.assertEqual(engine.journal.query_one("SELECT actual FROM instances WHERE instance_id=?", (instance_id,))["actual"], "stopped")
        self.assertEqual(engine.journal.query_one("SELECT state FROM operations")["state"], "done")
        self.assertIsNone(engine.node)
        self.assertEqual(engine.journal.query_all("SELECT * FROM intents"), [])

    def test_unproven_account_or_incomplete_stop_step_is_not_finished(self):
        cases = ((None, "confirm"), (True, "cancel_opening"))
        for index, (clear, step) in enumerate(cases):
            engine = self.make_engine(venue="ASTER", mode="live", key="ta_" + str(index+6) * 32)
            instance_id = self.stopped_confirmation(engine, step)
            snapshot = reconcile.Snapshot((), {ETH: "0"}, frozenset(), True, (ETH,), account_clear=clear)
            engine.operations.confirm_exhausted_stops(snapshot)
            self.assertEqual(engine.journal.query_one("SELECT actual FROM instances WHERE instance_id=?", (instance_id,))["actual"], "stopping")
