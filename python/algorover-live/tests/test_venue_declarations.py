"""What used to be a branch on an exchange's name in shared code is a declaration of that exchange."""

from __future__ import annotations

import unittest

from algorover.venues.capabilities import leverage_control, venue_trading
from algorover.venues.registry import venue_hook
from algorover_core.venue_catalog import CATALOG, named_venue


class VenueDeclarationTests(unittest.TestCase):
    def test_a_venue_is_found_by_its_id_or_an_alias(self) -> None:
        self.assertEqual(named_venue("gate"), "GATEIO")
        self.assertEqual(named_venue("Gate.io"), "GATEIO")
        self.assertEqual(named_venue("coinbase"), "COINBASE_INTL")
        self.assertEqual(named_venue("coinbase intl"), "COINBASE_INTL")
        self.assertEqual(named_venue("OKX"), "OKX")
        self.assertIsNone(named_venue("nowhere"))
        self.assertIsNone(named_venue(""))

    def test_fixed_backtest_fees_are_one_of_the_declared_assumptions(self) -> None:
        fixed = sorted(name for name, profile in CATALOG.items() if profile.fixed_backtest_fees)
        self.assertEqual(fixed, ["COINBASE_INTL"])
        self.assertEqual(CATALOG["COINBASE_INTL"].backtest_assumptions,
                         ("funding_excluded", "existing_margin_model", "fixed_backtest_fee"))
        self.assertEqual(CATALOG["BINANCE"].backtest_assumptions, ())

    def test_a_history_download_names_the_account_type_where_the_downloader_needs_it(self) -> None:
        binance = CATALOG["BINANCE"]
        self.assertTrue(binance.history_names_account_type)
        self.assertEqual((binance.perpetual_suffix, binance.account_type), ("-PERP.BINANCE", "USDT_FUTURES"))
        self.assertEqual([name for name, profile in CATALOG.items() if profile.history_names_account_type], ["BINANCE"])

    def test_leverage_control_may_depend_on_the_account_type(self) -> None:
        self.assertEqual(leverage_control("BINANCE", "USDT_FUTURES"), venue_trading("BINANCE").leverage_control)
        self.assertEqual(leverage_control("BINANCE", "MARGIN"), "venue_account")
        self.assertEqual(leverage_control("OKX", "MARGIN"), venue_trading("OKX").leverage_control)

    def test_a_capability_a_venue_needs_is_named_in_the_catalog(self) -> None:
        self.assertEqual({name: profile.requires_capability for name, profile in CATALOG.items() if profile.requires_capability},
                         {"LONGBRIDGE": "longbridge"})


if __name__ == "__main__":
    unittest.main()
