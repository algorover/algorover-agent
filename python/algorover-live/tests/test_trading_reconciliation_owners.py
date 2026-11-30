"""07 section 9: node reconciliation ownership comes only from the journal.

The platform hands the execution engine each node instance's intents (client_order_id and the venue order id
recorded from the order acknowledgement) and the instruments the journal marks owned; every other order at the
venue is EXTERNAL. Previously ownership was claimed per instrument, so a manually placed protective order and the
fills of a manually opened position on the same instrument were handed to the strategy (EP-605, Bitget Demo
2026-11-21).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId, StrategyId, VenueOrderId

from algorover.trading_engine.node import node_host

from test_trading_engine import BTC, EngineFixture


class ReconciliationOwnersTests(EngineFixture):
    def test_an_instances_intents_and_held_position_are_its_own(self) -> None:
        mine, other = self.deploy(), "si_other"
        # One instance slot per account: another (stopped) instance is a copy of the row.
        row = dict(self.instance(mine), instance_id=other, short_code="zzz999", actual="stopped", desired="stopped")
        with self.engine.journal.transaction() as tx:
            tx.insert("instances", row)
        self.entry_order(mine, "O-MINE")
        self.engine.ledger.register_intent({"client_order_id": "O-OTHER", "instance_id": other, "instrument_id": BTC,
                                     "side": "BUY", "order_type": "LIMIT", "quantity": "1", "price": "100",
                                     "reduce_only": False, "origin": "strategy"})
        self.engine.ledger.register_intent({"client_order_id": "P-CLOSE", "instance_id": mine, "instrument_id": BTC,
                                     "side": "SELL", "order_type": "MARKET", "quantity": "1", "reduce_only": True,
                                     "origin": "platform"})
        self.engine.ledger.register_intent({"client_order_id": "P-FLATTEN", "instance_id": None, "instrument_id": BTC,
                                     "side": "SELL", "order_type": "MARKET", "quantity": "1", "reduce_only": True,
                                     "origin": "platform"})
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET venue_order_id = 'V-MINE' WHERE client_order_id = 'O-MINE'")
        self.own(mine)

        owners = self.engine.reconciliation_owners([mine])

        self.assertEqual(owners["client_order_ids"], {"O-MINE": mine, "P-CLOSE": mine})
        self.assertEqual(owners["venue_order_ids"], {"V-MINE": mine})
        self.assertEqual(owners["positions"], {BTC: mine})
        self.assertEqual(self.engine.reconciliation_owners([other])["positions"], {})
        self.assertEqual(self.engine.reconciliation_owners([]),
                         {"client_order_ids": {}, "venue_order_ids": {}, "positions": {}})

    def test_a_syncing_exposure_keeps_its_owner_after_a_restart(self) -> None:
        mine = self.deploy()
        self.own(mine)
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE exposures SET state = 'syncing' WHERE instrument_id = ?", (BTC,))
        self.assertEqual(self.engine.reconciliation_owners([mine])["positions"], {BTC: mine})


class SeedTests(EngineFixture):
    def test_the_node_hands_the_tables_to_the_execution_engine_by_strategy(self) -> None:
        session = node_host.NodeSession.__new__(node_host.NodeSession)
        session._declared = {"si_1": SimpleNamespace(strategy=SimpleNamespace(id=StrategyId("Probe-abc123")))}
        session.engine = Mock()
        session.engine.reconciliation_owners.return_value = {
            "client_order_ids": {"O-1": "si_1"}, "venue_order_ids": {"V-1": "si_1"}, "positions": {BTC: "si_1"}}
        exec_engine = Mock()
        session.node = SimpleNamespace(kernel=SimpleNamespace(exec_engine=exec_engine))

        session.build._seed_reconciliation_owners()

        session.engine.reconciliation_owners.assert_called_once_with(["si_1"])
        strategy = StrategyId("Probe-abc123")
        exec_engine.set_reconciliation_owners.assert_called_once_with(
            {ClientOrderId("O-1"): strategy}, {VenueOrderId("V-1"): strategy}, {InstrumentId.from_str(BTC): strategy})
