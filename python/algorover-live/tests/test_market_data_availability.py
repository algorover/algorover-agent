from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from algorover.venues.market_data_availability import (
    DATA_INSUFFICIENT,
    INSTRUMENT_NOT_LISTED,
    InstrumentNotListedError,
    MarketDataInsufficientError,
    NoBarsReturnedError,
    leading_shortfall,
)

UTC = timezone.utc
START = datetime(2026, 1, 1, tzinfo=UTC)
END = datetime(2026, 2, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)


def _at(days: float) -> datetime:
    return START + timedelta(days=days)


class LeadingShortfallTests(unittest.TestCase):
    def judge(self, gaps, step=HOUR):
        return leading_shortfall(gaps, start=START, end=END, step=step)

    def test_no_gap_is_fine(self) -> None:
        self.assertIsNone(self.judge([]))

    def test_a_long_leading_gap_reports_the_first_present_bar(self) -> None:
        shortfall = self.judge([(START, _at(10) - HOUR)])
        self.assertEqual(shortfall.earliest_bar, _at(10))

    def test_a_gap_that_covers_everything_has_no_earliest_bar(self) -> None:
        self.assertIsNone(self.judge([(START, END - HOUR)]).earliest_bar)
        self.assertIsNone(self.judge([(START, END)]).earliest_bar)  # no catalog: the whole request is missing

    def test_the_tolerance_is_one_day_for_short_bars_and_three_bars_for_long_ones(self) -> None:
        self.assertIsNone(self.judge([(START, START + timedelta(hours=22))]))        # 23 hourly bars
        self.assertIsNotNone(self.judge([(START, START + timedelta(hours=24))]))     # 25 hourly bars, over a day
        four_hours = timedelta(hours=4)
        self.assertIsNone(self.judge([(START, START + 2 * four_hours)], four_hours))   # 3 bars
        day = timedelta(days=1)
        self.assertIsNone(self.judge([(START, START + 2 * day)], day))                 # 3 daily bars
        self.assertIsNotNone(self.judge([(START, START + 3 * day)], day))              # 4 daily bars

    def test_gaps_in_the_middle_or_at_the_end_do_not_count(self) -> None:
        self.assertIsNone(self.judge([(_at(5), _at(15))]))
        self.assertIsNone(self.judge([(_at(20), END - HOUR)]))

    def test_a_gap_on_the_first_close_is_still_leading(self) -> None:
        # An aligned request's first close is one bar after ``start``.
        shortfall = self.judge([(START + HOUR, _at(10))])
        self.assertEqual(shortfall.earliest_bar, _at(10) + HOUR)

    def test_only_the_first_gap_is_judged(self) -> None:
        self.assertIsNone(self.judge([(START, START + HOUR), (_at(5), _at(15))]))


class ErrorTests(unittest.TestCase):
    def test_not_listed_keeps_the_existing_message_and_maps_to_a_code(self) -> None:
        error = InstrumentNotListedError("okx", "X-USDT-SWAP.OKX", "Native OKX client did not return X-USDT-SWAP.OKX")
        self.assertIsInstance(error, RuntimeError)
        self.assertEqual(str(error), "Native OKX client did not return X-USDT-SWAP.OKX")
        failure = error.task_failure()
        self.assertEqual((failure.code, failure.retry_safe), (INSTRUMENT_NOT_LISTED, False))
        self.assertEqual(failure.parameters, {"venue": "OKX", "instrument_id": "X-USDT-SWAP.OKX"})

    def test_insufficient_names_the_venue_instrument_bar_type_and_dates(self) -> None:
        earliest = _at(10)
        error = MarketDataInsufficientError("hyperliquid", "BTC-USD-PERP.HYPERLIQUID", "BTC-1-MINUTE", START, earliest)
        failure = error.task_failure()
        self.assertEqual(failure.code, DATA_INSUFFICIENT)
        self.assertEqual(failure.parameters, {
            "venue": "HYPERLIQUID", "instrument_id": "BTC-USD-PERP.HYPERLIQUID", "bar_type": "BTC-1-MINUTE",
            "requested_start": START.isoformat(), "earliest_bar": earliest.isoformat()})
        self.assertIn(earliest.isoformat(), str(error))

    def test_insufficient_without_any_bar_omits_the_earliest_date(self) -> None:
        parameters = MarketDataInsufficientError("OKX", "A", "B", START, None).task_failure().parameters
        self.assertNotIn("earliest_bar", parameters)

    def test_no_bars_keeps_the_existing_message(self) -> None:
        self.assertEqual(str(NoBarsReturnedError("Gate.io", "B")),
                         "Native Gate.io adapter returned no B bars for the requested period")
        self.assertIsInstance(NoBarsReturnedError("X", "B"), RuntimeError)


if __name__ == "__main__":
    unittest.main()
