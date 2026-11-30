import json
import unittest
from datetime import datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, uuid4, uuid5

from algorover.trading_engine.app.engine import Engine, EngineConfig
from algorover.trading_engine.store.intents import confirmed_order_ids_on
from algorover.trading_engine.store.journal import Journal, JournalUnavailable
from algorover.trading_engine.node.node_host import NodeSession
from algorover.trading_engine.prepare import EnginePreparer
from algorover.trading_engine.node.runner import NodeRunner
from algorover.trading_engine.server import default_blueprint_factory


REPLAY = Path(__file__).parent / "fixtures" / "coinbase_intl" / "historical_replay_fill.json"


def open_engine(path):
    journal = Journal(path)
    config = EngineConfig("local", "coinbase-replay", "local-replay", "COINBASE_INTL", "live", path.stem)
    runner = NodeRunner(lambda instances, extra: default_blueprint_factory(engine)(instances, extra))
    engine = Engine(config, journal, EnginePreparer(venue=config.venue, mode=config.mode), partial(NodeSession, runner))
    return engine


class CoinbaseJournalTests(unittest.TestCase):
    def test_known_order_id_requires_the_same_venue_account_and_market(self):
        row = json.loads(REPLAY.read_text())["order_fill"]
        client = row["client_order_id"]
        market = (row["instrument_id"],)
        directory = self.enterContext(TemporaryDirectory())
        engine = open_engine(Path(directory) / "orders.sqlite3")
        self.addCleanup(engine.journal.close)
        engine.start(run_controller=False)
        self.addCleanup(engine.close)
        engine.ledger.register_intent({"client_order_id": client, "instrument_id": market[0], "side": row["side"],
                                      "order_type": row["type"], "quantity": row["quantity"], "origin": "platform",
                                      "reduce_only": True})
        self.assertTrue(engine.bind_venue_account("replay-account"))
        self.assertEqual(confirmed_order_ids_on(engine.journal, "replay-account", market), [])
        engine.ledger.intent_event(client, "submitting")
        engine.ledger.intent_event(client, "accepted", venue_order_id=row["venue_order_id"])
        engine.ledger.intent_event(client, "filled", filled=row["filled_qty"])
        self.assertEqual(confirmed_order_ids_on(engine.journal, "replay-account", market), [{
            "client_order_id": client, "venue_order_id": row["venue_order_id"],
            "instrument_id": market[0], "side": row["side"],
        }])
        self.assertEqual(confirmed_order_ids_on(engine.journal, "other-account", market), [])
        self.assertEqual(confirmed_order_ids_on(engine.journal, "replay-account", ("OTHER",)), [])

    def test_same_fill_is_journaled_once_across_restart(self):
        # The input is real output of the normal backtest engine; this only checks the local ledger and restart and is not evidence of exchange fills.
        history = json.loads(REPLAY.read_text())
        row = history["order_fill"]
        scope = json.dumps([row["instrument_id"], row["venue_order_id"], row["last_trade_id"]], separators=(",", ":"))
        client = row["client_order_id"]
        normalized = {"venue": "COINBASE_INTL", "trade_id": str(uuid5(NAMESPACE_URL, scope)),
            "client_order_id": client, "venue_order_id": row["venue_order_id"], "instrument_id": row["instrument_id"],
            "side": row["side"], "quantity": row["filled_qty"], "price": row["avg_px"], "commission": row["commission"],
            "liquidity_side": row["liquidity_side"], "order_type": row["type"], "ts_event": row["ts_last"]}
        stamp = int(datetime.fromisoformat(row["ts_last"]).timestamp() * 1_000_000_000)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "orders.sqlite3"
            engine = open_engine(path)
            engine.clock = partial(datetime.fromisoformat, history["period"][1])
            try:
                engine.ledger.register_intent({"client_order_id": client, "instrument_id": row["instrument_id"],
                    "side": row["side"], "order_type": row["type"], "quantity": row["quantity"], "origin": "strategy",
                    "created_at": row["ts_init"]})
                engine.ledger.intent_event(client, "submitting")
                engine.ledger.intent_event(client, "accepted", venue_order_id=row["venue_order_id"])
                lookback = engine.reconciliation_lookback_mins([], [row["instrument_id"]])
                self.assertIsNotNone(lookback)
                self.assertGreaterEqual(lookback * 60, (engine.clock() - datetime.fromisoformat(row["ts_init"])).total_seconds())
                with engine.journal.transaction() as tx:
                    intent = tx.one("SELECT intent_id FROM intents WHERE client_order_id = ?", (client,))
                    old_timestamp_key = "coinbase.order_terms." + intent["intent_id"]
                    tx.set_meta(old_timestamp_key, str(stamp))
                engine.ledger.fill_recorded(normalized)
                # Closing the ledger here covers a process interruption after the fill is recorded but before the cumulative quantity is written.
            finally:
                engine.journal.close()
            restarted = open_engine(path)
            try:
                restarted.start(run_controller=False)
                restarted.ledger.order_terms(client, row["venue_order_id"], row["instrument_id"], Decimal(row["quantity"]) * 2, None, stamp - 1)
                with restarted.journal.transaction() as tx:
                    self.assertEqual(tx.meta(old_timestamp_key), str(stamp))
                    self.assertIsNone(tx.meta("order_terms." + intent["intent_id"]))
                    self.assertEqual(Decimal(tx.one("SELECT quantity FROM intents WHERE client_order_id = ?", (client,))["quantity"]),
                                     Decimal(row["quantity"]))
                restarted.ledger.order_terms(client, row["venue_order_id"], row["instrument_id"], row["quantity"], None, stamp)
                restarted.ledger.fill_recorded(normalized)
                self.assertEqual(restarted.ledger.backfill_venue_fills([normalized]), 0)
                restored_id = str(uuid4())
                replayed = {**normalized, "client_order_id": restored_id}
                self.assertEqual(restarted.ledger.backfill_venue_fills([replayed]), 0)
                records = restarted.journal.query_all("SELECT * FROM fills WHERE client_order_id = ?", (client,))
                self.assertEqual(len(records), 1)
                self.assertEqual(records[0]["commission"], row["commission"])
                intent = restarted.journal.query_one("SELECT * FROM intents WHERE client_order_id = ?", (client,))
                self.assertEqual((intent["state"], Decimal(intent["filled_quantity"])), ("filled", Decimal(row["filled_qty"])))
                self.assertEqual(intent["venue_order_id"], row["venue_order_id"])
                self.assertEqual(Decimal(intent["quantity"]), Decimal(row["quantity"]))
                restarted.ledger.register_intent({"client_order_id": restored_id, "instrument_id": row["instrument_id"],
                    "side": row["side"], "order_type": row["type"], "quantity": row["quantity"], "origin": "strategy"})
                with self.assertRaisesRegex(JournalUnavailable, "conflicts with journaled order"):
                    restarted.ledger.backfill_venue_fills([replayed])
            finally:
                restarted.journal.close()
