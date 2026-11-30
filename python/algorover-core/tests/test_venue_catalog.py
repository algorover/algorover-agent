"""Venue catalog and variant derivation (docs/architecture/adr/0024: PRD 4.2, AC-07, AC-01, AC-12)."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import unittest

from algorover_core.venue_catalog import (
    CATALOG,
    WITHHELD,
    credentials_delete_only,
    catalog_venues,
    dashboard_venues,
    derivable_markets,
    derivable_venues,
    derive_variant,
    instrument_id,
    shown_on_dashboard,
    translate_instrument_id,
    with_derived_variant,
)


def _preset(venue: str = "BINANCE", pairs=(("SOL", "USDT"),), intervals=("1-HOUR",), **backtest_extra):
    markets = []
    for base, quote in pairs:
        identifier = instrument_id(venue, base, quote)
        for interval in intervals:
            markets.append({"instrument_id": identifier, "bar_type": f"{identifier}-{interval}-LAST-EXTERNAL",
                            "venue": venue, "data_type": "bars"})
    ids = list(dict.fromkeys(market["instrument_id"] for market in markets))
    bars = [market["bar_type"] for market in markets]
    strategy = {"instrument_ids": ids, "bar_types": bars, "order_fraction": 0.3}
    if len(ids) == 1:
        strategy.update(instrument_id=ids[0], bar_type=bars[0])
    return {
        "strategy": strategy,
        "backtest": {
            "days": 90,
            "markets": markets,
            "venues": {venue: {"starting_balance": 100000, "base_currency": "USDT", "account_type": "USDT_FUTURES",
                               "oms_type": "NETTING", "maker_fee_bps": 2.0, "taker_fee_bps": 5.0,
                               "default_leverage": 1.0, "liquidation_enabled": True}},
            **backtest_extra,
        },
    }


class InstrumentIdTests(unittest.TestCase):
    def test_native_currencies_do_not_change_symbol_aliases_or_derivation(self) -> None:
        # Currency facts and the instrument naming kept for compatibility with old presets are maintained separately.
        expected = {"KALSHI": ("USD", "USD"), "DYDX": ("USD", "USDC"),
                    "LIGHTER": ("USDC", "USDC"), "HYPERLIQUID": ("USDC", "USDC"),
                    "BINANCE": ("USDT", "USDT"), "OKX": ("USDT", "USDT")}
        for venue, currencies in expected.items():
            with self.subTest(venue=venue):
                identifier = instrument_id(venue, "BTC", "USDT")
                self.assertEqual(CATALOG[venue].currencies(identifier), currencies)
                self.assertIsNone(CATALOG[venue].currencies("unknown.instrument"))

    def test_each_venue_template(self) -> None:
        self.assertEqual(instrument_id("BINANCE", "BTC", "USDT"), "BTCUSDT-PERP.BINANCE")
        self.assertEqual(instrument_id("OKX", "BTC", "USDT"), "BTC-USDT-SWAP.OKX")
        self.assertEqual(instrument_id("GATEIO", "BTC", "USDT"), "BTC_USDT-PERP.GATEIO")
        self.assertEqual(instrument_id("BYBIT", "BTC", "USDT"), "BTCUSDT-LINEAR.BYBIT")
        self.assertEqual(instrument_id("BITGET", "BTC", "USDT"), "BTCUSDT-USDT-FUTURES.BITGET")
        self.assertEqual(instrument_id("HYPERLIQUID", "BTC", "USDT"), "BTC-USD-PERP.HYPERLIQUID")
        self.assertEqual(instrument_id("DERIBIT", "BTC", "USDT"), "BTC_USDC-PERPETUAL.DERIBIT")

    def test_venue_name_is_case_insensitive_and_inputs_upper_cased(self) -> None:
        self.assertEqual(instrument_id("okx", "hype", "usdt"), "HYPE-USDT-SWAP.OKX")

    def test_unsupported_kind_and_venue_are_errors(self) -> None:
        with self.assertRaises(ValueError):
            instrument_id("BINANCE", "BTC", "USDT", kind="spot")
        with self.assertRaises(ValueError):
            instrument_id("NOWHERE", "BTC", "USDT")
        with self.assertRaises(ValueError):
            instrument_id("ALPACA", "SPY", "USD")
        with self.assertRaises(ValueError):
            instrument_id("LONGBRIDGE", "SPY", "USD")


class TranslateInstrumentIdTests(unittest.TestCase):
    def test_a_binance_perpetual_spells_each_catalog_venue(self) -> None:
        source = "ETHUSDT-PERP.BINANCE"
        self.assertEqual(translate_instrument_id(source, "OKX"), "ETH-USDT-SWAP.OKX")
        self.assertEqual(translate_instrument_id(source, "BYBIT"), "ETHUSDT-LINEAR.BYBIT")
        self.assertEqual(translate_instrument_id(source, "BITGET"), "ETHUSDT-USDT-FUTURES.BITGET")
        self.assertEqual(translate_instrument_id(source, "GATEIO"), "ETH_USDT-PERP.GATEIO")
        self.assertEqual(translate_instrument_id(source, "HYPERLIQUID"), "ETH-USD-PERP.HYPERLIQUID")
        self.assertEqual(translate_instrument_id(source, "binance"), source)

    def test_unknown_equity_and_unreversible_ids_are_errors(self) -> None:
        with self.assertRaisesRegex(ValueError, "cannot be mapped to BYBIT"):
            translate_instrument_id("ETH-USD-PERP.HYPERLIQUID", "BYBIT")
        with self.assertRaisesRegex(ValueError, "cannot be translated"):
            translate_instrument_id("SPY:ARCA.ALPACA", "OKX")
        with self.assertRaisesRegex(ValueError, "cannot be translated"):
            translate_instrument_id("SPY.US.LONGBRIDGE", "ALPACA")
        with self.assertRaisesRegex(ValueError, "not a catalog instrument id"):
            translate_instrument_id("ETHUSDT", "OKX")
        with self.assertRaisesRegex(ValueError, "not in the venue catalog"):
            translate_instrument_id("ETHUSDT-PERP.BINANCE", "NOWHERE")


class CatalogTests(unittest.TestCase):
    def test_initial_catalog(self) -> None:
        self.assertEqual(set(CATALOG), {"BINANCE", "OKX", "GATEIO", "BYBIT", "BITGET", "HYPERLIQUID", "DYDX", "KRAKEN",
                                        "LIGHTER", "ASTER", "KALSHI", "COINBASE_INTL", "DERIBIT", "BITHUMB", "UPBIT", "ALPACA", "LONGBRIDGE"})
        self.assertEqual({name for name, profile in CATALOG.items() if profile.asset_class == "broker"},
                         {"ALPACA", "LONGBRIDGE"})
        self.assertTrue(all(profile.asset_class == "crypto" for name, profile in CATALOG.items()
                            if name not in {"ALPACA", "LONGBRIDGE"}))
        alpaca = CATALOG["ALPACA"]
        self.assertEqual(alpaca.asset_class, "broker")
        self.assertEqual(alpaca.account_type, "CASH")
        self.assertEqual(alpaca.trading_hours, "us_equity")
        self.assertTrue(all(profile.trading_hours is None for name, profile in CATALOG.items()
                            if name not in {"ALPACA", "LONGBRIDGE"}))
        self.assertEqual((alpaca.maker_fee_bps, alpaca.taker_fee_bps), (0.0, 0.0))
        self.assertTrue(alpaca.backtest_data)
        self.assertEqual(alpaca.split("SPY:ARCA.ALPACA"), ("SPY", "ARCA"))
        self.assertEqual(alpaca.instrument_id("SPY", "ARCA"), "SPY:ARCA.ALPACA")
        self.assertIsNone(alpaca.split("SPY.ALPACA"))
        longbridge = CATALOG["LONGBRIDGE"]
        self.assertEqual(longbridge.asset_class, "broker")
        self.assertEqual(longbridge.account_type, "CASH")
        self.assertEqual(longbridge.trading_hours, "us_equity")
        self.assertEqual((longbridge.maker_fee_bps, longbridge.taker_fee_bps), (0.0, 0.0))
        self.assertTrue(longbridge.backtest_data)
        self.assertEqual(longbridge.split("SPY.US.LONGBRIDGE"), ("SPY", "US"))
        self.assertEqual(longbridge.instrument_id("SPY", "US"), "SPY.US.LONGBRIDGE")
        self.assertIsNone(longbridge.split("SPY:ARCA.LONGBRIDGE"))

    def test_lighter_mapping_and_settlement(self) -> None:
        profile = CATALOG["LIGHTER"]
        self.assertEqual(profile.instrument_id("BTC", "USDT"), "BTC-PERP.LIGHTER")
        self.assertEqual(profile.split("BTC-PERP.LIGHTER"), ("BTC", "USDT"))
        self.assertEqual(profile.settle_currency, "USDC")
        self.assertFalse(profile.maps_listed_equities)
        self.assertIsNone(profile.split("BTC/USDC-SPOT.LIGHTER"))
        variant = derive_variant(_preset(), "LIGHTER")
        self.assertEqual(variant["venues"]["LIGHTER"]["base_currency"], "USDC")

    def test_withheld_and_unknown_venues_are_not_shown_on_the_dashboard(self) -> None:
        hidden = {venue for venue, withheld in WITHHELD.items() if withheld.pickers}
        self.assertEqual(hidden, {"KRAKEN", "ARCHITECT_AX"})
        for venue in hidden:
            # ARCHITECT_AX is an adapter of the wheel only: hidden without ever being a catalog entry.
            self.assertEqual(venue in CATALOG, venue != "ARCHITECT_AX")
            self.assertFalse(shown_on_dashboard(venue))
            self.assertFalse(shown_on_dashboard(f"BINANCE+{venue}"))
        self.assertTrue(shown_on_dashboard("binance"))
        self.assertTrue(shown_on_dashboard("UPBIT"))
        # A venue the catalog does not know (a published package may still name a removed exchange) is not shown.
        self.assertFalse(shown_on_dashboard("RETIRED"))
        self.assertFalse(shown_on_dashboard("BINANCE+RETIRED"))
        self.assertEqual(dashboard_venues(["BINANCE", "OKX", "RETIRED", "KRAKEN", "UPBIT", 7, None]), ["BINANCE", "OKX", "UPBIT"])
        self.assertEqual(dashboard_venues(None), [])
        self.assertEqual(dashboard_venues("BINANCE"), [])

    def test_withdrawn_venues_take_no_new_credentials(self) -> None:
        self.assertEqual({venue for venue, withheld in WITHHELD.items() if withheld.credentials}, {"ARCHITECT_AX"})
        self.assertTrue(credentials_delete_only("architect_ax"))
        self.assertFalse(credentials_delete_only("KRAKEN"))
        self.assertFalse(credentials_delete_only("BINANCE"))

    def test_a_conversation_is_not_told_about_architect_ax_in_compatibility_evidence(self) -> None:
        from algorover_core.venue_catalog import without_conversation_hidden_venues

        self.assertEqual({venue for venue, withheld in WITHHELD.items() if withheld.conversation}, {"ARCHITECT_AX"})
        evidence = {
            "schema_version": 1, "runnable": True,
            "assessed_exchanges": ["ALPACA", "ARCHITECT_AX", "BINANCE", "RETIRED", "KRAKEN"],
            "strategy_logic_compatible_exchanges": ["BINANCE", "RETIRED", "KRAKEN"],
            "not_compatible_exchanges": {"ALPACA": "equities only", "ARCHITECT_AX": "traditional assets only"},
            "compatibility_conditions": ["needs a linear perpetual"],
        }
        strategy = {"slug": "a", "deployable_venues": ["BINANCE", "KRAKEN"], "exchange_compatibility_evidence": evidence}
        told = without_conversation_hidden_venues(strategy)
        # ARCHITECT_AX and the venue outside the catalog go; the Dashboard-hidden KRAKEN stays as published.
        self.assertEqual(told["exchange_compatibility_evidence"], {
            **evidence, "assessed_exchanges": ["ALPACA", "BINANCE", "KRAKEN"],
            "strategy_logic_compatible_exchanges": ["BINANCE", "KRAKEN"],
            "not_compatible_exchanges": {"ALPACA": "equities only"}})
        self.assertEqual(told["deployable_venues"], ["BINANCE", "KRAKEN"])
        self.assertIn("ARCHITECT_AX", evidence["assessed_exchanges"])  # input untouched
        self.assertIn("ARCHITECT_AX", evidence["not_compatible_exchanges"])
        for untouched in ({"slug": "a"}, {"exchange_compatibility_evidence": None}, None, "text"):
            self.assertIs(without_conversation_hidden_venues(untouched), untouched)

    def test_kraken_names_usd_margined_perpetuals_with_xbt_for_bitcoin(self) -> None:
        kraken = CATALOG["KRAKEN"]
        self.assertEqual(kraken.instrument_id("BTC", "USDT"), "PF_XBTUSD.KRAKEN")
        self.assertEqual(kraken.instrument_id("SOL", "USDT"), "PF_SOLUSD.KRAKEN")
        self.assertEqual(kraken.split("PF_XBTUSD.KRAKEN"), ("BTC", "USD"))
        self.assertEqual(kraken.split("PF_SOLUSD.KRAKEN"), ("SOL", "USD"))
        self.assertIsNone(kraken.split("PI_XBTUSD.KRAKEN"))
        self.assertEqual((kraken.settle_currency, kraken.product_types), ("USD", ("FUTURES",)))
        self.assertTrue(kraken.backtest_data)
        self.assertEqual(instrument_id("KRAKEN", "btc", "usdt"), "PF_XBTUSD.KRAKEN")

    def test_kalshi_names_usd_perpetuals_and_maps_thousand_unit_contracts(self) -> None:
        kalshi = CATALOG["KALSHI"]
        self.assertEqual(kalshi.instrument_id("BTC", "USDT"), "BTC-USD-PERP.KALSHI")
        self.assertEqual(kalshi.split("BTC-USD-PERP.KALSHI"), ("BTC", "USD"))
        # Binance's 1000SHIB is Kalshi's KSHIB (1000 SHIB), both ways.
        self.assertEqual(kalshi.instrument_id("1000SHIB", "USDT"), "KSHIB-USD-PERP.KALSHI")
        self.assertEqual(kalshi.split("KSHIB-USD-PERP.KALSHI"), ("1000SHIB", "USD"))
        self.assertIsNone(kalshi.split("BTC-USDT-PERP.KALSHI"))
        self.assertEqual((kalshi.account_type, kalshi.settle_currency), ("MARGIN", "USD"))
        self.assertEqual((kalshi.maker_fee_bps, kalshi.taker_fee_bps), (2.0, 12.0))
        self.assertTrue(kalshi.backtest_data)
        self.assertEqual(derive_variant(_preset(), "KALSHI")["venues"]["KALSHI"]["base_currency"], "USD")

    def test_deribit_maps_usdt_perpetuals_onto_usdc_linear_perpetuals(self) -> None:
        deribit = CATALOG["DERIBIT"]
        self.assertEqual(deribit.instrument_id("BTC", "USDT"), "BTC_USDC-PERPETUAL.DERIBIT")
        self.assertEqual(deribit.instrument_id("1000PEPE", "USDT"), "1000PEPE_USDC-PERPETUAL.DERIBIT")
        self.assertEqual(deribit.split("1000PEPE_USDC-PERPETUAL.DERIBIT"), ("1000PEPE", "USDC"))
        # Inverse perpetuals and dated futures are not in the template.
        self.assertIsNone(deribit.split("BTC-PERPETUAL.DERIBIT"))
        self.assertIsNone(deribit.split("BTC-25DEC26.DERIBIT"))
        self.assertEqual((deribit.account_type, deribit.settle_currency), ("MARGIN", "USDC"))
        self.assertEqual((deribit.maker_fee_bps, deribit.taker_fee_bps), (1.5, 3.5))
        self.assertFalse(deribit.maps_listed_equities)
        self.assertTrue(deribit.backtest_data)
        variant = derive_variant(_preset(), "DERIBIT")
        self.assertEqual(variant["markets"][0]["instrument_id"], "SOL_USDC-PERPETUAL.DERIBIT")
        self.assertEqual(variant["markets"][0]["bar_type"], "SOL_USDC-PERPETUAL.DERIBIT-1-HOUR-LAST-EXTERNAL")
        self.assertEqual(variant["venues"]["DERIBIT"]["base_currency"], "USDC")
        self.assertEqual((variant["venues"]["DERIBIT"]["maker_fee_bps"], variant["venues"]["DERIBIT"]["taker_fee_bps"]), (1.5, 3.5))

    def test_purposes(self) -> None:
        self.assertEqual(set(catalog_venues("backtest")),
                         {"BINANCE", "OKX", "GATEIO", "BYBIT", "BITGET", "HYPERLIQUID", "DYDX", "KRAKEN", "LIGHTER", "ASTER", "KALSHI", "COINBASE_INTL", "DERIBIT", "BITHUMB", "UPBIT", "ALPACA", "LONGBRIDGE"})
        self.assertEqual(set(catalog_venues("run")), set(CATALOG))
        with self.assertRaises(ValueError):
            catalog_venues("other")

class AsterCatalogTests(unittest.TestCase):
    def test_usdt_perpetual_naming_round_trips(self) -> None:
        profile = CATALOG["ASTER"]
        self.assertEqual(profile.instrument_id("BTC", "USDT"), "BTCUSDT-PERP.ASTER")
        self.assertEqual(profile.split("BTCUSDT-PERP.ASTER"), ("BTC", "USDT"))
        self.assertEqual(profile.split("1000PEPEUSDT-PERP.ASTER"), ("1000PEPE", "USDT"))
        self.assertIsNone(profile.split("BTCUSDC-PERP.ASTER"))
        self.assertIsNone(profile.split("BTC-USDT-PERP.ASTER"))

    def test_only_usdt_quote_is_mapped(self) -> None:
        profile = CATALOG["ASTER"]
        for quote in ("USDC", "USD", "USD1"):
            with self.subTest(quote), self.assertRaises(ValueError):
                profile.instrument_id("BTC", quote)

    def test_registration_values(self) -> None:
        profile = CATALOG["ASTER"]
        self.assertEqual((profile.account_type, profile.settle_currency), ("MARGIN", "USDT"))
        self.assertEqual((profile.maker_fee_bps, profile.taker_fee_bps), (0.0, 4.0))
        self.assertTrue(profile.backtest_data)

    def test_usdt_benchmark_derives_and_other_quotes_do_not(self) -> None:
        variant = derive_variant(_preset(), "ASTER")
        self.assertEqual(variant["markets"][0]["instrument_id"], "SOLUSDT-PERP.ASTER")
        self.assertEqual(variant["markets"][0]["bar_type"], "SOLUSDT-PERP.ASTER-1-HOUR-LAST-EXTERNAL")
        self.assertEqual(variant["venues"]["ASTER"]["base_currency"], "USDT")
        self.assertEqual((variant["venues"]["ASTER"]["maker_fee_bps"], variant["venues"]["ASTER"]["taker_fee_bps"]), (0.0, 4.0))
        # For a USD-quoted base the matching USDT contract cannot be determined, so no guess is made.
        self.assertIsNone(derive_variant(_preset("KRAKEN", pairs=(("SOL", "USD"),)), "ASTER"))


class DeriveVariantTests(unittest.TestCase):
    def test_single_market_to_okx(self) -> None:
        variant = derive_variant(_preset(), "OKX")
        self.assertEqual(variant["markets"], [{"instrument_id": "SOL-USDT-SWAP.OKX",
                                               "bar_type": "SOL-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL",
                                               "venue": "OKX", "data_type": "bars"}])
        self.assertEqual(variant["strategy"]["instrument_id"], "SOL-USDT-SWAP.OKX")
        self.assertEqual(variant["strategy"]["bar_type"], "SOL-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL")
        self.assertNotIn("order_fraction", variant["strategy"])
        settings = variant["venues"]["OKX"]
        self.assertEqual(settings["account_type"], "MARGIN")
        self.assertEqual(settings["instrument_types"], ["SWAP"])
        self.assertEqual((settings["maker_fee_bps"], settings["taker_fee_bps"]), (1.2, 3.0))
        self.assertEqual(settings["starting_balance"], 100000)
        self.assertEqual(settings["default_leverage"], 1.0)
        self.assertTrue(settings["liquidation_enabled"])

    def test_cash_spot_drops_futures_leverage(self) -> None:
        preset = _preset()
        preset["backtest"]["venues"]["BINANCE"]["default_leverage"] = 10.0
        preset["backtest"]["venues"]["BINANCE"]["leverages"] = {"SOLUSDT-PERP.BINANCE": 10.0}
        settings = derive_variant(preset, "UPBIT")["venues"]["UPBIT"]
        self.assertEqual(settings["account_type"], "CASH")
        self.assertEqual(settings["default_leverage"], 1.0)
        self.assertNotIn("leverages", settings)
        self.assertEqual(derive_variant(preset, "OKX")["venues"]["OKX"]["default_leverage"], 10.0)

    def test_every_catalog_venue_is_derivable_from_binance(self) -> None:
        for venue in CATALOG:
            if venue == "BINANCE" or CATALOG[venue].asset_class == "broker":
                continue
            if CATALOG[venue].allowed_quotes and "USDT" not in CATALOG[venue].allowed_quotes:
                self.assertIsNone(derive_variant(_preset(), venue), venue)
                continue
            variant = derive_variant(_preset(), venue)
            self.assertEqual(variant["markets"][0]["instrument_id"], instrument_id(venue, "SOL", "USDT"))

    def test_bybit_bitget_and_hyperliquid_can_backtest_and_run(self) -> None:
        for venue in ("BYBIT", "BITGET", "HYPERLIQUID"):
            self.assertIn(venue, catalog_venues("backtest"))
            self.assertIn(venue, catalog_venues("run"))
        self.assertEqual(derive_variant(_preset(), "BYBIT")["venues"]["BYBIT"]["base_currency"], "USDT")
        self.assertEqual(derive_variant(_preset(), "HYPERLIQUID")["venues"]["HYPERLIQUID"]["base_currency"], "USDC")

    def test_a_usdt_pair_reaches_bybit_and_bitget_but_not_a_usdc_pair(self) -> None:
        # Those venues name USDC perpetuals differently; the unlisted id is reported by the availability check.
        self.assertEqual(CATALOG["BYBIT"].split("SOLUSDT-LINEAR.BYBIT"), ("SOL", "USDT"))
        self.assertIsNone(CATALOG["BYBIT"].split("SOLUSDC-LINEAR.BYBIT"))
        self.assertEqual(CATALOG["BITGET"].split("SOLUSDT-USDT-FUTURES.BITGET"), ("SOL", "USDT"))
        self.assertIsNone(CATALOG["BITGET"].split("SOLUSDT-USDC-FUTURES.BITGET"))

    def test_derives_from_a_non_binance_benchmark(self) -> None:
        okx = _preset("OKX")
        okx["backtest"]["venues"]["OKX"]["account_type"] = "MARGIN"
        variant = derive_variant(okx, "BINANCE")
        self.assertEqual(variant["markets"][0]["instrument_id"], "SOLUSDT-PERP.BINANCE")
        self.assertEqual(variant["venues"]["BINANCE"]["account_type"], "USDT_FUTURES")

    def test_fees_are_replaced_only_when_the_benchmark_declares_them(self) -> None:
        preset = _preset()
        del preset["backtest"]["venues"]["BINANCE"]["maker_fee_bps"]
        del preset["backtest"]["venues"]["BINANCE"]["taker_fee_bps"]
        settings = derive_variant(preset, "OKX")["venues"]["OKX"]
        self.assertNotIn("maker_fee_bps", settings)
        self.assertNotIn("taker_fee_bps", settings)

    def test_multi_timeframe_keeps_every_bar_type_in_order(self) -> None:
        variant = derive_variant(_preset(intervals=("1-HOUR", "4-HOUR", "1-DAY")), "OKX")
        self.assertEqual([market["bar_type"] for market in variant["markets"]],
                         ["SOL-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL", "SOL-USDT-SWAP.OKX-4-HOUR-LAST-EXTERNAL",
                          "SOL-USDT-SWAP.OKX-1-DAY-LAST-EXTERNAL"])
        self.assertEqual(variant["strategy"]["bar_types"], [market["bar_type"] for market in variant["markets"]])
        self.assertEqual(variant["strategy"]["instrument_ids"], ["SOL-USDT-SWAP.OKX"])

    def test_two_instruments_keep_count_and_order(self) -> None:
        variant = derive_variant(_preset(pairs=(("ETH", "USDT"), ("BTC", "USDT"))), "GATEIO")
        self.assertEqual(variant["strategy"]["instrument_ids"], ["ETH_USDT-PERP.GATEIO", "BTC_USDT-PERP.GATEIO"])
        self.assertEqual([market["instrument_id"] for market in variant["markets"]],
                         ["ETH_USDT-PERP.GATEIO", "BTC_USDT-PERP.GATEIO"])

    def test_usdc_quote_is_derivable(self) -> None:
        variant = derive_variant(_preset(pairs=(("BTC", "USDC"),)), "OKX")
        self.assertEqual(variant["markets"][0]["instrument_id"], "BTC-USDC-SWAP.OKX")

    def test_shapes_that_cannot_be_expressed_are_not_derived(self) -> None:
        self.assertIsNone(derive_variant(_preset(), "NOWHERE"))
        self.assertIsNone(derive_variant(_preset(), "ALPACA"))
        self.assertIsNone(derive_variant(_preset(), "LONGBRIDGE"))
        cross = _preset()
        cross["backtest"]["markets"].append({"instrument_id": "BTC-USDT-SWAP.OKX", "bar_type": "BTC-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL",
                                             "venue": "OKX", "data_type": "bars"})
        self.assertIsNone(derive_variant(cross, "GATEIO"))
        other_quote = _preset(pairs=(("BTC", "EUR"),))
        self.assertIsNone(derive_variant(other_quote, "OKX"))
        not_bars = _preset()
        not_bars["backtest"]["markets"][0]["data_type"] = "quotes"
        self.assertIsNone(derive_variant(not_bars, "OKX"))
        irreversible = _preset()
        irreversible["backtest"]["markets"][0]["instrument_id"] = "SOL-WEIRD.BINANCE"
        irreversible["backtest"]["markets"][0]["bar_type"] = "SOL-WEIRD.BINANCE-1-HOUR-LAST-EXTERNAL"
        self.assertIsNone(derive_variant(irreversible, "OKX"))

    def test_a_broker_benchmark_reverses_to_ticker_and_listing_venue(self) -> None:
        preset = _preset()
        preset["backtest"]["markets"] = [
            {"instrument_id": "SPY:ARCA.ALPACA", "bar_type": "SPY:ARCA.ALPACA-1-DAY-LAST-EXTERNAL",
             "venue": "ALPACA", "data_type": "bars"},
            {"instrument_id": "SPY:ARCA.ALPACA", "bar_type": "SPY:ARCA.ALPACA-1-MINUTE-LAST-EXTERNAL",
             "venue": "ALPACA", "data_type": "bars"},
            {"instrument_id": "BND:NASDAQ.ALPACA", "bar_type": "BND:NASDAQ.ALPACA-1-DAY-LAST-EXTERNAL",
             "venue": "ALPACA", "data_type": "bars"},
        ]
        preset["strategy"] = {
            "instrument_ids": ["SPY:ARCA.ALPACA", "BND:NASDAQ.ALPACA"],
            "bar_types": ["SPY:ARCA.ALPACA-1-DAY-LAST-EXTERNAL", "SPY:ARCA.ALPACA-1-MINUTE-LAST-EXTERNAL",
                          "BND:NASDAQ.ALPACA-1-DAY-LAST-EXTERNAL"],
        }
        preset["backtest"]["venues"] = {"ALPACA": {"starting_balance": 100000, "base_currency": "USD",
                                                   "account_type": "CASH", "maker_fee_bps": 0.0, "taker_fee_bps": 0.0,
                                                   "default_leverage": 1.0, "environment": "DEMO", "feed": "sip",
                                                   "adjustment": "all", "use_regular_trading_hours": True}}
        markets = derivable_markets(preset)
        steps = [(item.ticker, item.listing_mic,
                  [bar[len(item.instrument_id) + 1:].split("-LAST-", 1)[0] for bar in item.bar_types])
                 for item in markets]
        self.assertEqual(steps, [("SPY", "ARCA", ["1-DAY", "1-MINUTE"]), ("BND", "NASDAQ", ["1-DAY"])])
        variant = derive_variant(preset, "OKX")
        self.assertEqual([market["instrument_id"] for market in variant["markets"]],
                         ["SPY-USDT-SWAP.OKX", "SPY-USDT-SWAP.OKX", "BND-USDT-SWAP.OKX"])
        self.assertEqual(variant["strategy"]["instrument_ids"], ["SPY-USDT-SWAP.OKX", "BND-USDT-SWAP.OKX"])
        self.assertEqual(variant["strategy"]["bar_types"],
                         ["SPY-USDT-SWAP.OKX-1-DAY-LAST-EXTERNAL", "SPY-USDT-SWAP.OKX-1-MINUTE-LAST-EXTERNAL",
                          "BND-USDT-SWAP.OKX-1-DAY-LAST-EXTERNAL"])
        settings = variant["venues"]["OKX"]
        self.assertEqual(settings["base_currency"], "USDT")
        self.assertEqual(settings["starting_balance"], 100000)
        self.assertEqual(settings["account_type"], "MARGIN")
        self.assertEqual((settings["maker_fee_bps"], settings["taker_fee_bps"]), (1.2, 3.0))
        for key in ("feed", "adjustment", "use_regular_trading_hours", "environment"):
            self.assertNotIn(key, settings)
        self.assertIsNone(derive_variant(preset, "HYPERLIQUID"))
        self.assertIsNone(derive_variant(preset, "ALPACA"))
        longbridge = derive_variant(preset, "LONGBRIDGE")
        self.assertEqual([market["instrument_id"] for market in longbridge["markets"]],
                         ["SPY.US.LONGBRIDGE", "SPY.US.LONGBRIDGE", "BND.US.LONGBRIDGE"])
        self.assertEqual(longbridge["strategy"]["instrument_ids"], ["SPY.US.LONGBRIDGE", "BND.US.LONGBRIDGE"])
        self.assertEqual(longbridge["strategy"]["bar_types"],
                         ["SPY.US.LONGBRIDGE-1-DAY-LAST-EXTERNAL", "SPY.US.LONGBRIDGE-1-MINUTE-LAST-EXTERNAL",
                          "BND.US.LONGBRIDGE-1-DAY-LAST-EXTERNAL"])
        lb_settings = longbridge["venues"]["LONGBRIDGE"]
        self.assertEqual(lb_settings["base_currency"], "USD")
        self.assertEqual(lb_settings["starting_balance"], 100000)
        self.assertEqual(lb_settings["account_type"], "CASH")
        self.assertEqual(lb_settings["environment"], "DEMO")
        self.assertEqual((lb_settings["maker_fee_bps"], lb_settings["taker_fee_bps"]), (0.0, 0.0))
        for key in ("feed", "adjustment", "use_regular_trading_hours"):
            self.assertNotIn(key, lb_settings)
        hk = copy.deepcopy(preset)
        hk["backtest"]["markets"] = [
            {"instrument_id": "TCH:SEHK.ALPACA", "bar_type": "TCH:SEHK.ALPACA-1-DAY-LAST-EXTERNAL",
             "venue": "ALPACA", "data_type": "bars"},
        ]
        hk["strategy"] = {"instrument_id": "TCH:SEHK.ALPACA", "bar_type": "TCH:SEHK.ALPACA-1-DAY-LAST-EXTERNAL"}
        self.assertIsNone(derive_variant(hk, "LONGBRIDGE"))

    def test_a_strategy_id_outside_the_markets_is_not_derived(self) -> None:
        preset = _preset()
        preset["strategy"]["leader_instrument_id"] = "ETHUSDT-PERP.BINANCE"
        self.assertIsNone(derive_variant(preset, "OKX"))

    def test_prefixed_instrument_id_lists_keep_order_on_the_target_venue(self) -> None:
        preset = _preset(pairs=(("ETH", "USDT"), ("SOL", "USDT")))
        preset["strategy"]["auction_long_instrument_ids"] = ["ETHUSDT-PERP.BINANCE"]
        preset["strategy"]["auction_short_instrument_ids"] = ["SOLUSDT-PERP.BINANCE"]
        variant = derive_variant(preset, "BYBIT")
        self.assertEqual(variant["strategy"]["instrument_ids"], ["ETHUSDT-LINEAR.BYBIT", "SOLUSDT-LINEAR.BYBIT"])
        self.assertEqual(variant["strategy"]["auction_long_instrument_ids"], ["ETHUSDT-LINEAR.BYBIT"])
        self.assertEqual(variant["strategy"]["auction_short_instrument_ids"], ["SOLUSDT-LINEAR.BYBIT"])

    def test_an_unmapped_instrument_id_list_is_not_derived(self) -> None:
        preset = _preset(pairs=(("ETH", "USDT"), ("SOL", "USDT")))
        preset["strategy"]["auction_long_instrument_ids"] = ["BTCUSDT-PERP.BINANCE"]
        self.assertIsNone(derive_variant(preset, "BYBIT"))

    def test_missing_benchmark_venue_settings_is_not_derived(self) -> None:
        preset = _preset()
        preset["backtest"]["venues"] = {}
        self.assertIsNone(derive_variant(preset, "OKX"))

    def test_derivation_does_not_mutate_the_preset(self) -> None:
        preset = _preset()
        before = copy.deepcopy(preset)
        derive_variant(preset, "OKX")
        with_derived_variant(preset, "OKX")
        self.assertEqual(preset, before)


class DerivableVenuesTests(unittest.TestCase):
    def test_lists_catalog_venues_other_than_declared_ones(self) -> None:
        self.assertEqual(derivable_venues(_preset()), ["OKX", "GATEIO", "BYBIT", "BITGET", "HYPERLIQUID", "DYDX", "KRAKEN", "LIGHTER", "ASTER", "KALSHI", "COINBASE_INTL", "DERIBIT", "UPBIT"])

    def test_declared_variants_are_not_listed_again(self) -> None:
        preset = _preset(venue_variants={"OKX": {"markets": [], "venues": {}}})
        self.assertEqual(derivable_venues(preset), ["GATEIO", "BYBIT", "BITGET", "HYPERLIQUID", "DYDX", "KRAKEN", "LIGHTER", "ASTER", "KALSHI", "COINBASE_INTL", "DERIBIT", "UPBIT"])

    def test_not_derivable_presets_list_nothing(self) -> None:
        preset = _preset()
        preset["backtest"]["markets"][0]["data_type"] = "quotes"
        self.assertEqual(derivable_venues(preset), [])


class WithDerivedVariantTests(unittest.TestCase):
    def test_injects_into_a_copy(self) -> None:
        preset = _preset()
        result = with_derived_variant(preset, "okx")
        self.assertIn("OKX", result["backtest"]["venue_variants"])
        self.assertNotIn("venue_variants", preset["backtest"])

    def test_explicit_variant_wins(self) -> None:
        explicit = {"markets": [{"instrument_id": "X.OKX", "bar_type": "X.OKX-1-HOUR-LAST-EXTERNAL", "venue": "OKX",
                                 "data_type": "bars"}], "venues": {"OKX": {"account_type": "MARGIN"}}}
        preset = _preset(venue_variants={"OKX": explicit})
        self.assertIs(with_derived_variant(preset, "OKX"), preset)

    def test_benchmark_venue_is_unchanged(self) -> None:
        preset = _preset()
        self.assertIs(with_derived_variant(preset, "BINANCE"), preset)

    def test_not_derivable_is_unchanged(self) -> None:
        preset = _preset()
        self.assertIs(with_derived_variant(preset, "NOWHERE"), preset)

    def test_other_explicit_variants_are_kept(self) -> None:
        explicit = {"markets": [], "venues": {}}
        preset = _preset(venue_variants={"GATEIO": explicit})
        result = with_derived_variant(preset, "OKX")
        self.assertEqual(set(result["backtest"]["venue_variants"]), {"GATEIO", "OKX"})
        self.assertIs(result["backtest"]["venue_variants"]["GATEIO"], explicit)

    def test_resolves_through_the_unchanged_preset_schema(self) -> None:
        try:
            from algorover_backtest_core.preset_schema import resolve_preset, validate_venue_variants
        except ImportError:  # the backtest core sibling is injected by scripts/dev/check.sh
            self.skipTest("algorover_backtest_core is not importable")
        for venue in ("BYBIT", "BITGET", "HYPERLIQUID"):
            injected = with_derived_variant(_preset(), venue)
            validate_venue_variants(injected)
            resolved = resolve_preset(injected, venue)
            self.assertEqual({market["venue"] for market in resolved["backtest"]["markets"]}, {venue})
        injected = with_derived_variant(_preset(intervals=("1-HOUR", "1-DAY")), "OKX")
        validate_venue_variants(injected)
        resolved = resolve_preset(injected, "OKX")
        self.assertEqual({market["venue"] for market in resolved["backtest"]["markets"]}, {"OKX"})
        self.assertEqual(resolved["strategy"]["instrument_id"], "SOL-USDT-SWAP.OKX")
        self.assertEqual(resolved["strategy"]["order_fraction"], 0.3)
        self.assertIn("OKX", resolved["backtest"]["venues"])


def _strategies_root() -> Path | None:
    configured = os.environ.get("ALGOROVER_STRATEGIES_DIR")
    candidates = [Path(configured)] if configured else []
    candidates.append(Path(__file__).resolve().parents[3].parent / "strategies" / "strategies")
    return next((path for path in candidates if path.is_dir()), None)


class ExistingVariantParityTests(unittest.TestCase):
    """Derivation reproduces every hand-written variant (PRD 4.2: 5036 variants)."""

    def test_markets_and_strategy_fields_match_every_explicit_variant(self) -> None:
        root = _strategies_root()
        if root is None:
            self.skipTest("the strategies repository is not checked out next to this repository")
        checked = 0
        settings_total = settings_equal = 0
        mismatches: list[str] = []
        for directory in sorted(root.iterdir()):
            path = directory / "configs" / "default.json"
            if not path.is_file():
                continue
            preset = json.loads(path.read_text(encoding="utf-8"))
            backtest = preset.get("backtest") or {}
            for venue, explicit in (backtest.get("venue_variants") or {}).items():
                if venue not in CATALOG or len({m["venue"] for m in backtest.get("markets", [])}) != 1:
                    continue
                derived = derive_variant({**preset, "backtest": {k: v for k, v in backtest.items()
                                                                 if k != "venue_variants"}}, venue)
                if derived is None:
                    mismatches.append(f"{directory.name}/{venue}: not derivable")
                    continue
                checked += 1
                if derived["markets"] != explicit["markets"]:
                    mismatches.append(f"{directory.name}/{venue}: markets")
                overrides = explicit.get("strategy", {})
                if derived.get("strategy", {}) != overrides:
                    mismatches.append(f"{directory.name}/{venue}: strategy")
                settings_total += 1
                settings_equal += derived["venues"] == explicit.get("venues")
        self.assertGreater(checked, 0)
        self.assertEqual(mismatches, [])
        # Account settings were tuned by hand in a few variants (explicit declarations still win);
        # the catalog defaults must agree with the large majority.
        self.assertGreaterEqual(settings_equal / settings_total, 0.98)


if __name__ == "__main__":
    unittest.main()
