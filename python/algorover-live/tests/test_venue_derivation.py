"""Venues derived from a preset reach every resolution path (spec 5.2, 5.7; PRD 4.1-4.3, AC-01, AC-10, AC-12)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from algorover.platform.paths import activate_account, deactivate_account, strategies_state_root
from algorover.services.backtests import prepare_backtest
from algorover.services.workspace import WorkspaceService
from algorover_core.venue_catalog import derivable_markets
from algorover_core.venue_catalog import derive_variant
from algorover_core.venue_catalog import instrument_id

from algorover.venues.derivation import resolve_preset
from algorover.strategies.workspace import strategy_workspace
from algorover.venues.preflight import (
    RuntimePreflightError,
    apply_manifest_market_resolution,
    discover_manifest_markets,
    discover_venues_for_requirements,
    resolve_logical_market,
)


def _requirements(base: str = "ETH", interval: str = "1h") -> dict[str, object]:
    return {"family": "pair", "base": base, "quote": "USDT", "instrument_kind": "perpetual", "settlement": "USDT",
            "contract_form": "linear", "data": {"type": "bars", "interval": interval, "price_type": "last"}}


def _market(venue: str, instrument: str, interval: str = "1-HOUR") -> dict[str, str]:
    return {"instrument_id": instrument, "bar_type": f"{instrument}-{interval}-LAST-EXTERNAL", "venue": venue,
            "data_type": "bars"}


def _preset(*symbols: str) -> dict[str, object]:
    markets = [_market("BINANCE", f"{symbol}USDT-PERP.BINANCE") for symbol in symbols]
    first = markets[0]
    return {
        "strategy": {"instrument_id": first["instrument_id"], "bar_type": first["bar_type"], "fast_period": 12},
        "backtest": {
            "days": 365, "markets": markets,
            "venues": {"BINANCE": {"starting_balance": 100_000, "base_currency": "USDT", "account_type": "USDT_FUTURES",
                                   "oms_type": "NETTING", "maker_fee_bps": 2, "taker_fee_bps": 5,
                                   "default_leverage": 5}},
        },
    }


class PreflightCatalogTests(unittest.TestCase):
    def test_resolver_uses_the_catalog_for_every_registered_venue(self) -> None:
        expected = {"BINANCE": "ETHUSDT-PERP.BINANCE", "OKX": "ETH-USDT-SWAP.OKX",
                    "GATEIO": "ETH_USDT-PERP.GATEIO"}
        for venue, instrument in expected.items():
            with self.subTest(venue=venue):
                resolved = resolve_logical_market(_requirements(), venue)
                self.assertEqual(resolved["instrument_id"], instrument)
                self.assertEqual(resolved["bar_type"], f"{instrument}-1-HOUR-LAST-EXTERNAL")

    def test_discovery_lists_catalog_venues_only(self) -> None:
        self.assertEqual(
            discover_venues_for_requirements(_requirements(), ["BINANCE", "OKX", "GATEIO", "ALPACA", "x"]),
            ["BINANCE", "OKX", "GATEIO"],
        )
        self.assertEqual(discover_manifest_markets({"market_requirements": _requirements()}, ["GATEIO"])["venues"],
                         ["GATEIO"])

    def test_a_one_market_requirement_resolves_inside_a_two_instrument_preset(self) -> None:
        markets = [_market("BINANCE", "ETHUSDT-PERP.BINANCE"), _market("BINANCE", "BTCUSDT-PERP.BINANCE")]
        resolved = apply_manifest_market_resolution({"market_requirements": _requirements("ETH")}, "BINANCE", markets)
        self.assertEqual(resolved["instrument_id"], "ETHUSDT-PERP.BINANCE")
        self.assertEqual(resolved["bar_type"], "ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL")

    def test_a_requirement_outside_the_presets_instruments_is_still_refused(self) -> None:
        markets = [_market("BINANCE", "ETHUSDT-PERP.BINANCE"), _market("BINANCE", "BTCUSDT-PERP.BINANCE")]
        with self.assertRaisesRegex(RuntimePreflightError, "market_resolution"):
            apply_manifest_market_resolution({"market_requirements": _requirements("SOL")}, "BINANCE", markets)

    def test_the_low_level_resolver_keeps_refusing_ambiguous_presets(self) -> None:
        markets = [_market("BINANCE", "ETHUSDT-PERP.BINANCE"), _market("BINANCE", "BTCUSDT-PERP.BINANCE")]
        with self.assertRaisesRegex(RuntimePreflightError, "exactly one instrument"):
            resolve_logical_market(_requirements("ETH"), "BINANCE", preset_markets=markets)

    def test_single_instrument_checks_are_unchanged(self) -> None:
        markets = [_market("BINANCE", "ETHUSDT-PERP.BINANCE")]
        with self.assertRaisesRegex(RuntimePreflightError, "does not match"):
            apply_manifest_market_resolution({"market_requirements": _requirements("BTC")}, "BINANCE", markets)
        self.assertIsNone(apply_manifest_market_resolution({}, "BINANCE", markets))


class PresetResolutionTests(unittest.TestCase):
    def test_the_derivation_seam_resolves_a_derived_venue(self) -> None:
        resolved = resolve_preset(_preset("ETH"), "okx")
        self.assertEqual(list(resolved["backtest"]["venues"]), ["OKX"])
        self.assertEqual(resolved["backtest"]["markets"][0]["instrument_id"], "ETH-USDT-SWAP.OKX")
        self.assertEqual(resolved["strategy"]["instrument_id"], "ETH-USDT-SWAP.OKX")
        self.assertEqual(resolved["strategy"]["fast_period"], 12)
        self.assertNotIn("venue_variants", resolved["backtest"])

    def test_benchmark_and_missing_venue_are_unchanged(self) -> None:
        preset = _preset("ETH")
        self.assertEqual(resolve_preset(preset, "BINANCE")["strategy"], preset["strategy"])
        self.assertEqual(resolve_preset(preset, None)["strategy"], preset["strategy"])

    def test_unregistered_venues_are_still_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "does not support venue NOWHERE"):
            resolve_preset(_preset("ETH"), "NOWHERE")

    def test_legacy_dydx_variant_uses_usdc_without_mutating_the_saved_preset(self) -> None:
        from algorover.strategies.run_record import run_venues, workspace_preset

        preset = _preset("ETH")
        variant = derive_variant(preset, "DYDX")
        self.assertIsNotNone(variant)
        variant["venues"]["DYDX"]["base_currency"] = "USD"
        preset["backtest"]["venue_variants"] = {"DYDX": variant}
        original = json.loads(json.dumps(preset))

        resolved = resolve_preset(preset, "dydx")
        self.assertEqual(resolved["backtest"]["venues"]["DYDX"]["base_currency"], "USDC")
        self.assertEqual(preset, original)
        applied = workspace_preset(resolved, SimpleNamespace(workspace_configuration="default", starting_balance=123))
        with patch("algorover.strategies.run_record.resolve_adapter", return_value=SimpleNamespace(name="DYDX")):
            venue = run_venues(applied)[0]
        self.assertEqual((venue.base_currency, venue.starting_balance), ("USDC", 123))
        self.assertEqual(variant["venues"]["DYDX"]["base_currency"], "USD")

    def test_legacy_dydx_benchmark_is_normalized_for_selected_and_default_venue(self) -> None:
        preset = _preset("ETH")
        variant = derive_variant(preset, "DYDX")
        self.assertIsNotNone(variant)
        preset["backtest"]["venues"] = variant["venues"]
        preset["backtest"]["markets"] = variant["markets"]
        preset["backtest"]["venues"]["DYDX"]["base_currency"] = "USD"
        for venue in ("DYDX", None):
            with self.subTest(venue=venue):
                resolved = resolve_preset(preset, venue)
                self.assertEqual(resolved["backtest"]["venues"]["DYDX"]["base_currency"], "USDC")
                self.assertEqual(preset["backtest"]["venues"]["DYDX"]["base_currency"], "USD")

    def test_only_dydx_usd_settlement_is_normalized(self) -> None:
        for name, currency in (("BINANCE", "USD"), ("DYDX", "USDC"), ("DYDX", "EUR")):
            with self.subTest(venue=name, currency=currency):
                preset = _preset("ETH")
                if name == "DYDX":
                    variant = derive_variant(preset, "DYDX")
                    self.assertIsNotNone(variant)
                    preset["backtest"]["venues"] = variant["venues"]
                    preset["backtest"]["markets"] = variant["markets"]
                preset["backtest"]["venues"][name]["base_currency"] = currency
                resolved = resolve_preset(preset, name)
                self.assertEqual(resolved["backtest"]["venues"][name]["base_currency"], currency)

    def test_prefixed_instrument_id_lists_are_spelled_for_the_resolved_venue(self) -> None:
        preset = _preset("ETH", "SOL")
        preset["strategy"]["instrument_ids"] = ["ETHUSDT-PERP.BINANCE", "SOLUSDT-PERP.BINANCE"]
        preset["strategy"]["auction_long_instrument_ids"] = ["ETHUSDT-PERP.BINANCE"]
        preset["strategy"]["auction_short_instrument_ids"] = ["SOLUSDT-PERP.BINANCE"]
        expected = {
            "OKX": (["ETH-USDT-SWAP.OKX"], ["SOL-USDT-SWAP.OKX"]),
            "BYBIT": (["ETHUSDT-LINEAR.BYBIT"], ["SOLUSDT-LINEAR.BYBIT"]),
            "BITGET": (["ETHUSDT-USDT-FUTURES.BITGET"], ["SOLUSDT-USDT-FUTURES.BITGET"]),
            "GATEIO": (["ETH_USDT-PERP.GATEIO"], ["SOL_USDT-PERP.GATEIO"]),
            "HYPERLIQUID": (["ETH-USD-PERP.HYPERLIQUID"], ["SOL-USD-PERP.HYPERLIQUID"]),
        }
        for venue, (longs, shorts) in expected.items():
            with self.subTest(venue=venue):
                resolved = resolve_preset(preset, venue)
                self.assertEqual(resolved["strategy"]["auction_long_instrument_ids"], longs)
                self.assertEqual(resolved["strategy"]["auction_short_instrument_ids"], shorts)
                self.assertEqual(set(longs).union(shorts),
                                 {market["instrument_id"] for market in resolved["backtest"]["markets"]})
        benchmark = resolve_preset(preset, "BINANCE")
        self.assertEqual(benchmark["strategy"]["auction_long_instrument_ids"], ["ETHUSDT-PERP.BINANCE"])
        self.assertEqual(benchmark["strategy"]["auction_short_instrument_ids"], ["SOLUSDT-PERP.BINANCE"])

    def test_an_unmapped_instrument_id_list_is_not_a_supported_venue(self) -> None:
        preset = _preset("ETH", "SOL")
        preset["strategy"]["auction_short_instrument_ids"] = ["BTCUSDT-PERP.BINANCE"]
        with self.assertRaisesRegex(ValueError, "does not support venue OKX"):
            resolve_preset(preset, "OKX")


class _StrategyRoot(unittest.TestCase):
    def setUp(self) -> None:
        self.state = tempfile.TemporaryDirectory()
        self.root = Path(self.state.name) / "strategies"
        (self.root / "sample" / "configs").mkdir(parents=True)
        (self.root / "sample" / "marketplace.json").write_text(json.dumps({"name": "Sample"}), encoding="utf-8")

    def tearDown(self) -> None:
        self.state.cleanup()

    def write(self, preset: dict[str, object]) -> None:
        (self.root / "sample" / "configs" / "default.json").write_text(json.dumps(preset), encoding="utf-8")


class ServiceResolutionTests(_StrategyRoot):
    def test_prepare_backtest_accepts_a_derived_venue_and_rejects_others(self) -> None:
        self.write(_preset("ETH"))
        prepared = prepare_backtest(self.root, {"strategy": "sample", "preset": "default", "venue": "OKX"})
        self.assertEqual(prepared["venue"], "OKX")
        with self.assertRaisesRegex(ValueError, "does not support venue NOWHERE"):
            prepare_backtest(self.root, {"strategy": "sample", "preset": "default", "venue": "NOWHERE"})

    def test_strategy_config_returns_the_derived_venue_and_keeps_the_declared_list(self) -> None:
        self.write(_preset("ETH"))
        service = WorkspaceService(SimpleNamespace(strategies_root=lambda: self.root), SimpleNamespace(), {})
        config = service.strategy_config({"strategy": "sample", "name": "default", "venue": "gateio"})
        self.assertEqual(config["venue"], "GATEIO")
        self.assertEqual(config["config"]["strategy"]["instrument_id"], "ETH_USDT-PERP.GATEIO")
        self.assertEqual(config["venues"], ["BINANCE"])  # declared venues; availability is a separate operation


class DiscoverDefaultTests(unittest.TestCase):
    def test_discovery_without_a_venue_list_covers_every_run_venue_in_the_catalog(self) -> None:
        install = SimpleNamespace(package_digest=lambda slug, version: "d", manifest=lambda slug: {
            "market_requirements": _requirements()})
        discovered = WorkspaceService(install, SimpleNamespace(), {}).discover_markets(
            {"strategy_slug": "alpha", "strategy_version": "1"})
        self.assertEqual(discovered["venues"], ["BINANCE", "OKX", "GATEIO", "BYBIT", "BITGET", "HYPERLIQUID", "DYDX", "KRAKEN", "LIGHTER", "ASTER", "KALSHI", "COINBASE_INTL", "DERIBIT", "UPBIT"])
        self.assertEqual(len(discovered["resolved_markets"]), 14)


class WorkspaceTargetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = tempfile.TemporaryDirectory()
        self.environment = patch.dict(os.environ, {"ALGOROVER_HOME": self.state.name}, clear=False)
        self.environment.start()
        deactivate_account()
        activate_account("101", "https://marketplace.example")
        self.strategy = strategies_state_root() / "sample"
        (self.strategy / "configs").mkdir(parents=True)
        (self.strategy / "marketplace.json").write_text(
            json.dumps({"name": "Sample", "execution_profile": {"maximum_supported_leverage": 10}}), encoding="utf-8")

    def tearDown(self) -> None:
        deactivate_account()
        self.environment.stop()
        self.state.cleanup()

    def targets(self, preset: dict[str, object]) -> list[dict[str, object]]:
        (self.strategy / "configs" / "default.json").write_text(json.dumps(preset), encoding="utf-8")
        return strategy_workspace("sample")["active_configuration"]["targets"]

    def test_derived_venues_follow_the_benchmark_and_declared_ones(self) -> None:
        preset = _preset("ETH")
        preset["backtest"]["venue_variants"] = {"OKX": {  # type: ignore[index]
            "venues": {"OKX": {"starting_balance": 80_000, "base_currency": "USDT", "account_type": "MARGIN",
                               "oms_type": "NETTING", "default_leverage": 3}},
            "markets": [_market("OKX", "ETH-USDT-SWAP.OKX")],
            "strategy": {"instrument_id": "ETH-USDT-SWAP.OKX",
                         "bar_type": "ETH-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL"}}}
        targets = self.targets(preset)
        self.assertEqual([target["id"] for target in targets], ["BINANCE", "OKX", "GATEIO", "BYBIT", "BITGET", "HYPERLIQUID", "DYDX", "LIGHTER", "ASTER", "KALSHI", "COINBASE_INTL", "DERIBIT", "UPBIT"])
        by_id = {target["id"]: target for target in targets}
        self.assertEqual(by_id["OKX"]["legs"][0]["defaults"]["starting_balance"], 80_000)  # declared wins
        gate = by_id["GATEIO"]["legs"][0]
        self.assertEqual(gate["markets"][0]["instrument_id"], "ETH_USDT-PERP.GATEIO")
        self.assertEqual(gate["defaults"]["maker_fee_bps"], 2.0)
        self.assertEqual(gate["defaults"]["taker_fee_bps"], 5.0)
        self.assertEqual(gate["defaults"]["starting_balance"], 100_000)

    def test_two_instruments_map_together_in_order(self) -> None:
        by_id = {target["id"]: target for target in self.targets(_preset("ETH", "BTC"))}
        self.assertEqual([m["instrument_id"] for m in by_id["OKX"]["legs"][0]["markets"]],
                         ["ETH-USDT-SWAP.OKX", "BTC-USDT-SWAP.OKX"])

    def test_a_preset_that_cannot_be_derived_keeps_its_declared_targets(self) -> None:
        preset = _preset("ETH")
        preset["backtest"]["markets"][0]["data_type"] = "quotes"  # type: ignore[index]
        self.assertEqual([target["id"] for target in self.targets(preset)], ["BINANCE"])


_EQUITY_STRATEGIES = Path(__file__).resolve().parents[4] / "strategies" / "strategies"
# (ticker, listing venue, bar steps) in preset order. The same ticker keeps every step.
_EQUITY_MARKETS = {
    "asset_class_momentum": [("SPY", "ARCA", ["1-DAY"]), ("EFA", "ARCA", ["1-DAY"]), ("BND", "NASDAQ", ["1-DAY"]),
                             ("VNQ", "ARCA", ["1-DAY"]), ("GSG", "ARCA", ["1-DAY"])],
    "asset_class_trend_following": [("SPY", "ARCA", ["1-DAY"]), ("EFA", "ARCA", ["1-DAY"]), ("BND", "NASDAQ", ["1-DAY"]),
                                    ("VNQ", "ARCA", ["1-DAY"]), ("GSG", "ARCA", ["1-DAY"])],
    "intraday_etf_momentum": [("SPY", "ARCA", ["1-MINUTE"]), ("IWM", "ARCA", ["1-MINUTE"]), ("IYR", "ARCA", ["1-MINUTE"])],
    "january_barometer": [("SPY", "ARCA", ["1-DAY"]), ("BIL", "ARCA", ["1-DAY"])],
    "leveraged_etf_systematic_risk": [("SSO", "ARCA", ["1-DAY"]), ("SHY", "NASDAQ", ["1-DAY"])],
    "momentum_style_rotation": [("IJJ", "ARCA", ["1-DAY", "1-MINUTE"]), ("IJK", "ARCA", ["1-DAY"]),
                                ("IJS", "ARCA", ["1-DAY"]), ("IJT", "NASDAQ", ["1-DAY"]),
                                ("IVE", "ARCA", ["1-DAY"]), ("IVW", "ARCA", ["1-DAY"])],
    "optimal_pairs_trading": [("GLD", "ARCA", ["1-DAY"]), ("SLV", "ARCA", ["1-DAY"])],
    "overnight_anomaly": [("SPY", "ARCA", ["1-MINUTE"])],
    "paired_switching": [("SPY", "ARCA", ["1-MINUTE"]), ("AGG", "ARCA", ["1-MINUTE"])],
    "preholiday_effect": [("SPY", "ARCA", ["1-DAY"])],
    "sector_momentum": [("VNQ", "ARCA", ["1-DAY"]), ("XLK", "ARCA", ["1-DAY"]), ("XLE", "ARCA", ["1-DAY"]),
                        ("XLV", "ARCA", ["1-DAY"]), ("XLF", "ARCA", ["1-DAY"]), ("KBE", "ARCA", ["1-DAY"]),
                        ("VAW", "ARCA", ["1-DAY"]), ("XLY", "ARCA", ["1-DAY"]), ("XLP", "ARCA", ["1-DAY"]),
                        ("VGT", "ARCA", ["1-DAY"])],
    "turn_of_month": [("SPY", "ARCA", ["1-DAY", "1-MINUTE"])],
}
_SESSION_DEPENDENT = {"turn_of_month", "overnight_anomaly", "intraday_etf_momentum", "preholiday_effect"}


def _bar_step(instrument_id: str, bar_type: str) -> str:
    return bar_type[len(instrument_id) + 1:].split("-LAST-", 1)[0]


class EquityMarketTests(unittest.TestCase):
    def test_twelve_alpaca_presets_reverse_to_ticker_listing_venue_and_steps(self) -> None:
        if not _EQUITY_STRATEGIES.is_dir():
            self.skipTest("the strategies repository is not checked out next to this repository")
        self.assertEqual(len(_EQUITY_MARKETS), 12)
        for name, expected in _EQUITY_MARKETS.items():
            preset = json.loads((_EQUITY_STRATEGIES / name / "configs" / "default.json").read_text(encoding="utf-8"))
            markets = derivable_markets(preset)
            with self.subTest(strategy=name):
                self.assertIsNotNone(markets)
                self.assertEqual([(item.ticker, item.listing_mic, [_bar_step(item.instrument_id, bar) for bar in item.bar_types])
                                  for item in markets], expected)
                manifest = json.loads((_EQUITY_STRATEGIES / name / "marketplace.json").read_text(encoding="utf-8"))
                if name in _SESSION_DEPENDENT:
                    self.assertIs(manifest.get("session_dependent"), True)
                else:
                    self.assertNotIn("session_dependent", manifest)

    def test_twelve_alpaca_presets_derive_stock_perpetuals_in_market_order(self) -> None:
        if not _EQUITY_STRATEGIES.is_dir():
            self.skipTest("the strategies repository is not checked out next to this repository")
        for name in _EQUITY_MARKETS:
            preset = json.loads((_EQUITY_STRATEGIES / name / "configs" / "default.json").read_text(encoding="utf-8"))
            variant = derive_variant(preset, "GATEIO")
            with self.subTest(strategy=name):
                self.assertIsNotNone(variant)
                expected = [instrument_id("GATEIO", market["instrument_id"].split(":", 1)[0], "USDT")
                            for market in preset["backtest"]["markets"]]
                self.assertEqual([market["instrument_id"] for market in variant["markets"]], expected)
                self.assertEqual([market["bar_type"] for market in variant["markets"]], [
                    instrument + market["bar_type"][len(market["instrument_id"]):]
                    for market, instrument in zip(preset["backtest"]["markets"], expected)])
                settings = variant["venues"]["GATEIO"]
                self.assertEqual(settings["base_currency"], "USDT")
                self.assertEqual(settings["starting_balance"], preset["backtest"]["venues"]["ALPACA"]["starting_balance"])
                self.assertEqual(settings["account_type"], "MARGIN")
                for key in ("feed", "adjustment", "use_regular_trading_hours", "environment"):
                    self.assertNotIn(key, settings)
                strategy = variant["strategy"]
                original = preset["strategy"]

                def mapped(value: str) -> str:
                    if value.count("-") >= 4:
                        instrument, step, aggregation, price, source = value.rsplit("-", 4)
                        ticker = instrument.split(":", 1)[0]
                        return f"{instrument_id('GATEIO', ticker, 'USDT')}-{step}-{aggregation}-{price}-{source}"
                    return instrument_id("GATEIO", value.split(":", 1)[0], "USDT")

                for key, value in original.items():
                    if not key.endswith(("instrument_id", "instrument_ids", "bar_type", "bar_types")):
                        self.assertNotIn(key, strategy)
                        continue
                    expected_value = [mapped(item) for item in value] if isinstance(value, list) else mapped(value)
                    self.assertEqual(strategy[key], expected_value)
                self.assertIsNone(derive_variant(preset, "HYPERLIQUID"))
                longbridge = derive_variant(preset, "LONGBRIDGE")
                self.assertIsNotNone(longbridge)
                expected_longbridge = [
                    f"{market['instrument_id'].split(':', 1)[0]}.US.LONGBRIDGE"
                    for market in preset["backtest"]["markets"]
                ]
                self.assertEqual([market["instrument_id"] for market in longbridge["markets"]], expected_longbridge)
                self.assertEqual(longbridge["venues"]["LONGBRIDGE"]["base_currency"], "USD")
                self.assertEqual(longbridge["venues"]["LONGBRIDGE"]["account_type"], "CASH")
                self.assertEqual(longbridge["venues"]["LONGBRIDGE"]["environment"],
                                 preset["backtest"]["venues"]["ALPACA"].get("environment"))
                for key in ("feed", "adjustment", "use_regular_trading_hours"):
                    self.assertNotIn(key, longbridge["venues"]["LONGBRIDGE"])


if __name__ == "__main__":
    unittest.main()
