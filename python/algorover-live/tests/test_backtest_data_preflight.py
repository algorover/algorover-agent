from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from email.message import Message
import logging
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler

from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.config import StrategyConfig

from algorover.backtesting.backtest import (
    BacktestDataPreparationError,
    BacktestReportError,
    BacktestRequest,
    _download_adapter_options,
    _export_backtest_reports,
    execute_backtest,
)
from algorover_backtest_core import reporting
from algorover.venues.alpaca.history import _alpaca_recent_sip_retry_params
from algorover.venues.binance.history import _binance_request_window
from algorover.venues.bar_history.public_http import _https_proxy_url
from algorover.venues.bar_history.public_http import _read_public_bytes
from algorover.venues.bar_history.public_http import _read_public_json
from algorover.venues.bar_history.bars import bar_step
from algorover.venues.bar_history.bars import missing_bar_intervals
from algorover.venues.market_data_access import market_data_access_error
from algorover.venues.market_data_availability import MarketDataInsufficientError, NoBarsReturnedError
from algorover.venues.market_data_availability import leading_shortfall
from algorover.venues.run_requests import MarketRequest, VenueRequest
from algorover.venues.adapters import AdapterDescriptor
from algorover.strategies.discovery import StrategyDescriptor
from algorover.venues.bar_history import clients as bar_history_clients
from algorover.venues.bitget import history as bitget_history


class _WarmupConfig(StrategyConfig, frozen=True):
    warmup_days: int = 3


class BacktestDataPreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        self.start = datetime(2026, 8, 1, tzinfo=timezone.utc)
        self.end = datetime(2026, 8, 2, tzinfo=timezone.utc)
        self.market = MarketRequest(
            instrument_id="BTC-USDT.OKX",
            bar_type="BTC-USDT.OKX-1-MINUTE-LAST-EXTERNAL",
            venue="OKX",
        )

    def test_fresh_state_root_without_catalog_data_is_fully_missing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "catalog"
            root.mkdir()
            self.assertEqual(missing_bar_intervals(root, self.market.bar_type, self.start, self.end),
                             [(self.start, self.end)])

    def test_aligned_minute_range_is_covered_by_closes_through_the_request_end(self) -> None:
        start = datetime(2026, 10, 28, 8, tzinfo=timezone.utc)
        end = start + timedelta(hours=48)
        step = timedelta(minutes=1)
        closes = [start + step * offset for offset in range(1, 48 * 60 + 1)]
        bar_type = "BTC_USDT-PERP.GATEIO-1-MINUTE-LAST-EXTERNAL"
        self.assertEqual(len(closes), 2880)
        self.assertEqual(closes[0], start + step)
        self.assertEqual(closes[-1], end)
        self.assertEqual(self._gaps(bar_type, start, end, closes), [])

        # The series that stops one minute early is only missing the final close.
        # Refilling must target that close, not the request start.
        self.assertEqual(self._gaps(bar_type, start, end, closes[:-1]), [(end, end)])

    def test_non_aligned_period_uses_canonical_bar_close_boundaries(self) -> None:
        start = datetime(2026, 8, 1, 10, 12, 31, tzinfo=timezone.utc)
        end = datetime(2026, 8, 1, 13, 12, 31, tzinfo=timezone.utc)
        closes = [
            datetime(2026, 8, 1, hour, tzinfo=timezone.utc)
            for hour in (11, 12, 13)
        ]
        bars = [SimpleNamespace(ts_event=int(value.timestamp() * 1_000_000_000)) for value in closes]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "catalog"
            (root / "data").mkdir(parents=True)
            with patch("algorover.venues.bar_history.bars.ParquetDataCatalog") as catalog:
                catalog.return_value.bars.return_value = bars
                self.assertEqual(
                    missing_bar_intervals(
                        root,
                        "ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                        start,
                        end,
                    ),
                    [],
                )

    def _gaps(self, bar_type: str, start: datetime, end: datetime, timestamps: list[datetime]):
        bars = [SimpleNamespace(ts_event=int(value.timestamp() * 1_000_000_000)) for value in timestamps]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "catalog"
            (root / "data").mkdir(parents=True)
            with patch("algorover.venues.bar_history.bars.ParquetDataCatalog") as catalog:
                catalog.return_value.bars.return_value = bars
                return missing_bar_intervals(root, bar_type, start, end)

    def test_epoch_aligned_daily_bars_still_cover_the_request(self) -> None:
        start = datetime(2026, 7, 27, tzinfo=timezone.utc)
        end = datetime(2026, 7, 30, tzinfo=timezone.utc)
        # Close stamps of the three sessions inside [start, end): the bar that
        # opens on July 27 closes on July 28.
        closes = [datetime(2026, 7, day, tzinfo=timezone.utc) for day in (28, 29, 30)]
        bar_type = "HYPEUSDT-PERP.BINANCE-1-DAY-LAST-EXTERNAL"
        gaps = self._gaps(bar_type, start, end, closes)
        self.assertEqual(gaps, [])
        self.assertIsNone(leading_shortfall(gaps, start=start, end=end, step=bar_step(bar_type)))

    def test_empty_warmup_uses_the_phase_of_cached_evaluation_bars(self) -> None:
        start = datetime(2026, 8, 1, tzinfo=timezone.utc)
        bar_type = "ETHUSDT-USDT-FUTURES.BITGET-1-DAY-LAST-EXTERNAL"
        evaluation = [start + timedelta(hours=16), start + timedelta(days=1, hours=16)]
        gaps = self._gaps(bar_type, start - timedelta(days=3, microseconds=1),
                          start - timedelta(microseconds=1), evaluation)
        self.assertEqual(gaps, [(datetime(2026, 7, 29, 16, tzinfo=timezone.utc),
                                 datetime(2026, 7, 31, 16, tzinfo=timezone.utc))])

    def test_bitget_warmup_download_preserves_the_first_and_last_daily_closes(self) -> None:
        from nautilus_trader.model.data import Bar, BarType
        from nautilus_trader.model.instruments import CryptoPerpetual
        from nautilus_trader.model.objects import Price, Quantity
        from nautilus_trader.persistence.catalog import ParquetDataCatalog
        from nautilus_trader.test_kit.providers import TestInstrumentProvider
        from algorover.backtesting import download as catalog_module
        from algorover.venues.adapters import resolve_adapter

        # The network boundary uses fixed public OHLCV; gap computation, the Bitget downloader and real parquet all keep their original path.
        start = datetime(2026, 8, 1, tzinfo=timezone.utc)
        values = CryptoPerpetual.to_dict(TestInstrumentProvider.ethusdt_perp_binance())
        values["id"] = "ETHUSDT-USDT-FUTURES.BITGET"
        instrument = CryptoPerpetual.from_dict(values)
        bar_type = BarType.from_str(f"{instrument.id}-1-DAY-LAST-EXTERNAL")
        price = Price.from_str("2000.00")
        closes = [start - timedelta(days=days) + timedelta(hours=16) for days in (3, 2, 1)]
        rows = [[int((close - timedelta(days=1)).timestamp() * 1000), "2000", "2000", "2000", "2000", "1"]
                for close in closes]
        client = SimpleNamespace(request_instruments=AsyncMock(return_value=[SimpleNamespace(id=instrument.id)]))
        config = SimpleNamespace(api_key=None, api_secret=None, api_passphrase=None,
                                 base_url_http=None, proxy_url=None)
        adapter = resolve_adapter("BITGET")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            catalog = ParquetDataCatalog(str(root / "catalog"))
            bars = []
            for offset in (0, 1):
                ts = int((start + timedelta(days=offset, hours=16)).timestamp()) * 1_000_000_000
                bars.append(Bar(bar_type, price, price, price, price, Quantity.from_str("1.000"), ts, ts))
            catalog.write_data(bars)
            request = BacktestRequest(
                strategy=cast(StrategyDescriptor, cast(object, SimpleNamespace(name="phase", config_cls=_WarmupConfig))),
                markets=(MarketRequest(str(instrument.id), str(bar_type), "BITGET"),),
                venues=(VenueRequest(adapter=adapter),), start=start, end=start + timedelta(days=2),
                parameters={}, catalog_path=root / "catalog", runs_path=root / "runs",
            )
            with (
                patch.object(bar_history_clients, "_client_config", return_value=config),
                patch("algorover.backtesting.backtest._download_adapter_options", return_value={}),
                patch("nautilus_trader.adapters.bitget.factories.get_cached_bitget_http_client", return_value=client),
                patch("nautilus_trader.model.instruments.instruments_from_pyo3", return_value=[instrument]),
                patch.object(bitget_history, "_bitget_history_rows", return_value=rows) as fetch,
                patch("algorover.backtesting.backtest.execute_local_backtest", return_value=("phase", {})),
            ):
                execute_backtest(request)
                initial_requests = fetch.call_count
                actual = [bar.ts_event for bar in catalog.bars(bar_types=[str(bar_type)])
                          if bar.ts_event < int(start.timestamp()) * 1_000_000_000]
                self.assertEqual(actual, [int(close.timestamp()) * 1_000_000_000 for close in closes])
                # A rerun on the cache must not download again or append duplicate timestamps.
                execute_backtest(request)
                self.assertEqual(fetch.call_count, initial_requests)
                self.assertEqual(len(catalog.bars(bar_types=[str(bar_type)])), 5)

    def test_daily_bars_on_the_venue_day_boundary_cover_the_request(self) -> None:
        # Bitget daily bars open at 16:00Z (UTC+8 midnight), not 00:00Z.
        start = datetime(2026, 7, 27, tzinfo=timezone.utc)
        end = datetime(2026, 7, 30, tzinfo=timezone.utc)
        opens = [datetime(2026, 7, day, 16, tzinfo=timezone.utc) for day in (27, 28, 29)]
        bar_type = "HYPEUSDT-USDT-FUTURES.BITGET-1-DAY-LAST-EXTERNAL"
        gaps = self._gaps(bar_type, start, end, opens)
        self.assertEqual(gaps, [])
        self.assertIsNone(leading_shortfall(gaps, start=start, end=end, step=bar_step(bar_type)))

    def test_a_trailing_daily_gap_on_either_day_boundary_is_not_missing_history(self) -> None:
        start = datetime(2026, 7, 27, tzinfo=timezone.utc)
        end = datetime(2026, 7, 30, tzinfo=timezone.utc)
        # Midnight closes sit one day after the session open. 16:00Z is already
        # the close of a UTC+8 day, so those timestamps stay on the venue grid.
        cases = (
            (
                "HYPEUSDT-PERP.BINANCE-1-DAY-LAST-EXTERNAL",
                [datetime(2026, 7, day, tzinfo=timezone.utc) for day in (28, 29)],
                datetime(2026, 7, 30, tzinfo=timezone.utc),
            ),
            (
                "HYPEUSDT-USDT-FUTURES.BITGET-1-DAY-LAST-EXTERNAL",
                [datetime(2026, 7, day, 16, tzinfo=timezone.utc) for day in (27, 28)],
                datetime(2026, 7, 29, 16, tzinfo=timezone.utc),
            ),
        )
        for bar_type, present, missing in cases:
            gaps = self._gaps(bar_type, start, end, present)
            self.assertEqual(gaps, [(missing, missing)])
            self.assertIsNone(leading_shortfall(gaps, start=start, end=end, step=bar_step(bar_type)))

    def test_a_one_bar_open_offset_is_not_missing_history_but_a_late_listing_still_is(self) -> None:
        start = datetime(2026, 7, 1, tzinfo=timezone.utc)
        end = datetime(2026, 7, 30, tzinfo=timezone.utc)
        bar_type = "HYPEUSDT-USDT-FUTURES.BITGET-1-DAY-LAST-EXTERNAL"
        one_bar_late = [datetime(2026, 7, day, 16, tzinfo=timezone.utc) for day in range(2, 30)]
        gaps = self._gaps(bar_type, start, end, one_bar_late)
        self.assertIsNone(leading_shortfall(gaps, start=start, end=end, step=bar_step(bar_type)))

        listed_late = [datetime(2026, 7, day, 16, tzinfo=timezone.utc) for day in range(20, 30)]
        gaps = self._gaps(bar_type, start, end, listed_late)
        shortfall = leading_shortfall(gaps, start=start, end=end, step=bar_step(bar_type))
        self.assertEqual(shortfall.earliest_bar, datetime(2026, 7, 20, 16, tzinfo=timezone.utc))

    def test_no_daily_bars_are_still_reported_as_no_history(self) -> None:
        start = datetime(2026, 7, 1, tzinfo=timezone.utc)
        end = datetime(2026, 7, 30, tzinfo=timezone.utc)
        bar_type = "HYPEUSDT-USDT-FUTURES.BITGET-1-DAY-LAST-EXTERNAL"
        gaps = self._gaps(bar_type, start, end, [])
        shortfall = leading_shortfall(gaps, start=start, end=end, step=bar_step(bar_type))
        self.assertIsNotNone(shortfall)
        self.assertIsNone(shortfall.earliest_bar)
        self.assertEqual(
            gaps,
            [(datetime(2026, 7, 2, tzinfo=timezone.utc), datetime(2026, 7, 30, tzinfo=timezone.utc))],
        )

    def test_a_hole_inside_a_venue_day_boundary_series_stays_missing(self) -> None:
        start = datetime(2026, 7, 27, tzinfo=timezone.utc)
        end = datetime(2026, 7, 30, tzinfo=timezone.utc)
        opens = [datetime(2026, 7, day, 16, tzinfo=timezone.utc) for day in (27, 29)]
        gaps = self._gaps("HYPEUSDT-USDT-FUTURES.BITGET-1-DAY-LAST-EXTERNAL", start, end, opens)
        self.assertEqual(
            gaps,
            [(datetime(2026, 7, 28, 16, tzinfo=timezone.utc), datetime(2026, 7, 28, 16, tzinfo=timezone.utc))],
        )

    def test_binance_request_window_pads_a_native_boundary_before_the_first_close(self) -> None:
        hour_ns = 3_600_000_000_000
        start = datetime(2026, 5, 1, tzinfo=timezone.utc)

        request_start_ms, request_end_ms, first_close_ns, last_close_ns = _binance_request_window(
            start,
            start,
            hour_ns,
        )

        self.assertEqual(request_start_ms, int(start.timestamp() * 1_000) - 7_200_000)
        self.assertEqual(request_end_ms, int(start.timestamp() * 1_000) - 3_600_000)
        self.assertEqual(first_close_ns, int(start.timestamp() * 1_000_000_000))
        self.assertEqual(last_close_ns, first_close_ns)

    def test_a_broker_daily_gap_of_a_long_weekend_passes_but_a_mid_window_listing_does_not(self) -> None:
        """Daily bars: max(5 days, the usual tolerance). Four missing opens are a long weekend; six are not."""
        start = datetime(2026, 7, 1, tzinfo=timezone.utc)
        end = datetime(2026, 7, 31, tzinfo=timezone.utc)
        market = MarketRequest(
            instrument_id="SPY:ARCA.ALPACA",
            bar_type="SPY:ARCA.ALPACA-1-DAY-LAST-EXTERNAL",
            venue="ALPACA",
        )
        venue = VenueRequest(adapter=AdapterDescriptor("ALPACA", "unused", "unused", None, None))
        request = BacktestRequest(
            strategy=cast(StrategyDescriptor, cast(object, SimpleNamespace(name="sample", config_cls=StrategyConfig))),
            markets=(market,), venues=(venue,), start=start, end=end, parameters={},
            catalog_path=Path("catalog"), runs_path=Path("runs"), download=True,
        )
        run = ("run-1", {})
        weekend = (start, start + timedelta(days=3))  # four daily opens, inside the 5-day floor
        answers = iter([[weekend], [weekend], [weekend]])
        with patch("algorover.backtesting.backtest.missing_bar_intervals", side_effect=lambda *a, **k: next(answers)), \
                patch("algorover.backtesting.backtest._download_adapter_options", return_value={}), \
                patch("algorover.backtesting.backtest.pull_data"), \
                patch("algorover.backtesting.backtest.execute_local_backtest", return_value=run):
            self.assertEqual(execute_backtest(request), run)

        listed_late = (start, start + timedelta(days=6))
        answers = iter([[listed_late], [listed_late]])
        with patch("algorover.backtesting.backtest.missing_bar_intervals", side_effect=lambda *a, **k: next(answers)), \
                patch("algorover.backtesting.backtest._download_adapter_options", return_value={}), \
                patch("algorover.backtesting.backtest.pull_data"), \
                patch("algorover.backtesting.backtest.execute_local_backtest", return_value=run), \
                self.assertRaises(BacktestDataPreparationError) as caught:
            execute_backtest(request)
        failure = caught.exception.availability
        self.assertEqual(failure.code, "market_data_insufficient")
        self.assertEqual(failure.parameters()["venue"], "ALPACA")
        self.assertEqual(failure.parameters()["instrument_id"], "SPY:ARCA.ALPACA")
        self.assertEqual(failure.parameters()["bar_type"], market.bar_type)
        self.assertEqual(failure.parameters()["requested_start"], start.isoformat())
        self.assertIn("earliest_bar", failure.parameters())

    def test_native_binance_client_uses_standard_process_https_proxy(self) -> None:
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.example:8080"}, clear=True):
            self.assertEqual(_https_proxy_url(), "http://proxy.example:8080")
        with patch.dict(os.environ, {"https_proxy": "http://lowercase.example:8080"}, clear=True):
            self.assertEqual(_https_proxy_url(), "http://lowercase.example:8080")
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(_https_proxy_url())

    def test_recent_alpaca_sip_403_retries_without_explicit_end(self) -> None:
        now = datetime(2026, 8, 31, 1, 0, tzinfo=timezone.utc)
        error = RuntimeError("Alpaca request failed")
        error.__cause__ = HTTPError("https://data.alpaca.markets", 403, "forbidden", Message(), None)

        self.assertEqual(
            _alpaca_recent_sip_retry_params(
                {"feed": "sip", "start": self.start.isoformat(), "end": now.isoformat()},
                now,
                error,
                now=now,
            ),
            {"feed": "sip", "start": self.start.isoformat()},
        )

    def test_alpaca_sip_retry_does_not_mask_unrelated_403(self) -> None:
        now = datetime(2026, 8, 31, 1, 0, tzinfo=timezone.utc)
        error = RuntimeError("Alpaca request failed")
        error.__cause__ = HTTPError("https://data.alpaca.markets", 403, "forbidden", Message(), None)
        unauthorized = RuntimeError("Alpaca request failed")
        unauthorized.__cause__ = HTTPError(
            "https://data.alpaca.markets", 401, "unauthorized", Message(), None,
        )

        self.assertIsNone(
            _alpaca_recent_sip_retry_params(
                {"feed": "iex", "end": now.isoformat()},
                now,
                error,
                now=now,
            ),
        )
        self.assertIsNone(
            _alpaca_recent_sip_retry_params(
                {"feed": "sip", "end": self.end.isoformat()},
                self.end,
                error,
                now=now,
            ),
        )
        self.assertIsNone(
            _alpaca_recent_sip_retry_params(
                {"feed": "sip", "end": now.isoformat()},
                now,
                unauthorized,
                now=now,
            ),
        )

    def test_automatic_download_failure_identifies_market_and_reason(self) -> None:
        venue = VenueRequest(
            adapter=cast(AdapterDescriptor, cast(object, SimpleNamespace(name="OKX"))),
        )
        request = BacktestRequest(
            strategy=cast(
                StrategyDescriptor,
                cast(object, SimpleNamespace(name="sample", config_cls=StrategyConfig)),
            ),
            markets=(self.market,), venues=(venue,),
            start=self.start, end=self.end, parameters={}, catalog_path=Path("catalog"),
            runs_path=Path("runs"), download=True,
        )
        with patch("algorover.backtesting.backtest.missing_bar_intervals", return_value=[(self.start, self.end)]), \
                patch("algorover.backtesting.backtest._download_adapter_options", return_value={}), \
                patch("algorover.backtesting.backtest.pull_data", side_effect=ValueError("unsupported interval")):
            with self.assertRaisesRegex(
                BacktestDataPreparationError,
                "Automatic market-data preparation failed for BTC-USDT.OKX on OKX: unsupported interval",
            ) as caught:
                execute_backtest(request)
        self.assertIsNone(caught.exception.access)

    def test_unreachable_venue_is_classified_for_the_user(self) -> None:
        venue = VenueRequest(
            adapter=cast(AdapterDescriptor, cast(object, SimpleNamespace(name="OKX"))),
        )
        request = BacktestRequest(
            strategy=cast(
                StrategyDescriptor,
                cast(object, SimpleNamespace(name="sample", config_cls=StrategyConfig)),
            ),
            markets=(self.market,), venues=(venue,),
            start=self.start, end=self.end, parameters={}, catalog_path=Path("catalog"),
            runs_path=Path("runs"), download=True,
        )
        offline = ValueError("Network error: HTTP error occurred: error sending request for url (https://www.okx.com/api/v5)")
        with patch("algorover.backtesting.backtest.missing_bar_intervals", return_value=[(self.start, self.end)]), \
                patch("algorover.backtesting.backtest._download_adapter_options", return_value={}), \
                patch("algorover.backtesting.backtest.pull_data", side_effect=offline):
            with self.assertRaisesRegex(BacktestDataPreparationError, "OKX market data could not be reached; check your network and VPN") as caught:
                execute_backtest(request)
        access = caught.exception.access
        self.assertEqual((access.code, access.venue), ("market_data_network_unreachable", "OKX"))

    def test_report_failure_has_stable_public_code(self) -> None:
        with patch("algorover.backtesting.backtest.export_reports", side_effect=RuntimeError("private report detail")):
            with self.assertRaises(BacktestReportError) as caught:
                _export_backtest_reports(object())
        self.assertEqual(str(caught.exception), "BACKTEST_REPORT_FAILED")
        self.assertEqual(str(caught.exception.__cause__), "private report detail")

    def test_offline_backtest_uses_validated_catalog_without_gap_download(self) -> None:
        venue = VenueRequest(
            adapter=cast(AdapterDescriptor, cast(object, SimpleNamespace(name="OKX"))),
        )
        request = BacktestRequest(
            strategy=cast(StrategyDescriptor, cast(object, SimpleNamespace(name="sample", config_cls=StrategyConfig))),
            markets=(self.market,), venues=(venue,),
            start=self.start, end=self.end, parameters={}, catalog_path=Path("catalog"),
            runs_path=Path("runs"), download=False,
        )
        with patch(
            "algorover.backtesting.backtest.missing_bar_intervals",
            side_effect=AssertionError("offline replay inspected download gaps"),
        ), patch(
            "algorover.backtesting.backtest.pull_data",
            side_effect=AssertionError("offline replay downloaded market data"),
        ), patch(
            "algorover.backtesting.backtest.execute_local_backtest",
            return_value=("run-1", {}),
        ) as execute:
            self.assertEqual(execute_backtest(request), ("run-1", {}))
        execute.assert_called_once()

    def test_execute_backtest_passes_skip_chart_to_report_exporter(self) -> None:
        venue = VenueRequest(
            adapter=cast(AdapterDescriptor, cast(object, SimpleNamespace(name="OKX"))),
        )
        request = BacktestRequest(
            strategy=cast(StrategyDescriptor, cast(object, SimpleNamespace(name="sample", config_cls=StrategyConfig))),
            markets=(self.market,), venues=(venue,),
            start=self.start, end=self.end, parameters={}, catalog_path=Path("catalog"),
            runs_path=Path("runs"), export_artifacts=True, export_chart=False,
        )
        with patch("algorover.backtesting.backtest.missing_bar_intervals", return_value=[]), patch(
            "algorover.backtesting.backtest.execute_local_backtest", return_value=("run-1", {})
        ) as execute, patch("algorover.backtesting.backtest._export_backtest_reports", return_value={}) as export:
            self.assertEqual(execute_backtest(request), ("run-1", {}))
            execute.call_args.kwargs["report_exporter"]("engine", "run-dir", {})
        export.assert_called_once_with("engine", "run-dir", {}, export_chart=False, write_artifacts=True)

    def test_execute_backtest_reports_its_stages_in_order(self) -> None:
        venue = VenueRequest(
            adapter=cast(AdapterDescriptor, cast(object, SimpleNamespace(name="OKX"))),
        )
        reported: list[tuple] = []
        request = BacktestRequest(
            strategy=cast(StrategyDescriptor, cast(object, SimpleNamespace(name="sample", config_cls=StrategyConfig))),
            markets=(self.market,), venues=(venue,),
            start=self.start, end=self.end, parameters={}, catalog_path=Path("catalog"),
            runs_path=Path("runs"), progress=lambda *values: reported.append(values),
        )

        def run(_request, *, run_id, report_exporter):
            report_exporter("engine", "run-dir", {})
            return "run-1", {}

        windows = [(self.start, self.start + timedelta(days=1)), (self.start + timedelta(days=1), self.end)]
        with patch("algorover.backtesting.backtest.missing_bar_intervals", return_value=iter(windows)), \
                patch("algorover.backtesting.backtest.pull_data"), \
                patch("algorover.backtesting.backtest._download_adapter_options", return_value={}), \
                patch("algorover.backtesting.backtest._export_backtest_reports", return_value={}), \
                patch("algorover.backtesting.backtest.execute_local_backtest", side_effect=run):
            execute_backtest(request)
        instrument = self.market.instrument_id
        self.assertEqual(reported, [
            (0, 3, "preparing_data", {"done": 0, "total": 1, "instrument": instrument}),
            (0, 3, "downloading_data", {"done": 0, "total": 2, "instrument": instrument}),
            (0, 3, "downloading_data", {"done": 1, "total": 2, "instrument": instrument}),
            (1, 3, "running_backtest", {}),
            (2, 3, "writing_report", {}),
        ])

    def _download_with_warmup(self, pull: Any) -> Mock:
        """Simulate a download with three days of warmup and record the actual requests for the main range and the warmup gap."""
        venue = VenueRequest(adapter=cast(AdapterDescriptor, cast(object, SimpleNamespace(name="OKX"))))
        request = BacktestRequest(
            strategy=cast(StrategyDescriptor, cast(object, SimpleNamespace(name="sample", config_cls=_WarmupConfig))),
            markets=(self.market,), venues=(venue,), start=self.start, end=self.end,
            parameters={}, catalog_path=Path("catalog"), runs_path=Path("runs"),
        )
        evaluation = iter([[(self.start, self.end)]])

        def gaps(_catalog: Any, _bar_type: str, start: datetime, end: datetime) -> list:
            return [(start, end)] if end < self.start else next(evaluation, [])

        with patch("algorover.backtesting.backtest.missing_bar_intervals", side_effect=gaps), \
                patch("algorover.backtesting.backtest._download_adapter_options", return_value={}), \
                patch("algorover.backtesting.backtest.pull_data", side_effect=pull) as pulled, \
                patch("algorover.backtesting.backtest.execute_local_backtest", return_value=("run-1", {})):
            execute_backtest(request)
        return pulled

    def test_warmup_days_before_the_start_are_downloaded_after_the_period(self) -> None:
        pulled = self._download_with_warmup(None)
        self.assertEqual(
            [(call.kwargs["start"], call.kwargs["end"]) for call in pulled.call_args_list],
            [(self.start, self.end), (self.start - timedelta(days=3, microseconds=1), self.start - timedelta(microseconds=1))],
        )

    def test_warmup_includes_its_first_close_when_evaluation_bars_are_already_cached(self) -> None:
        from nautilus_trader.model.data import Bar, BarType
        from nautilus_trader.model.objects import Price, Quantity
        from nautilus_trader.persistence.catalog import ParquetDataCatalog

        # When the main range already has data, the full three days of warmup must still be filled; the
        # open interval of the gap interface must not drop the first bar.
        bar_type = BarType.from_str(self.market.bar_type)
        timestamp = int(self.start.timestamp()) * 1_000_000_000
        bar = Bar(bar_type, *([Price.from_str("1.00")] * 4), Quantity.from_str("1.000"), timestamp, timestamp)
        with tempfile.TemporaryDirectory() as directory:
            catalog = Path(directory)
            ParquetDataCatalog(str(catalog)).write_data([bar])
            lower = self.start - timedelta(days=3)
            gaps = missing_bar_intervals(catalog, self.market.bar_type,
                                         lower - timedelta(microseconds=1), self.start - timedelta(microseconds=1))
        self.assertEqual(gaps, [(lower, self.start - timedelta(minutes=1))])

    def test_an_unknown_warmup_error_is_not_ignored(self) -> None:
        def pull(**kwargs: Any) -> None:
            if kwargs["end"] < self.start:
                raise ValueError("invalid candle response")

        with self.assertRaises(BacktestDataPreparationError) as caught:
            self._download_with_warmup(pull)
        self.assertIsInstance(caught.exception.__cause__, ValueError)

    def test_a_venue_without_the_warmup_history_still_runs_the_backtest(self) -> None:
        for missing in (
            NoBarsReturnedError("OKX", self.market.bar_type),
            MarketDataInsufficientError("OKX", self.market.instrument_id, self.market.bar_type, self.start, None),
        ):
            def pull(**kwargs: Any) -> None:
                if kwargs["end"] < self.start:
                    raise missing

            with self.subTest(error=type(missing).__name__), \
                    self.assertLogs("algorover.backtesting.backtest", logging.WARNING) as logs:
                self._download_with_warmup(pull)
            self.assertTrue(any("warmup bars unavailable" in line for line in logs.output))

    def test_an_unreachable_venue_during_warmup_still_fails_the_preparation(self) -> None:
        def pull(**kwargs: Any) -> None:
            if kwargs["end"] < self.start:
                raise ValueError("Network error: HTTP error occurred: error sending request for url (https://www.okx.com/api/v5)")

        with self.assertRaises(BacktestDataPreparationError) as caught:
            self._download_with_warmup(pull)
        self.assertEqual(caught.exception.access.code, "market_data_network_unreachable")
        # EP-432: the job failure says which market and window could not be fetched, not only the venue.
        self.assertEqual(caught.exception.access.task_failure().parameters, {
            "venue": "OKX",
            "instrument_id": self.market.instrument_id,
            "bar_type": self.market.bar_type,
            "window_start": (self.start - timedelta(days=3, microseconds=1)).isoformat(),
            "window_end": (self.start - timedelta(microseconds=1)).isoformat(),
            "window_kind": "warmup",
            "error_type": "ValueError",
        })

    def test_an_unclassified_failure_names_the_market_window_and_http_status(self) -> None:
        # EP-398: these failures used to leave only backtest_data_preparation_failed, with no market or reason.
        history = {
            "instrument_id": self.market.instrument_id, "bar_type": self.market.bar_type,
            "window_start": self.start.isoformat(), "window_end": self.end.isoformat(), "window_kind": "history",
        }

        def refused() -> HTTPError:
            return HTTPError("https://fapi.asterdex.com/fapi/v3/klines", 403, "Forbidden", Message(), None)

        def wrapped() -> None:
            raise RuntimeError("venue request failed") from refused()

        def failed_while_handling() -> None:
            # A later error raised inside a handler is not the earlier answer (Alpaca's SIP retry).
            try:
                raise refused()
            except HTTPError:
                raise KeyError("open")

        def raise_refused() -> None:
            raise refused()

        def raise_key_error() -> None:
            raise KeyError("open")

        for fail, extra in (
            (raise_refused, {"error_type": "HTTPError", "http_status": "403"}),
            (wrapped, {"error_type": "RuntimeError", "http_status": "403"}),
            (failed_while_handling, {"error_type": "KeyError"}),
            (raise_key_error, {"error_type": "KeyError"}),
        ):
            with self.subTest(fail=fail.__name__), self.assertRaises(BacktestDataPreparationError) as caught:
                self._download_with_warmup(lambda **kwargs: fail())
            prepared = caught.exception
            # The code stays generic: no new classification, only what failed and how.
            self.assertIsNone(prepared.access)
            self.assertIsNone(prepared.availability)
            self.assertEqual(prepared.context, {"venue": "OKX", **history, **extra})

    def test_report_export_without_chart_keeps_machine_readable_artifacts(self) -> None:
        trader = SimpleNamespace(
            generate_order_fills_report=Mock(return_value=reporting.pd.DataFrame()),
            generate_fills_report=Mock(return_value=reporting.pd.DataFrame()),
            generate_positions_report=Mock(return_value=reporting.pd.DataFrame()),
        )
        engine = cast(BacktestEngine, cast(object, SimpleNamespace(trader=trader)))
        market_frame = reporting.pd.DataFrame({
            "timestamp": [reporting.pd.Timestamp(self.start)],
            "close": [100.0],
        })
        series = reporting.pd.DataFrame({
            "timestamp": [reporting.pd.Timestamp(self.start)],
            "close": [100.0],
            "equity": [10_000.0],
            "realized_pnl": [0.0],
            "unrealized_pnl": [0.0],
        })
        series.attrs["positions"] = {}  # the mocked replay ends flat, like the empty positions report
        with tempfile.TemporaryDirectory() as temporary, patch.object(
            reporting, "_load_market", return_value=(market_frame, 1.0)
        ), patch.object(
            reporting, "_build_timeseries", return_value=series
        ), patch.object(
            reporting, "_aggregate_timeseries", return_value=series
        ), patch.object(reporting, "_export_chart") as chart:
            run = Path(temporary)
            metrics = reporting.export_reports(
                engine,
                run,
                {"return_pct": 1.0},
                catalog_path=Path("catalog"),
                bar_types=[self.market.bar_type],
                start=self.start,
                end=self.end,
                starting_balance=10_000.0,
                export_chart=False,
            )
            chart.assert_not_called()
            self.assertEqual(metrics["return_pct"], 0.0)
            self.assertEqual(metrics["max_drawdown_pct"], 0.0)
            self.assertEqual(
                {path.name for path in run.iterdir()},
                {
                    "fills.csv",
                    "positions.csv",
                    "metrics.json",
                    "timeseries.json",
                    "market_timeseries.json",
                    "trade_report.json",
                },
            )

    def test_report_export_rejects_insolvent_equity_before_success_artifacts(self) -> None:
        trader = SimpleNamespace(
            generate_order_fills_report=Mock(return_value=reporting.pd.DataFrame()),
            generate_fills_report=Mock(return_value=reporting.pd.DataFrame()),
            generate_positions_report=Mock(return_value=reporting.pd.DataFrame()),
        )
        engine = cast(BacktestEngine, cast(object, SimpleNamespace(trader=trader)))
        market_frame = reporting.pd.DataFrame({
            "timestamp": [reporting.pd.Timestamp(self.start)],
            "close": [100.0],
        })
        series = reporting.pd.DataFrame({
            "timestamp": [reporting.pd.Timestamp(self.start)],
            "close": [100.0],
            "equity": [-1.0],
            "realized_pnl": [-10_001.0],
            "unrealized_pnl": [0.0],
        })
        series.attrs["positions"] = {}  # the mocked replay ends flat, like the empty positions report
        with tempfile.TemporaryDirectory() as temporary, patch.object(
            reporting, "_load_market", return_value=(market_frame, 1.0)
        ), patch.object(
            reporting, "_build_timeseries", return_value=series
        ), patch.object(
            reporting, "_aggregate_timeseries", return_value=series
        ):
            run = Path(temporary)
            with self.assertRaisesRegex(RuntimeError, "require equity above zero"):
                reporting.export_reports(
                    engine,
                    run,
                    {},
                    catalog_path=Path("catalog"),
                    bar_types=[self.market.bar_type],
                    start=self.start,
                    end=self.end,
                    starting_balance=10_000.0,
                    export_chart=False,
                )
            self.assertEqual(list(run.iterdir()), [])

    def test_metric_reconciliation_without_artifacts_writes_no_report_files(self) -> None:
        trader = SimpleNamespace(
            generate_order_fills_report=Mock(return_value=reporting.pd.DataFrame()),
            generate_fills_report=Mock(return_value=reporting.pd.DataFrame()),
            generate_positions_report=Mock(return_value=reporting.pd.DataFrame()),
        )
        engine = cast(BacktestEngine, cast(object, SimpleNamespace(trader=trader)))
        market_frame = reporting.pd.DataFrame({
            "timestamp": [reporting.pd.Timestamp(self.start)],
            "close": [100.0],
        })
        series = reporting.pd.DataFrame({
            "timestamp": [reporting.pd.Timestamp(self.start)],
            "close": [100.0],
            "equity": [10_500.0],
            "realized_pnl": [500.0],
            "unrealized_pnl": [0.0],
        })
        series.attrs["positions"] = {}  # the mocked replay ends flat, like the empty positions report
        with tempfile.TemporaryDirectory() as temporary, patch.object(
            reporting, "_load_market", return_value=(market_frame, 1.0)
        ), patch.object(
            reporting, "_build_timeseries", return_value=series
        ), patch.object(
            reporting, "_aggregate_timeseries", return_value=series
        ):
            run = Path(temporary)
            metrics = reporting.export_reports(
                engine,
                run,
                {},
                catalog_path=Path("catalog"),
                bar_types=[self.market.bar_type],
                start=self.start,
                end=self.end,
                starting_balance=10_000.0,
                write_artifacts=False,
            )
            self.assertEqual(metrics["return_pct"], 5.0)
            self.assertEqual(list(run.iterdir()), [])

    def test_market_timeseries_marks_an_open_position_to_market(self) -> None:
        bars = reporting.pd.DataFrame({
            "timestamp": [reporting.pd.Timestamp(self.start), reporting.pd.Timestamp(self.start + timedelta(hours=1))],
            "close": [100.0, 200.0],
        })
        fills = reporting.pd.DataFrame([{
            "position_id": "P-1", "order_side": "BUY", "last_qty": "1", "last_px": "100",
            "commission": "1 USDT", "ts_event": reporting.pd.Timestamp(self.start),
        }])

        series = reporting._build_timeseries(
            bars,
            fills,
            starting_balance=1_000.0,
            multiplier=1.0,
        )

        self.assertEqual(series["equity"].tolist(), [999.0, 1_099.0])

    def test_market_timeseries_accounts_for_a_partial_close(self) -> None:
        times = [reporting.pd.Timestamp(self.start + timedelta(hours=index)) for index in range(3)]
        bars = reporting.pd.DataFrame({"timestamp": times, "close": [100.0, 120.0, 130.0]})
        fills = reporting.pd.DataFrame([
            {"position_id": "P-1", "order_side": "BUY", "last_qty": "2", "last_px": "100", "commission": "0 USDT", "ts_event": times[0]},
            {"position_id": "P-1", "order_side": "SELL", "last_qty": "1", "last_px": "120", "commission": "0 USDT", "ts_event": times[1]},
        ])

        series = reporting._build_timeseries(
            bars,
            fills,
            starting_balance=1_000.0,
            multiplier=1.0,
        )

        self.assertEqual(series["equity"].tolist(), [1_000.0, 1_040.0, 1_050.0])

    def test_alpaca_cash_account_type_is_not_forwarded_to_data_config(self) -> None:
        venue = VenueRequest(
            adapter=AdapterDescriptor(
                "ALPACA",
                "nautilus_trader.adapters.alpaca.config:AlpacaDataClientConfig",
                "unused",
                None,
                None,
            ),
            adapter_options={"feed": "iex"},
            account_type="CASH",
        )

        self.assertEqual(_download_adapter_options(venue), {"feed": "iex"})

    def test_binance_futures_account_type_is_forwarded_to_data_config(self) -> None:
        venue = VenueRequest(
            adapter=AdapterDescriptor(
                "BINANCE",
                "nautilus_trader.adapters.binance.config:BinanceDataClientConfig",
                "unused",
                None,
                None,
            ),
            adapter_options={"environment": "LIVE"},
            account_type="USDT_FUTURES",
        )

        self.assertEqual(
            _download_adapter_options(venue),
            {"environment": "LIVE", "account_type": "USDT_FUTURES"},
        )

    def test_generic_margin_account_type_is_not_forwarded_to_data_config(self) -> None:
        venue = VenueRequest(
            adapter=AdapterDescriptor(
                "BINANCE",
                "nautilus_trader.adapters.binance.config:BinanceDataClientConfig",
                "unused",
                None,
                None,
            ),
            account_type="margin",
        )

        self.assertEqual(_download_adapter_options(venue), {})

    def _run_binance_pull(self, *, cached: bool) -> tuple[Mock, Mock, Mock, Mock, Mock]:
        from nautilus_trader.adapters.binance.common.enums import BinanceAccountType
        from algorover.venues.binance.history import _pull_binance_bars

        instrument_id = "ETHUSDT-PERP.BINANCE"
        bar_type = f"{instrument_id}-1-HOUR-LAST-EXTERNAL"
        instrument = Mock()
        existing_bar = SimpleNamespace(ts_event=int(self.start.timestamp() * 1_000_000_000))
        catalog = Mock()
        catalog.instruments.return_value = [instrument] if cached else []
        catalog.filter_files.return_value = []
        catalog.bars.return_value = [existing_bar]
        provider = Mock()
        provider.initialize = AsyncMock()
        provider.find.return_value = instrument
        provider_cls = Mock(return_value=provider)
        market = Mock()
        market.request_binance_bars = AsyncMock(return_value=[])
        config = SimpleNamespace(
            account_type=BinanceAccountType.USDT_FUTURES,
            environment=None,
            api_key=None,
            api_secret=None,
            key_type=None,
            base_url_http=None,
            us=False,
            proxy_url=None,
            instrument_provider=None,
        )

        with patch("algorover.venues.bar_history.clients._client_config", return_value=config), \
                patch("algorover.venues.binance.history.ParquetDataCatalog", return_value=catalog), \
                patch("nautilus_trader.adapters.binance.factories.get_cached_binance_http_client", return_value=Mock()), \
                patch("nautilus_trader.adapters.binance.futures.providers.BinanceFuturesInstrumentProvider", provider_cls), \
                patch("nautilus_trader.adapters.binance.futures.http.market.BinanceFuturesMarketHttpAPI", return_value=market):
            asyncio.run(_pull_binance_bars(
                catalog_path=Path("catalog"),
                adapter=cast(AdapterDescriptor, cast(object, SimpleNamespace())),
                instrument_id=instrument_id,
                bar_type=bar_type,
                start=self.start,
                end=self.end,
                adapter_options={},
            ))

        return provider_cls, provider, market, catalog, instrument

    def test_binance_bar_pull_reuses_cached_instrument_without_exchange_info(self) -> None:
        provider_cls, provider, market, catalog, instrument = self._run_binance_pull(cached=True)

        provider_cls.assert_not_called()
        provider.initialize.assert_not_awaited()
        market.request_binance_bars.assert_awaited_once()
        catalog.write_data.assert_called_once_with([instrument])

    def test_binance_bar_pull_loads_exchange_info_without_cached_instrument(self) -> None:
        provider_cls, provider, _market, catalog, instrument = self._run_binance_pull(cached=False)

        provider_cls.assert_called_once()
        provider.initialize.assert_awaited_once()
        provider.find.assert_called_once()
        catalog.write_data.assert_called_once_with([instrument])


class PublicBarProxyTests(unittest.TestCase):
    """Bybit, Bitget and Hyperliquid klines must follow the account proxy, not only HTTPS_PROXY."""

    PROXY = "http://user:s3cret@10.9.8.7:9"

    def environment(self) -> dict[str, str]:
        return {
            "ALGOROVER_PROXY_URL": self.PROXY,
            "ALGOROVER_PROXY_MODE": "",
            "ALGOROVER_SYSTEM_PROXY_URL": "",
            "https_proxy": "",
            "HTTPS_PROXY": "",
            "http_proxy": "",
            "HTTP_PROXY": "",
        }

    def test_public_json_uses_the_account_proxy_and_keeps_it_out_of_errors(self) -> None:
        opener = Mock()
        opener.open.side_effect = URLError(f"tunnel connection failed via {self.PROXY}")
        handler = logging.Handler()
        handler.emit = lambda record: captured.append(record.getMessage())  # type: ignore[method-assign]
        captured: list[str] = []
        logger = logging.getLogger("algorover.backtesting.download")
        logger.addHandler(handler)
        try:
            with patch.dict(os.environ, self.environment(), clear=False), \
                    patch("urllib.request.ProxyHandler", wraps=ProxyHandler) as proxy_handler, \
                    patch("urllib.request.build_opener", return_value=opener) as build_opener, \
                    patch("algorover.venues.bar_history.public_http.time.sleep"), \
                    self.assertRaises(URLError) as caught:
                _read_public_json("https://api.bybit.com/v5/market/kline?symbol=BTCUSDT")
        finally:
            logger.removeHandler(handler)
        proxy_handler.assert_called_once_with({"http": self.PROXY, "https": self.PROXY})
        build_opener.assert_called_once()
        self.assertEqual(opener.open.call_count, 4)  # a tunnel without an answer is tried again (EP-432)
        handler = build_opener.call_args.args[0]
        self.assertIsInstance(handler, ProxyHandler)
        self.assertEqual(handler.proxies["http"], self.PROXY)
        self.assertEqual(handler.proxies["https"], self.PROXY)
        self.assertNotIn(self.PROXY, str(caught.exception))
        self.assertNotIn("s3cret", str(caught.exception))
        self.assertNotIn(self.PROXY, "\n".join(captured))
        self.assertNotIn("s3cret", "\n".join(captured))
        access = market_data_access_error("BYBIT", caught.exception)
        self.assertEqual(access.code, "market_data_network_unreachable")
        self.assertNotIn(self.PROXY, str(access))
        self.assertNotIn("s3cret", str(access))

    def test_a_restricted_public_response_stays_access_restricted(self) -> None:
        opener = Mock()
        opener.open.side_effect = HTTPError(
            "https://api.bybit.com/v5/market/kline", 451, "Unavailable For Legal Reasons", Message(), None,
        )
        with patch.dict(os.environ, self.environment(), clear=False), \
                patch("urllib.request.build_opener", return_value=opener), \
                self.assertRaises(HTTPError) as caught:
            _read_public_json("https://api.bybit.com/v5/market/kline")
        opener.open.assert_called_once()
        access = market_data_access_error("BYBIT", caught.exception)
        self.assertEqual(access.code, "market_data_access_restricted")
        self.assertNotIn(self.PROXY, str(caught.exception))

    def test_bitget_instrument_client_is_offered_the_account_proxy(self) -> None:
        from algorover.backtesting import download as catalog_module

        seen: dict[str, object] = {}

        def factory(**kwargs: object) -> Mock:
            seen.update(kwargs)
            if "proxy_url" in kwargs:
                raise TypeError("get_cached_bitget_http_client() got an unexpected keyword argument 'proxy_url'")
            raise RuntimeError("stop-after-client")

        config = SimpleNamespace(
            api_key=None, api_secret=None, api_passphrase=None, base_url_http=None, proxy_url=None,
        )
        with patch.dict(os.environ, self.environment(), clear=False), \
                patch.object(bar_history_clients, "_client_config", return_value=config), \
                patch("nautilus_trader.adapters.bitget.factories.get_cached_bitget_http_client", factory), \
                self.assertRaises(RuntimeError) as caught:
            asyncio.run(bitget_history._pull_bitget_bars(
                catalog_path=Path("catalog"),
                adapter=cast(AdapterDescriptor, cast(object, SimpleNamespace(name="BITGET"))),
                instrument_id="BTCUSDT-USDT-FUTURES.BITGET",
                bar_type="BTCUSDT-USDT-FUTURES.BITGET-1-HOUR-LAST-EXTERNAL",
                start=datetime(2026, 8, 1, tzinfo=timezone.utc),
                end=datetime(2026, 8, 2, tzinfo=timezone.utc),
                adapter_options={},
            ))
        self.assertEqual(seen.get("proxy_url"), self.PROXY)
        self.assertNotIn(self.PROXY, str(caught.exception))
        self.assertNotIn("s3cret", str(caught.exception))


class HttpsProxyTests(unittest.TestCase):
    """A TLS-only proxy, as the AlgoRover proxy is: urllib alone resets it, whatever the URL's scheme says."""

    def fixtures(self, *, status: int = 200, connect_status: int = 200) -> tuple[Any, Any]:
        from support.tls_proxy import ForwardProxy, HttpsTarget, trusting_context

        target = HttpsTarget(status=status)
        proxy = ForwardProxy(tls=True, target_port=target.port, connect_status=connect_status)
        self.addCleanup(target.close)
        self.addCleanup(proxy.close)
        for patcher in (patch("nautilus_trader.adapters._urllib_proxy._default_context", return_value=trusting_context()),
                        patch.dict(os.environ, {"ALGOROVER_PROXY_URL": f"https://user:secret@localhost:{proxy.port}"})):
            patcher.start()
            self.addCleanup(patcher.stop)
        return proxy, target

    def test_public_reads_go_through_the_tunnel(self) -> None:
        proxy, target = self.fixtures()
        self.assertEqual(_read_public_json("https://localhost/v5/market/kline?symbol=BTCUSDT"), {"ok": True})
        self.assertEqual(_read_public_bytes("https://localhost/archive.csv.gz"), b'{"ok": true}')
        self.assertEqual(proxy.connects, ["localhost:443", "localhost:443"])
        self.assertEqual(proxy.authorizations, ["user:secret", "user:secret"])
        self.assertIn(b"GET /v5/market/kline?symbol=BTCUSDT HTTP/1.1", target.requests[0])

    def test_a_venue_refusal_is_still_an_http_error(self) -> None:
        self.fixtures(status=451)
        with self.assertRaises(HTTPError) as caught:
            _read_public_json("https://localhost/v5/market/kline")
        self.assertEqual(caught.exception.code, 451)

    def test_a_refused_tunnel_is_a_url_error_without_the_proxy_credentials(self) -> None:
        self.fixtures(connect_status=403)
        with patch("algorover.venues.bar_history.public_http.time.sleep"), self.assertRaises(URLError) as caught:
            _read_public_json("https://localhost/v5/market/kline")
        self.assertNotIn("secret", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
