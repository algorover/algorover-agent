"""Read-only extraction of market data coverage evidence for a failed request; makes no extra exchange request and does not change the download decision."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

from nautilus_trader.persistence.catalog import ParquetDataCatalog
from algorover.venues.market_data_availability import HistoryCoverage
from algorover.venues.bar_history.bars import bar_step, _aligned_bar_bounds, _series_phase_ns

MAX_REPORTED_GAPS = 20


def observed_coverage(path: Path, bar_type: str, start: datetime, end: datetime) -> HistoryCoverage | None:
    """Check the close points against the phase of the existing series; the suggested window must
    reach the end of the request and cannot be derived from min/max alone."""
    step = bar_step(bar_type)
    if step is None or step <= timedelta(0) or end <= start:
        return None
    step_ns = int(step.total_seconds() * 1_000_000_000)
    start_ns, end_ns = int(start.timestamp() * 1e9), int(end.timestamp() * 1e9)
    stamps: set[int] = set()
    if (path / "data").is_dir():
        # Filter on ts_event in the where clause, avoiding the ts_init offset of old data and a
        # read of the full history.
        stamps = {int(bar.ts_event) for bar in ParquetDataCatalog(str(path)).bars(
            bar_types=[bar_type], where=f"ts_event >= {start_ns-step_ns} AND ts_event <= {end_ns}")}
    ordered = sorted(stamps)
    phase = _series_phase_ns(ordered, step_ns)
    first, last = _aligned_bar_bounds(start_ns, end_ns, step_ns, phase)
    if first > last:
        return None
    present = [t for t in ordered if first <= t <= last and t % step_ns == phase]
    observed = [t for t in ordered if start_ns <= t <= end_ns]
    gaps: list[tuple[datetime, datetime]] = []
    gap_count = 0

    def moment(ns: int) -> datetime:
        return datetime.fromtimestamp(ns / 1e9, timezone.utc)

    def gap(left: int, right: int) -> None:
        nonlocal gap_count
        gap_count += 1
        if len(gaps) < MAX_REPORTED_GAPS:
            gaps.append((moment(left), moment(right)))

    cursor = first
    for stamp in present:
        if stamp > cursor:
            gap(cursor, stamp-step_ns)
        cursor = stamp+step_ns
    if cursor <= last:
        gap(cursor, last)
    days = None
    if present and present[-1] == last:
        suffix = last
        for previous in reversed(present[:-1]):
            if suffix-previous != step_ns:
                break
            suffix = previous
        # The backtest uses the close points in (start, end]; the interval the first bar belongs
        # to starts one period before it.
        earliest_start = max(start, moment(suffix-step_ns))
        complete_days = (end-earliest_start) // timedelta(days=1)
        if complete_days > 0:
            days = complete_days
    return HistoryCoverage(end, moment(observed[0]) if observed else None,
                           moment(observed[-1]) if observed else None, tuple(gaps), gap_count, days)
