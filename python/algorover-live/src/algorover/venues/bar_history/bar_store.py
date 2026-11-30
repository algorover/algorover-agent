"""The bar write entry point of the backtest catalog; every exchange downloader stores bars
through ``write_bars``.

In the Nautilus parquet catalog, each file of a bar type represents one contiguous time range (the
file name is the first and last ``ts_init``), and the ranges of the files must not overlap. Bars
that fall outside the ranges of existing files are grouped by gap and written as new files; bars
that fall inside a file's range (filling holes inside that file) are handled by reading that file,
merging, writing a file of the same name and replacing it atomically.
Backtests and data downloads may write the same bar type from several processes at once; writes
are serialized with that bar type's file lock.
"""

from __future__ import annotations

import bisect
import os
from pathlib import Path
import shutil
import tempfile
import time

from nautilus_trader.model.data import Bar
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from nautilus_trader.persistence.catalog.parquet import _parse_filename_timestamps
from nautilus_trader.persistence.funcs import urisafe_identifier

from algorover_core.trading.locks import FileLock

# The lock covers only local file writes and is held for seconds; failing to get it after waiting
# this long means another process is stuck.
LOCK_WAIT_SECONDS = 120.0
_LOCK_POLL_SECONDS = 0.1


def write_bars(catalog: ParquetDataCatalog, bar_type: str, bars: list[Bar]) -> None:
    """Write ``bars`` into ``catalog``; close times that already exist are not written again, and
    holes inside a file are filled.

    The caller is responsible for setting ``ts_init`` to ``ts_event`` (the close time); files are
    named by ``ts_init``.
    """
    if not bars:
        return
    root = Path(catalog.path)
    lock = FileLock(root / ".locks" / f"{urisafe_identifier(bar_type)}.lock")
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while not lock.acquire():
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for the catalog write lock of {bar_type}")
        time.sleep(_LOCK_POLL_SECONDS)
    try:
        _write_locked(catalog, root, bar_type, bars)
    finally:
        lock.release()


def _write_locked(catalog: ParquetDataCatalog, root: Path, bar_type: str, bars: list[Bar]) -> None:
    # Re-read the file list after taking the lock: another process may have written the same
    # range since the caller computed the gaps.
    directory = urisafe_identifier(bar_type)
    files = sorted(
        (interval, path)
        for path in catalog.get_file_list_from_data_cls(Bar)
        if path.replace("\\", "/").split("/")[-2] == directory
        and (interval := _parse_filename_timestamps(path)) is not None
    )
    starts = [interval[0] for interval, _path in files]
    inside: dict[int, list[Bar]] = {}
    between: dict[int, list[Bar]] = {}
    seen: set[int] = set()
    for bar in sorted(bars, key=lambda item: (item.ts_init, item.ts_event)):
        if bar.ts_event in seen:
            continue
        seen.add(bar.ts_event)
        index = bisect.bisect_right(starts, bar.ts_init) - 1
        if index >= 0 and bar.ts_init <= files[index][0][1]:
            inside.setdefault(index, []).append(bar)
        else:
            # The gap after file number index and before the next file; bars in the same gap go
            # into one new file.
            between.setdefault(index, []).append(bar)
    for group in between.values():
        catalog.write_data(group)
    for index, group in inside.items():
        interval, path = files[index]
        _merge_into_file(catalog, root, path, interval, group)


def _merge_into_file(
    catalog: ParquetDataCatalog,
    root: Path,
    path: str,
    interval: tuple[int, int],
    additions: list[Bar],
) -> None:
    existing = catalog.query(Bar, files=[path])
    present = {bar.ts_event for bar in existing}
    fresh = [bar for bar in additions if bar.ts_event not in present]
    if not fresh:
        return
    merged = sorted([*existing, *fresh], key=lambda bar: (bar.ts_init, bar.ts_event))
    # The new file is first written under the catalog root on the same disk (outside data/, so
    # queries cannot see it) and then replaces the old file in one step; if this fails midway the
    # old file stays as it was. The file name keeps the original time range, and every added bar
    # falls inside it.
    staging = Path(tempfile.mkdtemp(prefix=".bar-merge-", dir=root))
    try:
        ParquetDataCatalog(str(staging)).write_data(merged, start=interval[0], end=interval[1])
        written = list(staging.rglob("*.parquet"))
        if len(written) != 1:
            raise RuntimeError(f"Expected one merged parquet file for {path}, found {len(written)}")
        os.replace(written[0], path)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _store_bars(
    catalog: ParquetDataCatalog,
    bar_type: str,
    bars: list[Bar],
    *,
    start_ns: int,
    end_ns: int,
    existing_events: set[int],
) -> list[Bar]:
    fresh = [
        bar for bar in bars
        if start_ns <= bar.ts_event <= end_ns and bar.ts_event not in existing_events
    ]
    normalized: list[Bar] = []
    for bar in fresh:
        values = Bar.to_dict(bar)
        values["ts_init"] = values["ts_event"]
        normalized.append(Bar.from_dict(values))
    if normalized:
        write_bars(catalog, bar_type, normalized)
        existing_events.update(bar.ts_event for bar in normalized)
    return normalized
