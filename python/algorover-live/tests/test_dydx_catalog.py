"""dYdX public market data download: initialization, time boundaries and failures must be observable."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from nautilus_trader.model.data import Bar
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from algorover.venues.dydx.history import _pull_dydx_bars, _request_dydx_bars
from algorover.backtesting.download import pull_data
from algorover.venues.market_data_availability import InstrumentNotListedError

START = datetime(2026, 10, 14, tzinfo=timezone.utc)
INSTRUMENT = "ETH-USD-PERP.DYDX"
BAR_TYPE = f"{INSTRUMENT}-1-HOUR-LAST-EXTERNAL"


class DydxCatalogTests(unittest.TestCase):
    def test_existing_single_bar_uses_close_time_even_when_init_is_later(self):
        # In an old catalog ts_init may differ from the close time, so it cannot be queried by start/end.
        stamp = int(START.timestamp() * 1_000_000_000)
        with tempfile.TemporaryDirectory() as directory:
            catalog = ParquetDataCatalog(directory)
            bar = Bar.from_dict({
                "type": "Bar", "bar_type": BAR_TYPE,
                "open": "100.0", "high": "101.0", "low": "99.0", "close": "100.0",
                "volume": "1.0", "ts_event": stamp, "ts_init": stamp + 3_600_000_000_000,
            })
            catalog.write_data([bar])
            client = Mock()
            client.fetch_and_cache_instruments = AsyncMock()
            client.get_instrument.return_value = SimpleNamespace(id=INSTRUMENT)
            client.request_bars = AsyncMock()
            config = SimpleNamespace(environment=None, base_url_http=None, proxy_url=None)
            with patch("algorover.venues.bar_history.clients._client_config", return_value=config), \
                 patch("algorover.venues.dydx.history.ParquetDataCatalog", return_value=catalog), \
                 patch.object(catalog, "write_data") as write_data, \
                 patch("algorover.venues.dydx.history.instruments_from_pyo3", return_value=[]), \
                 patch("nautilus_trader.adapters.dydx.factories.get_cached_dydx_http_client", return_value=client):
                asyncio.run(_pull_dydx_bars(
                    catalog_path=Path(directory), adapter=SimpleNamespace(name="DYDX"),
                    instrument_id=INSTRUMENT, bar_type=BAR_TYPE, start=START, end=START,
                    adapter_options={},
                ))
            client.request_bars.assert_not_awaited()
            write_data.assert_called_once_with([])

    def run_pull(self, *, count=1, error=None, init_error=None, missing=False, timeout=False, unknown=False, init_timeout=False, failures=None):
        client = Mock()
        async def initialize():
            if init_timeout:
                await asyncio.Event().wait()
            if init_error:
                raise init_error
        client.fetch_and_cache_instruments = AsyncMock(side_effect=initialize)
        client.get_instrument.return_value = None if unknown else SimpleNamespace(id=INSTRUMENT)
        written = []
        calls = []

        async def request(**kwargs):
            client.fetch_and_cache_instruments.assert_awaited_once()
            calls.append(kwargs)
            if failures and len(calls) in failures:
                raise failures[len(calls)]
            if timeout:
                await asyncio.Event().wait()
            if error:
                raise error
            first = kwargs["start"] + timedelta(hours=1)
            last = kwargs["end"]
            bars = []
            while first <= last + timedelta(microseconds=1):
                bars.append(SimpleNamespace(ts_event=int(first.timestamp() * 1e9)))
                first += timedelta(hours=1)
            # The public API returns newest first and may repeat rows; what is written to disk must be ordered and deduplicated.
            return [] if missing else list(reversed(bars)) + bars[:1]

        client.request_bars = AsyncMock(side_effect=request)
        catalog = Mock()
        catalog.bars.return_value = []
        catalog.write_data.side_effect = lambda data: written.extend(data)
        config = SimpleNamespace(environment=None, base_url_http=None, proxy_url="http://proxy.example:8080")
        fake_bar = Mock()
        fake_bar.from_pyo3_list.side_effect = lambda bars: bars
        fake_bar.to_dict.side_effect = lambda bar: {"ts_event": bar.ts_event, "ts_init": 0}
        fake_bar.from_dict.side_effect = lambda values: SimpleNamespace(**values)
        factory = Mock(return_value=client)
        with patch("algorover.venues.bar_history.clients._client_config", return_value=config), \
             patch("algorover.venues.dydx.history.ParquetDataCatalog", return_value=catalog), \
             patch("algorover.venues.bar_history.bars.missing_close_intervals", return_value=[(START, START + timedelta(hours=count-1))]) as gaps, \
             patch("algorover.venues.dydx.history.write_bars", side_effect=lambda _catalog, _bar_type, data: written.extend(data)), \
             patch("algorover.venues.dydx.history.instruments_from_pyo3", return_value=[SimpleNamespace(id=INSTRUMENT)]), \
             patch("algorover.venues.dydx.history.Bar", fake_bar), \
             patch("algorover.venues.dydx.history.asyncio.sleep", new_callable=AsyncMock) as sleep, \
             patch("algorover.venues.dydx.history.DYDX_REQUEST_TIMEOUT_SECONDS", 0.01 if timeout or init_timeout else 60), \
             patch("nautilus_trader.adapters.dydx.factories.get_cached_dydx_http_client", factory):
            asyncio.run(_pull_dydx_bars(
                catalog_path=Path("catalog"), adapter=SimpleNamespace(name="DYDX"),
                instrument_id=INSTRUMENT, bar_type=BAR_TYPE, start=START,
                end=START + timedelta(hours=count-1), adapter_options={},
            ))
        if count > 1:
            gaps.assert_called_once_with(Path("catalog"), BAR_TYPE, START,
                                         START + timedelta(hours=count-1, microseconds=1))
        first_ns = int(START.timestamp() * 1_000_000_000)
        last_ns = int((START + timedelta(hours=count - 1)).timestamp() * 1_000_000_000)
        catalog.bars.assert_called_once_with(
            bar_types=[BAR_TYPE], where=f"ts_event >= {first_ns} AND ts_event <= {last_ns}",
        )
        return factory, client, calls, written, sleep

    def test_initializes_native_cache_and_requests_single_bar(self):
        factory, client, calls, written, _ = self.run_pull()
        self.assertEqual(factory.call_args.kwargs["proxy_url"], "http://proxy.example:8080")
        client.get_instrument.assert_called_once_with("ETH-USD-PERP")
        self.assertEqual(calls[0]["start"], START - timedelta(hours=1))
        self.assertEqual(calls[0]["end"], START - timedelta(microseconds=1))
        self.assertTrue(calls[0]["timestamp_on_close"])
        self.assertEqual(written[-1].ts_init, int(START.timestamp() * 1e9))

    def test_pages_are_bounded_sorted_and_without_gaps_or_duplicates(self):
        _, _, calls, written, sleep = self.run_pull(count=205)
        self.assertEqual(len(calls), 3)
        bars = written[1:]
        self.assertEqual([b.ts_event for b in bars], [int((START + timedelta(hours=i)).timestamp() * 1e9) for i in range(205)])
        self.assertTrue(all(call["limit"] <= 100 for call in calls))
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [1.2, 1.2])

    def test_rate_limited_middle_page_retries_without_gaps_or_duplicates(self):
        _, _, calls, written, sleep = self.run_pull(
            count=205, failures={2: ValueError('dYdX API error 429: {"code": 429}')},
        )
        self.assertEqual(calls[1], calls[2])
        self.assertEqual([b.ts_event for b in written[1:]],
                         [int((START + timedelta(hours=i)).timestamp() * 1e9) for i in range(205)])
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [1.2, 15, 1.2])

    def test_initialization_failure_is_returned(self):
        with self.assertRaisesRegex(RuntimeError, "instrument service unavailable"):
            self.run_pull(init_error=RuntimeError("instrument service unavailable"))

    def test_unknown_instrument_fails_before_requesting_bars(self):
        with self.assertRaisesRegex(InstrumentNotListedError, "did not return ETH-USD-PERP.DYDX"):
            self.run_pull(unknown=True)

    def test_initialization_timeout_finishes(self):
        with self.assertRaises(TimeoutError):
            self.run_pull(init_timeout=True)

    def test_bar_failure_is_returned(self):
        with self.assertRaisesRegex(RuntimeError, "candles HTTP 503"):
            self.run_pull(error=RuntimeError("candles HTTP 503"))

    def test_empty_page_is_failure(self):
        with self.assertRaisesRegex(RuntimeError, "missing.*bars"):
            self.run_pull(missing=True)

    def test_timeout_finishes_instead_of_waiting_for_callback(self):
        with self.assertRaises(TimeoutError):
            self.run_pull(timeout=True)

    def test_dispatch_uses_direct_dydx_path(self):
        with patch("algorover.venues.dydx.history._pull_dydx_bars", new_callable=AsyncMock) as direct, \
             patch("algorover.backtesting.download.BacktestNode") as node, \
             patch.object(Path, "mkdir"):
            pull_data(catalog_path=Path("catalog"), adapter=SimpleNamespace(name="DYDX"),
                      instrument_id=INSTRUMENT, data_type="bars", bar_type=BAR_TYPE,
                      start=START, end=START, adapter_options={})
        direct.assert_awaited_once()
        node.assert_not_called()


class DydxRateLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_exhausted_429_reraises_original(self):
        failure = ValueError('dYdX API error 429: {"code": 429}')
        client = SimpleNamespace(request_bars=AsyncMock(side_effect=failure))
        with patch("algorover.venues.dydx.history.asyncio.sleep", new_callable=AsyncMock) as sleep:
            with self.assertRaises(ValueError) as raised:
                await _request_dydx_bars(client)
        self.assertIs(raised.exception, failure)
        self.assertEqual(client.request_bars.await_count, 4)
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [15, 30, 60])

    async def test_other_errors_are_not_retried(self):
        for failure in (ValueError('dYdX API error 503: 429'),
                        ValueError('other error with 429'), RuntimeError('429')):
            with self.subTest(error=str(failure)):
                client = SimpleNamespace(request_bars=AsyncMock(side_effect=failure))
                with patch("algorover.venues.dydx.history.asyncio.sleep", new_callable=AsyncMock) as sleep:
                    with self.assertRaises(type(failure)) as raised:
                        await _request_dydx_bars(client)
                self.assertIs(raised.exception, failure)
                client.request_bars.assert_awaited_once()
                sleep.assert_not_awaited()

    async def test_cancel_interrupts_retry_wait(self):
        client = SimpleNamespace(request_bars=AsyncMock(side_effect=ValueError('dYdX API error 429: limited')))
        waiting = asyncio.Event()
        async def wait_forever(_delay):
            waiting.set()
            await asyncio.Event().wait()
        with patch("algorover.venues.dydx.history.asyncio.sleep", side_effect=wait_forever):
            task = asyncio.create_task(_request_dydx_bars(client))
            await asyncio.wait_for(waiting.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        client.request_bars.assert_awaited_once()

    async def test_page_deadline_covers_retry_backoff(self):
        client = SimpleNamespace(request_bars=AsyncMock(side_effect=ValueError('dYdX API error 429: limited')))
        with patch("algorover.venues.dydx.history.DYDX_PAGE_TIMEOUT_SECONDS", 0.01):
            with self.assertRaises(TimeoutError):
                await _request_dydx_bars(client)
        client.request_bars.assert_awaited_once()
