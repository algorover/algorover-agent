"""What each venue can do in a live run: capability records, bar synthesis and the gaps that close a venue."""

from __future__ import annotations

import sys
import unittest
from unittest.mock import patch

from algorover_core.trading.accounts import trading_account_key
from algorover.venues.bar_synthesis import stream_source_bar_type
from algorover.venues.capabilities import (
    known_gaps,
    capabilities,
    run_account_type,
    unsupported_live_bar,
    venue_gaps,
    venue_trading,
)

ACCOUNT = "a" * 64
KEY = trading_account_key("production", ACCOUNT, "BINANCE", "demo")


class CapabilityTests(unittest.TestCase):
    def test_live_bars_follow_what_each_adapter_streams(self) -> None:
        """A missing interval is allowed when a finer streamed candle divides it. Months do not."""
        self.assertIsNone(unsupported_live_bar("BINANCE", "BTCUSDT-PERP.BINANCE-1-WEEK-LAST-EXTERNAL"))
        self.assertIsNone(unsupported_live_bar("OKX", "BTC-USDT-SWAP.OKX-3-MONTH-LAST-EXTERNAL"))
        self.assertIsNone(unsupported_live_bar("OKX", "BTC-USDT-SWAP.OKX-8-HOUR-LAST-EXTERNAL"))
        self.assertIsNone(unsupported_live_bar("GATEIO", "BTC_USDT-PERP.GATEIO-1-HOUR-LAST-EXTERNAL"))
        self.assertIsNone(unsupported_live_bar("GATEIO", "BTC_USDT-PERP.GATEIO-3-MINUTE-LAST-EXTERNAL"))
        self.assertIsNone(unsupported_live_bar("BITGET", "BTCUSDT-USDT-FUTURES.BITGET-1-MINUTE-LAST-EXTERNAL"))
        self.assertIsNone(unsupported_live_bar("BITGET", "BTCUSDT-USDT-FUTURES.BITGET-2-HOUR-LAST-EXTERNAL"))
        self.assertEqual(unsupported_live_bar("BITGET", "BTCUSDT-USDT-FUTURES.BITGET-1-MONTH-LAST-EXTERNAL"), "interval")
        self.assertEqual(unsupported_live_bar("BITGET", "BTCUSDT-USDT-FUTURES.BITGET-90-SECOND-LAST-EXTERNAL"), "interval")
        self.assertEqual(unsupported_live_bar("BINANCE", "BTCUSDT-PERP.BINANCE-1-HOUR-MID-EXTERNAL"), "price_type")
        self.assertIsNone(unsupported_live_bar("GATEIO", "BTC_USDT-PERP.GATEIO-1-HOUR-LAST-INTERNAL"))
        self.assertIsNone(unsupported_live_bar("HYPERLIQUID", "BTC-USD-PERP.HYPERLIQUID-2-HOUR-LAST-EXTERNAL"))
        self.assertIsNone(unsupported_live_bar("HYPERLIQUID", "BTC-USD-PERP.HYPERLIQUID-6-HOUR-LAST-EXTERNAL"))
        self.assertIsNone(unsupported_live_bar("HYPERLIQUID", "BTC-USD-PERP.HYPERLIQUID-6-HOUR-LAST-INTERNAL"))
        self.assertEqual(unsupported_live_bar("HYPERLIQUID", "BTC-USD-PERP.HYPERLIQUID-2-MONTH-LAST-EXTERNAL"), "interval")

    def test_leverage_and_position_mode_control_per_venue(self) -> None:
        """Q1 / Q4: only Binance sets and reads both back."""
        self.assertEqual((venue_trading("binance").leverage_control, venue_trading("BINANCE").position_mode),
                         ("set_and_verify", "readable"))
        self.assertEqual((venue_trading("OKX").leverage_control, venue_trading("OKX").position_mode),
                         ("venue_account", "unverified"))
        self.assertEqual(venue_trading("BYBIT").leverage_control, "set_unverified")
        self.assertIsNone(venue_trading("UNKNOWN").live_bars)  # not measured: nothing is refused for it

    def test_unmeasured_venues_and_bar_types_are_open(self) -> None:
        for venue in ("ALPACA", "BYBIT_UNLISTED"):
            self.assertIsNone(unsupported_live_bar(venue, f"X.{venue}-1-MINUTE-LAST-EXTERNAL"), venue)
        self.assertIsNone(unsupported_live_bar("GATEIO", "X.GATEIO-1-HOUR-LAST-INTERNAL"))

    def test_every_known_gap_names_its_evidence_and_date(self) -> None:
        for gap in known_gaps():
            self.assertTrue(gap.evidence and gap.date and gap.mode in ("demo", "live", "any"), gap)

    def test_a_known_gap_closes_only_the_modes_it_names(self) -> None:
        from unittest.mock import patch

        from algorover.venues.capabilities import Gap

        demo_only = Gap("HYPERLIQUID", "demo", "bars", "fixture", "2026-10-24")
        bar = "X.HYPERLIQUID-1-HOUR-LAST-EXTERNAL"
        with patch("algorover.venues.capabilities.known_gaps", return_value=(demo_only,)):
            self.assertEqual(unsupported_live_bar("HYPERLIQUID", bar, "demo"), "no_live_bars")
            self.assertIsNone(unsupported_live_bar("HYPERLIQUID", bar, "live"))

    def test_only_verified_adapters_allow_live(self) -> None:
        self.assertTrue(capabilities("BINANCE").live_allowed)
        self.assertTrue(capabilities("okx").live_allowed)
        # A venue nothing was measured for is not allowed live.
        self.assertFalse(capabilities("UNMEASURED").live_allowed)
        self.assertEqual(capabilities("UNMEASURED").order_lookup, "unverified")


class BarSynthesisTests(unittest.TestCase):
    def test_a_missing_interval_uses_the_coarsest_candle_that_divides_it(self) -> None:
        from decimal import Decimal

        from algorover.venues.bar_synthesis import aggregate_ohlc, history_source_bar_type, stream_source_bar_type

        bitget = "SOLUSDT-USDT-FUTURES.BITGET-2-HOUR-LAST-EXTERNAL"
        self.assertEqual(stream_source_bar_type("BITGET", bitget), "SOLUSDT-USDT-FUTURES.BITGET-1-HOUR-LAST-EXTERNAL")
        self.assertEqual(history_source_bar_type("BITGET", bitget), "SOLUSDT-USDT-FUTURES.BITGET-1-HOUR-LAST-EXTERNAL")
        self.assertIsNone(stream_source_bar_type("BITGET", "SOLUSDT-USDT-FUTURES.BITGET-1-HOUR-LAST-EXTERNAL"))
        self.assertEqual(
            stream_source_bar_type("OKX", "BTC-USDT-SWAP.OKX-8-HOUR-LAST-EXTERNAL"),
            "BTC-USDT-SWAP.OKX-4-HOUR-LAST-EXTERNAL",
        )
        self.assertIsNone(stream_source_bar_type("KRAKEN", "PF_XBTUSD.KRAKEN-2-HOUR-LAST-EXTERNAL"))
        self.assertEqual(
            history_source_bar_type("KRAKEN", "PF_XBTUSD.KRAKEN-2-HOUR-LAST-INTERNAL"),
            "PF_XBTUSD.KRAKEN-1-HOUR-LAST-EXTERNAL",
        )
        hyperliquid = "BTC-USD-PERP.HYPERLIQUID-6-HOUR-LAST-EXTERNAL"
        self.assertEqual(
            stream_source_bar_type("HYPERLIQUID", hyperliquid),
            "BTC-USD-PERP.HYPERLIQUID-2-HOUR-LAST-EXTERNAL",
        )
        self.assertEqual(
            history_source_bar_type("HYPERLIQUID", hyperliquid),
            "BTC-USD-PERP.HYPERLIQUID-2-HOUR-LAST-EXTERNAL",
        )
        self.assertIsNone(stream_source_bar_type("HYPERLIQUID", "BTC-USD-PERP.HYPERLIQUID-2-HOUR-LAST-EXTERNAL"))
        # Kalshi downloads 1-minute and 1-hour candles; its daily candle closes at New York midnight,
        # so a UTC day is built from hours like every other coarser bar.
        for spec, source in (("1-DAY", "1-HOUR"), ("4-HOUR", "1-HOUR"), ("1-WEEK", "1-HOUR"),
                             ("15-MINUTE", "1-MINUTE"), ("30-MINUTE", "1-MINUTE")):
            self.assertEqual(
                history_source_bar_type("KALSHI", f"BTC-USD-PERP.KALSHI-{spec}-LAST-EXTERNAL"),
                f"BTC-USD-PERP.KALSHI-{source}-LAST-EXTERNAL",
            )
        self.assertIsNone(history_source_bar_type("KALSHI", "BTC-USD-PERP.KALSHI-1-HOUR-LAST-EXTERNAL"))
        hour = 3_600_000_000_000
        rows = [
            (hour, Decimal("10"), Decimal("12"), Decimal("9"), Decimal("11"), Decimal("1")),
            (2 * hour, Decimal("11"), Decimal("15"), Decimal("8"), Decimal("14"), Decimal("2")),
            (3 * hour, Decimal("14"), Decimal("16"), Decimal("13"), Decimal("15"), Decimal("4")),
        ]
        self.assertEqual(aggregate_ohlc(rows, hour, 2 * hour), [
            (2 * hour, Decimal("10"), Decimal("15"), Decimal("8"), Decimal("14"), Decimal("3")),
        ])
        from algorover.venues.capabilities import apply_live_bar_source

        bitget_record = {
            "markets": [{"instrument_id": "SOLUSDT-USDT-FUTURES.BITGET", "bar_type": bitget}],
            "strategy": {"parameters": {"bar_type": bitget}},
        }
        apply_live_bar_source("BITGET", bitget_record)
        self.assertEqual(bitget_record["markets"][0]["bar_type"], bitget)
        kraken = "PF_XBTUSD.KRAKEN-2-HOUR-LAST-EXTERNAL"
        kraken_record = {
            "markets": [{"instrument_id": "PF_XBTUSD.KRAKEN", "bar_type": kraken}],
            "strategy": {"parameters": {"bar_type": kraken}},
        }
        apply_live_bar_source("KRAKEN", kraken_record)
        self.assertEqual(kraken_record["markets"][0]["bar_type"], "PF_XBTUSD.KRAKEN-2-HOUR-LAST-INTERNAL")


def _record(venue: str, account_type: str, *bar_types: str, instrument: str = "X") -> dict:
    return {"venues": [{"account_type": account_type}],
            "markets": [{"instrument_id": instrument, "bar_type": bar} for bar in bar_types] or [{"instrument_id": instrument}]}


# ``algorover.venues.capabilities`` is shadowed by the function re-exported under the same name.
capability_table = sys.modules["algorover.venues.capabilities"]


class VenueGapTests(unittest.TestCase):
    """PRD 4.11: only measured gaps close a venue; the deploy check and the selector share one function."""

    def test_dydx_runs_on_demo_and_live(self) -> None:
        record = _record("DYDX", "MARGIN", "ETH-USD-PERP.DYDX-1-HOUR-LAST-EXTERNAL")
        self.assertEqual(venue_gaps("DYDX", "demo", record), [])
        self.assertEqual(venue_gaps("DYDX", "live", record), [])
        # 2-hour bars are synthesized from streamed 1-hour bars and are no longer a gap.
        self.assertIsNone(unsupported_live_bar("DYDX", "ETH-USD-PERP.DYDX-2-HOUR-LAST-EXTERNAL"))
        self.assertIsNone(unsupported_live_bar("DYDX", "ETH-USD-PERP.DYDX-1-HOUR-LAST-EXTERNAL"))

    def test_dydx_rejects_unknown_modes(self) -> None:
        """An unknown mode must not fall back to the adapter's mainnet default just because live is open."""
        record = _record("DYDX", "MARGIN", "ETH-USD-PERP.DYDX-1-HOUR-LAST-EXTERNAL")
        for mode in ("unknown", "", "DEMO", "LIVE"):
            with self.subTest(mode=mode):
                self.assertTrue(any(hit.capability == "trading_validation"
                                    for hit in venue_gaps("DYDX", mode, record)))

    def test_an_unverified_venue_has_no_gap(self) -> None:
        for mode in ("demo", "live"):
            for venue in ("HYPERLIQUID", "BYBIT"):
                record = _record(venue, "MARGIN", f"X.{venue}-5-MINUTE-LAST-EXTERNAL")
                self.assertEqual(venue_gaps(venue, mode, record), [], (venue, mode))

    def test_hyperliquid_six_hour_external_aggregates_from_the_two_hour_candle(self) -> None:
        bar = "BTC-USD-PERP.HYPERLIQUID-6-HOUR-LAST-EXTERNAL"
        for mode in ("demo", "live"):
            self.assertEqual(venue_gaps("HYPERLIQUID", mode, _record("HYPERLIQUID", "MARGIN", bar)), [])
        self.assertEqual(
            venue_gaps("HYPERLIQUID", "live", _record(
                "HYPERLIQUID", "MARGIN", "BTC-USD-PERP.HYPERLIQUID-6-HOUR-LAST-INTERNAL",
            )),
            [],
        )
        hits = venue_gaps(
            "HYPERLIQUID", "live", _record("HYPERLIQUID", "MARGIN", "BTC-USD-PERP.HYPERLIQUID-90-SECOND-LAST-EXTERNAL"),
        )
        self.assertEqual([(hit.capability, hit.parameters["problem"]) for hit in hits], [("bars", "interval")])

    def test_bitget_external_bars_follow_the_candlestick_intervals(self) -> None:
        def bars_only(mode: str, bar: str) -> list:
            return [hit for hit in venue_gaps("BITGET", mode, _record("BITGET", "MARGIN", bar)) if hit.capability == "bars"]

        self.assertEqual(bars_only("live", "X.BITGET-1-HOUR-LAST-EXTERNAL"), [])
        self.assertEqual(bars_only("demo", "X.BITGET-2-HOUR-LAST-EXTERNAL"), [])
        hits = bars_only("demo", "X.BITGET-1-MONTH-LAST-EXTERNAL")
        self.assertEqual([(hit.capability, hit.parameters["problem"]) for hit in hits], [("bars", "interval")])
        self.assertEqual(bars_only("live", "X.BITGET-1-HOUR-LAST-INTERNAL"), [])

    def test_a_registered_gap_closes_its_venue_in_both_modes_whatever_the_bars(self) -> None:
        # Reconcile resolves an unresolved order by asking the venue for it; a venue measured to return nothing
        # for a resting order is closed until a retest removes the entry.
        gap = capability_table.Gap("BITGET", "any", "order_reports", "test evidence", "2026-10-24")
        with patch.object(capability_table, "known_gaps", return_value=(gap,)):
            for mode in ("demo", "live"):
                hits = venue_gaps("BITGET", mode, _record("BITGET", "MARGIN", "X.BITGET-1-HOUR-LAST-INTERNAL"))
                self.assertEqual([(hit.capability, hit.parameters["venue"]) for hit in hits], [("order_reports", "BITGET")])
            self.assertEqual(venue_gaps("GATEIO", "live", _record("GATEIO", "MARGIN", "X.GATEIO-1-HOUR-LAST-INTERNAL")), [])

    def test_registered_demo_gaps_and_coinbase_runtime_dependency(self) -> None:
        self.assertEqual([(gap.venue, gap.capability) for gap in capability_table.known_gaps()],
                         [("ASTER", "demo_environment"), ("BITHUMB", "demo_environment"),
                          ("COINBASE_INTL", "demo_environment"), ("UPBIT", "demo_environment")])
        record = _record("COINBASE_INTL", "MARGIN", "BTC_USDC-PERPETUAL.COINBASE_INTL-1-HOUR-LAST-EXTERNAL")
        self.assertIn("demo_environment", [h.capability for h in venue_gaps("COINBASE_INTL", "demo", record)])
        self.assertLessEqual({h.capability for h in venue_gaps("COINBASE_INTL", "live", record)},
                             {"coinbase_sdk_intel_mac", "coinbase_sdk_missing"})
        self.assertEqual(venue_gaps("ASTER", "live", _record("ASTER", "MARGIN", "BTCUSDT-PERP.ASTER-1-HOUR-LAST-EXTERNAL")), [])
        self.assertIn("demo_environment", [hit.capability for hit in venue_gaps(
            "ASTER", "demo", _record("ASTER", "MARGIN", "BTCUSDT-PERP.ASTER-1-HOUR-LAST-EXTERNAL"))])
        self.assertEqual(venue_gaps("BITGET", "live", _record("BITGET", "MARGIN", "X.BITGET-1-HOUR-LAST-INTERNAL")), [])

    def test_a_strategy_that_requires_shorting_cannot_run_on_a_cash_spot_account(self) -> None:
        """V4.1: psar/sma/moving-average flips declare shorting_required and were prepared on Upbit spot."""
        spot = _record("UPBIT", "CASH", "HYPE-USDT.UPBIT-1-MINUTE-LAST-INTERNAL", instrument="HYPE-USDT.UPBIT")
        hits = venue_gaps("UPBIT", "live", spot, shorting_required=True)
        self.assertEqual([(hit.capability, hit.parameters) for hit in hits],
                         [("shorting", {"venue": "UPBIT", "capability": "shorting", "account_type": "CASH"})])
        self.assertIn("cannot sell short", hits[0].message)
        self.assertEqual(venue_gaps("UPBIT", "live", spot), [])  # long-only strategies keep running on spot
        perp = _record("BITGET", "MARGIN", "X.BITGET-1-HOUR-LAST-INTERNAL")
        self.assertEqual(venue_gaps("BITGET", "live", perp, shorting_required=True), [])
        # A broker preset says CASH for its backtest; the run uses the adapter's MARGIN account.
        self.assertEqual(venue_gaps("ALPACA", "live", _record("ALPACA", "CASH"), shorting_required=True), [])

    def test_only_a_boolean_true_shorting_requirement_counts(self) -> None:
        required = capability_table.manifest_shorting_required
        self.assertTrue(required({"execution_profile": {"shorting_required": True}}))
        for manifest in (None, {}, {"execution_profile": None}, {"execution_profile": {"shorting_required": "true"}},
                         {"execution_profile": {"shorting_required": False, "shorting_supported": True}},
                         {"execution_profile": {"benchmark_directionality": "long_short"}}):
            with self.subTest(manifest=manifest):
                self.assertFalse(required(manifest))

    def test_deribit_runs_on_demo_and_live_within_its_order_types(self) -> None:
        record = _record("DERIBIT", "MARGIN", "BTC_USDC-PERPETUAL.DERIBIT-1-HOUR-LAST-EXTERNAL")
        for mode in ("demo", "live"):
            with self.subTest(mode=mode):
                self.assertEqual(venue_gaps("DERIBIT", mode, record, required_order_types=("MARKET", "STOP_MARKET"),
                                            required_operations=("modify",)), [])
                hits = venue_gaps("DERIBIT", mode, record, required_order_types=("MARKET_IF_TOUCHED",),
                                  required_operations=("order_list",), required_time_in_forces=("GTD",))
                self.assertEqual(sorted(hit.capability for hit in hits), ["order_list", "order_type", "time_in_force"])
        # 3, 4, 6 and 12-hour and daily bars are synthesized from 2-hour bars and are not subscribed as native intervals.
        self.assertEqual(stream_source_bar_type("DERIBIT", "BTC_USDC-PERPETUAL.DERIBIT-4-HOUR-LAST-EXTERNAL"),
                         "BTC_USDC-PERPETUAL.DERIBIT-2-HOUR-LAST-EXTERNAL")
        self.assertIsNone(stream_source_bar_type("DERIBIT", "BTC_USDC-PERPETUAL.DERIBIT-2-HOUR-LAST-EXTERNAL"))

    def test_kalshi_runs_on_demo_and_live(self) -> None:
        record = _record("KALSHI", "MARGIN", "X.KALSHI-1-HOUR-LAST-INTERNAL")
        self.assertEqual(venue_gaps("KALSHI", "demo", record), [])
        self.assertEqual(venue_gaps("KALSHI", "live", record), [])

    def test_kraken_futures_candles_are_aggregated_by_the_node_for_the_steps_its_charts_have(self) -> None:
        for mode in ("demo", "live"):
            for spec in ("1-MINUTE", "5-MINUTE", "30-MINUTE", "1-HOUR", "2-HOUR", "4-HOUR", "12-HOUR", "1-DAY", "1-WEEK"):
                self.assertEqual(
                    venue_gaps("KRAKEN", mode, _record("KRAKEN", "MARGIN", f"PF_XBTUSD.KRAKEN-{spec}-LAST-EXTERNAL")), [], spec)
        for spec, problem in (("1-HOUR", "price_type"),):
            price = "MID" if problem == "price_type" else "LAST"
            hits = venue_gaps("KRAKEN", "live", _record("KRAKEN", "MARGIN", f"PF_XBTUSD.KRAKEN-{spec}-{price}-EXTERNAL"))
            self.assertEqual([(hit.capability, hit.parameters["problem"]) for hit in hits], [("bars", problem)])

    def test_a_run_on_kraken_subscribes_internal_bars_and_other_venues_keep_external_ones(self) -> None:
        record = {
            "markets": [{"instrument_id": "PF_XBTUSD.KRAKEN", "bar_type": "PF_XBTUSD.KRAKEN-1-HOUR-LAST-EXTERNAL"}],
            "strategy": {"parameters": {
                "instrument_id": "PF_XBTUSD.KRAKEN",
                "bar_type": "PF_XBTUSD.KRAKEN-1-HOUR-LAST-EXTERNAL",
                "bar_types": ["PF_XBTUSD.KRAKEN-1-HOUR-LAST-EXTERNAL", "PF_XBTUSD.KRAKEN-1-DAY-LAST-EXTERNAL"],
                "nested": {"daily": "PF_XBTUSD.KRAKEN-1-DAY-LAST-EXTERNAL"},
                "other": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL", "count": 3,
            }},
        }
        result = capability_table.apply_live_bar_source("KRAKEN", record)
        self.assertIs(result, record)
        self.assertEqual(record["markets"][0]["bar_type"], "PF_XBTUSD.KRAKEN-1-HOUR-LAST-INTERNAL")
        parameters = record["strategy"]["parameters"]
        self.assertEqual(parameters["bar_type"], "PF_XBTUSD.KRAKEN-1-HOUR-LAST-INTERNAL")
        self.assertEqual(parameters["bar_types"], ["PF_XBTUSD.KRAKEN-1-HOUR-LAST-INTERNAL", "PF_XBTUSD.KRAKEN-1-DAY-LAST-INTERNAL"])
        self.assertEqual(parameters["nested"], {"daily": "PF_XBTUSD.KRAKEN-1-DAY-LAST-INTERNAL"})
        self.assertEqual(parameters["other"], "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL")  # not one of the record's instruments
        self.assertEqual(parameters["instrument_id"], "PF_XBTUSD.KRAKEN")
        untouched = {"markets": [{"instrument_id": "BTCUSDT-PERP.BINANCE", "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"}],
                     "strategy": {"parameters": {"bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"}}}
        before = repr(untouched)
        capability_table.apply_live_bar_source("BINANCE", untouched)
        self.assertEqual(repr(untouched), before)

    def test_gateio_external_bars_follow_the_candlestick_intervals(self) -> None:
        self.assertEqual(
            venue_gaps("GATEIO", "live", _record("GATEIO", "MARGIN", "X.GATEIO-1-HOUR-LAST-EXTERNAL")),
            [],
        )
        self.assertEqual(venue_gaps("GATEIO", "demo", _record("GATEIO", "MARGIN", "X.GATEIO-3-MINUTE-LAST-EXTERNAL")), [])
        hits = venue_gaps("GATEIO", "demo", _record("GATEIO", "MARGIN", "X.GATEIO-7-SECOND-LAST-EXTERNAL"))
        self.assertEqual([(hit.capability, hit.parameters["problem"]) for hit in hits], [("bars", "interval")])

    def test_a_hedging_preset_is_not_a_venue_gap_once_the_executor_can_send_both_order_shapes(self) -> None:
        """Dual-mode venues send the order fields the strategy asks for. The account check is separate."""
        hedging = _record("BITGET", "MARGIN", "X.BITGET-1-HOUR-LAST-EXTERNAL")
        hedging["venues"][0]["oms_type"] = "HEDGING"
        self.assertEqual(venue_gaps("BITGET", "demo", hedging), [])
        netting = _record("BITGET", "MARGIN", "X.BITGET-1-HOUR-LAST-EXTERNAL")
        netting["venues"][0]["oms_type"] = "NETTING"
        self.assertEqual(venue_gaps("BITGET", "demo", netting), [])
        binance = _record("BINANCE", "USDT_FUTURES", instrument="BTCUSDT-PERP.BINANCE")
        binance["venues"][0]["oms_type"] = "HEDGING"
        self.assertEqual(venue_gaps("BINANCE", "live", binance), [])
        self.assertIsNone(venue_trading("BITGET").native_oms)
        self.assertIsNone(venue_trading("OKX").native_oms)

    def test_cash_accounts_are_allowed_and_binance_margin_perpetuals_stay_refused(self) -> None:
        self.assertEqual(venue_gaps("OKX", "demo", _record("OKX", "CASH")), [])
        self.assertEqual(
            venue_gaps("BITHUMB", "live", _record("BITHUMB", "CASH", "BTC-KRW.BITHUMB-1-HOUR-LAST-EXTERNAL", instrument="BTC-KRW.BITHUMB")),
            [],
        )
        self.assertEqual(
            venue_gaps("UPBIT", "live", _record("UPBIT", "CASH", "BTC-KRW.UPBIT-1-HOUR-LAST-EXTERNAL", instrument="BTC-KRW.UPBIT")),
            [],
        )
        self.assertEqual(venue_gaps("BINANCE", "live", _record("BINANCE", "MARGIN", instrument="BTCUSDT-PERP.BINANCE"))[0].capability,
                         "account_type")
        self.assertEqual(venue_gaps("BINANCE", "live", _record("BINANCE", "USDT_FUTURES", instrument="BTCUSDT-PERP.BINANCE")), [])

    def test_bybit_rejects_a_declared_trailing_stop_that_okx_can_submit(self) -> None:
        """Bybit's submit path has no TrailingStopMarket. OKX sends it as an algo order."""
        record = _record("BYBIT", "MARGIN", "BTCUSDT-LINEAR.BYBIT-4-HOUR-LAST-EXTERNAL")
        required = ("TRAILING_STOP_MARKET",)
        for mode in ("demo", "live"):
            hits = venue_gaps("BYBIT", mode, record, required_order_types=required)
            self.assertEqual([(hit.capability, hit.parameters["order_type"]) for hit in hits],
                             [("order_type", "TRAILING_STOP_MARKET")])
            self.assertIn("rejects TRAILING_STOP_MARKET", hits[0].message)
        self.assertEqual(venue_gaps("BYBIT", "demo", record), [])
        self.assertEqual(venue_gaps("OKX", "demo", _record("OKX", "MARGIN"), required_order_types=required), [])
        self.assertEqual(
            [(hit.capability, hit.parameters["order_type"]) for hit in venue_gaps(
                "OKX", "demo", _record("OKX", "MARGIN"), required_order_types=("TRAILING_STOP_LIMIT",))],
            [("order_type", "TRAILING_STOP_LIMIT")],
        )
        self.assertEqual(venue_gaps("BYBIT", "demo", record, required_order_types=("MARKET",)), [])

    def test_bitget_accepts_a_stop_an_order_list_and_a_modify(self) -> None:
        """Bitget documents trigger orders, preset brackets, and modify-order."""
        record = _record("BITGET", "MARGIN", "X.BITGET-1-HOUR-LAST-EXTERNAL")
        for mode in ("demo", "live"):
            self.assertEqual(venue_gaps(
                "BITGET", mode, record,
                required_order_types=("MARKET", "LIMIT", "STOP_MARKET", "TRAILING_STOP_MARKET"),
                required_operations=("order_list", "modify"),
            ), [])
        self.assertEqual(
            [(hit.capability, hit.parameters.get("order_type")) for hit in venue_gaps(
                "BITGET", "demo", record, required_order_types=("MARKET_TO_LIMIT",))],
            [("order_type", "MARKET_TO_LIMIT")],
        )
        self.assertEqual(
            venue_gaps("BYBIT", "demo", _record("BYBIT", "MARGIN"), required_order_types=("STOP_MARKET",),
                       required_operations=("order_list", "modify")),
            [],
        )

    def test_every_catalog_venue_uses_its_adapter_submit_path(self) -> None:
        """A stop, an order list and a modify are allowed only where that adapter implements them."""
        bracket = dict(required_order_types=("MARKET", "LIMIT", "STOP_MARKET"),
                       required_operations=("order_list", "modify"))
        open_venues = ("BINANCE", "OKX", "BYBIT", "HYPERLIQUID", "KRAKEN", "BITGET", "GATEIO", "ALPACA")
        for venue in open_venues:
            account = "USDT_FUTURES" if venue == "BINANCE" else "MARGIN"
            hits = [hit for hit in venue_gaps(venue, "demo", _record(venue, account), **bracket)
                    if hit.capability in {"order_type", "order_list", "modify"}]
            self.assertEqual(hits, [], venue)

    def test_a_brokers_run_account_comes_from_its_adapter_not_the_backtest_preset(self) -> None:
        self.assertEqual(run_account_type("alpaca", "CASH"), "MARGIN")
        self.assertEqual(run_account_type("longbridge", "CASH"), "MARGIN")
        self.assertEqual(run_account_type("OKX", "cash"), "CASH")
        self.assertEqual(venue_gaps("ALPACA", "demo", _record("ALPACA", "CASH", "SPY.ALPACA-1-DAY-LAST-EXTERNAL")), [])
        self.assertEqual(
            venue_gaps("LONGBRIDGE", "demo", _record("LONGBRIDGE", "CASH", "SPY.US.LONGBRIDGE-1-MINUTE-LAST-EXTERNAL")),
            [],
        )
        hits = venue_gaps(
            "LONGBRIDGE", "demo", _record("LONGBRIDGE", "CASH", "SPY.US.LONGBRIDGE-1-MINUTE-LAST-EXTERNAL"),
            required_order_types=("STOP_MARKET",), required_operations=("order_list",),
        )
        self.assertEqual({hit.capability for hit in hits}, {"order_type", "order_list"})


class DeclaredTradingHoursTests(unittest.TestCase):
    def test_stock_tokens_are_around_the_clock_until_the_venue_declares_hours(self) -> None:
        from algorover.venues.capabilities import session_hours_block
        from algorover_core.venue_catalog import CATALOG, declared_trading_hours

        for name, profile in CATALOG.items():
            self.assertIsNone(session_hours_block(profile.trading_hours, True), name)
            self.assertIsNone(session_hours_block(profile.trading_hours, False), name)
            self.assertEqual(declared_trading_hours(name), profile.trading_hours)
        self.assertIsNone(declared_trading_hours("UNKNOWN"))
        self.assertIsNone(session_hours_block(None, True))
        self.assertEqual(
            session_hours_block("asia_cash", True),
            {"code": "session_hours_mismatch", "parameters": {"trading_hours": "asia_cash"}},
        )
        self.assertIsNone(session_hours_block("asia_cash", False))


if __name__ == "__main__":
    unittest.main()
