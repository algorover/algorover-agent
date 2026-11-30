"""dYdX fill ID replays and identity conflicts must be told apart; a conflict must not advance the intent."""

from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from nautilus_trader.model.enums import LiquiditySide, OrderSide, OrderType

from algorover.trading_engine.node.gateway import IntentGateway
from algorover.trading_engine.store.journal import Journal, JournalUnavailable
from test_trading_engine import EngineFixture


class DydxFillIdentityTests(EngineFixture):
    def setUp(self) -> None:
        super().setUp()
        self.engine.config = replace(self.engine.config, venue="DYDX")
        self.fill = {"venue": "DYDX", "trade_id": "trade-1", "instrument_id": "BTC-USD-PERP.DYDX",
                     "client_order_id": "order-1", "venue_order_id": "venue-1", "instance_id": None,
                     "side": "BUY", "quantity": "1.00", "price": "100.00", "commission": "0 USDC",
                     "order_type": "MARKET", "liquidity_side": "TAKER", "ts_event": "2026-10-30T00:00:00Z"}
        self.engine.ledger.register_intent({"client_order_id": "order-1", "instance_id": None,
                                     "instrument_id": self.fill["instrument_id"], "side": "BUY",
                                     "order_type": "MARKET", "quantity": "1", "price": None,
                                     "reduce_only": False, "origin": "strategy"})
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET venue_order_id = 'venue-1', state = 'accepted' WHERE client_order_id = 'order-1'")

    def test_identical_duplicate_is_idempotent_even_with_decimal_formatting(self) -> None:
        self.engine.ledger.fill_recorded(self.fill)
        self.engine.ledger.fill_recorded({**self.fill, "quantity": "1", "price": "100", "commission": "0.000 USDC",
                                   "ts_event": "2026-10-30T00:00:00+00:00"})
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 1)
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM events WHERE type = 'fill.recorded'")), 1)

    def test_duplicate_with_changed_or_unavailable_commission_fails_closed(self) -> None:
        self.engine.ledger.fill_recorded(self.fill)
        for commission in (None, "0.01 USDC", "0 BTC", "NaN USDC"):
            with self.subTest(commission=commission), self.assertRaises(JournalUnavailable):
                self.engine.ledger.fill_recorded({**self.fill, "commission": commission})
        self.assertEqual(self.engine.journal.query_one("SELECT commission FROM fills"), {"commission": "0 USDC"})

    def test_collision_or_missing_identity_fails_closed(self) -> None:
        self.engine.ledger.fill_recorded(self.fill)
        cases = ({"client_order_id": "other"}, {"venue_order_id": "other"}, {"venue_order_id": None},
                 {"trade_id": None}, {"instrument_id": "ETH-USD-PERP.DYDX"}, {"side": "SELL"},
                 {"quantity": "2"}, {"price": "101"}, {"quantity": "NaN"},
                 {"ts_event": "2026-10-30T00:00:01Z"}, {"order_type": "LIMIT"}, {"liquidity_side": "MAKER"})
        for changes in cases:
            with self.subTest(changes=changes), self.assertRaises(JournalUnavailable):
                self.engine.ledger.fill_recorded({**self.fill, **changes})
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 1)

    def test_first_fill_requires_local_intent_and_venue_identity(self) -> None:
        for changes in ({"client_order_id": "unknown"}, {"venue_order_id": None},
                        {"venue_order_id": "different"}, {"quantity": "0"}, {"price": "Infinity"}):
            with self.subTest(changes=changes), self.assertRaises(JournalUnavailable):
                self.engine.ledger.fill_recorded({**self.fill, **changes})
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])

    def test_accepted_order_id_must_be_persisted_before_first_fill(self) -> None:
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET venue_order_id = NULL WHERE client_order_id = 'order-1'")
        with self.assertRaises(JournalUnavailable):
            self.engine.ledger.fill_recorded(self.fill)
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])
        self.engine.ledger.intent_event("order-1", "accepted", venue_order_id="venue-1")
        self.engine.ledger.fill_recorded(self.fill)
        self.assertEqual(self.engine.journal.query_one("SELECT state, filled_quantity FROM intents"),
                         {"state": "filled", "filled_quantity": "1.00"})

    def test_fill_and_intent_update_roll_back_together_and_retry(self) -> None:
        with patch.object(self.engine.ledger, "_apply_intent_state", side_effect=RuntimeError("injected")):
            with self.assertRaises(RuntimeError):
                self.engine.ledger.fill_recorded(self.fill)
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])
        self.assertEqual(self.engine.journal.query_one("SELECT state, filled_quantity FROM intents"),
                         {"state": "accepted", "filled_quantity": "0"})
        self.engine.ledger.fill_recorded(self.fill)
        self.assertEqual(self.engine.journal.query_one("SELECT state, filled_quantity FROM intents"),
                         {"state": "filled", "filled_quantity": "1.00"})

    def test_replay_repairs_old_committed_fill_after_journal_reopen(self) -> None:
        # Simulate the old implementation writing the fill and crashing before writing the intent; a replay
        # after restart must not insert the fill again.
        with self.engine.journal.transaction() as tx:
            tx.insert("fills", {key: value for key, value in self.fill.items() if key != "venue_order_id"})
        path = self.engine.journal.path
        self.engine.journal.close()
        self.engine.journal = Journal(path)
        self.assertFalse(self.engine.ledger.fill_recorded(self.fill))
        self.assertEqual(self.engine.journal.query_one("SELECT state, filled_quantity FROM intents"),
                         {"state": "filled", "filled_quantity": "1.00"})
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 1)

    def test_post_commit_listener_failure_blocks_without_losing_committed_state(self) -> None:
        def fail_listener(_):
            raise RuntimeError("injected listener failure")
        self.engine.journal.add_listener(fail_listener)
        event = type("OrderFilled", (), {"client_order_id": "order-1",
                                         "instrument_id": SimpleNamespace(venue="DYDX")})()
        gateway = SimpleNamespace(engine=self.engine, _fill=lambda *_: self.engine.ledger.fill_recorded(self.fill))
        IntentGateway._on_order_event(gateway, event)
        self.assertTrue(self.engine._journal_broken)
        self.assertEqual(self.engine.journal.query_one("SELECT state, filled_quantity FROM intents"),
                         {"state": "filled", "filled_quantity": "1.00"})
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 1)
        path = self.engine.journal.path
        self.engine.journal.close()
        self.engine.journal = Journal(path)
        self.assertFalse(self.engine.ledger.fill_recorded(self.fill))
        self.assertEqual(self.engine.journal.query_one("SELECT state, filled_quantity FROM intents"),
                         {"state": "filled", "filled_quantity": "1.00"})

    def test_partial_fills_and_replays_sum_unique_journal_records(self) -> None:
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET quantity = '2' WHERE client_order_id = 'order-1'")
        first = {**self.fill, "quantity": "0.4"}
        second = {**self.fill, "trade_id": "trade-2", "quantity": "0.6"}
        self.engine.ledger.fill_recorded(first)
        self.engine.ledger.fill_recorded(second)
        self.engine.ledger.fill_recorded(first)
        self.assertEqual(self.engine.journal.query_one("SELECT state, filled_quantity FROM intents"),
                         {"state": "partially_filled", "filled_quantity": "1.0"})
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 2)

    def test_partial_fill_sum_keeps_decimal_tail_beyond_default_precision(self) -> None:
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET quantity = '2' WHERE client_order_id = 'order-1'")
        self.engine.ledger.fill_recorded({**self.fill, "quantity": "1"})
        self.engine.ledger.fill_recorded({**self.fill, "trade_id": "trade-2", "quantity": "1e-40"})
        row = self.engine.journal.query_one("SELECT filled_quantity FROM intents WHERE client_order_id='order-1'")
        self.assertEqual(row["filled_quantity"], "1." + "0" * 39 + "1")

    def test_partial_fill_does_not_clear_pending_cancel(self) -> None:
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET quantity = '2' WHERE client_order_id = 'order-1'")
        self.engine.ledger.intent_event("order-1", "unresolved", pending_operation="cancel:token")
        self.engine.ledger.fill_recorded({**self.fill, "quantity": "1"})
        self.assertEqual(self.engine.journal.query_one("SELECT state, filled_quantity FROM intents"),
                         {"state": "unresolved", "filled_quantity": "1"})
        self.assertIsNotNone(self.engine.journal.query_one(
            "SELECT value FROM meta WHERE key = 'dydx_pending_operation:order-1'"))

    def test_gateway_updates_intent_even_when_order_cache_is_missing(self) -> None:
        class Instrument:
            venue = "DYDX"
            def __str__(self):
                return "BTC-USD-PERP.DYDX"

        event = type("OrderFilled", (), {
            "trade_id": "trade-1", "instrument_id": Instrument(), "client_order_id": "order-1",
            "venue_order_id": "venue-1", "strategy_id": "strategy", "order_side": OrderSide.BUY,
            "last_qty": "1", "last_px": "100", "commission": None, "order_type": OrderType.MARKET,
            "liquidity_side": LiquiditySide.TAKER, "ts_event": 1793318400000000000,
        })()
        self.engine.ledger.intent_event("order-1", "unresolved", pending_operation="cancel:token")
        gateway = SimpleNamespace(engine=self.engine, cache=SimpleNamespace(order=lambda _: None),
                                  binding_for=lambda _: None, _pending_operation_tokens={"order-1": "cancel:token"})
        IntentGateway._fill(gateway, event, str(event.client_order_id))
        self.assertEqual(self.engine.journal.query_one("SELECT state, filled_quantity FROM intents"),
                         {"state": "filled", "filled_quantity": "1"})
        self.assertEqual(gateway._pending_operation_tokens, {})

    def test_gateway_partial_fill_keeps_pending_cancel_token(self) -> None:
        class Instrument:
            venue = "DYDX"
            def __str__(self):
                return "BTC-USD-PERP.DYDX"

        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET quantity = '2' WHERE client_order_id = 'order-1'")
        self.engine.ledger.intent_event("order-1", "unresolved", pending_operation="cancel:token")
        event = type("OrderFilled", (), {
            "trade_id": "trade-1", "instrument_id": Instrument(), "client_order_id": "order-1",
            "venue_order_id": "venue-1", "strategy_id": "strategy", "order_side": OrderSide.BUY,
            "last_qty": "1", "last_px": "100", "commission": None, "order_type": OrderType.MARKET,
            "liquidity_side": LiquiditySide.TAKER, "ts_event": 1793318400000000000,
        })()
        gateway = SimpleNamespace(engine=self.engine, cache=SimpleNamespace(order=lambda _: None),
                                  binding_for=lambda _: None, _pending_operation_tokens={"order-1": "cancel:token"})
        IntentGateway._fill(gateway, event, str(event.client_order_id))
        self.assertEqual(gateway._pending_operation_tokens, {"order-1": "cancel:token"})

    def test_unproven_cumulative_fill_refuses_and_keeps_existing_state(self) -> None:
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET filled_quantity = '2' WHERE client_order_id = 'order-1'")
        with self.assertRaises(JournalUnavailable):
            self.engine.ledger.fill_recorded(self.fill)
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])

    def test_invalid_older_fill_identity_cannot_contribute_to_cumulative_quantity(self) -> None:
        old = {key: value for key, value in self.fill.items() if key != "venue_order_id"}
        old.update(trade_id="older", quantity="0.4", instrument_id="ETH-USD-PERP.DYDX")
        with self.engine.journal.transaction() as tx:
            tx.insert("fills", old)
        with self.assertRaises(JournalUnavailable):
            self.engine.ledger.fill_recorded({**self.fill, "quantity": "0.6"})
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 1)
        self.assertEqual(self.engine.journal.query_one("SELECT state, filled_quantity FROM intents"),
                         {"state": "accepted", "filled_quantity": "0"})

    def test_same_trade_id_on_two_valid_local_orders_is_a_conflict(self) -> None:
        self.engine.ledger.register_intent({"client_order_id": "order-2", "instance_id": None,
                                     "instrument_id": self.fill["instrument_id"], "side": "BUY",
                                     "order_type": "MARKET", "quantity": "1", "price": None,
                                     "reduce_only": False, "origin": "strategy"})
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET venue_order_id = 'venue-2', state = 'accepted' WHERE client_order_id = 'order-2'")
        self.engine.ledger.fill_recorded(self.fill)
        with self.assertRaises(JournalUnavailable):
            self.engine.ledger.fill_recorded({**self.fill, "client_order_id": "order-2", "venue_order_id": "venue-2"})
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 1)

    def test_gateway_collision_blocks_before_advancing_intent(self) -> None:
        self.engine.ledger.fill_recorded(self.fill)

        class Instrument:
            venue = "DYDX"
            def __str__(self):
                return "BTC-USD-PERP.DYDX"

        event = type("OrderFilled", (), {
            "trade_id": "trade-1", "instrument_id": Instrument(), "client_order_id": "order-1",
            "venue_order_id": "venue-1", "strategy_id": "strategy", "order_side": OrderSide.BUY,
            "last_qty": "2", "last_px": "100", "commission": "0 USDC", "order_type": OrderType.MARKET,
            "liquidity_side": LiquiditySide.TAKER, "ts_event": 1793318400000000000,
        })()
        order = SimpleNamespace(is_closed=True, leaves_qty=SimpleNamespace(as_decimal=lambda: Decimal(0)),
                                filled_qty="2", venue_order_id="venue-1")
        gateway = SimpleNamespace(engine=self.engine, cache=SimpleNamespace(order=lambda _: order),
                                  binding_for=lambda _: None, _pending_operation_tokens={}, _strict_journal=False)
        gateway._fill = lambda value, client_order_id: IntentGateway._fill(gateway, value, client_order_id)
        gateway._intent = lambda *args, **kwargs: self.fail("冲突成交不得推进意图")
        # When the same fill arrives again, the intent must not advance again even if the cache has already accumulated wrongly.
        event.last_qty = "1"
        IntentGateway._on_order_event(gateway, event)
        self.assertFalse(self.engine._journal_broken)
        event.last_qty = "2"
        IntentGateway._on_order_event(gateway, event)
        self.assertTrue(self.engine._journal_broken)
        self.assertEqual(self.engine.platform_blocked(), "journal_unavailable")

    def test_other_venue_duplicate_behavior_is_unchanged(self) -> None:
        ordinary = {key: value for key, value in self.fill.items() if key != "venue_order_id"}
        ordinary["venue"] = "BINANCE"
        self.engine.ledger.fill_recorded(ordinary)
        self.engine.ledger.fill_recorded({**ordinary, "price": "101"})
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills WHERE venue = 'BINANCE'")), 1)

    def test_live_fill_uses_original_duplicate_and_unknown_order_rules(self) -> None:
        self.engine.config = replace(self.engine.config, mode="live")
        fill = {key: value for key, value in self.fill.items() if key != "venue_order_id"}
        self.engine.ledger.fill_recorded(fill)
        # Mainnet keeps HEAD's dedup by trade ID; it does not reject a replay with the demo commission check.
        self.engine.ledger.fill_recorded({**fill, "commission": "0.1 USDC"})
        self.engine.ledger.fill_recorded({**fill, "trade_id": "external", "client_order_id": "unknown"})
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 1)
        self.assertEqual(self.engine.journal.query_one("SELECT state, filled_quantity FROM intents"),
                         {"state": "accepted", "filled_quantity": "0"})

    def test_live_gateway_uses_cache_and_does_not_attach_demo_identity(self) -> None:
        self.engine.config = replace(self.engine.config, mode="live")
        class Instrument:
            venue = "DYDX"
            def __str__(self):
                return "BTC-USD-PERP.DYDX"
        event = type("OrderFilled", (), {
            "trade_id": "trade-1", "instrument_id": Instrument(), "client_order_id": "order-1",
            "venue_order_id": "venue-1", "strategy_id": "strategy", "order_side": OrderSide.BUY,
            "last_qty": "1", "last_px": "100", "commission": None, "order_type": OrderType.MARKET,
            "liquidity_side": LiquiditySide.TAKER, "ts_event": 1793318400000000000,
        })()
        order = SimpleNamespace(is_closed=True, leaves_qty=SimpleNamespace(as_decimal=lambda: Decimal(0)),
                                filled_qty="1", venue_order_id="venue-1")
        gateway = SimpleNamespace(engine=self.engine, cache=SimpleNamespace(order=lambda _: order),
                                  binding_for=lambda _: None, _pending_operation_tokens={}, _strict_journal=False,
                                  _intent=self.engine.ledger.intent_event)
        IntentGateway._fill(gateway, event, str(event.client_order_id))
        self.assertEqual(self.engine.journal.query_one("SELECT state, filled_quantity FROM intents"),
                         {"state": "filled", "filled_quantity": "1"})
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 1)

    def test_dydx_pending_cancel_marker_only_applies_to_demo(self) -> None:
        event = type("OrderPendingCancel", (), {"client_order_id": "order-1"})()
        calls = []
        gateway = SimpleNamespace(engine=self.engine, _pending_operation_tokens={},
                                  _intent=lambda *args, **kwargs: calls.append((args, kwargs)))
        self.engine.config = replace(self.engine.config, mode="live")
        IntentGateway._on_order_event(gateway, event)
        self.assertEqual(calls, [])
        self.assertEqual(gateway._pending_operation_tokens, {})
        self.engine.config = replace(self.engine.config, mode="demo")
        IntentGateway._on_order_event(gateway, event)
        self.assertEqual(len(calls), 1)
        self.assertTrue(gateway._pending_operation_tokens["order-1"].startswith("cancel:"))

    def test_cross_venue_event_does_not_enter_demo_atomic_path(self) -> None:
        class Instrument:
            venue = "DYDX"
            def __str__(self):
                return "BTC-USD-PERP.DYDX"
        event = type("OrderFilled", (), {
            "trade_id": "trade-1", "instrument_id": Instrument(), "client_order_id": "order-1",
            "venue_order_id": "venue-1", "strategy_id": "strategy", "order_side": OrderSide.BUY,
            "last_qty": "1", "last_px": "100", "commission": None, "order_type": OrderType.MARKET,
            "liquidity_side": LiquiditySide.TAKER, "ts_event": 1793318400000000000,
        })()
        engine = SimpleNamespace(config=SimpleNamespace(venue="BINANCE", mode="demo"),
            ledger=SimpleNamespace(fill_recorded=Mock()))
        gateway = SimpleNamespace(engine=engine, cache=SimpleNamespace(order=lambda _: None),
                                  binding_for=lambda _: None)
        IntentGateway._fill(gateway, event, str(event.client_order_id))
        self.assertNotIn("venue_order_id", engine.ledger.fill_recorded.call_args.args[0])
        # The gateway and the journal must agree on the venue decision; extra columns must not be passed to the generic path.
        engine.config.venue = "DYDX"
        Instrument.venue = "dydx"
        IntentGateway._fill(gateway, event, str(event.client_order_id))
        self.assertNotIn("venue_order_id", engine.ledger.fill_recorded.call_args.args[0])

    def test_live_unexpected_fill_error_retains_baseline_propagation(self) -> None:
        event = type("OrderFilled", (), {"client_order_id": "order-1",
                                         "instrument_id": SimpleNamespace(venue="DYDX")})()
        engine = SimpleNamespace(config=SimpleNamespace(venue="DYDX", mode="live"), journal_failed=Mock(),
            ledger=SimpleNamespace(intent_client_order_id=lambda client_order_id, _venue_order_id: client_order_id))
        gateway = SimpleNamespace(engine=engine, _fill=Mock(side_effect=RuntimeError("listener failed")))
        with self.assertRaisesRegex(RuntimeError, "listener failed"):
            IntentGateway._on_order_event(gateway, event)
        engine.journal_failed.assert_not_called()

    def test_demo_fee_backfill_then_old_stream_replay_remains_unresolved(self) -> None:
        initial = {**self.fill, "commission": None}
        self.engine.ledger.fill_recorded(initial)
        report = SimpleNamespace(trade_id="trade-1", commission="0.01 USDC",
                                 instrument_id=self.fill["instrument_id"], venue_order_id="venue-1")
        self.engine.ledger.apply_venue_fill_commissions("DYDX", [report])
        # Existing correction events carry no per-fill correction source, so a replay with the old commission
        # must be conservatively rejected rather than guessed to be consistent.
        with self.assertRaises(JournalUnavailable):
            self.engine.ledger.fill_recorded(initial)
        self.assertEqual(self.engine.journal.query_one("SELECT commission FROM fills"), {"commission": "0.01 USDC"})
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 1)


if __name__ == "__main__":
    unittest.main()
