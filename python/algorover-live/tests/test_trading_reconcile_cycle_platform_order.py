"""EP-620: with a platform reduce-only open order that no instance owns (a per-instrument flatten order still
resting) and no position at the venue, the reconciliation cycle was aborted by StopIteration. Now the whole cycle
completes, the instrument is recorded as flat with that open order kept, and the node keeps loading the instrument."""

from __future__ import annotations

from test_trading_engine import BTC, EngineFixture, FakeNode


class PlatformOrderCycleTests(EngineFixture):
    def test_the_cycle_completes_and_keeps_the_order_on_record(self) -> None:
        self.engine.node = FakeNode(self.engine, self.venue)
        self.engine.ledger.register_intent({"client_order_id": "P-1", "instance_id": None, "instrument_id": BTC,
                                     "side": "SELL", "order_type": "LIMIT", "quantity": "0.25", "price": "100",
                                     "reduce_only": True, "origin": "platform"})
        for state in ("submitting", "accepted"):
            self.engine.ledger.intent_event("P-1", state)
        self.venue.orders["P-1"] = {"instrument": BTC, "side": "SELL", "qty": "0.25", "reduce_only": True,
                                    "open": True}

        self.engine.reconciler.reconcile_cycle()

        row = self.engine.journal.query_one("SELECT * FROM exposures WHERE instrument_id = ?", (BTC,))
        self.assertEqual((row["state"], row["instance_id"], row["open_orders"]), ("flat", None, 1))
        self.assertEqual(row["detail"]["platform_orders"], ["P-1"])
        self.assertTrue(self.engine._reconciled["healthy"])
        self.assertIn(BTC, self.engine.node_instruments())
