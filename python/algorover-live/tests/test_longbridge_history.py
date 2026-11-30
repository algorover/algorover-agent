"""Longbridge history pagination for the dedicated backtest downloader."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from datetime import timezone
import unittest

from algorover.venues.longbridge import history as longbridge_history


UTC = timezone.utc


class _Candle:
    def __init__(self, timestamp: datetime) -> None:
        self.timestamp = timestamp


class LongbridgeHistoryTests(unittest.TestCase):
    def test_native_symbol_splits_us_and_hk_ids(self) -> None:
        self.assertEqual(longbridge_history.native_symbol("SPY.US.LONGBRIDGE"), "SPY.US")
        self.assertEqual(longbridge_history.native_symbol("700.HK.LONGBRIDGE"), "700.HK")

    def test_normalized_candlestick_clamps_inverted_low(self) -> None:
        candle = longbridge_history.normalized_candlestick(
            {"timestamp": "t", "open": "10", "high": "11", "low": "12", "close": "10.5", "volume": "1"},
        )
        self.assertEqual(candle.low, "10")
        self.assertEqual(candle.high, "12")
        self.assertEqual(candle.open, "10")
        self.assertEqual(candle.close, "10.5")


class LongbridgeHistoryAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_pages_backward_until_start_and_returns_oldest_first(self) -> None:
        start = datetime(2026, 11, 3, 14, 30, tzinfo=UTC)
        end = datetime(2026, 11, 3, 14, 35, tzinfo=UTC)
        times = [start + timedelta(minutes=offset) for offset in range(6)]
        calls: list[datetime] = []

        async def fetch(_symbol: str, _period: str, *, count: int, end: datetime) -> list[_Candle]:
            calls.append(end)
            chosen = [stamp for stamp in times if stamp <= end]
            return [_Candle(stamp) for stamp in reversed(chosen[-count:])]

        rows = await longbridge_history.history_candlesticks(
            fetch=fetch, symbol="SPY.US", period="Min_1", start=start, end=end, page_limit=2,
        )
        self.assertEqual([row.timestamp for row in rows], times)
        self.assertGreaterEqual(len(calls), 3)

    async def test_an_empty_first_page_is_no_history(self) -> None:
        async def fetch(_symbol: str, _period: str, *, count: int, end: datetime) -> list[_Candle]:
            return []

        rows = await longbridge_history.history_candlesticks(
            fetch=fetch, symbol="SPY.US", period="Min_1",
            start=datetime(2026, 11, 3, tzinfo=UTC), end=datetime(2026, 11, 4, tzinfo=UTC),
        )
        self.assertEqual(rows, [])


if __name__ == "__main__":
    unittest.main()
