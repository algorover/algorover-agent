"""EP-399: real isolated Parquet coverage, the suggested window and the error path, no network."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from nautilus_trader.model.data import Bar
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from algorover.backtesting.coverage import observed_coverage, MAX_REPORTED_GAPS
from algorover.backtesting import backtest
from algorover.venues.market_data_availability import MarketDataInsufficientError, NoBarsReturnedError
from test_market_data_unavailable import _request

START = datetime(2026, 8, 13, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
TYPE = 'BTC-USD-PERP.KALSHI-1-HOUR-LAST-EXTERNAL'


class HistoryCoverageTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)
        self.catalog = ParquetDataCatalog(str(self.path))

    def write(self, hours, *, late=False, kind=TYPE):
        bars = []
        for hour in hours:
            timestamp = int((START + hour*HOUR).timestamp()) * 1_000_000_000
            bars.append(Bar.from_dict(dict(type='Bar', bar_type=kind, open='1.0', high='1.0', low='1.0', close='1.0',
                                          volume='1.0', ts_event=timestamp,
                                          ts_init=timestamp+(86400_000_000_000 if late else 0))))
        if bars:self.catalog.write_data(bars)

    def test_late_start_preserves_utc_range_and_suggests_only_complete_days(self):
        self.write(range(24*60+1,24*90+1), late=True)
        end = START+timedelta(days=90)
        coverage = observed_coverage(self.path, TYPE, START, end)
        self.assertEqual((coverage.available_start,coverage.available_end), (START+timedelta(days=60)+HOUR,end))
        self.assertEqual(coverage.missing_intervals, ((START+HOUR,START+timedelta(days=60)),))
        self.assertEqual(coverage.suggested_days,30)
        error = MarketDataInsufficientError('KALSHI','BTC-USD-PERP.KALSHI',TYPE,START,coverage.available_start,coverage=coverage)
        failure = error.task_failure()
        self.assertEqual((failure.code,failure.retry_safe),('market_data_insufficient',False))
        self.assertEqual(failure.parameters['requested_end'],end.isoformat())
        self.assertEqual(failure.parameters['suggested_days'],'30')
        self.assertEqual(json.loads(json.dumps(failure.parameters))['missing_intervals'][0]['end'],(START+timedelta(days=60)).isoformat())

    def test_middle_gap_limits_recommendation_to_the_contiguous_suffix(self):
        self.write(list(range(25,49))+list(range(73,121)))
        result = observed_coverage(self.path,TYPE,START,START+HOUR*120)
        self.assertEqual(result.suggested_days,2)
        self.assertEqual(result.missing_interval_count,2)
        self.assertEqual(result.available_start,START+HOUR*25)

    def test_tail_gap_does_not_recommend_a_window_ending_after_data(self):
        self.write(range(25,120))
        result = observed_coverage(self.path,TYPE,START,START+HOUR*120)
        self.assertIsNone(result.suggested_days)
        self.assertEqual(result.available_end,START+HOUR*119)

    def test_no_data_and_subday_history_have_no_whole_day_suggestion(self):
        result = observed_coverage(self.path,TYPE,START,START+HOUR*72)
        self.assertIsNone(result.available_start)
        self.assertIsNone(result.available_end)
        self.assertIsNone(result.suggested_days)
        self.assertEqual(result.missing_intervals,((START+HOUR,START+HOUR*72),))
        self.write(range(61,73))
        self.assertIsNone(observed_coverage(self.path,TYPE,START,START+HOUR*72).suggested_days)

    def test_gap_payload_is_bounded_and_keeps_total_count(self):
        self.write(range(2,81,2))
        result = observed_coverage(self.path,TYPE,START,START+HOUR*80)
        self.assertEqual(len(result.missing_intervals),MAX_REPORTED_GAPS)
        self.assertEqual(result.missing_interval_count,40)
        self.assertIsNone(result.suggested_days)

    def test_other_instrument_and_outside_window_cannot_create_coverage(self):
        self.write(range(1,73),kind=TYPE.replace('BTC','ETH'))
        self.write([-100,200])
        result = observed_coverage(self.path,TYPE,START,START+HOUR*72)
        self.assertIsNone(result.available_start)
        self.assertIsNone(result.suggested_days)

    def test_partial_final_bar_and_nonzero_series_phase_are_respected(self):
        # This series closes at half past every hour; it must not be forced onto the hour, which would create false gaps.
        self.write([hour+0.5 for hour in range(24,72)])
        result = observed_coverage(self.path,TYPE,START,START+HOUR*72)
        self.assertEqual(result.available_end,START+HOUR*71.5)
        self.assertEqual(result.suggested_days,2)

    def test_wrong_interval_is_not_mistaken_for_the_requested_series(self):
        self.write(range(1,73),kind=TYPE.replace('1-HOUR','2-HOUR'))
        result = observed_coverage(self.path,TYPE,START,START+HOUR*72)
        self.assertIsNone(result.available_start)
        self.assertIsNone(result.suggested_days)

    def test_successful_download_and_zero_new_data_paths_both_carry_details(self):
        self.write(range(24*60+1,24*90+1))
        request=replace(_request('KALSHI'),start=START,end=START+timedelta(days=90),catalog_path=self.path)
        for error in (None,NoBarsReturnedError('KALSHI',TYPE)):
            with self.subTest(error=error),patch.object(backtest,'_download_adapter_options',return_value={}),patch.object(backtest,'pull_data',side_effect=error),self.assertRaises(backtest.BacktestDataPreparationError) as caught:
                backtest.execute_backtest(request)
            failure=caught.exception.availability.task_failure()
            self.assertEqual(failure.code,'market_data_insufficient')
            self.assertEqual(failure.parameters['suggested_days'],'30')
            self.assertIn('available_end',failure.parameters)

    def test_network_and_generic_errors_are_not_relabelled_as_shortage(self):
        request=replace(_request('KALSHI'),start=START,end=START+HOUR*72,catalog_path=self.path)
        for error in (ConnectionError('offline'),RuntimeError('invalid response')):
            with self.subTest(error=error),patch.object(backtest,'_download_adapter_options',return_value={}),patch.object(backtest,'pull_data',side_effect=error),self.assertRaises(backtest.BacktestDataPreparationError) as caught:
                backtest.execute_backtest(request)
            self.assertIsNone(caught.exception.availability)

    def test_coverage_read_failure_keeps_the_original_shortage(self):
        self.write([25])
        request=replace(_request('KALSHI'),start=START,end=START+HOUR*72,catalog_path=self.path)
        error=MarketDataInsufficientError('KALSHI','BTC-USD-PERP.KALSHI',TYPE,START,START+HOUR*25)
        with patch('algorover.backtesting.coverage.observed_coverage',side_effect=RuntimeError('catalog unreadable')), \
             self.assertLogs('algorover.backtesting.backtest','WARNING'):
            self.assertIs(backtest._coverage_details(error,request.markets[0],request),error)
        self.assertIsNone(error.coverage)
        self.assertEqual(error.task_failure().code,'market_data_insufficient')
