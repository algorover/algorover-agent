"""Market data a venue does not have: the instrument is not listed, or its history starts too late.

Both are about the venue's data, not the user's network (see ``market_data_access``): retrying
the same venue cannot help, the user picks another backtest venue or a shorter period.  The
data is judged from what the download actually returned; no probing request is made.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from algorover_core.runtime_jobs import TaskFailure

INSTRUMENT_NOT_LISTED = "market_instrument_not_listed"
DATA_INSUFFICIENT = "market_data_insufficient"
_TOLERANCE_FLOOR = timedelta(days=1)
_TOLERANCE_BARS = 3


class MarketDataUnavailableError(RuntimeError):
    """The venue cannot supply the requested data; carries the code and parameters the page shows."""

    code = ""

    def __init__(self, message: str, venue: str, instrument_id: str) -> None:
        super().__init__(message)
        self.venue = venue.upper()
        self.instrument_id = instrument_id

    def parameters(self) -> dict[str, str]:
        return {"venue": self.venue, "instrument_id": self.instrument_id}

    def task_failure(self) -> TaskFailure:
        return TaskFailure(self.code, retry_safe=False, parameters=self.parameters())


class InstrumentNotListedError(MarketDataUnavailableError):
    """The venue's instrument list does not contain the instrument."""

    code = INSTRUMENT_NOT_LISTED

    def __init__(self, venue: str, instrument_id: str, message: str | None = None) -> None:
        super().__init__(message or f"Native {venue} adapter did not return {instrument_id}", venue, instrument_id)


class NoBarsReturnedError(RuntimeError):
    """A download window came back with no bars at all."""

    def __init__(self, venue: str, bar_type: str, message: str | None = None) -> None:
        super().__init__(message or f"Native {venue} adapter returned no {bar_type} bars for the requested period")
        self.venue = venue.upper()
        self.bar_type = bar_type


@dataclass(frozen=True)
class HistoryCoverage:
    """The coverage observed for this request, not the exchange's full history; gaps are closed
    ranges of close times."""
    requested_end: datetime
    available_start: datetime | None
    available_end: datetime | None
    missing_intervals: tuple[tuple[datetime, datetime], ...]
    missing_interval_count: int
    suggested_days: int | None = None

    def parameters(self) -> dict[str, Any]:
        values: dict[str, Any] = {
            "requested_end": self.requested_end.isoformat(),
            "available_start": self.available_start.isoformat() if self.available_start else None,
            "available_end": self.available_end.isoformat() if self.available_end else None,
            "missing_intervals": [{"start": start.isoformat(), "end": end.isoformat()}
                                  for start, end in self.missing_intervals],
            "missing_interval_count": str(self.missing_interval_count),
        }
        if self.suggested_days is not None and self.suggested_days > 0:
            values["suggested_days"] = str(self.suggested_days)
        return values


class MarketDataInsufficientError(MarketDataUnavailableError):
    """The history starts after the requested start; ``earliest_bar`` is empty when there is none at all."""

    code = DATA_INSUFFICIENT

    def __init__(self, venue: str, instrument_id: str, bar_type: str, requested_start: datetime,
                 earliest_bar: datetime | None, *, detail: str | None = None,
                 history_bars: int | None = None, interval: str | None = None,
                 coverage: HistoryCoverage | None = None) -> None:
        since = f"starts at {earliest_bar.isoformat()}" if earliest_bar else "has no bars in the period"
        super().__init__(
            detail or f"{venue.upper()} {bar_type} history {since}; requested from {requested_start.isoformat()}",
            venue, instrument_id,
        )
        self.bar_type = bar_type
        self.requested_start = requested_start
        self.earliest_bar = earliest_bar
        self.history_bars = history_bars
        self.interval = interval
        self.coverage = coverage

    def parameters(self) -> dict[str, Any]:
        values: dict[str, Any] = {**super().parameters(), "bar_type": self.bar_type,
                  "requested_start": self.requested_start.isoformat()}
        if self.earliest_bar is not None:
            values["earliest_bar"] = self.earliest_bar.isoformat()
        if self.history_bars is not None:
            values["history_bars"] = str(self.history_bars)
        if self.interval:
            values["interval"] = self.interval
        if self.coverage is not None:
            values.update(self.coverage.parameters())
        return values


@dataclass(frozen=True)
class LeadingShortfall:
    """The first requested bars are missing; ``earliest_bar`` is the first present one, if any."""

    earliest_bar: datetime | None


def leading_shortfall(
    gaps: Sequence[tuple[datetime, datetime]],
    *,
    start: datetime,
    end: datetime,
    step: timedelta,
    floor: timedelta | None = None,
) -> LeadingShortfall | None:
    """Judge ``gaps`` (missing bar runs, first and last missing bar time) of a ``start``..``end`` request.

    Only a gap that begins at the first requested bar and is longer than ``max(3 bars, floor)``
    counts. ``floor`` defaults to one day. A broker passes five days so a weekend or holiday
    at the open is not a late listing. A gap in the middle or at the end does not count.

    The first close of an aligned request is one bar after ``start``, so a gap that
    begins there is still the first bar.
    """
    if not gaps:
        return None
    first_start, first_end = gaps[0]
    if first_start - start > step:
        return None
    if (first_end - first_start) + step <= max(_TOLERANCE_BARS * step, floor if floor is not None else _TOLERANCE_FLOOR):
        return None
    following = first_end + step
    return LeadingShortfall(following if following < end else None)
