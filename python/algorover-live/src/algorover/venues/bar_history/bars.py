"""Bars of a history download: steps and alignment, gaps, OHLCV rows to Nautilus bars, backward paging."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from datetime import timezone
from decimal import Decimal
from pathlib import Path
from collections.abc import Callable, Iterable
from typing import Any
from nautilus_trader.model.data import Bar
from nautilus_trader.model.data import BarType
from nautilus_trader.persistence.catalog import ParquetDataCatalog


UTC = timezone.utc


def _interval_code(bar_type: BarType) -> str:
    from nautilus_trader.model.enums import bar_aggregation_to_str

    return f"{bar_type.spec.step}-{bar_aggregation_to_str(bar_type.spec.aggregation)}"


def _require_external_last(bar_type: BarType, venue: str) -> None:
    from nautilus_trader.model.enums import PriceType

    if bar_type.is_internally_aggregated() or not bar_type.spec.is_time_aggregated():
        raise ValueError(f"{venue} historical bars must be time-aggregated EXTERNAL bars, not {bar_type}")
    if bar_type.spec.price_type != PriceType.LAST:
        raise ValueError(f"{venue} historical bars only support the LAST price, not {bar_type}")


def collect_backward_pages(
    start: datetime,
    end: datetime,
    *,
    page_size: int,
    max_window: timedelta | None,
    fetch: Callable[[datetime, datetime], list[Any]],
    stamp: Callable[[Any], datetime],
) -> list[Any]:
    """Concatenate a venue's newest-first pages into one oldest-first series.

    ``fetch(window_start, window_end)`` returns the latest page whose timestamps
    fall in that window. ``page_size`` is the venue's maximum (Bybit 1000,
    Bitget 200). ``max_window`` splits requests a venue rejects when start and
    end are too far apart (Bitget history candles: 90 days). Duplicate
    timestamps across pages are dropped.
    """
    if page_size <= 0:
        raise ValueError("page_size must be positive")
    if end < start:
        return []
    collected: list[tuple[int, Any]] = []
    cursor_end = end
    for _step in range(100_000):
        if cursor_end < start:
            break
        window_start = start if max_window is None else max(start, cursor_end - max_window)
        page = [item for item in fetch(window_start, cursor_end) if window_start <= stamp(item) <= cursor_end]
        if not page:
            if window_start <= start:
                break
            cursor_end = _pagination_cursor(window_start, cursor_end)
            continue
        page.sort(key=stamp)
        oldest = stamp(page[0])
        for item in page:
            collected.append((int(stamp(item).timestamp() * 1000), item))
        exhausted = len(page) < page_size or oldest <= window_start
        if exhausted and window_start <= start:
            break
        # Overlap the boundary bar. Bitget treats ``endTime`` as the last candle
        # close, so moving it back by one millisecond skips the previous open.
        # The duplicate boundary is removed when the pages are merged.
        if exhausted:
            cursor_end = _pagination_cursor(window_start, cursor_end)
        elif oldest >= cursor_end:
            raise RuntimeError("historical bar pagination cursor did not advance")
        else:
            cursor_end = oldest
    else:
        raise RuntimeError("historical bar pagination did not finish")
    chosen: dict[int, Any] = {}
    for stamp_ms, item in collected:
        chosen.setdefault(stamp_ms, item)
    return [chosen[stamp_ms] for stamp_ms in sorted(chosen)]


def _pagination_cursor(moment: datetime, current_end: datetime) -> datetime:
    nxt = moment - timedelta(milliseconds=1)
    if nxt >= current_end:
        raise RuntimeError("historical bar pagination cursor did not advance")
    return nxt


def _bars_from_ohlcv(
    instrument: Any,
    bar_type: BarType,
    rows: list[tuple[Any, Any, Any, Any, Any, Any]],
) -> list[Bar]:
    """Build close-stamped external bars quantized to the instrument precision."""
    from nautilus_trader.model.objects import Price
    from nautilus_trader.model.objects import Quantity

    step_ns = int(bar_type.spec.timedelta.total_seconds() * 1_000_000_000)
    price_precision = int(instrument.price_precision)
    size_precision = int(instrument.size_precision)

    def fit(value: Any, precision: int) -> Decimal:
        return Decimal(f"{Decimal(str(value)):.{precision}f}")

    bars: list[Bar] = []
    for open_ms, open_, high, low, close, volume in rows:
        quantity = fit(volume, size_precision)
        size = Quantity.zero(size_precision) if quantity == 0 else Quantity(quantity, size_precision)
        close_ns = int(open_ms) * 1_000_000 + step_ns
        bars.append(Bar(
            bar_type=bar_type,
            open=Price(fit(open_, price_precision), price_precision),
            high=Price(fit(high, price_precision), price_precision),
            low=Price(fit(low, price_precision), price_precision),
            close=Price(fit(close, price_precision), price_precision),
            volume=size,
            ts_event=close_ns,
            ts_init=close_ns,
        ))
    return bars


def bar_step(bar_type: str) -> timedelta | None:
    """The bar period of a time-aggregated bar type; ``None`` for tick, volume and value bars."""
    spec = BarType.from_str(bar_type).spec
    return spec.timedelta if spec.is_time_aggregated() else None


def _series_phase_ns(timestamps: Iterable[int], step_ns: int) -> int:
    """Close-time offset of a bar series, in ``[0, step_ns)``.

    Time bars are not required to close on the Unix epoch. Bitget daily bars fall
    at 16:00Z, which is midnight in UTC+8. An empty series stays on the epoch grid.
    """
    counts: dict[int, int] = {}
    for timestamp in timestamps:
        phase = timestamp % step_ns
        counts[phase] = counts.get(phase, 0) + 1
    # Equal counts keep the earlier offset, so an epoch-aligned series stays put.
    return max(counts, key=lambda phase: (counts[phase], -phase)) if counts else 0


def _aligned_bar_bounds(start_ns: int, end_ns: int, step_ns: int, phase_ns: int) -> tuple[int, int]:
    """First and last close at ``phase_ns`` inside ``(start_ns, end_ns]``.

    External bars are stamped at their close. ``[start, end)`` is covered by the
    bar that contains ``start`` through the bar that closes at or before ``end``.
    """
    remainder = (start_ns - phase_ns) % step_ns
    first_ns = start_ns + step_ns if remainder == 0 else start_ns + (step_ns - remainder)
    end_remainder = (end_ns - phase_ns) % step_ns
    last_ns = end_ns if end_remainder == 0 else end_ns - end_remainder
    return first_ns, last_ns


def missing_bar_intervals(
    catalog_path: Path,
    bar_type: str,
    start: datetime,
    end: datetime,
) -> list[tuple[datetime, datetime]]:
    # A Nautilus parquet catalog is rooted at ``catalog_path`` and stores its
    # datasets below ``data``.  The state root itself may already exist even on
    # a fresh installation, so treating that directory as a usable catalog
    # only defers the failure to ParquetDataCatalog with an opaque exception.
    if not catalog_path.exists() or not (catalog_path / "data").is_dir():
        return [(start, end)]
    parsed_bar_type = BarType.from_str(bar_type)
    if parsed_bar_type.spec.is_time_aggregated():
        interval = parsed_bar_type.spec.timedelta
        step_ns = int(interval.total_seconds() * 1_000_000_000)
        start_ns = int(start.timestamp() * 1_000_000_000)
        end_ns = int(end.timestamp() * 1_000_000_000)
        catalog = ParquetDataCatalog(str(catalog_path))
        # One bar before the request still reveals the venue phase. The close
        # that lands on ``end`` belongs to the request and must stay visible.
        available = catalog.bars(bar_types=[bar_type])
        observed = [
            bar.ts_event
            for bar in available
            if start_ns - step_ns <= bar.ts_event <= end_ns
        ]
        # When the warmup window has no data yet, infer the phase from the cached evaluation range
        # of the same series, instead of falling back to UTC midnight.
        phase_ns = _series_phase_ns(observed if observed else (bar.ts_event for bar in available), step_ns)
        del available  # the gap scan only needs timestamps; release the Bar objects of the whole catalog query early
        first_ns, last_ns = _aligned_bar_bounds(start_ns, end_ns, step_ns, phase_ns)
        if first_ns > last_ns:
            return []
        present = {timestamp for timestamp in observed if first_ns <= timestamp <= last_ns}
        cursor_ns = first_ns
        gaps: list[tuple[datetime, datetime]] = []
        gap_start_ns: int | None = None
        while cursor_ns <= last_ns:
            if cursor_ns not in present and gap_start_ns is None:
                gap_start_ns = cursor_ns
            elif cursor_ns in present and gap_start_ns is not None:
                gaps.append(
                    (
                        datetime.fromtimestamp(gap_start_ns / 1_000_000_000, tz=UTC),
                        datetime.fromtimestamp((cursor_ns - step_ns) / 1_000_000_000, tz=UTC),
                    ),
                )
                gap_start_ns = None
            cursor_ns += step_ns
        if gap_start_ns is not None:
            gaps.append(
                (
                    datetime.fromtimestamp(gap_start_ns / 1_000_000_000, tz=UTC),
                    datetime.fromtimestamp(last_ns / 1_000_000_000, tz=UTC),
                ),
            )
        return gaps

    catalog = ParquetDataCatalog(str(catalog_path))
    intervals = catalog.get_missing_intervals_for_request(
        start=int(start.timestamp() * 1_000_000_000),
        end=int(end.timestamp() * 1_000_000_000),
        data_cls=Bar,
        identifier=bar_type,
    )
    return [
        (
            datetime.fromtimestamp(interval_start / 1_000_000_000, tz=UTC),
            datetime.fromtimestamp(interval_end / 1_000_000_000, tz=UTC),
        )
        for interval_start, interval_end in intervals
    ]


def missing_close_intervals(
    catalog_path: Path,
    bar_type: str,
    first_close: datetime,
    last_close: datetime,
) -> list[tuple[datetime, datetime]]:
    """Missing close times in ``[first_close, last_close]``, both ends included.

    The ``start``/``end`` that ``pull_data`` receives are a gap returned by
    ``missing_bar_intervals``, that is a closed range of missing close times; for a single-bar gap
    the two are equal. A downloader that looks for gaps again inside ``pull_data`` must use this
    function: passing ``start`` straight to ``missing_bar_intervals``, whose left end is open,
    would miss the first bar of the gap, and a single-bar gap would never be filled.
    """
    if not catalog_path.exists() or not (catalog_path / "data").is_dir():
        return [(first_close, last_close)]
    return missing_bar_intervals(catalog_path, bar_type, first_close - timedelta(microseconds=1), last_close)
