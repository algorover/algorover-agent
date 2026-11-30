"""A venue that lacks the data fails the backtest with the real reason (PRD 4.5, AC-05)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast
import tempfile
import unittest
from unittest.mock import patch

from nautilus_trader.config import StrategyConfig

from algorover.venues.market_data_availability import InstrumentNotListedError, NoBarsReturnedError
from algorover_core.runtime_jobs import TaskContext, TaskFailure

from algorover.backtesting.backtest import BacktestDataPreparationError, BacktestRequest, execute_backtest
from algorover.venues.run_requests import MarketRequest, VenueRequest
from algorover.venues.adapters import AdapterDescriptor
from algorover.strategies.discovery import StrategyDescriptor
from algorover.task import __main__ as task

START = datetime(2026, 8, 1, tzinfo=timezone.utc)
END = datetime(2026, 8, 31, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)


def _request(venue: str = "HYPERLIQUID") -> BacktestRequest:
    market = MarketRequest(instrument_id=f"BTC-USD-PERP.{venue}", bar_type=f"BTC-USD-PERP.{venue}-1-HOUR-LAST-EXTERNAL",
                           venue=venue)
    return BacktestRequest(
        strategy=cast(StrategyDescriptor, cast(object, SimpleNamespace(name="sample", config_cls=StrategyConfig))),
        markets=(market,), venues=(VenueRequest(adapter=cast(AdapterDescriptor, cast(object, SimpleNamespace(name=venue)))),),
        start=START, end=END, parameters={}, catalog_path=Path("catalog"), runs_path=Path("runs"), download=True,
    )


class MarketDataUnavailableTests(unittest.TestCase):
    def prepare(self, request: BacktestRequest, *, windows, gaps_after, pull=None) -> BacktestDataPreparationError:
        """Run the data preparation with ``windows`` missing before and ``gaps_after`` missing after the download."""
        answers = iter([windows, gaps_after, gaps_after])
        with patch("algorover.backtesting.backtest.missing_bar_intervals", side_effect=lambda *a, **k: next(answers)), \
                patch("algorover.backtesting.backtest._download_adapter_options", return_value={}), \
                patch("algorover.backtesting.backtest.pull_data", side_effect=pull), \
                patch("algorover.backtesting.backtest.execute_local_backtest", return_value=("run-1", {})), \
                self.assertRaises(BacktestDataPreparationError) as caught:
            execute_backtest(request)
        return caught.exception

    def test_a_long_leading_gap_after_the_download_names_the_earliest_bar(self) -> None:
        earliest = START + timedelta(days=12)
        error = self.prepare(_request(), windows=[(START, END)], gaps_after=[(START, earliest - HOUR)])
        failure = error.availability
        self.assertEqual(failure.code, "market_data_insufficient")
        self.assertEqual(failure.earliest_bar, earliest)
        self.assertEqual(failure.requested_start, START)
        self.assertIsNone(error.access)

    def test_a_first_window_without_any_bar_is_insufficient_not_a_generic_failure(self) -> None:
        error = self.prepare(
            _request(), windows=[(START, END)], gaps_after=[(START, END)],
            pull=NoBarsReturnedError("HYPERLIQUID", "BTC-1-HOUR"),
        )
        self.assertEqual(error.availability.code, "market_data_insufficient")
        self.assertIsNone(error.availability.earliest_bar)

    def test_an_instrument_the_venue_does_not_list_has_its_own_reason(self) -> None:
        error = self.prepare(
            _request("OKX"), windows=[(START, END)], gaps_after=[],
            pull=InstrumentNotListedError("OKX", "BTC-USD-PERP.OKX", "Native OKX client did not return BTC-USD-PERP.OKX"),
        )
        self.assertEqual(error.availability.code, "market_instrument_not_listed")
        self.assertEqual(error.availability.parameters(), {"venue": "OKX", "instrument_id": "BTC-USD-PERP.OKX"})

    def test_gaps_inside_or_after_the_period_and_short_gaps_do_not_fail(self) -> None:
        run = ("run-1", {})
        for gaps in ([], [(START, START + timedelta(hours=10))], [(START + timedelta(days=5), START + timedelta(days=9))],
                     [(END - timedelta(days=3), END - HOUR)]):
            answers = iter([[(START, END)], gaps])
            with self.subTest(gaps=gaps), \
                    patch("algorover.backtesting.backtest.missing_bar_intervals", side_effect=lambda *a, **k: next(answers)), \
                    patch("algorover.backtesting.backtest._download_adapter_options", return_value={}), \
                    patch("algorover.backtesting.backtest.pull_data"), \
                    patch("algorover.backtesting.backtest.execute_local_backtest", return_value=run):
                self.assertEqual(execute_backtest(_request()), run)

    def test_an_empty_trailing_window_does_not_reject_a_covered_series(self) -> None:
        trailing = (END - timedelta(days=1), END - HOUR)
        answers = iter([[trailing], [trailing], [trailing]])
        run = ("run-1", {})
        with patch("algorover.backtesting.backtest.missing_bar_intervals", side_effect=lambda *a, **k: next(answers)), \
                patch("algorover.backtesting.backtest._download_adapter_options", return_value={}), \
                patch("algorover.backtesting.backtest.pull_data", side_effect=NoBarsReturnedError("BITGET", "B")), \
                patch("algorover.backtesting.backtest.execute_local_backtest", return_value=run):
            self.assertEqual(execute_backtest(_request("BITGET")), run)

    def test_a_broker_weekend_at_the_start_is_not_missing_history(self) -> None:
        """A cash session is closed over a weekend; that leading hole is not a late listing."""
        weekend = (START, START + timedelta(days=2))
        answers = iter([[weekend], [weekend], [weekend]])
        run = ("run-1", {})
        with patch("algorover.backtesting.backtest.missing_bar_intervals", side_effect=lambda *a, **k: next(answers)), \
                patch("algorover.backtesting.backtest._download_adapter_options", return_value={}), \
                patch("algorover.backtesting.backtest.pull_data"), \
                patch("algorover.backtesting.backtest.execute_local_backtest", return_value=run):
            self.assertEqual(execute_backtest(_request("ALPACA")), run)

    def test_a_broker_whose_history_starts_mid_window_is_insufficient(self) -> None:
        earliest = START + timedelta(days=12)
        error = self.prepare(
            _request("ALPACA"), windows=[(START, END)], gaps_after=[(START, earliest - HOUR)],
        )
        failure = error.availability
        self.assertEqual(failure.code, "market_data_insufficient")
        self.assertEqual(failure.parameters()["venue"], "ALPACA")
        self.assertEqual(failure.parameters()["instrument_id"], "BTC-USD-PERP.ALPACA")
        self.assertEqual(failure.parameters()["bar_type"], "BTC-USD-PERP.ALPACA-1-HOUR-LAST-EXTERNAL")
        self.assertEqual(failure.parameters()["requested_start"], START.isoformat())
        self.assertEqual(failure.parameters()["earliest_bar"], earliest.isoformat())
        self.assertIsNone(error.access)

    def test_an_empty_broker_window_uses_the_same_code_as_any_other_venue(self) -> None:
        alpaca = self.prepare(
            _request("ALPACA"), windows=[(START, END)], gaps_after=[(START, END)],
            pull=NoBarsReturnedError("ALPACA", "B"),
        )
        other = self.prepare(
            _request("OKX"), windows=[(START, END)], gaps_after=[(START, END)],
            pull=NoBarsReturnedError("OKX", "B"),
        )
        self.assertEqual(getattr(alpaca.availability, "code", None), getattr(other.availability, "code", None))
        self.assertEqual(getattr(alpaca.availability, "code", None), "market_data_insufficient")
        self.assertIsNone(alpaca.availability.earliest_bar)
        self.assertIsNone(other.availability.earliest_bar)

    def test_a_crypto_venue_still_rejects_a_multi_day_leading_gap(self) -> None:
        earliest = START + timedelta(days=3)
        error = self.prepare(_request("OKX"), windows=[(START, END)], gaps_after=[(START, earliest - HOUR)])
        self.assertEqual(error.availability.code, "market_data_insufficient")
        self.assertEqual(error.availability.earliest_bar, earliest)

    def test_the_task_reports_the_codes_with_their_parameters(self) -> None:
        earliest = START + timedelta(days=12)
        error = self.prepare(_request(), windows=[(START, END)], gaps_after=[(START, earliest - HOUR)])
        arguments = {"strategy": "sample", "preset": "default", "venue": "BINANCE", "start": START.isoformat(),
                     "end": END.isoformat(), "workspace_plan": None, "resolved_market": None}
        with tempfile.TemporaryDirectory() as temporary, \
                patch("algorover.identity.facade.authorize_backtest"), \
                patch("algorover.application.cli.run_backtest", side_effect=error), \
                self.assertRaises(TaskFailure) as raised:
            task.backtest(arguments, TaskContext(Path(temporary)))
        self.assertEqual((raised.exception.code, raised.exception.retry_safe), ("market_data_insufficient", False))
        self.assertEqual(raised.exception.parameters["earliest_bar"], earliest.isoformat())
        self.assertEqual(raised.exception.parameters["venue"], "HYPERLIQUID")


if __name__ == "__main__":
    unittest.main()
