"""Engine-level regression between unhealthy reconciliation and independent order and fill events."""

from algorover.trading_engine.rules.reconcile import Snapshot
from test_trading_engine import BTC, EngineFixture


class ReconcileEventTests(EngineFixture):
    def test_fill_and_terminal_order_survive_unhealthy_snapshot_and_account_once(self) -> None:
        instance_id = self.deploy()
        self.settle()
        self.entry_order(instance_id)
        # Register the accepted open order as existing exposure, then simulate a failed report query.
        self.engine.reconciler.reconcile_cycle()
        before = self.engine.journal.query_one(
            "SELECT state, instance_id, position_qty, open_orders, unconfirmed_cycles FROM exposures WHERE instrument_id = ?",
            (BTC,),
        )
        self.engine.reconciler.apply_snapshot(Snapshot((), {}, frozenset(), False, (BTC,)))
        self.assertEqual(self.engine.journal.query_one(
            "SELECT state, instance_id, position_qty, open_orders, unconfirmed_cycles FROM exposures WHERE instrument_id = ?",
            (BTC,),
        ), before)

        # User stream events are stored independently; an unhealthy reconciliation does not lose terminal states or fills.
        fill = {"trade_id": "T-WS-1", "venue": "BINANCE", "client_order_id": "O-ENTRY", "instance_id": None,
                "instrument_id": BTC, "side": "BUY", "quantity": "1", "price": "100", "commission": "0 USDT",
                "order_type": "LIMIT", "liquidity_side": "MAKER", "ts_event": "2026-10-30T00:00:00Z"}
        self.engine.ledger.intent_event("O-ENTRY", "filled", filled="1")
        self.engine.ledger.fill_recorded(fill)
        self.engine.ledger.fill_recorded(fill)
        self.engine.reconciler.apply_snapshot(Snapshot((), {}, frozenset(), False, (BTC,)))
        self.assertEqual(self.engine.journal.query_one(
            "SELECT state, filled_quantity, reconciled_filled FROM intents WHERE client_order_id = 'O-ENTRY'"),
            {"state": "filled", "filled_quantity": "1", "reconciled_filled": "0"})
        self.assertEqual(self.engine.journal.query_one("SELECT COUNT(*) AS n FROM fills WHERE trade_id = 'T-WS-1'"), {"n": 1})

        # The healthy report shows the real position after the fill; repeated reconciliation must not accumulate it again.
        healthy = Snapshot((), {BTC: "1"}, frozenset({"O-ENTRY"}), True, (BTC,))
        self.engine.reconciler.apply_snapshot(healthy)
        self.engine.reconciler.apply_snapshot(healthy)
        self.assertEqual(self.engine.journal.query_one(
            "SELECT state, instance_id, position_qty, open_orders FROM exposures WHERE instrument_id = ?", (BTC,)),
            {"state": "owned", "instance_id": instance_id, "position_qty": "1", "open_orders": 0})
        self.assertEqual(self.engine.journal.query_one(
            "SELECT state, filled_quantity, reconciled_filled FROM intents WHERE client_order_id = 'O-ENTRY'"),
            {"state": "filled", "filled_quantity": "1", "reconciled_filled": "1"})
        self.assertEqual(self.engine.journal.query_one("SELECT COUNT(*) AS n FROM fills WHERE trade_id = 'T-WS-1'"), {"n": 1})
