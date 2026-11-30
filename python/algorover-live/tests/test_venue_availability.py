"""``strategy.venue.availability``: which venues a strategy's preset can backtest and run on, and why not (PRD 4.6)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

from algorover_core.venue_catalog import instrument_id
from algorover.venues import listing_cache as cache

from algorover.services.venue_availability import VenueAvailabilityService

NOW = datetime(2026, 10, 24, 12, 0, tzinfo=timezone.utc)
SLUG, VERSION = "demo-strategy", "1.0.0"


def preset(venue="BINANCE", base="SOL", declared=()) -> dict:
    identifier = instrument_id(venue, base, "USDT")
    bar = f"{identifier}-1-HOUR-LAST-EXTERNAL"
    value = {
        "strategy": {"instrument_id": identifier, "bar_type": bar, "instrument_ids": [identifier], "bar_types": [bar]},
        "backtest": {"days": 90,
                     "markets": [{"instrument_id": identifier, "bar_type": bar, "venue": venue, "data_type": "bars"}],
                     "venues": {venue: {"starting_balance": 100000, "base_currency": "USDT", "account_type": "USDT_FUTURES",
                                        "oms_type": "NETTING", "maker_fee_bps": 2.0, "taker_fee_bps": 5.0,
                                        "default_leverage": 1.0, "liquidation_enabled": True}}},
    }
    if declared:
        from algorover_core.venue_catalog import derive_variant

        value["backtest"]["venue_variants"] = {name: derive_variant(value, name) for name in declared}
    return value


class FakeInstall:
    def __init__(self, root: Path) -> None:
        self.root = root

    def strategies_root(self) -> Path:
        return self.root

    def package_digest(self, slug: str, version: str) -> str:
        return "sha256:" + "a" * 64


class FakeInspection:
    """Scripted listing states: ``{(venue, mode): ("fresh", ids) | ("pending",) | ("failed", code)}``."""

    def __init__(self, states) -> None:
        self.states, self.asked, self.refresh_asked = states, [], []

    def venue_listings(self, pairs, *, refresh=(), wait=6.0):
        self.asked = sorted(pairs)
        self.refresh_asked = sorted(refresh)
        result = {}
        for pair in pairs:
            state = self.states.get(pair, ("fresh", None))
            if state[0] == "fresh":
                ids = state[1]
                result[pair] = {"status": "fresh", "fetched_at": NOW,
                                "instrument_ids": None if ids is None else frozenset(ids), "error_code": None}
            elif state[0] == "pending":
                result[pair] = {"status": "pending", "fetched_at": None, "instrument_ids": None, "error_code": None}
            else:
                result[pair] = {"status": "failed", "fetched_at": None, "instrument_ids": None, "error_code": state[1]}
        return result


def everything_listed(*venues):
    """Fresh listings that contain SOL on each venue, in both modes."""
    return {(venue, mode): ("fresh", [instrument_id(venue, "SOL", "USDT")]) for venue in venues for mode in ("demo", "live")}


class AvailabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())

    def service(self, values: dict, states=None) -> tuple[VenueAvailabilityService, FakeInspection]:
        package = self.root / SLUG.replace("-", "_") / "configs"
        package.mkdir(parents=True, exist_ok=True)
        (package / "default.json").write_text(json.dumps(values), encoding="utf-8")
        inspection = FakeInspection(states if states is not None else {})
        return VenueAvailabilityService(FakeInstall(self.root), inspection), inspection

    def ask(self, service, **arguments) -> dict:
        return service.availability({"strategy_slug": SLUG, "strategy_version": VERSION, **arguments})

    def venue(self, result: dict, name: str) -> dict:
        return next(item for item in result["venues"] if item["venue"] == name)

    def test_lists_the_benchmark_then_declared_then_derivable_venues_with_their_source(self) -> None:
        service, _ = self.service(preset(declared=("OKX",)), everything_listed("BINANCE", "OKX", "GATEIO",
                                                                                "BYBIT", "BITGET", "HYPERLIQUID", "KRAKEN"))
        result = self.ask(service)
        self.assertEqual([(item["venue"], item["source"]) for item in result["venues"]],
                         [("BINANCE", "declared"), ("OKX", "declared"), ("GATEIO", "derived"),
                          ("BYBIT", "derived"), ("BITGET", "derived"), ("HYPERLIQUID", "derived"),
                          ("DYDX", "derived"), ("LIGHTER", "derived"), ("ASTER", "derived"), ("KALSHI", "derived"), ("COINBASE_INTL", "derived"), ("DERIBIT", "derived"), ("UPBIT", "derived")])
        self.assertEqual((result["strategy"], result["version"], result["preset"]), (SLUG, VERSION, "default"))

    def test_a_derived_venue_that_lists_the_market_is_open_for_every_purpose_it_supports(self) -> None:
        service, _ = self.service(preset(), everything_listed("BINANCE", "OKX", "GATEIO", "BYBIT", "BITGET", "HYPERLIQUID"))
        okx = self.venue(self.ask(service), "OKX")
        self.assertEqual({purpose: okx[purpose]["ok"] for purpose in ("backtest", "run_demo", "run_live")},
                         {"backtest": True, "run_demo": True, "run_live": True})

    def test_kraken_is_withheld_from_the_dashboard_until_the_adapter_is_ready(self) -> None:
        service, inspection = self.service(preset(), everything_listed("BINANCE", "KRAKEN"))
        result = self.ask(service)
        self.assertNotIn("KRAKEN", [item["venue"] for item in result["venues"]])
        self.assertNotIn("KRAKEN", [item["venue"] for item in result["listings"]])
        self.assertFalse(any(pair[0] == "KRAKEN" for pair in inspection.asked))

    def test_dydx_backtest_demo_and_live_available(self) -> None:
        service, _ = self.service(preset(), everything_listed("BINANCE", "DYDX"))
        item = self.venue(self.ask(service), "DYDX")
        self.assertEqual(item["backtest"], {"ok": True, "reasons": []})
        self.assertEqual(item["run_demo"], {"ok": True, "reasons": []})
        self.assertEqual(item["run_live"], {"ok": True, "reasons": []})

    def test_a_venue_outside_the_catalog_is_not_offered_even_when_the_preset_declares_it(self) -> None:
        # Published packages may still carry a variant for an exchange the product no longer has.
        value = preset(declared=("OKX",))
        variants = value["backtest"]["venue_variants"]
        variants["RETIRED"] = json.loads(json.dumps(variants.pop("OKX")).replace("OKX", "RETIRED"))
        service, inspection = self.service(value, everything_listed("BINANCE"))
        result = self.ask(service)
        self.assertNotIn("RETIRED", [item["venue"] for item in result["venues"]])
        self.assertNotIn("RETIRED", [item["venue"] for item in result["listings"]])
        self.assertFalse(any(pair[0] == "RETIRED" for pair in inspection.asked))

    def test_a_hedging_preset_can_run_on_bitget_and_binance(self) -> None:
        values = preset()
        values["backtest"]["venues"]["BINANCE"]["oms_type"] = "HEDGING"
        service, _ = self.service(values, everything_listed("BINANCE", "BITGET"))
        result = self.ask(service)
        for name in ("BITGET", "BINANCE"):
            item = self.venue(result, name)
            for purpose in ("backtest", "run_demo", "run_live"):
                self.assertTrue(item[purpose]["ok"], item[purpose])
                self.assertEqual(item[purpose]["reasons"], [])

    def test_bybit_bitget_and_hyperliquid_are_selectable_backtest_venues_when_listed(self) -> None:
        service, _ = self.service(preset(), everything_listed("BINANCE", "BYBIT", "BITGET", "HYPERLIQUID"))
        for name in ("BYBIT", "BITGET", "HYPERLIQUID"):
            item = self.venue(self.ask(service), name)
            self.assertTrue(item["backtest"]["ok"], item)
            self.assertEqual(item["backtest"]["reasons"], [])
            self.assertTrue(item["run_demo"]["ok"])
            self.assertTrue(item["run_live"]["ok"])

    def test_a_market_missing_from_the_demo_listing_closes_demo_only(self) -> None:
        states = everything_listed("BINANCE", "OKX")
        states[("OKX", "demo")] = ("fresh", [instrument_id("OKX", "BTC", "USDT")])
        service, _ = self.service(preset(), states)
        okx = self.venue(self.ask(service), "OKX")
        self.assertEqual(okx["run_demo"]["reasons"], [{"code": "instrument_not_listed", "parameters": {
            "mode": "demo", "instrument_ids": ["SOL-USDT-SWAP.OKX"]}}])
        self.assertFalse(okx["run_demo"]["ok"])
        self.assertTrue(okx["run_live"]["ok"])
        self.assertTrue(okx["backtest"]["ok"])

    def test_the_backtest_uses_the_live_listing(self) -> None:
        states = everything_listed("BINANCE", "OKX")
        states[("OKX", "live")] = ("fresh", [instrument_id("OKX", "BTC", "USDT")])
        service, _ = self.service(preset(), states)
        okx = self.venue(self.ask(service), "OKX")
        self.assertFalse(okx["backtest"]["ok"])
        self.assertEqual(okx["backtest"]["reasons"][0]["code"], "instrument_not_listed")
        self.assertEqual(okx["backtest"]["reasons"][0]["parameters"]["mode"], "live")

    def test_a_listing_still_loading_or_failed_makes_the_answer_unknown_with_the_reason(self) -> None:
        states = everything_listed("BINANCE")
        states[("OKX", "demo")] = ("pending",)
        states[("OKX", "live")] = ("failed", "region_restricted")
        service, _ = self.service(preset(), states)
        okx = self.venue(self.ask(service), "OKX")
        self.assertEqual(okx["run_demo"], {"ok": None, "reasons": [{"code": "listing_pending", "parameters": {"mode": "demo"}}]})
        self.assertEqual(okx["run_live"]["reasons"], [{"code": "listing_unavailable", "parameters": {
            "mode": "live", "error_code": "region_restricted"}}])
        self.assertIsNone(okx["run_live"]["ok"])
        self.assertIsNone(okx["backtest"]["ok"])  # backtest rides on the live listing

    def test_kalshi_selector_shares_prepare_order_combination_gate(self) -> None:
        service, _ = self.service(preset())
        # Scan the installed package and really go from the selector to the shared capability check, without accessing the venue.
        package = self.root / SLUG.replace("-", "_")
        for source, blocked in (
            ('self.order_factory.limit(reduce_only=True)', True),
            ('self.order_factory.limit(i, side, qty, price, TimeInForce.GTC, None, False, True)', True),
            ('self.order_factory.limit(i, side, qty, price, TimeInForce.IOC, reduce_only=True)', False),
            ('self.order_factory.limit(i, side, qty, price, TimeInForce.FOK, None, False, True)', False),
        ):
            with self.subTest(source=source):
                (package / "strategy.py").write_text(source)
                row = self.venue(self.ask(service), "KALSHI")
                for purpose in ("run_demo", "run_live"):
                    self.assertEqual(any(r["parameters"].get("capability") == "order_combination"
                                         for r in row[purpose]["reasons"]), blocked)
                    if blocked:
                        self.assertFalse(row[purpose]["ok"])

    def test_a_declared_venue_is_never_closed_by_a_listing(self) -> None:
        states = everything_listed("BINANCE")
        states[("OKX", "demo")] = ("fresh", [])
        states[("OKX", "live")] = ("failed", "network_unreachable")
        service, _ = self.service(preset(declared=("OKX",)), states)
        okx = self.venue(self.ask(service), "OKX")
        self.assertEqual(okx["source"], "declared")
        self.assertIsNone(okx["run_demo"]["ok"])
        self.assertEqual(okx["run_demo"]["reasons"][0]["code"], "instrument_not_listed")
        self.assertIsNone(okx["run_live"]["ok"])
        self.assertIsNone(okx["backtest"]["ok"])

    def test_a_registered_gap_closes_the_mode_it_names_and_asks_nothing_of_that_venue(self) -> None:
        from unittest.mock import patch
        import sys

        table = sys.modules["algorover.venues.capabilities"]
        gap = table.Gap("OKX", "demo", "bars", "fixture", "2026-10-24")
        service, inspection = self.service(preset(), everything_listed("BINANCE", "OKX"))
        with patch.object(table, "known_gaps", return_value=(gap,)):
            okx = self.venue(self.ask(service), "OKX")
        self.assertFalse(okx["run_demo"]["ok"])
        self.assertEqual(okx["run_demo"]["reasons"][0]["code"], "known_gap")
        self.assertEqual(okx["run_demo"]["reasons"][0]["parameters"]["capability"], "bars")
        self.assertTrue(okx["run_live"]["ok"])
        self.assertNotIn(("OKX", "demo"), inspection.asked)

    def test_purposes_limit_which_listings_are_requested(self) -> None:
        service, inspection = self.service(preset(), everything_listed("BINANCE", "OKX", "GATEIO", "BYBIT", "BITGET", "HYPERLIQUID"))
        result = self.ask(service, purposes=["backtest"])
        self.assertTrue(all(pair[1] == "live" for pair in inspection.asked))
        okx = self.venue(result, "OKX")
        self.assertNotIn("run_demo", okx)
        self.assertNotIn("run_live", okx)
        self.assertEqual({item["mode"] for item in result["listings"]}, {"live"})

    def test_refresh_names_the_venues_to_fetch_again(self) -> None:
        service, inspection = self.service(preset(), everything_listed("BINANCE", "OKX"))
        self.ask(service, refresh=["okx"])
        self.assertEqual(inspection.refresh_asked, [("OKX", "demo"), ("OKX", "live")])

    def test_listings_are_reported_with_their_status(self) -> None:
        states = everything_listed("BINANCE")
        states[("OKX", "live")] = ("failed", "network_unreachable")
        service, _ = self.service(preset(), states)
        listings = {(item["venue"], item["mode"]): item for item in self.ask(service)["listings"]}
        self.assertEqual(listings[("BINANCE", "live")]["status"], "fresh")
        self.assertEqual(listings[("OKX", "live")]["status"], "failed")
        self.assertEqual(listings[("OKX", "live")]["error_code"], "network_unreachable")
        self.assertEqual(listings[("BINANCE", "live")]["fetched_at"], "2026-10-24T12:00:00Z")

    def test_unknown_preset_and_invalid_purposes_are_refused(self) -> None:
        from algorover_core.runtime_operations import OwnerFailure

        service, _ = self.service(preset())
        with self.assertRaises(OwnerFailure) as missing:
            self.ask(service, preset="nope")
        self.assertEqual(missing.exception.code, "preset_not_found")
        with self.assertRaises(OwnerFailure) as bad:
            self.ask(service, purposes=["trade"])
        self.assertEqual(bad.exception.code, "invalid_product_input")

    def _write_manifest(self, body: dict) -> None:
        directory = self.root / SLUG.replace("-", "_")
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "marketplace.json").write_text(json.dumps(body), encoding="utf-8")

    def test_session_dependent_leaves_every_crypto_venue_open(self) -> None:
        """Stock tokens and stock contracts trade 24 hours on every crypto venue."""
        venues = ("BINANCE", "OKX", "GATEIO", "BYBIT", "BITGET", "HYPERLIQUID")
        service, inspection = self.service(preset(), everything_listed(*venues))
        self._write_manifest({"session_dependent": True})
        result = self.ask(service)
        seen = {item["venue"] for item in result["venues"]}
        self.assertTrue(set(venues).issubset(seen), seen)
        for item in result["venues"]:
            self.assertEqual(item["asset_class"], "crypto")
            if item["venue"] not in venues:
                continue  # not listed here, so it is closed for that reason, not the session
            for purpose in ("backtest", "run_demo", "run_live"):
                self.assertTrue(item[purpose]["ok"], (item["venue"], item[purpose]))
                self.assertEqual(item[purpose]["reasons"], [])
        self.assertTrue(inspection.asked)

    def test_source_order_operations_let_bitget_runs_and_backtests_open(self) -> None:
        service, inspection = self.service(preset(), everything_listed(
            "BINANCE", "OKX", "GATEIO", "BYBIT", "BITGET", "HYPERLIQUID"))
        package = self.root / SLUG.replace("-", "_")
        (package / "strategy.py").write_text(
            "order_list = self.order_factory.bracket(\n"
            "    instrument_id=self.config.instrument_id, order_side=side, quantity=quantity,\n"
            "    tp_price=target, sl_trigger_price=stop)\n"
            "self.submit_order_list(order_list)\n"
            "self.order_factory.stop_market(\n"
            "    instrument_id=self.config.instrument_id, order_side=side, quantity=quantity,\n"
            "    trigger_price=stop, reduce_only=True)\n"
            "self.modify_order(stop_order, trigger_price=stop)\n",
            encoding="utf-8",
        )
        result = self.ask(service)
        bitget = self.venue(result, "BITGET")
        for purpose in ("backtest", "run_demo", "run_live"):
            self.assertTrue(bitget[purpose]["ok"], bitget[purpose])
        binance = self.venue(result, "BINANCE")
        for purpose in ("backtest", "run_demo", "run_live"):
            self.assertTrue(binance[purpose]["ok"], binance[purpose])
        self.assertIn(("BITGET", "demo"), inspection.asked)

    def test_a_market_only_strategy_can_still_run_on_bitget(self) -> None:
        service, _ = self.service(preset(), everything_listed("BINANCE", "BITGET"))
        package = self.root / SLUG.replace("-", "_")
        (package / "strategy.py").write_text(
            "order = self.order_factory.market(\n"
            "    instrument_id=self.config.instrument_id, order_side=side, quantity=quantity)\n"
            "self.submit_order(order)\n",
            encoding="utf-8",
        )
        bitget = self.venue(self.ask(service), "BITGET")
        for purpose in ("backtest", "run_demo", "run_live"):
            self.assertTrue(bitget[purpose]["ok"], bitget[purpose])

    def test_gtd_closes_hyperliquid_runs_and_leaves_gtc_and_ioc_open(self) -> None:
        service, _inspection = self.service(preset(), everything_listed(
            "BINANCE", "OKX", "GATEIO", "BYBIT", "BITGET", "HYPERLIQUID"))
        package = self.root / SLUG.replace("-", "_")
        (package / "strategy.py").write_text(
            "entry = self.order_factory.limit(\n"
            "    instrument_id=self.config.instrument_id, order_side=side, quantity=quantity,\n"
            "    price=price, time_in_force=TimeInForce.GTD, post_only=True)\n"
            "resting = self.order_factory.limit(\n"
            "    instrument_id=self.config.instrument_id, order_side=side, quantity=quantity,\n"
            "    price=price, time_in_force=TimeInForce.GTC)\n"
            "immediate = self.order_factory.market(\n"
            "    instrument_id=self.config.instrument_id, order_side=side, quantity=quantity,\n"
            "    time_in_force=TimeInForce.IOC)\n",
            encoding="utf-8",
        )
        result = self.ask(service)
        hyperliquid = self.venue(result, "HYPERLIQUID")
        self.assertTrue(hyperliquid["backtest"]["ok"])
        for purpose in ("run_demo", "run_live"):
            self.assertFalse(hyperliquid[purpose]["ok"])
            self.assertEqual(hyperliquid[purpose]["reasons"][0]["code"], "known_gap")
            self.assertEqual(hyperliquid[purpose]["reasons"][0]["parameters"]["capability"], "time_in_force")
            self.assertEqual(hyperliquid[purpose]["reasons"][0]["parameters"]["time_in_force"], "GTD")
        binance = self.venue(result, "BINANCE")
        for purpose in ("backtest", "run_demo", "run_live"):
            self.assertTrue(binance[purpose]["ok"], binance[purpose])
        (package / "strategy.py").write_text(
            "resting = self.order_factory.limit(\n"
            "    instrument_id=self.config.instrument_id, order_side=side, quantity=quantity,\n"
            "    price=price, time_in_force=TimeInForce.GTC)\n"
            "immediate = self.order_factory.market(\n"
            "    instrument_id=self.config.instrument_id, order_side=side, quantity=quantity,\n"
            "    time_in_force=TimeInForce.IOC)\n",
            encoding="utf-8",
        )
        opened = self.venue(self.ask(service), "HYPERLIQUID")
        for purpose in ("run_demo", "run_live"):
            self.assertTrue(opened[purpose]["ok"], opened[purpose])

    def test_a_trailing_stop_requirement_closes_bybit_runs_and_leaves_backtests_open(self) -> None:
        service, inspection = self.service(preset(), everything_listed(
            "BINANCE", "OKX", "GATEIO", "BYBIT", "BITGET", "HYPERLIQUID"))
        self._write_manifest({"required_order_types": ["TRAILING_STOP_MARKET"]})
        result = self.ask(service)
        bybit = self.venue(result, "BYBIT")
        self.assertTrue(bybit["backtest"]["ok"])
        self.assertEqual(bybit["backtest"]["reasons"], [])
        for purpose in ("run_demo", "run_live"):
            self.assertFalse(bybit[purpose]["ok"])
            self.assertEqual(bybit[purpose]["reasons"][0]["code"], "known_gap")
            self.assertEqual(bybit[purpose]["reasons"][0]["parameters"]["capability"], "order_type")
            self.assertEqual(bybit[purpose]["reasons"][0]["parameters"]["order_type"], "TRAILING_STOP_MARKET")
        binance = self.venue(result, "BINANCE")
        for purpose in ("backtest", "run_demo", "run_live"):
            self.assertTrue(binance[purpose]["ok"], binance[purpose])
        self.assertNotIn(("BYBIT", "demo"), inspection.asked)

    def test_a_shorting_requirement_closes_upbit_spot_runs_and_leaves_perpetual_venues_open(self) -> None:
        """V4.1: the selector and prepare share the cash-account shorting gap."""
        service, _ = self.service(preset(), everything_listed("BITGET", "UPBIT"))
        self._write_manifest({"execution_profile": {"shorting_required": True, "shorting_supported": True}})
        result = self.ask(service)
        upbit = self.venue(result, "UPBIT")
        for purpose in ("run_demo", "run_live"):
            self.assertFalse(upbit[purpose]["ok"])
            shorting = [reason for reason in upbit[purpose]["reasons"]
                        if reason["parameters"].get("capability") == "shorting"]
            self.assertEqual([reason["code"] for reason in shorting], ["known_gap"])
            self.assertEqual(shorting[0]["parameters"]["account_type"], "CASH")
        self.assertNotIn("shorting", [reason["parameters"].get("capability")
                                      for reason in upbit["backtest"]["reasons"]])
        bitget = self.venue(result, "BITGET")
        self.assertTrue(bitget["run_live"]["ok"], bitget["run_live"])

    def test_a_non_boolean_session_dependent_does_not_close_venues(self) -> None:
        service, _ = self.service(preset(), everything_listed("BINANCE", "OKX"))
        self._write_manifest({"session_dependent": "yes"})
        okx = self.venue(self.ask(service), "OKX")
        self.assertTrue(okx["backtest"]["ok"])
        self.assertEqual(okx["backtest"]["reasons"], [])

    def test_alpaca_can_run_when_it_has_no_known_gap(self) -> None:
        identifier = "SPY:ARCA.ALPACA"
        bar = f"{identifier}-1-DAY-LAST-EXTERNAL"
        values = {
            "strategy": {"instrument_id": identifier, "bar_type": bar},
            "backtest": {"days": 30, "markets": [{"instrument_id": identifier, "bar_type": bar, "venue": "ALPACA",
                                                  "data_type": "bars"}],
                         "venues": {"ALPACA": {"starting_balance": 100000, "base_currency": "USD",
                                               "account_type": "CASH", "oms_type": "NETTING",
                                               "maker_fee_bps": 0.0, "taker_fee_bps": 0.0, "default_leverage": 1.0}}},
        }
        service, inspection = self.service(values, {})
        alpaca = self.venue(self.ask(service), "ALPACA")
        self.assertEqual(alpaca["asset_class"], "broker")
        self.assertEqual(alpaca["source"], "declared")
        for purpose in ("backtest", "run_demo", "run_live"):
            self.assertTrue(alpaca[purpose]["ok"], alpaca[purpose])
            self.assertEqual(alpaca[purpose]["reasons"], [])
            self.assertNotIn("venue_run_unsupported", json.dumps(alpaca[purpose]))
        self.assertTrue(inspection.asked)
        self.assertTrue(all(pair[0] != "ALPACA" for pair in inspection.asked))


# Live listings measured 2026-10-23. Binance stock perpetuals are TRADIFI_PERPETUAL; the snapshot
# says so, and the parser must keep SPYUSDT.
_EQUITY_ROOT = Path(__file__).resolve().parents[4] / "strategies" / "strategies"
_EQUITY_NAMES = (
    "asset_class_momentum", "asset_class_trend_following", "intraday_etf_momentum", "january_barometer",
    "leveraged_etf_systematic_risk", "momentum_style_rotation", "optimal_pairs_trading", "overnight_anomaly",
    "paired_switching", "preholiday_effect", "sector_momentum", "turn_of_month",
)
_OPEN_ON_GATE = {"optimal_pairs_trading", "paired_switching"}
# These three trade only SPY. A listed SPY stock token or stock contract stays open on every
# crypto venue in the snapshot. session_dependent does not close those venues.
_SPY_ONLY = {"turn_of_month", "overnight_anomaly", "preholiday_effect"}
_LISTED_TICKERS = {
    "GATEIO": ["AGG", "GLD", "IWM", "SLV", "SPY", "XLE", "XLF", "XLK", "XLV"],
    "BYBIT": ["IWM", "SPY", "XLE", "XLF", "XLK", "XLP", "XLV"],
    "BITGET": ["IWM", "SPY", "XLE", "XLK", "XLV"],
    "BINANCE": ["IWM", "SPY", "XLE"],
    "OKX": ["IWM", "SPY", "XLE"],
}


def _equity_snapshot() -> dict:
    from algorover.venues.listing import parse_listing

    payload = {"symbols": [{"symbol": f"{ticker}USDT", "contractType": "TRADIFI_PERPETUAL", "status": "TRADING"}
                           for ticker in _LISTED_TICKERS["BINANCE"]]}
    listed = {"BINANCE": parse_listing("BINANCE", payload)}
    if "SPYUSDT-PERP.BINANCE" not in listed["BINANCE"]:
        raise AssertionError("the Binance snapshot dropped SPYUSDT")
    for venue, tickers in _LISTED_TICKERS.items():
        if venue == "BINANCE":
            continue
        listed[venue] = [instrument_id(venue, ticker, "USDT") for ticker in tickers]
    return {(venue, mode): ("fresh", ids) for venue, ids in listed.items() for mode in ("demo", "live")}


class EquityAvailabilityTests(unittest.TestCase):
    def test_gateio_lists_two_baskets_and_the_others_name_every_missing_symbol(self) -> None:
        if not _EQUITY_ROOT.is_dir():
            self.skipTest("the strategies repository is not checked out next to this repository")
        service = VenueAvailabilityService(FakeInstall(_EQUITY_ROOT), FakeInspection(_equity_snapshot()))
        self.assertEqual(len(_EQUITY_NAMES), 12)
        for name in _EQUITY_NAMES:
            result = service.availability({"strategy_slug": name.replace("_", "-"), "strategy_version": "1.0.0"})
            by_venue = {item["venue"]: item for item in result["venues"]}
            with self.subTest(strategy=name):
                self.assertNotIn("HYPERLIQUID", by_venue)
                alpaca = by_venue["ALPACA"]
                for purpose in ("backtest", "run_demo", "run_live"):
                    self.assertTrue(alpaca[purpose]["ok"], alpaca[purpose])
                    self.assertFalse(any(reason["code"] == "venue_run_unsupported" for reason in alpaca[purpose]["reasons"]))
                longbridge = by_venue["LONGBRIDGE"]
                self.assertEqual(longbridge["asset_class"], "broker")
                self.assertEqual(longbridge["source"], "derived")
                for purpose in ("backtest", "run_demo", "run_live"):
                    self.assertTrue(longbridge[purpose]["ok"], longbridge[purpose])
                    self.assertEqual(longbridge[purpose]["reasons"], [])
                crypto = [item for item in result["venues"] if item["asset_class"] == "crypto"]
                self.assertTrue(crypto)
                for item in crypto:
                    open_on_gate = name in _OPEN_ON_GATE and item["venue"] == "GATEIO"
                    open_on_spy = name in _SPY_ONLY and "SPY" in _LISTED_TICKERS.get(item["venue"], [])
                    for purpose in ("backtest", "run_demo", "run_live"):
                        codes = [reason["code"] for reason in item[purpose]["reasons"]]
                        self.assertNotIn("session_dependent_strategy", codes)
                        if open_on_gate or open_on_spy:
                            self.assertTrue(item[purpose]["ok"], item[purpose])
                            self.assertEqual(item[purpose]["reasons"], [])
                            continue
                        self.assertFalse(item[purpose]["ok"], (item["venue"], purpose, item[purpose]))
                        listed = [reason for reason in item[purpose]["reasons"] if reason["code"] == "instrument_not_listed"]
                        self.assertEqual(len(listed), 1, item[purpose])
                        missing = listed[0]["parameters"]["instrument_ids"]
                        self.assertTrue(missing)
                        self.assertTrue(all(isinstance(item_id, str) and item_id for item_id in missing))


if __name__ == "__main__":
    unittest.main()
