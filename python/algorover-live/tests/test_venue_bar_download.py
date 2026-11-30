"""Historical bar pagination and interval rules for Bybit, Bitget, Hyperliquid and Kalshi.

The HTTP calls are mocked. A live smoke test is not part of this module.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
import unittest

from nautilus_trader.model.data import BarType

from algorover.backtesting import download as catalog
from algorover.venues.market_data_availability import DATA_INSUFFICIENT
from algorover.venues.market_data_availability import InstrumentNotListedError
from algorover.venues.bar_history import bars as bar_history_bars
from algorover.venues.bar_history import public_http as bar_history_public_http
from algorover.venues.bitget import history as bitget_history
from algorover.venues.bybit import history as bybit_history
from algorover.venues.gateio import history as gateio_history
from algorover.venues.hyperliquid import history as hyperliquid_history
from algorover.venues.kalshi import history as kalshi_history
from algorover.venues.kraken import history as kraken_history


UTC = timezone.utc
ORIGIN = datetime(2024, 1, 1, tzinfo=UTC)


def _minutes(count: int) -> list[datetime]:
    return [ORIGIN + timedelta(minutes=offset) for offset in range(count)]


class PaginationTests(unittest.TestCase):
    def test_pages_are_concatenated_without_duplicates_or_gaps(self) -> None:
        series = _minutes(450)
        calls: list[tuple[datetime, datetime]] = []

        def fetch(start: datetime, end: datetime) -> list[datetime]:
            calls.append((start, end))
            return [moment for moment in series if start <= moment <= end][-200:]

        merged = bar_history_bars.collect_backward_pages(
            series[0], series[-1], page_size=200, max_window=None, fetch=fetch, stamp=lambda moment: moment,
        )
        self.assertEqual(merged, series)
        self.assertEqual(len(merged), len(set(merged)))
        self.assertGreaterEqual(len(calls), 3)
        self.assertEqual(merged[0], series[0])
        self.assertEqual(merged[-1], series[-1])

    def test_a_window_cap_still_covers_the_whole_range(self) -> None:
        series = _minutes(250)

        def fetch(start: datetime, end: datetime) -> list[datetime]:
            return [moment for moment in series if start <= moment <= end][-80:]

        merged = bar_history_bars.collect_backward_pages(
            series[0], series[-1], page_size=80, max_window=timedelta(minutes=100),
            fetch=fetch, stamp=lambda moment: moment,
        )
        self.assertEqual(merged, series)
        self.assertEqual(len(merged), len(set(merged)))
        for earlier, later in zip(merged, merged[1:]):
            self.assertEqual(later - earlier, timedelta(minutes=1))

    def test_duplicate_timestamps_collapse_to_one_bar(self) -> None:
        moment = ORIGIN
        duplicate = moment + timedelta(minutes=1)

        def fetch(start: datetime, end: datetime) -> list[datetime]:
            return [moment, duplicate, duplicate]

        merged = bar_history_bars.collect_backward_pages(
            moment, duplicate, page_size=10, max_window=None, fetch=fetch, stamp=lambda item: item,
        )
        self.assertEqual(merged, [moment, duplicate])

    def test_a_cursor_that_does_not_move_is_rejected(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "did not advance"):
            bar_history_bars._pagination_cursor(ORIGIN + timedelta(seconds=1), ORIGIN)


class IntervalTests(unittest.TestCase):
    def test_bybit_interval_map_and_unsupported_steps(self) -> None:
        self.assertEqual(bybit_history.bybit_kline_interval(BarType.from_str("BTCUSDT-LINEAR.BYBIT-1-MINUTE-LAST-EXTERNAL")), "1")
        self.assertEqual(bybit_history.bybit_kline_interval(BarType.from_str("BTCUSDT-LINEAR.BYBIT-1-HOUR-LAST-EXTERNAL")), "60")
        self.assertEqual(bybit_history.bybit_kline_interval(BarType.from_str("BTCUSDT-LINEAR.BYBIT-2-HOUR-LAST-EXTERNAL")), "120")
        self.assertEqual(bybit_history.bybit_kline_interval(BarType.from_str("BTCUSDT-LINEAR.BYBIT-1-DAY-LAST-EXTERNAL")), "D")
        self.assertEqual(bybit_history.bybit_kline_interval(BarType.from_str("BTCUSDT-LINEAR.BYBIT-1-WEEK-LAST-EXTERNAL")), "W")
        with self.assertRaisesRegex(ValueError, "does not provide 3-HOUR"):
            bybit_history.bybit_kline_interval(BarType.from_str("BTCUSDT-LINEAR.BYBIT-3-HOUR-LAST-EXTERNAL"))

    def test_bitget_granularity_accepts_3m_and_rejects_2h_and_1w(self) -> None:
        self.assertEqual(
            bitget_history._bitget_granularity(BarType.from_str("BTCUSDT-USDT-FUTURES.BITGET-3-MINUTE-LAST-EXTERNAL")),
            "3m",
        )
        self.assertEqual(
            bitget_history._bitget_granularity(BarType.from_str("BTCUSDT-USDT-FUTURES.BITGET-1-HOUR-LAST-EXTERNAL")),
            "1H",
        )
        with self.assertRaisesRegex(ValueError, "not supported"):
            bitget_history._bitget_granularity(BarType.from_str("BTCUSDT-USDT-FUTURES.BITGET-2-HOUR-LAST-EXTERNAL"))
        with self.assertRaisesRegex(ValueError, "not supported"):
            bitget_history._bitget_granularity(BarType.from_str("BTCUSDT-USDT-FUTURES.BITGET-1-WEEK-LAST-EXTERNAL"))

    def test_hyperliquid_interval_map_rejects_6h(self) -> None:
        self.assertEqual(
            hyperliquid_history.hyperliquid_candle_interval(BarType.from_str("BTC-USD-PERP.HYPERLIQUID-1-MINUTE-LAST-EXTERNAL")),
            "1m",
        )
        self.assertEqual(
            hyperliquid_history.hyperliquid_candle_interval(BarType.from_str("BTC-USD-PERP.HYPERLIQUID-4-HOUR-LAST-EXTERNAL")),
            "4h",
        )
        self.assertEqual(
            hyperliquid_history.hyperliquid_candle_interval(BarType.from_str("BTC-USD-PERP.HYPERLIQUID-1-DAY-LAST-EXTERNAL")),
            "1d",
        )
        with self.assertRaisesRegex(ValueError, "does not provide 6-HOUR"):
            hyperliquid_history.hyperliquid_candle_interval(BarType.from_str("BTC-USD-PERP.HYPERLIQUID-6-HOUR-LAST-EXTERNAL"))

    def test_kraken_chart_interval_map_has_no_2h_or_6h(self) -> None:
        for spec, expected in (("1-MINUTE", "1m"), ("30-MINUTE", "30m"), ("1-HOUR", "1h"), ("4-HOUR", "4h"),
                               ("12-HOUR", "12h"), ("1-DAY", "1d"), ("1-WEEK", "1w")):
            self.assertEqual(
                kraken_history.kraken_chart_interval(BarType.from_str(f"PF_XBTUSD.KRAKEN-{spec}-LAST-EXTERNAL")), expected)
        for spec in ("2-HOUR", "6-HOUR", "3-MINUTE"):
            with self.assertRaisesRegex(ValueError, "does not provide"):
                kraken_history.kraken_chart_interval(BarType.from_str(f"PF_XBTUSD.KRAKEN-{spec}-LAST-EXTERNAL"))
        with self.assertRaisesRegex(ValueError, "LAST price"):
            kraken_history.kraken_chart_interval(BarType.from_str("PF_XBTUSD.KRAKEN-1-HOUR-MID-EXTERNAL"))

    def test_kraken_candles_are_paged_forward_until_the_last_page(self) -> None:
        step = timedelta(hours=1)
        calls: list[tuple[datetime, datetime]] = []

        def candle(offset: int) -> dict[str, str]:
            return {"time": str(int((ORIGIN + step * offset).timestamp() * 1000)),
                    "open": "1", "high": "2", "low": "0.5", "close": "1.5", "volume": "3"}

        pages = [([candle(0), candle(1), candle(2)], True), ([candle(3), candle(4)], False)]

        def fetch(first: datetime, last: datetime) -> tuple[list[dict[str, str]], bool]:
            calls.append((first, last))
            return pages[len(calls) - 1]

        rows = kraken_history.kraken_collect_candles(fetch, ORIGIN, ORIGIN + step * 10, step, ORIGIN + step * 100)
        self.assertEqual([row[0] for row in rows], [int((ORIGIN + step * n).timestamp() * 1000) for n in range(5)])
        self.assertEqual(calls, [(ORIGIN, ORIGIN + step * 10), (ORIGIN + step * 3, ORIGIN + step * 10)])

    def test_kraken_drops_the_candle_still_forming_and_stops_when_a_page_does_not_advance(self) -> None:
        step = timedelta(hours=1)
        old = {"time": str(int(ORIGIN.timestamp() * 1000)), "open": "1", "high": "1", "low": "1", "close": "1"}
        forming = {"time": str(int((ORIGIN + step).timestamp() * 1000)), "open": "1", "high": "1", "low": "1",
                   "close": "1", "volume": "9"}
        calls = []

        def fetch(first: datetime, last: datetime) -> tuple[list[dict[str, str]], bool]:
            calls.append(first)
            return [old, forming], True  # claims more, but repeats itself

        rows = kraken_history.kraken_collect_candles(fetch, ORIGIN, ORIGIN + step * 5, step, ORIGIN + step + step / 2)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][5], "0")  # a candle without volume is zero volume
        self.assertEqual(len(calls), 2)

    def test_kraken_only_downloads_usd_margined_perpetuals(self) -> None:
        self.assertEqual(kraken_history._kraken_symbol("PF_XBTUSD.KRAKEN"), "PF_XBTUSD")
        for bad in ("PI_XBTUSD.KRAKEN", "BTC/USD.KRAKEN", "PF_XBTUSD.BYBIT"):
            with self.assertRaises(ValueError):
                kraken_history._kraken_symbol(bad)

    def test_gateio_splits_a_range_into_windows_of_at_most_2000_bars(self) -> None:
        step = timedelta(minutes=1)
        start = ORIGIN
        end = ORIGIN + step * 4500
        windows = gateio_history.gateio_candle_windows(start, end, step)
        self.assertGreater(len(windows), 1)
        self.assertEqual(windows[0][0], start)
        self.assertEqual(windows[-1][1], end)
        for window_start, window_end in windows:
            self.assertLessEqual(int((window_end - window_start) / step) + 1, 2000)
        for previous, following in zip(windows, windows[1:]):
            self.assertEqual(following[0], previous[1] + step)

    def test_gateio_keeps_a_short_range_and_an_exact_page_as_one_window(self) -> None:
        step = timedelta(hours=1)
        start = ORIGIN
        self.assertEqual(
            gateio_history.gateio_candle_windows(start, start + step * 10, step),
            [(start, start + step * 10)],
        )
        exact = start + step * 1999
        self.assertEqual(gateio_history.gateio_candle_windows(start, exact, step), [(start, exact)])
        self.assertEqual(
            gateio_history.gateio_candle_windows(start, exact + step, step),
            [(start, exact), (exact + step, exact + step)],
        )
        self.assertEqual(gateio_history.gateio_candle_windows(start, start - step, step), [])

    def test_gateio_clips_rest_windows_to_the_recent_10000_points(self) -> None:
        step = timedelta(minutes=1)
        now = ORIGIN + step * 20_000
        windows = gateio_history.gateio_candle_windows(ORIGIN, now, step, now=now)
        self.assertEqual(windows[0][0], now - step * 9999)
        self.assertEqual(windows[-1][1], now)
        self.assertEqual(
            gateio_history.gateio_candle_windows(ORIGIN, ORIGIN + step * 10, step, now=now),
            [],
        )

    def test_gateio_requests_opens_for_a_close_stamped_interval(self) -> None:
        step = timedelta(minutes=1)
        start = datetime(2026, 10, 28, 8, tzinfo=UTC)
        end = start + timedelta(hours=48)
        close_start, close_end = start + step, end
        self.assertEqual(
            gateio_history.gateio_open_bounds(close_start, close_end, step),
            (start, end - step),
        )
        windows = gateio_history.gateio_candle_windows(
            *gateio_history.gateio_open_bounds(close_start, close_end, step),
            step,
        )
        covered: list[datetime] = []
        for window_start, window_end in windows:
            cursor = window_start
            while cursor <= window_end:
                covered.append(cursor)
                cursor += step
        self.assertEqual(covered[0], start)
        self.assertEqual(covered[-1], end - step)
        self.assertEqual(len(covered), 2880)
        self.assertEqual(len(covered), len(set(covered)))

        refill = gateio_history.gateio_open_bounds(end, end, step)
        self.assertEqual(refill, (end - step, end - step))

        hour = timedelta(hours=1)
        month_close = datetime(2025, 8, 1, tzinfo=UTC)
        open_start, open_end = gateio_history.gateio_open_bounds(month_close, month_close + hour * 2, hour)
        self.assertEqual(open_start, datetime(2025, 7, 31, 23, tzinfo=UTC))
        self.assertEqual(gateio_history.gateio_archive_months(open_start, open_end), ["202507", "202508"])

    def test_gateio_archive_closes_keep_the_bar_that_closes_at_the_request_end(self) -> None:
        step = timedelta(hours=1)
        start = datetime(2025, 8, 1, tzinfo=UTC)
        end = datetime(2025, 8, 2, tzinfo=UTC)
        opens = [start + step * offset for offset in range(24)]
        text = "\n".join(f"{int(opened.timestamp())},1,2,3,1,1.5" for opened in opens)
        rows = gateio_history.gateio_parse_archive(text)
        bar_type = BarType.from_str("BTC_USDT-PERP.GATEIO-1-HOUR-LAST-EXTERNAL")
        bars = bar_history_bars._bars_from_ohlcv(
            type("Instrument", (), {"price_precision": 1, "size_precision": 1})(),
            bar_type,
            rows,
        )
        close_start_ns = int((start + step).timestamp() * 1_000_000_000)
        close_end_ns = int(end.timestamp() * 1_000_000_000)
        kept = [bar.ts_event for bar in bars if close_start_ns <= bar.ts_event <= close_end_ns]
        self.assertEqual(len(kept), 24)
        self.assertEqual(kept[0], close_start_ns)
        self.assertEqual(kept[-1], close_end_ns)

        # Filtering those same closes with the open-time end drops the last hour.
        open_end_ns = int((end - step).timestamp() * 1_000_000_000)
        mixed = [bar.ts_event for bar in bars if int(start.timestamp() * 1_000_000_000) <= bar.ts_event <= open_end_ns]
        self.assertEqual(len(mixed), 23)

    def test_gateio_recognizes_a_query_older_than_the_recent_window(self) -> None:
        rejected = RuntimeError(
            "Gate.io API error (HTTP 400) INVALID_PARAM_VALUE: "
            "Candlestick too long ago. Maximum 10000 points recently are allowed",
        )
        self.assertTrue(gateio_history.gateio_candles_too_old(rejected))
        self.assertFalse(gateio_history.gateio_candles_too_old(RuntimeError("HTTP request failed: timeout")))

    def test_gateio_archive_names_each_month_and_the_public_file(self) -> None:
        start = datetime(2024, 12, 19, tzinfo=UTC)
        end = datetime(2025, 2, 1, tzinfo=UTC)
        self.assertEqual(gateio_history.gateio_archive_months(start, end), ["202412", "202501", "202502"])
        self.assertEqual(gateio_history.gateio_archive_months(end, start), [])
        self.assertEqual(
            gateio_history.gateio_archive_url("HYPE_USDT", "1m", "202412"),
            "https://download.gatedata.org/futures_usdt/candlesticks_1m/202412/HYPE_USDT-202412.csv.gz",
        )

    def test_gateio_archive_csv_is_open_high_low_close(self) -> None:
        text = "1734608940,4875,25.384,30.593,14.195,14.467\n"
        self.assertEqual(
            gateio_history.gateio_parse_archive(text),
            [(1_734_608_940_000, "14.467", "30.593", "14.195", "25.384", "4875")],
        )

    def test_bitget_history_request_uses_the_v2_page(self) -> None:
        seen: dict[str, str] = {}

        def fake(url: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> dict[str, object]:
            seen["url"] = url
            return {"code": "00000", "data": [["1", "2", "3", "4", "5", "6", "7"]]}

        with patch.object(bar_history_public_http, "_read_public_json", fake):
            rows = bitget_history._bitget_history_rows("BTCUSDT", "usdt-futures", "1m", ORIGIN, ORIGIN + timedelta(minutes=10))
        self.assertEqual(rows, [["1", "2", "3", "4", "5", "6", "7"]])
        self.assertIn("https://api.bitget.com/api/v2/mix/market/history-candles?", seen["url"])
        self.assertIn("granularity=1m", seen["url"])
        self.assertIn("limit=200", seen["url"])
        self.assertIn("productType=usdt-futures", seen["url"])


class HyperliquidDepthTests(unittest.TestCase):
    def test_a_capped_snapshot_that_starts_late_names_the_limit(self) -> None:
        start = ORIGIN
        earliest = start + timedelta(days=2)
        error = hyperliquid_history.hyperliquid_history_limit(
            returned=5074,
            earliest=earliest,
            start=start,
            step=timedelta(minutes=1),
            instrument_id="BTC-USD-PERP.HYPERLIQUID",
            bar_type="BTC-USD-PERP.HYPERLIQUID-1-MINUTE-LAST-EXTERNAL",
            interval_code="1-MINUTE",
        )
        self.assertIsNotNone(error)
        assert error is not None
        self.assertIn("Hyperliquid 只提供最近约 5074 根 1 分钟 K 线，请缩短区间或改用其他回测交易所。", str(error))
        failure = error.task_failure()
        self.assertEqual(failure.code, DATA_INSUFFICIENT)
        self.assertFalse(failure.retry_safe)
        self.assertEqual(failure.parameters["history_bars"], "5074")
        self.assertEqual(failure.parameters["interval"], "1-MINUTE")
        self.assertEqual(failure.parameters["venue"], "HYPERLIQUID")

    def test_a_short_listing_or_a_covered_window_is_not_the_candle_cap(self) -> None:
        start = ORIGIN
        late = hyperliquid_history.hyperliquid_history_limit(
            returned=100, earliest=start + timedelta(days=3), start=start, step=timedelta(minutes=1),
            instrument_id="BTC-USD-PERP.HYPERLIQUID", bar_type="BTC-1-MINUTE", interval_code="1-MINUTE",
        )
        covered = hyperliquid_history.hyperliquid_history_limit(
            returned=5000, earliest=start, start=start, step=timedelta(minutes=1),
            instrument_id="BTC-USD-PERP.HYPERLIQUID", bar_type="BTC-1-MINUTE", interval_code="1-MINUTE",
        )
        self.assertIsNone(late)
        self.assertIsNone(covered)


KALSHI_BTC = {"ticker": "KXBTCPERP", "asset_class": "Crypto", "status": "active", "contract_size": "0.000100",
              "underlying_multiplier": "1.000000", "tick_size": "0.0001", "fractional_trading_enabled": False}
KALSHI_HOUR_BAR = "BTC-USD-PERP.KALSHI-1-HOUR-LAST-EXTERNAL"


def _kalshi_candle(close: datetime, price: str | None, previous: str = "7.6000", volume: str = "5.00") -> dict:
    prices = {key: price for key in ("open", "high", "low", "close")}
    return {"end_period_ts": int(close.timestamp()), "volume": volume if price else "0.00",
            "price": {**prices, "previous": previous}}


class KalshiDownloadTests(unittest.TestCase):
    def test_candles_are_walked_in_windows_of_4999_steps(self) -> None:
        step = timedelta(minutes=1)
        calls: list[tuple[int, int, bool]] = []

        def fetch(start_ts: int, end_ts: int, include_latest: bool) -> list[dict]:
            calls.append((start_ts, end_ts, include_latest))
            return [{"end_period_ts": ts} for ts in range(start_ts, end_ts + 1, 60)]

        last = ORIGIN + step * 12000
        candles = kalshi_history.kalshi_collect_candles(fetch, ORIGIN, last, step, last + step)
        origin = int(ORIGIN.timestamp())
        self.assertEqual(calls, [(origin, origin + 4999 * 60, True),
                                 (origin + 5000 * 60, origin + 9999 * 60, False),
                                 (origin + 10000 * 60, origin + 12000 * 60, False)])
        self.assertEqual(len(candles), 12001)
        self.assertEqual(len({candle["end_period_ts"] for candle in candles}), 12001)

    def test_a_candle_still_forming_is_dropped(self) -> None:
        step = timedelta(hours=1)
        candles = kalshi_history.kalshi_collect_candles(
            lambda *_: [{"end_period_ts": int((ORIGIN + step * n).timestamp())} for n in (1, 2)],
            ORIGIN, ORIGIN + step * 2, step, ORIGIN + step + step / 2)
        self.assertEqual([candle["end_period_ts"] for candle in candles], [int((ORIGIN + step).timestamp())])

    def test_pull_writes_coin_priced_bars_with_quiet_hours_and_maintenance_filled(self) -> None:
        import tempfile

        from nautilus_trader.persistence.catalog import ParquetDataCatalog

        hour = timedelta(hours=1)
        urls: list[str] = []
        candles = [
            _kalshi_candle(ORIGIN + hour, "7.6000"),
            # ORIGIN + 2h is missing: the exchange was down for maintenance.
            _kalshi_candle(ORIGIN + hour * 3, None, previous="7.6000"),  # no trade that hour
            _kalshi_candle(ORIGIN + hour * 4, "7.7000"),
        ]

        def fake(url: str, body: bytes | None = None, headers: dict | None = None) -> dict:
            urls.append(url)
            if url.endswith("/margin/markets?limit=1000"):
                return {"markets": [KALSHI_BTC]}
            return {"candlesticks": candles, "ticker": "KXBTCPERP"}

        with tempfile.TemporaryDirectory() as directory, patch.object(bar_history_public_http, "_read_public_json", fake):
            path = Path(directory)
            kalshi_history._pull_kalshi_bars(catalog_path=path, instrument_id="BTC-USD-PERP.KALSHI",
                                      bar_type=KALSHI_HOUR_BAR, start=ORIGIN, end=ORIGIN + hour * 4)
            stored = ParquetDataCatalog(str(path))
            bars = stored.bars(bar_types=[KALSHI_HOUR_BAR])
            instrument = stored.instruments()[0]
        self.assertEqual(str(instrument.id), "BTC-USD-PERP.KALSHI")
        self.assertEqual(instrument.multiplier.as_decimal(), Decimal("0.0001"))
        self.assertEqual([bar.ts_event for bar in bars],
                         [int((ORIGIN + hour * n).timestamp() * 1e9) for n in (1, 2, 3, 4)])
        self.assertEqual([str(bar.close) for bar in bars], ["76000", "76000", "76000", "77000"])
        self.assertEqual([str(bar.volume) for bar in bars], ["5", "0", "0", "5"])
        candle_urls = [url for url in urls if "/candlesticks?" in url]
        self.assertIn("https://external-api.kalshi.com/trade-api/v2/margin/markets/KXBTCPERP/candlesticks?", candle_urls[0])
        self.assertIn("period_interval=60", candle_urls[0])
        self.assertIn("include_latest_before_start=true", candle_urls[0])

    def test_a_single_cached_gap_inside_a_file_is_repaired_by_its_own_close(self) -> None:
        # The backtest hands the closed interval of missing close times to the downloader unchanged; a
        # single-bar gap has start == end and lies inside an existing file.
        import tempfile

        from nautilus_trader.model.data import Bar
        from nautilus_trader.persistence.catalog import ParquetDataCatalog

        hour = timedelta(hours=1)
        candles = [_kalshi_candle(ORIGIN + hour * n, price) for n, price in ((1, "7.6000"), (2, "7.6500"),
                                                                          (3, "7.7000"), (4, "7.7500"))]

        def fake(url: str, body: bytes | None = None, headers: dict | None = None) -> dict:
            if url.endswith("/margin/markets?limit=1000"):
                return {"markets": [KALSHI_BTC]}
            return {"candlesticks": candles, "ticker": "KXBTCPERP"}

        hole = ORIGIN + hour * 2
        hole_ns = int(hole.timestamp() * 1e9)
        with tempfile.TemporaryDirectory() as directory, patch.object(bar_history_public_http, "_read_public_json", fake):
            path = Path(directory)
            kalshi_history._pull_kalshi_bars(catalog_path=path, instrument_id="BTC-USD-PERP.KALSHI",
                                      bar_type=KALSHI_HOUR_BAR, start=ORIGIN, end=ORIGIN + hour * 4)
            stored = ParquetDataCatalog(str(path))
            [cached] = stored.get_file_list_from_data_cls(Bar)
            kept = [bar for bar in stored.bars(bar_types=[KALSHI_HOUR_BAR]) if bar.ts_event != hole_ns]
            Path(cached).unlink()
            stored.write_data(kept)
            gaps = bar_history_bars.missing_bar_intervals(path, KALSHI_HOUR_BAR, ORIGIN, ORIGIN + hour * 4)
            self.assertEqual(gaps, [(hole, hole)])

            for first, last in gaps:
                kalshi_history._pull_kalshi_bars(catalog_path=path, instrument_id="BTC-USD-PERP.KALSHI",
                                          bar_type=KALSHI_HOUR_BAR, start=first, end=last)
            bars = ParquetDataCatalog(str(path)).bars(bar_types=[KALSHI_HOUR_BAR])
            files = ParquetDataCatalog(str(path)).get_file_list_from_data_cls(Bar)
            remaining = bar_history_bars.missing_bar_intervals(path, KALSHI_HOUR_BAR, ORIGIN, ORIGIN + hour * 4)
        self.assertEqual(remaining, [])
        self.assertEqual(len(files), 1)
        self.assertEqual([str(bar.close) for bar in bars], ["76000", "76500", "77000", "77500"])

    def test_daily_candles_and_unlisted_markets_are_refused(self) -> None:
        def fake(url: str, body: bytes | None = None, headers: dict | None = None) -> dict:
            return {"markets": [KALSHI_BTC]}

        with patch.object(bar_history_public_http, "_read_public_json", fake):
            with self.assertRaisesRegex(ValueError, "New York midnight"):
                kalshi_history._pull_kalshi_bars(catalog_path=Path("/nonexistent"), instrument_id="BTC-USD-PERP.KALSHI",
                                          bar_type="BTC-USD-PERP.KALSHI-1-DAY-LAST-EXTERNAL",
                                          start=ORIGIN, end=ORIGIN + timedelta(days=2))
            with self.assertRaises(InstrumentNotListedError):
                kalshi_history._pull_kalshi_bars(catalog_path=Path("/nonexistent"), instrument_id="ZZZ-USD-PERP.KALSHI",
                                          bar_type="ZZZ-USD-PERP.KALSHI-1-HOUR-LAST-EXTERNAL",
                                          start=ORIGIN, end=ORIGIN + timedelta(hours=2))


if __name__ == "__main__":
    unittest.main()
