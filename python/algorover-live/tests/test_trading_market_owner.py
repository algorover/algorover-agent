"""EP-416: after a node rebuild the cached position owner is EXTERNAL; the positions page must not therefore
show the original strategy's position as owned by the "platform".

The journal's exposure record still knows the owner (syncing after a restart also keeps the owner). When a
position row has no owner, it is filled in only if both side and quantity match the journal; rows that do
not match, or whose owner the journal does not know either, are marked ``owner_unverified`` so the UI shows
"owner pending verification" and never attaches them to another strategy.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from nautilus_trader.model.enums import PositionSide
from nautilus_trader.model.objects import Quantity

from algorover.trading_engine.app.queries import _q_market
from algorover.trading_engine.node.node_host import NodeSession

from test_trading_engine import BTC, EngineFixture, FakeNode


def _position(**changes) -> dict:
    row = {"instrument_id": BTC, "instance_id": None, "side": "LONG", "quantity": "0.500", "avg_px_open": "100",
           "mark_price": "101", "unrealized_pnl": "0.5", "realized_pnl": "1.5", "currency": "USDT",
           "ts_opened": "2026-11-12T04:34:11Z"}
    row.update(changes)
    return row


class MarketOwnerTests(EngineFixture):
    def setUp(self) -> None:
        super().setUp()
        self.instance_id = self.deploy()
        self.settle()
        self.own(self.instance_id, "0.5")
        self.engine.node = FakeNode(self.engine, self.venue)

    def market(self, *positions: dict) -> dict:
        self.engine.market_updated({"updated_at": "2026-11-13T00:00:00Z", "positions": list(positions)})
        return _q_market(self.engine, {})

    def set_exposure(self, **changes) -> None:
        with self.engine.journal.transaction() as tx:
            tx.update("exposures", "instrument_id", BTC, changes)

    def test_a_position_without_an_owner_takes_the_one_the_journal_holds(self) -> None:
        view = {"updated_at": "t", "positions": [_position()]}
        self.engine.market_updated(view)
        result = _q_market(self.engine, {})
        shown = result["positions"][0]
        self.assertEqual(shown["instance_id"], self.instance_id)
        self.assertFalse(shown.get("owner_unverified"))
        self.assertEqual([item["instance_id"] for item in result["realized_pnl"]], [self.instance_id])
        self.assertIsNone(view["positions"][0]["instance_id"])  # the node's own view is not rewritten

    def test_a_syncing_exposure_keeps_its_owner_after_a_restart(self) -> None:
        self.set_exposure(state="syncing")
        self.assertEqual(self.market(_position())["positions"][0]["instance_id"], self.instance_id)

    def test_a_different_quantity_or_side_is_not_attributed(self) -> None:
        for changes in ({"quantity": "0.400"}, {"side": "SHORT"}):
            with self.subTest(changes=changes):
                shown = self.market(_position(**changes))["positions"][0]
                self.assertIsNone(shown["instance_id"])
                self.assertTrue(shown["owner_unverified"])

    def test_a_short_position_matches_a_negative_journal_quantity(self) -> None:
        self.set_exposure(position_qty="-0.5")
        shown = self.market(_position(side="SHORT"))["positions"][0]
        self.assertEqual(shown["instance_id"], self.instance_id)

    def test_nobody_owning_the_position_leaves_it_unverified(self) -> None:
        self.set_exposure(state="unattributed", instance_id=None)
        shown = self.market(_position())["positions"][0]
        self.assertIsNone(shown["instance_id"])
        self.assertTrue(shown["owner_unverified"])

    def test_a_position_that_already_has_an_owner_is_left_alone(self) -> None:
        shown = self.market(_position(instance_id="si_other"))["positions"][0]
        self.assertEqual(shown["instance_id"], "si_other")
        self.assertFalse(shown.get("owner_unverified"))

    def recovered_market(self, fills: list[dict]) -> dict:
        position = SimpleNamespace(
            instrument_id=BTC, strategy_id="EXTERNAL", quantity=Quantity.from_str("0.500"),
            side=PositionSide.LONG, avg_px_open=100, settlement_currency="USDT",
            ts_opened=1_763_102_296_329_132_000,
        )
        cache = SimpleNamespace(positions_open=lambda: [position], quote_tick=lambda _: None,
                                trade_tick=lambda _: None)
        session = object.__new__(NodeSession)
        session.engine, session.gateway = self.engine, None
        session.node = SimpleNamespace(kernel=SimpleNamespace(
            cache=cache, clock=SimpleNamespace(timestamp_ns=lambda: position.ts_opened)))
        session.monitoring._fill_history = lambda _: fills
        with patch("algorover.trading_engine.node.monitoring.booked_realized_pnl", return_value=None):
            session.monitoring._publish_market()
        return _q_market(self.engine, {})["positions"][0]

    def test_recovered_external_position_uses_original_fill_time_and_owner(self) -> None:
        opened = "2026-11-11T20:34:11.545597Z"
        shown = self.recovered_market([
            {"trade_id": "real-fill", "side": "BUY", "quantity": "0.500", "ts_event": opened},
        ])
        self.assertEqual(shown["ts_opened"], opened)
        self.assertEqual(shown["instance_id"], self.instance_id)

    def test_recovered_external_position_without_matching_history_has_no_open_time(self) -> None:
        for fills in ([], [{"trade_id": "other", "side": "BUY", "quantity": "0.400",
                            "ts_event": "2026-11-11T20:34:11Z"}]):
            with self.subTest(fills=fills):
                self.assertIsNone(self.recovered_market(fills)["ts_opened"])
