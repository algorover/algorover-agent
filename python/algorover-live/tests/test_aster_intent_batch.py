"""Aster journals a multi-order batch in one transaction before anything is forwarded."""
from algorover.trading_engine.store import intents as intents_store
from algorover.trading_engine.venue_specific.aster.engine import register_intents
from test_trading_engine import EngineFixture


def _intent(client_order_id: str) -> dict:
    return {"client_order_id": client_order_id, "instance_id": None, "instrument_id": "SOLUSDT-PERP.ASTER",
            "side": "BUY", "order_type": "LIMIT", "quantity": "1", "price": "100", "reduce_only": False,
            "origin": "platform"}


class AsterIntentBatchTests(EngineFixture):
    def test_batch_is_journaled_with_distinct_intent_ids(self):
        engine = self.make_engine(venue="ASTER", key="ta_" + "8" * 32)
        self.assertIsNone(register_intents(engine, [_intent("batch-1"), _intent("batch-2")]))
        with engine.journal.transaction() as tx:
            rows = tx.execute("SELECT intent_id, state FROM intents ORDER BY client_order_id").fetchall()
        self.assertEqual([row["state"] for row in rows], ["new", "new"])
        self.assertEqual(len({row["intent_id"] for row in rows}), 2)
        self.assertTrue(all(row["intent_id"].startswith("oi_") for row in rows))

    def test_existing_order_id_writes_nothing_of_the_batch(self):
        engine = self.make_engine(venue="ASTER", key="ta_" + "8" * 32)
        engine.ledger.register_intent(_intent("batch-2"))
        self.assertEqual(register_intents(engine, [_intent("batch-1"), _intent("batch-2")]), "new")
        with engine.journal.transaction() as tx:
            self.assertIsNone(intents_store.state_of(tx, "batch-1"))
