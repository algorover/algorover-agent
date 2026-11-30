"""A finished backtest records what its quantities count, read from the instruments the run used."""

from __future__ import annotations

import tempfile
from types import SimpleNamespace
import unittest

from nautilus_trader.persistence.catalog import ParquetDataCatalog
from nautilus_trader.test_kit.providers import TestInstrumentProvider

from algorover.backtesting.backtest import _quantity_units

from test_quantity_units import OKX_ETH, perpetual

BTC = "BTCUSDT-PERP.BINANCE"


class BacktestQuantityUnitTests(unittest.TestCase):
    def test_units_come_from_the_catalog_instruments(self) -> None:
        with tempfile.TemporaryDirectory() as path:
            ParquetDataCatalog(path).write_data([perpetual(OKX_ETH, "0.1"), TestInstrumentProvider.btcusdt_perp_binance()])
            request = SimpleNamespace(catalog_path=path, markets=[
                SimpleNamespace(instrument_id=OKX_ETH), SimpleNamespace(instrument_id=BTC),
                SimpleNamespace(instrument_id="DOGE-USDT-SWAP.OKX")])  # not in the catalog: left out
            self.assertEqual(_quantity_units(request), {
                OKX_ETH: {"kind": "contract", "unit": "ETH", "multiplier": "0.1"}, BTC: {"kind": "coin", "unit": "BTC"}})

    def test_an_unreadable_catalog_gives_no_units_and_does_not_fail_the_run(self) -> None:
        request = SimpleNamespace(catalog_path="/nonexistent/catalog", markets=[SimpleNamespace(instrument_id=BTC)])
        self.assertEqual(_quantity_units(request), {})


if __name__ == "__main__":
    unittest.main()
