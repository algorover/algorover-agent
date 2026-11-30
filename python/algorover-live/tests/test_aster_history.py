"""Aster backtest data: contract mapping, kline paging and catalog download (no network)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
from typing import Any
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from nautilus_trader.model.data import BarType
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from algorover.backtesting import download as catalog_module
from algorover.venues.adapters import discover_execution_adapters, resolve_adapter
from algorover.venues.aster import history as aster_history
from algorover.venues.lighter import history as lighter_history
from algorover.venues.aster.history import PAGE_LIMIT, history_candles, instrument_from_market
from algorover.venues.aster.history import is_usdt_perpetual, market_details, symbol_from_instrument_id
from algorover.venues.listing import ListingError, parse_listing
from algorover.venues.aster.listing import parse_instrument_ids
from algorover.venues.market_data_availability import InstrumentNotListedError, MarketDataInsufficientError
from algorover.venues.bar_history import public_http as bar_history_public_http

UTC = timezone.utc
MINUTE_MS = 60_000
HOUR_MS = 3_600_000
T0 = datetime(2026, 1, 1, tzinfo=UTC)
T0_MS = int(T0.timestamp() * 1000)
NOW_MS = T0_MS + 100 * HOUR_MS
INSTRUMENT = "BTCUSDT-PERP.ASTER"
BAR_TYPE = f"{INSTRUMENT}-1-MINUTE-LAST-EXTERNAL"

# The BTCUSDT record taken from https://fapi.asterdex.com/fapi/v3/exchangeInfo on 2026-11-05 (fields irrelevant to backtesting removed).
BTC_MARKET = {
    "symbol": "BTCUSDT", "pair": "BTCUSDT", "contractType": "PERPETUAL", "status": "TRADING",
    "baseAsset": "BTC", "quoteAsset": "USDT", "marginAsset": "USDT",
    "maintMarginPercent": "2.5000", "requiredMarginPercent": "5.0000",
    "filters": [
        {"filterType": "PRICE_FILTER", "minPrice": "1", "maxPrice": "1000000", "tickSize": "0.1"},
        {"filterType": "LOT_SIZE", "stepSize": "0.001", "maxQty": "1000", "minQty": "0.001"},
        {"filterType": "MARKET_LOT_SIZE", "stepSize": "0.001", "maxQty": "120", "minQty": "0.001"},
        {"filterType": "MIN_NOTIONAL", "notional": "5"},
    ],
}


def _kline(opened: int, interval_ms: int) -> list[Any]:
    return [opened, "100.5", "101.0", "99.5", "100.75", "2.5", opened + interval_ms - 1, "251.9", 10, "1", "100", "0"]


class _Venue:
    """Serves ``/klines`` as measured: ``startTime`` inclusive, ``endTime`` inclusive, ``limit`` oldest first."""

    def __init__(self, first_open: int, last_open: int, interval_ms: int = MINUTE_MS) -> None:
        self.interval_ms = interval_ms
        self.opens = list(range(first_open, last_open + 1, interval_ms))
        self.requests: list[dict[str, str]] = []

    def __call__(self, url: str) -> list[Any]:
        query = {key: value[0] for key, value in parse_qs(urlsplit(url).query).items()}
        self.requests.append(query)
        start, end, limit = int(query["startTime"]), int(query["endTime"]), int(query["limit"])
        return [_kline(opened, self.interval_ms) for opened in self.opens if start <= opened <= end][:limit]


class ResolutionTests(unittest.TestCase):
    def test_supported_bar_types_map_to_aster_intervals(self) -> None:
        for spec, expected in (("1-MINUTE", "1m"), ("3-MINUTE", "3m"), ("15-MINUTE", "15m"), ("2-HOUR", "2h"),
                               ("4-HOUR", "4h"), ("12-HOUR", "12h"), ("1-DAY", "1d")):
            self.assertEqual(
                aster_history.aster_candle_resolution(BarType.from_str(f"{INSTRUMENT}-{spec}-LAST-EXTERNAL")), expected)

    def test_unaligned_intervals_and_other_price_or_source_are_refused(self) -> None:
        for spec in ("2-MINUTE", "10-MINUTE", "3-DAY", "1-WEEK", "1-MONTH"):
            with self.subTest(spec), self.assertRaisesRegex(ValueError, "does not provide"):
                aster_history.aster_candle_resolution(BarType.from_str(f"{INSTRUMENT}-{spec}-LAST-EXTERNAL"))
        for text in (f"{INSTRUMENT}-1-HOUR-MID-EXTERNAL", f"{INSTRUMENT}-1-HOUR-LAST-INTERNAL"):
            with self.subTest(text), self.assertRaises(ValueError):
                aster_history.aster_candle_resolution(BarType.from_str(text))


class InstrumentTests(unittest.TestCase):
    def test_symbol_comes_from_the_usdt_perp_instrument_id(self) -> None:
        self.assertEqual(symbol_from_instrument_id(INSTRUMENT), "BTCUSDT")
        self.assertEqual(symbol_from_instrument_id("1000PEPEUSDT-PERP.ASTER"), "1000PEPEUSDT")
        for bad in ("BTCUSDC-PERP.ASTER", "BTCUSD1-PERP.ASTER", "BTCUSDT.ASTER", "BTCUSDT-PERP.BINANCE",
                    "BTC-USDT-PERP.ASTER", "USDT-PERP.ASTER"):
            with self.subTest(bad), self.assertRaises(ValueError):
                symbol_from_instrument_id(bad)

    def test_market_record_becomes_the_usdt_linear_perpetual_with_exchange_filters(self) -> None:
        instrument = instrument_from_market(BTC_MARKET, ts_ns=1)
        self.assertEqual(str(instrument.id), INSTRUMENT)
        self.assertEqual(instrument.raw_symbol.value, "BTCUSDT")
        self.assertEqual((instrument.quote_currency.code, instrument.settlement_currency.code), ("USDT", "USDT"))
        self.assertFalse(instrument.is_inverse)
        self.assertEqual((instrument.price_precision, instrument.size_precision), (1, 3))
        self.assertEqual((str(instrument.price_increment), str(instrument.size_increment)), ("0.1", "0.001"))
        # The limit-order and market-order maximums are intersected: min(1000, 120).
        self.assertEqual((str(instrument.min_quantity), str(instrument.max_quantity)), ("0.001", "120.000"))
        self.assertEqual(instrument.min_notional.as_decimal(), Decimal("5"))
        self.assertEqual((instrument.margin_init, instrument.margin_maint), (Decimal("0.05"), Decimal("0.025")))
        self.assertEqual((instrument.maker_fee, instrument.taker_fee), (Decimal(0), Decimal(0)))

    def test_1000_prefix_symbols_keep_their_base_asset(self) -> None:
        instrument = instrument_from_market({**BTC_MARKET, "symbol": "1000PEPEUSDT", "baseAsset": "1000PEPE"}, ts_ns=1)
        self.assertEqual((str(instrument.id), instrument.base_currency.code), ("1000PEPEUSDT-PERP.ASTER", "1000PEPE"))

    def test_only_usdt_perpetuals_are_accepted(self) -> None:
        for key, value in (("contractType", ""), ("quoteAsset", "USDC"), ("marginAsset", "USD1"), ("symbol", "BTCUSDC")):
            with self.subTest(key):
                market = {**BTC_MARKET, key: value}
                self.assertFalse(is_usdt_perpetual(market))
                with self.assertRaises(ValueError):
                    instrument_from_market(market, ts_ns=1)

    def test_incompatible_or_missing_filters_are_rejected(self) -> None:
        def with_filter(name: str, **changes: str) -> dict[str, Any]:
            return {**BTC_MARKET, "filters": [{**item, **changes} if item["filterType"] == name else item
                                              for item in BTC_MARKET["filters"]]}

        for market in (with_filter("MARKET_LOT_SIZE", stepSize="0.01"), with_filter("LOT_SIZE", minQty="0.0015"),
                       with_filter("PRICE_FILTER", tickSize="0"), with_filter("MARKET_LOT_SIZE", maxQty="0.0005"),
                       {**BTC_MARKET, "filters": BTC_MARKET["filters"][:2]}, {**BTC_MARKET, "requiredMarginPercent": "x"}):
            with self.assertRaises(ValueError):
                instrument_from_market(market, ts_ns=1)

    def test_market_details_picks_the_usdt_perpetual(self) -> None:
        listing = {"symbols": [{**BTC_MARKET, "symbol": "ETHUSDT", "baseAsset": "ETH"}, BTC_MARKET]}
        self.assertEqual(market_details("BTCUSDT", lambda _: listing)["baseAsset"], "BTC")
        self.assertIsNone(market_details("SOLUSDT", lambda _: listing))
        self.assertIsNone(market_details("BTCUSDT", lambda _: {"symbols": [{**BTC_MARKET, "quoteAsset": "USDC"}]}))
        with self.assertRaisesRegex(RuntimeError, "invalid"):
            market_details("BTCUSDT", lambda _: {"code": -1000, "msg": "boom"})


class ListingTests(unittest.TestCase):
    def test_listing_matches_the_downloader_boundary(self) -> None:
        payload = {"symbols": [
            BTC_MARKET,
            {**BTC_MARKET, "symbol": "1000PEPEUSDT", "baseAsset": "1000PEPE"},
            {**BTC_MARKET, "symbol": "OLDUSDT", "baseAsset": "OLD", "status": "SETTLING"},
            {**BTC_MARKET, "symbol": "NEWUSDT", "baseAsset": "NEW", "contractType": "", "status": "PENDING_TRADING"},
            {**BTC_MARKET, "symbol": "BTCUSDC", "quoteAsset": "USDC", "marginAsset": "USDC"},
            {**BTC_MARKET, "symbol": "BTCUSD1", "quoteAsset": "USD1", "marginAsset": "USD1"},
        ]}
        self.assertEqual(parse_instrument_ids(payload), ["BTCUSDT-PERP.ASTER", "1000PEPEUSDT-PERP.ASTER"])
        self.assertEqual(parse_listing("ASTER", payload), ["1000PEPEUSDT-PERP.ASTER", "BTCUSDT-PERP.ASTER"])
        with self.assertRaises(ListingError):
            parse_instrument_ids({"symbols": "nope"})

    def test_listed_ids_round_trip_through_the_catalog(self) -> None:
        from algorover_core.venue_catalog import CATALOG

        profile = CATALOG["ASTER"]
        for instrument_id in parse_instrument_ids({"symbols": [BTC_MARKET, {**BTC_MARKET, "symbol": "1000PEPEUSDT", "baseAsset": "1000PEPE"}]}):
            base, quote = profile.split(instrument_id)
            self.assertEqual(profile.instrument_id(base, quote), instrument_id)
            self.assertEqual(quote, "USDT")

    def test_demo_listing_is_not_offered(self) -> None:
        from algorover.venues.listing_fetch import fetch_listing

        with self.assertRaisesRegex(ListingError, "demo listing"):
            fetch_listing("ASTER", "demo")


class HistoryCandlesTests(unittest.TestCase):
    def _history(self, venue, start: int, end: int, *, now: int = NOW_MS) -> list[tuple]:
        return history_candles(symbol="BTCUSDT", resolution="1m", interval_ms=MINUTE_MS,
                               start_ms=start, end_ms=end, now_ms=now, fetch=venue)

    def test_pages_forward_past_the_cap_without_gaps_or_repeats(self) -> None:
        venue = _Venue(T0_MS, T0_MS + 5_000 * MINUTE_MS)
        start, end = T0_MS + 100 * MINUTE_MS, T0_MS + 2_499 * MINUTE_MS
        rows = self._history(venue, start, end)
        self.assertEqual([row[0] for row in rows], list(range(start, end + 1, MINUTE_MS)))
        self.assertEqual(len(venue.requests), 3)  # 2400 candles in pages of 1000
        self.assertEqual(int(venue.requests[0]["startTime"]), start)
        self.assertTrue(all(request["limit"] == str(PAGE_LIMIT) and request["symbol"] == "BTCUSDT"
                            and request["interval"] == "1m" for request in venue.requests))

    def test_the_candle_opening_at_end_is_included(self) -> None:
        rows = self._history(_Venue(T0_MS, T0_MS + 100 * MINUTE_MS), T0_MS, T0_MS + 10 * MINUTE_MS)
        self.assertEqual(rows[-1][0], T0_MS + 10 * MINUTE_MS)

    def test_a_market_listed_after_start_begins_at_its_first_candle(self) -> None:
        venue = _Venue(T0_MS + 30 * MINUTE_MS, T0_MS + 100 * MINUTE_MS)
        rows = self._history(venue, T0_MS, T0_MS + 100 * MINUTE_MS)
        self.assertEqual((len(rows), rows[0][0]), (71, T0_MS + 30 * MINUTE_MS))

    def test_a_candle_that_has_not_closed_yet_is_dropped(self) -> None:
        venue = _Venue(T0_MS, T0_MS + 100 * MINUTE_MS)
        rows = self._history(venue, T0_MS, T0_MS + 100 * MINUTE_MS, now=T0_MS + 50 * MINUTE_MS + 30_000)
        self.assertEqual(rows[-1][0], T0_MS + 49 * MINUTE_MS)

    def test_rows_carry_open_time_prices_and_base_volume(self) -> None:
        rows = self._history(_Venue(T0_MS, T0_MS + MINUTE_MS), T0_MS, T0_MS)
        self.assertEqual(rows, [(T0_MS, "100.5", "101.0", "99.5", "100.75", "2.5")])

    def test_an_error_payload_and_malformed_rows_raise(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "-1121"):
            self._history(lambda _: {"code": -1121, "msg": "Invalid symbol."}, T0_MS, T0_MS + MINUTE_MS)
        with self.assertRaisesRegex(RuntimeError, "malformed"):
            self._history(lambda _: [["x"]], T0_MS, T0_MS + MINUTE_MS)

    def test_a_page_that_does_not_advance_does_not_loop_forever(self) -> None:
        calls: list[str] = []

        def stuck(url: str) -> list[Any]:
            calls.append(url)
            return [_kline(T0_MS - MINUTE_MS, MINUTE_MS)]

        with self.assertRaisesRegex(RuntimeError, "did not advance"):
            self._history(stuck, T0_MS, T0_MS + 100 * MINUTE_MS)
        self.assertEqual(len(calls), 1)

    def test_250_daily_warmup(self) -> None:
        day = 86_400_000
        venue = _Venue(T0_MS, T0_MS + 249 * day, interval_ms=day)
        rows = history_candles(symbol="BTCUSDT", resolution="1d", interval_ms=day, start_ms=T0_MS,
                               end_ms=T0_MS + 249 * day, now_ms=T0_MS + 250 * day, fetch=venue)
        self.assertEqual(len(rows), 250)


class PullAsterBarsTests(unittest.TestCase):
    def _pull(self, path: Path, venue: _Venue, start: datetime, end: datetime, *, market: dict | None = BTC_MARKET) -> None:
        def read(url: str, attempts: int | None = None) -> Any:
            self.assertEqual(attempts, 1)  # paced() retries; each read is one request
            if "/exchangeInfo" in url:
                return {"symbols": [] if market is None else [market]}
            return venue(url)

        with patch.object(bar_history_public_http, "_read_public_json", side_effect=read), \
             patch.object(lighter_history, "paced", lambda read_, **_: read_), \
             patch.object(aster_history, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromtimestamp(NOW_MS / 1000, UTC)
            asyncio.run(aster_history._pull_aster_bars(
                catalog_path=path, instrument_id=INSTRUMENT, bar_type=BAR_TYPE, start=start, end=end))

    def test_bars_land_in_the_catalog_stamped_with_their_close_time(self) -> None:
        venue = _Venue(T0_MS - MINUTE_MS, T0_MS + 2_500 * MINUTE_MS)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            self._pull(path, venue, T0, T0 + timedelta(minutes=2_200))
            catalog = ParquetDataCatalog(str(path))
            self.assertEqual(len(catalog.instruments(instrument_ids=[INSTRUMENT])), 1)
            events = [bar.ts_event for bar in catalog.bars(bar_types=[BAR_TYPE])]
            self.assertEqual(events, [int((T0 + timedelta(minutes=minute)).timestamp() * 1e9) for minute in range(2_201)])
            bar = catalog.bars(bar_types=[BAR_TYPE])[0]
            self.assertEqual((str(bar.open), str(bar.close), str(bar.volume)), ("100.5", "100.8", "2.500"))

    def test_a_repeated_pull_downloads_only_what_is_missing(self) -> None:
        venue = _Venue(T0_MS - MINUTE_MS, T0_MS + 2_000 * MINUTE_MS)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            self._pull(path, venue, T0, T0 + timedelta(minutes=600))
            candle_requests = len(venue.requests)
            self._pull(path, venue, T0, T0 + timedelta(minutes=600))
            self.assertEqual(len(venue.requests), candle_requests)
            self._pull(path, venue, T0, T0 + timedelta(minutes=700))
            events = [bar.ts_event for bar in ParquetDataCatalog(str(path)).bars(bar_types=[BAR_TYPE])]
            self.assertEqual((len(events), len(set(events))), (701, 701))

    def test_an_unlisted_market_and_late_listing_fail_with_their_own_errors(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(InstrumentNotListedError) as listed:
                self._pull(Path(directory), _Venue(T0_MS, T0_MS), T0, T0 + timedelta(hours=1), market=None)
            self.assertEqual((listed.exception.venue, listed.exception.instrument_id), ("ASTER", INSTRUMENT))
        later = _Venue(T0_MS + 5_000 * MINUTE_MS, T0_MS + 6_000 * MINUTE_MS)
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(MarketDataInsufficientError):
            self._pull(Path(directory), later, T0, T0 + timedelta(minutes=60))

    def test_middle_gap_fails_instead_of_backtesting_partial_data(self) -> None:
        venue = _Venue(T0_MS - MINUTE_MS, T0_MS + 60 * MINUTE_MS)
        venue.opens.remove(T0_MS + 20 * MINUTE_MS)
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(MarketDataInsufficientError):
            self._pull(Path(directory), venue, T0, T0 + timedelta(minutes=60))

    def test_a_bar_type_for_another_instrument_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(ValueError, "does not match"):
            asyncio.run(aster_history._pull_aster_bars(
                catalog_path=Path(directory), instrument_id="ETHUSDT-PERP.ASTER", bar_type=BAR_TYPE,
                start=T0, end=T0 + timedelta(hours=1)))

    def test_only_bars_are_downloaded(self) -> None:
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(ValueError, "bars only"):
            catalog_module.pull_data(
                catalog_path=Path(directory), adapter=SimpleNamespace(name="ASTER"), instrument_id=INSTRUMENT,
                data_type="trades", start=T0, end=T0 + timedelta(hours=1), bar_type=None, adapter_options={})


class AsterAdapterTests(unittest.TestCase):
    def test_aster_resolves_to_the_live_adapter(self) -> None:
        adapter = resolve_adapter("aster")
        self.assertEqual(adapter.name, "ASTER")
        self.assertEqual(adapter.data_config_path, "nautilus_trader.adapters.aster.config:AsterDataClientConfig")
        self.assertEqual(adapter.exec_config_path, "nautilus_trader.adapters.aster.config:AsterExecClientConfig")
        self.assertEqual(adapter.exec_factory_path, "nautilus_trader.adapters.aster.factories:AsterLiveExecClientFactory")

    def test_aster_execution_is_discoverable(self) -> None:
        self.assertIn("ASTER", [adapter.name for adapter in discover_execution_adapters()])


if __name__ == "__main__":
    unittest.main()
