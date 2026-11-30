"""EP-590: Bitget UTA account reads carry only equity, no account-level floating P&L, so the exchange card showed no unrealized P&L.

When an account row lacks that field but every position in the same settlement currency has a current P&L, it is
filled in from the position total with its source marked; a value the exchange reported is left alone, spot cash
rows (no equity reading) are left alone, nothing is filled in when any position's P&L is unknown, and no 0 is made
up when there are no positions.
"""

from __future__ import annotations

from algorover.trading_engine.app.queries import _account_rows_with_position_pnl, _q_market

from test_trading_engine import BTC, EngineFixture, FakeNode


def _row(**changes) -> dict:
    row = {"currency": "USDT", "total": "4913.45", "free": "4900", "margin_used": None, "unrealized_pnl": None,
           "equity": "4908.44", "balance_kind": "cash", "account_scope": "account", "account_id": "BITGET-1"}
    row.update(changes)
    return row


def _position(instrument: str, pnl: str | None, **changes) -> dict:
    row = {"instrument_id": instrument, "instance_id": None, "side": "LONG", "quantity": "0.01", "avg_px_open": "100",
           "mark_price": "99", "unrealized_pnl": pnl, "realized_pnl": "0", "currency": "USDT",
           "mark_stale": False, "ts_opened": None}
    row.update(changes)
    return row


class AccountPnlFallbackTests(EngineFixture):
    def setUp(self) -> None:
        super().setUp()
        self.engine.node = FakeNode(self.engine, self.venue)

    def market(self, rows: list[dict], *positions: dict) -> dict:
        self.engine.market_updated({"updated_at": "2026-11-20T10:00:00Z", "positions": list(positions)})
        self.engine.account_updated(rows)
        return _q_market(self.engine, {})

    def test_bitget_rows_without_account_pnl_take_the_positions_sum(self) -> None:
        result = self.market([_row(), _row(currency="BTC", equity="0.1", total="0.1")],
                             _position(BTC, "-3.729"), _position("ETHUSDT-PERP.BITGET", "-1.3074"))
        usdt, btc = result["account"]["rows"]
        self.assertEqual(usdt["unrealized_pnl"], "-5.0364")
        self.assertEqual(usdt["unrealized_pnl_source"], "positions")
        self.assertIsNone(btc["unrealized_pnl"])  # no BTC-settled position
        self.assertIsNone(self.engine._account["rows"][0]["unrealized_pnl"])  # the stored read is not rewritten


class AccountPnlHelperTests(EngineFixture):
    def test_a_reported_account_value_is_kept(self) -> None:
        rows = _account_rows_with_position_pnl([_row(unrealized_pnl="-4.9")], [_position(BTC, "-3.7")])
        self.assertEqual(rows[0]["unrealized_pnl"], "-4.9")
        self.assertNotIn("unrealized_pnl_source", rows[0])

    def test_cash_rows_without_equity_are_left_alone(self) -> None:
        rows = _account_rows_with_position_pnl([_row(equity=None)], [_position(BTC, "-3.7")])
        self.assertIsNone(rows[0]["unrealized_pnl"])

    def test_one_unknown_or_stale_position_blocks_the_sum(self) -> None:
        for other in (_position("ETHUSDT-PERP.BITGET", None), _position("ETHUSDT-PERP.BITGET", "1", mark_stale=True)):
            with self.subTest(other=other):
                rows = _account_rows_with_position_pnl([_row()], [_position(BTC, "-3.7"), other])
                self.assertIsNone(rows[0]["unrealized_pnl"])

    def test_no_positions_does_not_invent_zero(self) -> None:
        self.assertIsNone(_account_rows_with_position_pnl([_row()], [])[0]["unrealized_pnl"])
