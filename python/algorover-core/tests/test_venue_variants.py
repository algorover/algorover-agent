from __future__ import annotations

import copy
import unittest

from algorover_backtest_core.presets import (
    benchmark_venue,
    preset_markets,
    preset_venue_options,
    resolve_preset,
    validate_venue_variants,
)


def binance_preset() -> dict:
    """A preset in the shape published today: one venue, no variants."""
    return {
        "strategy": {
            "instrument_id": "ETHUSDT-PERP.BINANCE",
            "bar_type": "ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
            "notional_fraction": 0.3,
            "fast_period": 12,
        },
        "backtest": {
            "days": 365,
            "venues": {"BINANCE": {"account_type": "USDT_FUTURES", "maker_fee_bps": 2.0}},
            "markets": [{
                "instrument_id": "ETHUSDT-PERP.BINANCE",
                "bar_type": "ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                "venue": "BINANCE",
                "data_type": "bars",
            }],
        },
    }


def okx_variant() -> dict:
    return {
        "venues": {"OKX": {"account_type": "MARGIN", "instrument_types": ["SWAP"], "maker_fee_bps": 1.2}},
        "markets": [{
            "instrument_id": "ETH-USDT-SWAP.OKX",
            "bar_type": "ETH-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL",
            "venue": "OKX",
            "data_type": "bars",
        }],
        "strategy": {
            "instrument_id": "ETH-USDT-SWAP.OKX",
            "bar_type": "ETH-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL",
        },
    }


def multi_venue_preset() -> dict:
    preset = binance_preset()
    preset["backtest"]["venue_variants"] = {"OKX": okx_variant()}
    return preset


class VenueOptionTests(unittest.TestCase):
    def test_preset_without_variants_offers_only_its_own_venue(self) -> None:
        self.assertEqual(preset_venue_options(binance_preset()), ["BINANCE"])

    def test_variants_extend_the_option_list(self) -> None:
        self.assertEqual(preset_venue_options(multi_venue_preset()), ["BINANCE", "OKX"])

    def test_cross_venue_portfolio_has_no_single_benchmark_venue(self) -> None:
        preset = binance_preset()
        preset["backtest"]["markets"].append({
            "instrument_id": "ETH-USDT-SWAP.OKX",
            "bar_type": "ETH-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL",
            "venue": "OKX",
            "data_type": "bars",
        })
        self.assertIsNone(benchmark_venue(preset))
        self.assertEqual(preset_venue_options(preset), [])

    def test_variant_venue_name_is_case_insensitive(self) -> None:
        preset = binance_preset()
        preset["backtest"]["venue_variants"] = {"okx": okx_variant()}
        self.assertEqual(preset_venue_options(preset), ["BINANCE", "OKX"])
        self.assertEqual(resolve_preset(preset, "OKX")["strategy"]["instrument_id"], "ETH-USDT-SWAP.OKX")


class ResolveTests(unittest.TestCase):
    def test_legacy_preset_passes_through_unchanged(self) -> None:
        preset = binance_preset()
        self.assertEqual(resolve_preset(preset), preset)
        self.assertEqual(resolve_preset(preset, "BINANCE"), preset)

    def test_resolving_the_benchmark_venue_drops_only_the_variants_key(self) -> None:
        self.assertEqual(resolve_preset(multi_venue_preset(), "BINANCE"), binance_preset())

    def test_resolving_a_variant_swaps_venue_markets_and_instruments(self) -> None:
        resolved = resolve_preset(multi_venue_preset(), "OKX")
        self.assertEqual(list(resolved["backtest"]["venues"]), ["OKX"])
        self.assertEqual(preset_markets(resolved)[0]["instrument_id"], "ETH-USDT-SWAP.OKX")
        self.assertEqual(resolved["strategy"]["instrument_id"], "ETH-USDT-SWAP.OKX")
        self.assertNotIn("venue_variants", resolved["backtest"])

    def test_resolving_keeps_trading_parameters_and_shared_backtest_settings(self) -> None:
        resolved = resolve_preset(multi_venue_preset(), "OKX")
        self.assertEqual(resolved["strategy"]["notional_fraction"], 0.3)
        self.assertEqual(resolved["strategy"]["fast_period"], 12)
        self.assertEqual(resolved["backtest"]["days"], 365)

    def test_resolving_does_not_mutate_the_input(self) -> None:
        preset = multi_venue_preset()
        snapshot = copy.deepcopy(preset)
        resolve_preset(preset, "OKX")
        self.assertEqual(preset, snapshot)

    def test_unknown_venue_lists_the_available_ones(self) -> None:
        with self.assertRaises(ValueError) as raised:
            resolve_preset(multi_venue_preset(), "BYBIT")
        self.assertIn("BINANCE", str(raised.exception))
        self.assertIn("OKX", str(raised.exception))

    def test_plural_instrument_keys_are_swapped_too(self) -> None:
        preset = binance_preset()
        preset["strategy"] = {
            "instrument_ids": ["BTCUSDT-PERP.BINANCE", "ETHUSDT-PERP.BINANCE"],
            "bar_types": ["BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"],
        }
        preset["backtest"]["markets"] = [
            {"instrument_id": f"{symbol}-PERP.BINANCE", "bar_type": f"{symbol}-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
             "venue": "BINANCE", "data_type": "bars"}
            for symbol in ("BTCUSDT", "ETHUSDT")
        ]
        preset["backtest"]["venue_variants"] = {"OKX": {
            "venues": {"OKX": {"account_type": "MARGIN", "instrument_types": ["SWAP"]}},
            "markets": [
                {"instrument_id": f"{asset}-USDT-SWAP.OKX", "bar_type": f"{asset}-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL",
                 "venue": "OKX", "data_type": "bars"}
                for asset in ("BTC", "ETH")
            ],
            "strategy": {
                "instrument_ids": ["BTC-USDT-SWAP.OKX", "ETH-USDT-SWAP.OKX"],
                "bar_types": ["BTC-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL"],
            },
        }}
        resolved = resolve_preset(preset, "OKX")
        self.assertEqual(resolved["strategy"]["instrument_ids"], ["BTC-USDT-SWAP.OKX", "ETH-USDT-SWAP.OKX"])
        self.assertEqual(resolved["strategy"]["bar_types"], ["BTC-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL"])


class ValidationTests(unittest.TestCase):
    def variant_raising(self, mutate) -> str:
        preset = multi_venue_preset()
        mutate(preset["backtest"]["venue_variants"]["OKX"])
        with self.assertRaises((ValueError, TypeError)) as raised:
            validate_venue_variants(preset)
        return str(raised.exception)

    def test_valid_variant_passes(self) -> None:
        validate_venue_variants(multi_venue_preset())
        validate_venue_variants(binance_preset())

    def test_trading_parameters_may_not_be_overridden(self) -> None:
        message = self.variant_raising(lambda variant: variant["strategy"].update({"fast_period": 5}))
        self.assertIn("fast_period", message)

    def test_shared_backtest_settings_may_not_live_in_a_variant(self) -> None:
        message = self.variant_raising(lambda variant: variant.update({"export_artifacts": False}))
        self.assertIn("export_artifacts", message)

    def test_a_variant_may_shorten_the_window_but_not_to_nonsense(self) -> None:
        # A newly listed exchange has less history than the benchmark venue.
        preset = multi_venue_preset()
        preset["backtest"]["venue_variants"]["OKX"]["days"] = 90
        validate_venue_variants(preset)
        self.assertEqual(resolve_preset(preset, "OKX")["backtest"]["days"], 90)
        self.assertEqual(resolve_preset(preset, "BINANCE")["backtest"]["days"], 365)

        message = self.variant_raising(lambda variant: variant.update({"days": 0}))
        self.assertIn("days", message)

    def test_variant_venue_table_must_match_the_variant_key(self) -> None:
        message = self.variant_raising(
            lambda variant: variant.update({"venues": {"BYBIT": {"account_type": "MARGIN"}}}),
        )
        self.assertIn("BYBIT", message)

    def test_market_venue_must_match_the_variant_key(self) -> None:
        message = self.variant_raising(lambda variant: variant["markets"][0].update({"venue": "BYBIT"}))
        self.assertIn("markets[0].venue", message)

    def test_instrument_suffix_must_match_the_variant_key(self) -> None:
        message = self.variant_raising(
            lambda variant: variant["markets"][0].update({"instrument_id": "ETHUSDT-PERP.BINANCE"}),
        )
        self.assertIn("BINANCE", message)

    def test_strategy_instruments_must_exist_in_the_variant_markets(self) -> None:
        # The deploy path rejects this at run time (_select_trading_venue); catching
        # it here means a broken variant never reaches a user's machine.
        message = self.variant_raising(
            lambda variant: variant["strategy"].update({"instrument_id": "SOL-USDT-SWAP.OKX"}),
        )
        self.assertIn("SOL-USDT-SWAP.OKX", message)

    def test_bar_type_may_aggregate_a_provided_instrument(self) -> None:
        # A strategy is allowed to subscribe to a coarser bar than the market supplies;
        # what a variant may not do is keep pointing at the source venue's instrument.
        preset = multi_venue_preset()
        preset["backtest"]["venue_variants"]["OKX"]["strategy"]["bar_type"] = (
            "ETH-USDT-SWAP.OKX-4-HOUR-LAST-INTERNAL"
        )
        validate_venue_variants(preset)

    def test_variant_may_not_shadow_the_benchmark_venue(self) -> None:
        preset = multi_venue_preset()
        preset["backtest"]["venue_variants"]["BINANCE"] = okx_variant()
        with self.assertRaises(ValueError) as raised:
            validate_venue_variants(preset)
        self.assertIn("BINANCE", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
