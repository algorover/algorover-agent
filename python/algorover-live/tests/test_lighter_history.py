"""Lighter backtest data: instrument mapping, candle paging and catalog download (no network)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
from typing import Any
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from algorover.backtesting import download as catalog_module
from algorover.venues.adapters import discover_execution_adapters, resolve_adapter
from algorover.venues.lighter import history as lighter_history
from algorover.venues.lighter.history import PAGE_LIMIT
from algorover.venues.lighter.history import history_candles
from algorover.venues.lighter.history import instrument_from_market
from algorover.venues.lighter.history import market_details
from algorover.venues.lighter.history import paced
from algorover.venues.lighter.history import symbol_from_instrument_id
from algorover.venues.market_data_availability import InstrumentNotListedError, MarketDataInsufficientError
from algorover.venues.bar_history import bars as bar_history_bars
from algorover.venues.bar_history import public_http as bar_history_public_http

UTC = timezone.utc
MINUTE_MS = 60_000
HOUR_MS = 3_600_000
T0 = datetime(2026, 1, 1, tzinfo=UTC)
T0_MS = int(T0.timestamp() * 1000)
NOW_MS = T0_MS + 100 * HOUR_MS
INSTRUMENT = "BTC-PERP.LIGHTER"
BAR_TYPE = f"{INSTRUMENT}-1-MINUTE-LAST-EXTERNAL"

BTC_MARKET = {
    "symbol": "BTC", "market_id": 1, "market_type": "perp", "status": "active",
    "price_decimals": 1, "size_decimals": 5,
    "min_base_amount": "0.00007", "min_quote_amount": "10.000000", "order_quote_limit": "281474976.710655",
    "default_initial_margin_fraction": 500, "maintenance_margin_fraction": 120,
}


def _candle(opened: int) -> dict[str, Any]:
    return {"t": opened, "o": 100.5, "h": 101.0, "l": 99.5, "c": 100.75, "v": 2.5000000000000004, "V": 250.0, "i": 1}


class _Venue:
    """Serves ``/candles`` as measured: open time in [start, end), the newest ``PAGE_LIMIT`` of them, ascending."""

    def __init__(self, first_open: int, last_open: int, interval_ms: int = MINUTE_MS) -> None:
        self.opens = list(range(first_open, last_open + 1, interval_ms))
        self.requests: list[dict[str, str]] = []

    def __call__(self, url: str) -> dict[str, Any]:
        query = {key: value[0] for key, value in parse_qs(urlsplit(url).query).items()}
        self.requests.append(query)
        start, end = int(query["start_timestamp"]), int(query["end_timestamp"])
        page = [opened for opened in self.opens if start <= opened < end][-PAGE_LIMIT:]
        return {"code": 200, "r": query["resolution"], "c": [_candle(opened) for opened in page]}


class ResolutionTests(unittest.TestCase):
    def test_supported_bar_types_map_to_lighter_resolutions(self) -> None:
        for spec, expected in (("1-MINUTE", "1m"), ("15-MINUTE", "15m"), ("4-HOUR", "4h"), ("12-HOUR", "12h"), ("1-DAY", "1d")):
            self.assertEqual(
                lighter_history.lighter_candle_resolution(BarType.from_str(f"{INSTRUMENT}-{spec}-LAST-EXTERNAL")), expected)

    def test_missing_candles_and_other_price_or_source_are_refused(self) -> None:
        for spec in ("3-MINUTE", "2-HOUR", "6-HOUR", "8-HOUR", "3-DAY", "1-WEEK", "1-MONTH"):
            with self.subTest(spec), self.assertRaisesRegex(ValueError, "does not provide"):
                lighter_history.lighter_candle_resolution(BarType.from_str(f"{INSTRUMENT}-{spec}-LAST-EXTERNAL"))
        for text in (f"{INSTRUMENT}-1-HOUR-MID-EXTERNAL", f"{INSTRUMENT}-1-HOUR-LAST-INTERNAL"):
            with self.subTest(text), self.assertRaises(ValueError):
                lighter_history.lighter_candle_resolution(BarType.from_str(text))


class InstrumentTests(unittest.TestCase):
    def test_symbol_comes_from_the_perp_instrument_id(self) -> None:
        self.assertEqual(symbol_from_instrument_id("BTC-PERP.LIGHTER"), "BTC")
        self.assertEqual(symbol_from_instrument_id("1000PEPE-PERP.LIGHTER"), "1000PEPE")
        for bad in ("BTC-USD-PERP.LIGHTER", "BTC-PERP.BINANCE", "ETH/USDC-SPOT.LIGHTER", "-PERP.LIGHTER"):
            with self.subTest(bad), self.assertRaises(ValueError):
                symbol_from_instrument_id(bad)

    def test_market_record_becomes_the_usdc_linear_perpetual_the_adapter_builds(self) -> None:
        instrument = instrument_from_market(BTC_MARKET, ts_ns=1)
        self.assertEqual(str(instrument.id), INSTRUMENT)
        self.assertEqual(instrument.raw_symbol.value, "BTC")
        self.assertEqual((instrument.quote_currency.code, instrument.settlement_currency.code), ("USDC", "USDC"))
        self.assertFalse(instrument.is_inverse)
        self.assertEqual((instrument.price_precision, instrument.size_precision), (1, 5))
        self.assertEqual((str(instrument.price_increment), str(instrument.size_increment)), ("0.1", "0.00001"))
        self.assertEqual(str(instrument.min_quantity), "0.00007")
        self.assertEqual(instrument.min_notional.as_decimal(), Decimal("10"))
        self.assertAlmostEqual(instrument.max_notional.as_decimal(), Decimal("281474976.710655"), places=6)
        self.assertEqual((instrument.margin_init, instrument.margin_maint), (Decimal("0.05"), Decimal("0.012")))
        self.assertEqual((instrument.maker_fee, instrument.taker_fee), (Decimal(0), Decimal(0)))
        self.assertEqual(instrument.info["market_id"], 1)

    def test_a_symbol_that_is_not_a_known_currency_still_makes_an_instrument(self) -> None:
        instrument = instrument_from_market({**BTC_MARKET, "symbol": "1000PEPE"}, ts_ns=1)
        self.assertEqual((str(instrument.id), instrument.base_currency.code), ("1000PEPE-PERP.LIGHTER", "1000PEPE"))

    def test_market_details_picks_the_perpetual(self) -> None:
        listing = {"code": 200, "order_book_details": [{**BTC_MARKET, "symbol": "ETH", "market_id": 0}, BTC_MARKET]}
        self.assertEqual(market_details("BTC", lambda _: listing)["market_id"], 1)
        self.assertIsNone(market_details("SOL", lambda _: listing))
        self.assertIsNone(market_details("BTC", lambda _: {"code": 200, "order_book_details": [{**BTC_MARKET, "market_type": "spot"}]}))
        with self.assertRaisesRegex(RuntimeError, "failed"):
            market_details("BTC", lambda _: {"code": 500, "message": "boom"})


class HistoryCandlesTests(unittest.TestCase):
    def _history(self, venue, start: int, end: int, *, now: int = NOW_MS) -> list[tuple]:
        return history_candles(
            market_id=1, resolution="1m", interval_ms=MINUTE_MS, start_ms=start, end_ms=end, now_ms=now, fetch=venue,
        )

    def test_walks_back_past_the_page_cap_without_gaps_or_repeats(self) -> None:
        venue = _Venue(T0_MS, T0_MS + 5_000 * MINUTE_MS)
        start, end = T0_MS + 100 * MINUTE_MS, T0_MS + 1_899 * MINUTE_MS
        rows = self._history(venue, start, end)
        self.assertEqual([row[0] for row in rows], list(range(start, end + 1, MINUTE_MS)))
        self.assertEqual(len(venue.requests), 4)  # 1800 candles in pages of 500
        self.assertEqual(int(venue.requests[0]["end_timestamp"]), end + 1000)
        self.assertTrue(all(int(request["start_timestamp"]) == start for request in venue.requests))
        self.assertTrue(all(request["count_back"] == "0" for request in venue.requests))

    def test_the_candle_opening_at_end_is_included(self) -> None:
        rows = self._history(_Venue(T0_MS, T0_MS + 100 * MINUTE_MS), T0_MS, T0_MS + 10 * MINUTE_MS)
        self.assertEqual(rows[-1][0], T0_MS + 10 * MINUTE_MS)

    def test_a_market_listed_after_start_stops_at_its_first_candle(self) -> None:
        venue = _Venue(T0_MS + 30 * MINUTE_MS, T0_MS + 100 * MINUTE_MS)
        rows = self._history(venue, T0_MS, T0_MS + 100 * MINUTE_MS)
        self.assertEqual((len(rows), rows[0][0]), (71, T0_MS + 30 * MINUTE_MS))
        self.assertEqual(len(venue.requests), 2)  # the second page is empty

    def test_a_candle_that_has_not_closed_yet_is_dropped(self) -> None:
        venue = _Venue(T0_MS, T0_MS + 100 * MINUTE_MS)
        rows = self._history(venue, T0_MS, T0_MS + 100 * MINUTE_MS, now=T0_MS + 50 * MINUTE_MS + 30_000)
        self.assertEqual(rows[-1][0], T0_MS + 49 * MINUTE_MS)

    def test_rows_carry_open_time_prices_and_base_volume(self) -> None:
        rows = self._history(_Venue(T0_MS, T0_MS + MINUTE_MS), T0_MS, T0_MS)
        self.assertEqual(rows, [(T0_MS, 100.5, 101.0, 99.5, 100.75, 2.5000000000000004)])

    def test_an_error_code_raises(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "20001"):
            self._history(lambda _: {"code": 20001, "message": "invalid param"}, T0_MS, T0_MS + MINUTE_MS)

    def test_250_daily_warmup_and_large_market_id(self) -> None:
        day = 86_400_000
        venue = _Venue(T0_MS, T0_MS + 249 * day, interval_ms=day)
        rows = history_candles(market_id=2**40, resolution="1d", interval_ms=day,
                               start_ms=T0_MS, end_ms=T0_MS + 249 * day,
                               now_ms=T0_MS + 250 * day, fetch=venue)
        self.assertEqual(len(rows), 250)
        self.assertEqual(venue.requests[0]["market_id"], str(2**40))

    def test_a_repeated_page_does_not_loop_forever(self) -> None:
        calls: list[str] = []

        def stuck(url: str) -> dict[str, Any]:
            calls.append(url)
            return {"code": 200, "c": [_candle(T0_MS + 50 * MINUTE_MS)]}

        self.assertEqual(len(self._history(stuck, T0_MS, T0_MS + 100 * MINUTE_MS)), 1)
        self.assertLess(len(calls), 5)


class PacedTests(unittest.TestCase):
    def test_retries_throttling_and_dropped_connections_but_not_a_bad_request(self) -> None:
        outcomes = [HTTPError("u", 429, "slow down", {}, None), URLError("reset"), {"code": 200}]
        calls: list[str] = []

        def read(url: str) -> Any:
            calls.append(url)
            outcome = outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        with patch.object(lighter_history.time, "sleep"):
            self.assertEqual(paced(read, pause_secs=0)("u"), {"code": 200})
        self.assertEqual(len(calls), 3)

        def bad_request(url: str) -> Any:
            calls.append(url)
            raise HTTPError(url, 400, "invalid param", {}, None)

        calls.clear()
        with patch.object(lighter_history.time, "sleep"), self.assertRaises(HTTPError):
            paced(bad_request, pause_secs=0)("u")
        self.assertEqual(len(calls), 1)

    def test_gives_up_after_the_last_attempt(self) -> None:
        def down(url: str) -> Any:
            raise HTTPError(url, 503, "unavailable", {}, None)

        with patch.object(lighter_history.time, "sleep"), self.assertRaises(HTTPError):
            paced(down, pause_secs=0)("u")


class PullLighterBarsTests(unittest.TestCase):
    def _pull(self, path: Path, venue: _Venue, start: datetime, end: datetime, *, market: dict | None = BTC_MARKET) -> None:
        def read(url: str, attempts: int | None = None) -> Any:
            self.assertEqual(attempts, 1)  # paced() retries; each read is one request
            if url.endswith("/orderBookDetails"):
                return {"code": 200, "order_book_details": [] if market is None else [market]}
            return venue(url)

        with patch.object(bar_history_public_http, "_read_public_json", side_effect=read), \
             patch.object(lighter_history, "REQUEST_PAUSE_SECS", 0), \
             patch.object(lighter_history, "paced", lambda read_: paced(read_, pause_secs=0)), \
             patch.object(lighter_history, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromtimestamp(NOW_MS / 1000, UTC)
            asyncio.run(lighter_history._pull_lighter_bars(
                catalog_path=path, instrument_id=INSTRUMENT, bar_type=BAR_TYPE, start=start, end=end))

    def test_bars_land_in_the_catalog_stamped_with_their_close_time(self) -> None:
        venue = _Venue(T0_MS - MINUTE_MS, T0_MS + 2_000 * MINUTE_MS)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            self._pull(path, venue, T0, T0 + timedelta(minutes=1_200))
            catalog = ParquetDataCatalog(str(path))
            self.assertEqual(len(catalog.instruments(instrument_ids=[INSTRUMENT])), 1)
            events = [bar.ts_event for bar in catalog.bars(bar_types=[BAR_TYPE])]
            # The download includes the closed-interval start; the replay layer trims the cache to its requested window.
            self.assertEqual(events, [int((T0 + timedelta(minutes=minute)).timestamp() * 1e9) for minute in range(1_201)])
            bar = catalog.bars(bar_types=[BAR_TYPE])[0]
            self.assertEqual((str(bar.open), str(bar.close), str(bar.volume)), ("100.5", "100.8", "2.50000"))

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

    def test_an_unlisted_market_and_an_empty_period_fail_with_their_own_errors(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(InstrumentNotListedError) as listed:
                self._pull(Path(directory), _Venue(T0_MS, T0_MS), T0, T0 + timedelta(hours=1), market=None)
            self.assertEqual((listed.exception.venue, listed.exception.instrument_id), ("LIGHTER", INSTRUMENT))
        later = _Venue(T0_MS + 5_000 * MINUTE_MS, T0_MS + 6_000 * MINUTE_MS)
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(MarketDataInsufficientError):
            self._pull(Path(directory), later, T0, T0 + timedelta(minutes=60))

    def test_middle_gap_fails_instead_of_backtesting_partial_data(self) -> None:
        venue = _Venue(T0_MS - MINUTE_MS, T0_MS + 60 * MINUTE_MS)
        venue.opens.remove(T0_MS + 20 * MINUTE_MS)
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(MarketDataInsufficientError):
            self._pull(Path(directory), venue, T0, T0 + timedelta(minutes=60))

    def test_late_listing_fails_with_insufficient_history(self) -> None:
        venue = _Venue(T0_MS + 20 * MINUTE_MS, T0_MS + 60 * MINUTE_MS)
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(MarketDataInsufficientError):
            self._pull(Path(directory), venue, T0, T0 + timedelta(minutes=60))

    def test_download_windows_remain_bounded(self) -> None:
        venue = _Venue(T0_MS - MINUTE_MS, T0_MS + 1500 * MINUTE_MS)
        with tempfile.TemporaryDirectory() as directory:
            self._pull(Path(directory), venue, T0, T0 + timedelta(minutes=1500))
        self.assertTrue(venue.requests)
        for query in venue.requests:
            self.assertLessEqual(int(query["end_timestamp"]) - int(query["start_timestamp"]),
                                 PAGE_LIMIT * MINUTE_MS)

    def test_single_cached_gap_is_repaired_through_backtest_download_entry(self) -> None:
        # The backtest first computes the missing close times, then passes the closed intervals to pull_data unchanged.
        from types import SimpleNamespace

        venue = _Venue(T0_MS, T0_MS + 10 * MINUTE_MS)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            catalog = ParquetDataCatalog(str(path))
            instrument = instrument_from_market(BTC_MARKET, ts_ns=0)
            catalog.write_data([instrument])
            rows = [(opened, 100.5, 101.0, 99.5, 100.75, 2.5)
                    for opened in venue.opens[:10] if opened != T0_MS + 4 * MINUTE_MS]
            bars = bar_history_bars._bars_from_ohlcv(instrument, BarType.from_str(BAR_TYPE), rows)
            # Leave a hole inside one file: the refetch must rewrite that file, not write a new file with an overlapping time span.
            catalog.write_data(bars)
            self.assertEqual(len(catalog.get_file_list_from_data_cls(Bar)), 1)
            end = T0 + timedelta(minutes=10)
            gaps = bar_history_bars.missing_bar_intervals(path, BAR_TYPE, T0, end)
            expected = T0 + timedelta(minutes=5)
            self.assertEqual(gaps, [(expected, expected)])

            def read(url, attempts=None):
                return {"code": 200, "order_book_details": [BTC_MARKET]} if url.endswith("/orderBookDetails") else venue(url)

            with patch.object(bar_history_public_http, "_read_public_json", side_effect=read), \
                 patch.object(lighter_history, "paced", lambda reader: paced(reader, pause_secs=0)):
                for first, last in gaps:
                    catalog_module.pull_data(catalog_path=path, adapter=SimpleNamespace(name="LIGHTER"),
                                             instrument_id=INSTRUMENT, data_type="bars", start=first, end=last,
                                             bar_type=BAR_TYPE, adapter_options={})
            self.assertEqual(bar_history_bars.missing_bar_intervals(path, BAR_TYPE, T0, end), [])
            self.assertEqual(len(catalog.bars(bar_types=[BAR_TYPE])), 10)

    def test_only_bars_are_downloaded(self) -> None:
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(ValueError, "bars only"):
            catalog_module.pull_data(
                catalog_path=Path(directory), adapter=resolve_adapter("lighter"), instrument_id=INSTRUMENT,
                data_type="trades", start=T0, end=T0 + timedelta(hours=1), bar_type=None, adapter_options={},
            )


class LighterAdapterTests(unittest.TestCase):
    def test_lighter_resolves_to_the_native_adapter(self) -> None:
        adapter = resolve_adapter("lighter")
        self.assertEqual(adapter.name, "LIGHTER")
        self.assertEqual(adapter.data_config_path, "nautilus_trader.adapters.lighter.config:LighterDataClientConfig")
        self.assertEqual(adapter.exec_config_path, "nautilus_trader.adapters.lighter.config:LighterExecClientConfig")
        self.assertEqual(adapter.exec_factory_path, "nautilus_trader.adapters.lighter.factories:LighterLiveExecClientFactory")

    def test_lighter_is_offered_for_trading(self) -> None:
        self.assertIn("LIGHTER", [adapter.name for adapter in discover_execution_adapters()])


if __name__ == "__main__":
    unittest.main()
