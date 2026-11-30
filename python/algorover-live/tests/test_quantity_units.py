"""A quantity is shown with what it counts: the unit comes from the instrument, is kept in the journal
and in a backtest's ``run.json``, and travels with ``market.view`` and the backtest fills."""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from nautilus_trader.model.currencies import ETH, USDT
from nautilus_trader.model.identifiers import InstrumentId, Symbol
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider

from algorover.services.backtests import run_fills
from algorover.trading_engine.app.queries import _q_market
from algorover.trading_engine.node.monitoring import Monitoring
from algorover.venues.quantity_units import quantity_unit

from test_trading_engine import BTC, EngineFixture

OKX_ETH = "ETH-USDT-SWAP.OKX"


def perpetual(instrument_id: str, multiplier: str) -> CryptoPerpetual:
    return CryptoPerpetual(
        instrument_id=InstrumentId.from_str(instrument_id), raw_symbol=Symbol(instrument_id.rsplit(".", 1)[0]),
        base_currency=ETH, quote_currency=USDT, settlement_currency=USDT, is_inverse=False,
        price_precision=2, size_precision=2, price_increment=Price.from_str("0.01"),
        size_increment=Quantity.from_str("0.01"), multiplier=Quantity.from_str(multiplier),
        margin_init=Decimal("0.01"), margin_maint=Decimal("0.005"), maker_fee=Decimal(0), taker_fee=Decimal(0),
        ts_event=0, ts_init=0)


class InstrumentUnitTests(unittest.TestCase):
    def test_a_contract_of_one_coin_counts_coins(self) -> None:
        self.assertEqual(quantity_unit(TestInstrumentProvider.btcusdt_perp_binance()), {"kind": "coin", "unit": "BTC"})

    def test_a_contract_of_a_fraction_of_a_coin_counts_contracts_and_says_its_size(self) -> None:
        self.assertEqual(quantity_unit(perpetual(OKX_ETH, "0.1")), {"kind": "contract", "unit": "ETH", "multiplier": "0.1"})

    def test_the_unit_is_named_as_the_instrument_id_names_it(self) -> None:
        # The base currency is ETH here, but the pair trades a unit of 1000 PEPE: the id is what a quantity counts.
        self.assertEqual(quantity_unit(perpetual("1000PEPEUSDT-LINEAR.BYBIT", "1")), {"kind": "coin", "unit": "1000PEPE"})

    def test_an_equity_counts_shares_and_an_inverse_contract_only_contracts(self) -> None:
        self.assertEqual(quantity_unit(TestInstrumentProvider.equity("AAPL", "XNAS")), {"kind": "share"})
        self.assertEqual(quantity_unit(TestInstrumentProvider.xbtusd_bitmex()), {"kind": "contract"})

    def test_an_object_that_is_not_an_instrument_has_no_unit(self) -> None:
        self.assertIsNone(quantity_unit(SimpleNamespace(id="X.Y")))


class MarketViewUnitTests(EngineFixture):
    def test_units_a_node_reported_stay_in_the_view_after_it_is_gone(self) -> None:
        self.assertEqual(_q_market(self.engine, {})["quantity_units"], {})
        self.engine.quantity_units_seen({OKX_ETH: {"kind": "contract", "unit": "ETH", "multiplier": "0.1"},
                                         BTC: {"kind": "coin", "unit": "BTC"}})
        self.engine.quantity_units_seen({})
        self.assertIsNone(self.engine.node)
        self.assertEqual(_q_market(self.engine, {})["quantity_units"],
                         {BTC: {"kind": "coin", "unit": "BTC"}, OKX_ETH: {"kind": "contract", "unit": "ETH", "multiplier": "0.1"}})

    def test_a_stored_value_that_is_not_a_unit_is_left_out(self) -> None:
        with self.engine.journal.transaction() as tx:
            tx.set_meta("quantity_unit:" + BTC, "not json")
            tx.set_meta("quantity_unit:" + OKX_ETH, json.dumps({"kind": "lot"}))
        self.assertEqual(_q_market(self.engine, {})["quantity_units"], {})

    def test_the_monitor_reports_each_loaded_instrument_once(self) -> None:
        instruments = {OKX_ETH: perpetual(OKX_ETH, "0.1")}
        seen: list[dict] = []
        cache = SimpleNamespace(positions_open=lambda: [SimpleNamespace(instrument_id=BTC)],
                                instrument=lambda instrument_id: instruments.get(str(instrument_id)))
        session = SimpleNamespace(node=SimpleNamespace(kernel=SimpleNamespace(cache=cache)),
                                  blueprint=SimpleNamespace(instruments=(OKX_ETH,)),
                                  engine=SimpleNamespace(quantity_units_seen=seen.append))
        monitoring = Monitoring(session)
        monitoring._record_quantity_units()
        # BTC is held but not in the cache yet: it is asked for again once the cache has it.
        instruments[BTC] = TestInstrumentProvider.btcusdt_perp_binance()
        monitoring._record_quantity_units()
        monitoring._record_quantity_units()
        self.assertEqual(seen, [{OKX_ETH: {"kind": "contract", "unit": "ETH", "multiplier": "0.1"}},
                                {BTC: {"kind": "coin", "unit": "BTC"}}, {}])

    def test_a_journal_that_refuses_the_write_is_asked_again(self) -> None:
        calls: list[dict] = []

        def refuse(units: dict) -> None:
            calls.append(units)
            raise RuntimeError("journal unavailable")

        cache = SimpleNamespace(positions_open=lambda: [], instrument=lambda instrument_id: perpetual(OKX_ETH, "0.1"))
        session = SimpleNamespace(node=SimpleNamespace(kernel=SimpleNamespace(cache=cache)),
                                  blueprint=SimpleNamespace(instruments=(OKX_ETH,)),
                                  engine=SimpleNamespace(quantity_units_seen=refuse))
        monitoring = Monitoring(session)
        with self.assertLogs("algorover", level="ERROR"):
            monitoring._record_quantity_units()
            monitoring._record_quantity_units()
        self.assertEqual(len(calls), 2)


class BacktestFillUnitTests(unittest.TestCase):
    def run_directory(self, root: Path, record: dict) -> Path:
        run = root / "run-00000001"
        run.mkdir()
        (run / "run.json").write_text(json.dumps(record), encoding="utf-8")
        (run / "fills.csv").write_text(
            "client_order_id,instrument_id,side,type,quantity,filled_qty,avg_px,liquidity_side,slippage,commissions,ts_last\n"
            f'O-1,{OKX_ETH},SELL,MARKET,514.75,514.75,1845.54,TAKER,0.0,"[]",2026-08-03 11:00:00+00:00\n'
            f'O-2,{BTC},BUY,MARKET,0.5,0.5,60000,TAKER,0.0,"[]",2026-08-03 12:00:00+00:00\n', encoding="utf-8")
        return run

    def test_each_fill_carries_the_unit_its_run_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            run = self.run_directory(Path(temporary), {"quantity_units": {
                OKX_ETH: {"kind": "contract", "unit": "ETH", "multiplier": "0.1"}, BTC: {"kind": "lot"}}})
            items = run_fills(run, limit=10, offset=0)["items"]
        self.assertEqual([(item["quantity"], item["quantity_unit"]) for item in items],
                         [("514.75", {"kind": "contract", "unit": "ETH", "multiplier": "0.1"}), ("0.5", None)])

    def test_a_run_saved_before_units_were_recorded_has_plain_quantities(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            items = run_fills(self.run_directory(Path(temporary), {}), limit=10, offset=0)["items"]
        self.assertEqual([item["quantity_unit"] for item in items], [None, None])


if __name__ == "__main__":
    unittest.main()
