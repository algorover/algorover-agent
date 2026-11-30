"""The single bar write entry of the backtest catalog and the interval convention for gap refetching."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import inspect
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from algorover.venues.bar_history import bar_store as bar_store
from algorover.backtesting import download as catalog_module
from algorover.venues.deribit import rpc as deribit_rpc
from algorover.venues.bar_history.bar_store import write_bars
from algorover.venues.bar_history.bars import missing_bar_intervals, missing_close_intervals
from algorover_core.trading.locks import FileLock


UTC = timezone.utc
BAR_TYPE = "SNDK-USDT-SWAP.OKX-5-MINUTE-LAST-EXTERNAL"
STEP = timedelta(minutes=5)
ORIGIN = datetime(2026, 11, 1, tzinfo=UTC)


def _close(index: int) -> datetime:
    return ORIGIN + index * STEP


def _bar(index: int, price: str = "10.00") -> Bar:
    ns = int(_close(index).timestamp() * 1_000_000_000)
    value = Price.from_str(price)
    return Bar(BarType.from_str(BAR_TYPE), value, value, value, value, Quantity.from_str("1"), ns, ns)


def _bars(indexes) -> list[Bar]:
    return [_bar(index) for index in indexes]


class WriteBarsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.path = Path(self._directory.name)
        self.catalog = ParquetDataCatalog(str(self.path))

    def _files(self) -> list[str]:
        return self.catalog.get_file_list_from_data_cls(Bar)

    def _closes(self) -> list[int]:
        return [bar.ts_event for bar in ParquetDataCatalog(str(self.path)).bars(bar_types=[BAR_TYPE])]

    def _assert_complete(self, last: int) -> None:
        self.assertEqual(missing_bar_intervals(self.path, BAR_TYPE, ORIGIN, _close(last)), [])
        self.assertEqual(self._closes(), [_bar(index).ts_event for index in range(1, last + 1)])
        intervals = self.catalog.get_intervals(Bar, BAR_TYPE)
        for (_, previous_end), (next_start, _) in zip(intervals, intervals[1:]):
            self.assertLess(previous_end, next_start)

    def test_a_hole_inside_one_file_is_merged_into_that_file(self) -> None:
        self.catalog.write_data(_bars(index for index in range(1, 13) if index != 6))
        [original] = self._files()

        write_bars(self.catalog, BAR_TYPE, [_bar(6)])

        self.assertEqual(self._files(), [original])
        self._assert_complete(12)

    def test_a_hole_between_files_becomes_its_own_file(self) -> None:
        self.catalog.write_data(_bars(range(1, 6)))
        self.catalog.write_data(_bars(range(7, 13)))

        write_bars(self.catalog, BAR_TYPE, [_bar(6)])

        self.assertEqual(len(self._files()), 3)
        self._assert_complete(12)

    def test_one_batch_fills_holes_in_several_files_and_extends_the_series(self) -> None:
        self.catalog.write_data(_bars(index for index in range(1, 6) if index != 3))
        self.catalog.write_data(_bars(index for index in range(8, 13) if index != 10))

        write_bars(self.catalog, BAR_TYPE, _bars([14, 3, 6, 7, 10, 13]))

        self._assert_complete(14)

    def test_bars_already_present_or_repeated_are_written_once(self) -> None:
        self.catalog.write_data(_bars(index for index in range(1, 6) if index != 3))

        write_bars(self.catalog, BAR_TYPE, [_bar(2, "99.00"), _bar(3), _bar(3, "11.00")])

        stored = ParquetDataCatalog(str(self.path)).bars(bar_types=[BAR_TYPE])
        self.assertEqual([bar.ts_event for bar in stored], [_bar(index).ts_event for index in range(1, 6)])
        # Existing bars are not overwritten; when the same close time is passed in again the first bar is kept.
        self.assertEqual([str(bar.close) for bar in stored], ["10.00", "10.00", "10.00", "10.00", "10.00"])

    def test_a_failed_merge_keeps_the_original_file_and_leaves_no_staging(self) -> None:
        self.catalog.write_data(_bars(index for index in range(1, 13) if index != 6))
        [original] = self._files()
        before = Path(original).read_bytes()

        class BrokenStaging:
            def __init__(self, _path: str) -> None:
                pass

            def write_data(self, *_args, **_kwargs) -> None:
                raise OSError("disk full")

        with patch.object(bar_store, "ParquetDataCatalog", BrokenStaging), self.assertRaises(OSError):
            write_bars(self.catalog, BAR_TYPE, [_bar(6)])

        self.assertEqual(Path(original).read_bytes(), before)
        self.assertEqual(list(self.path.glob(".bar-merge-*")), [])
        # The lock is released, so a retry after the fix can keep writing.
        write_bars(self.catalog, BAR_TYPE, [_bar(6)])
        self._assert_complete(12)

    def test_a_held_write_lock_times_out_instead_of_writing(self) -> None:
        lock = FileLock(self.path / ".locks" / f"{BAR_TYPE}.lock")
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)

        with patch.object(bar_store, "LOCK_WAIT_SECONDS", 0.2), self.assertRaises(TimeoutError):
            write_bars(self.catalog, BAR_TYPE, [_bar(1)])

        self.assertEqual(self._files(), [])


class MissingCloseIntervalTests(unittest.TestCase):
    def test_a_single_bar_gap_is_still_missing_when_queried_by_its_own_close(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            ParquetDataCatalog(str(path)).write_data(_bars(index for index in range(1, 13) if index != 6))
            gaps = missing_bar_intervals(path, BAR_TYPE, ORIGIN, _close(12))
            self.assertEqual(gaps, [(_close(6), _close(6))])

            first, last = gaps[0]
            self.assertEqual(missing_close_intervals(path, BAR_TYPE, first, last), [(_close(6), _close(6))])
            # The left-open window query counts the first bar of the gap as part of the previous segment,
            # which is exactly why downloaders must not reuse it.
            self.assertEqual(missing_bar_intervals(path, BAR_TYPE, first, last), [])

    def test_a_multi_bar_gap_keeps_its_first_close(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            ParquetDataCatalog(str(path)).write_data(_bars(index for index in range(1, 13) if index not in (5, 6, 7)))
            self.assertEqual(missing_close_intervals(path, BAR_TYPE, _close(5), _close(7)), [(_close(5), _close(7))])

    def test_an_empty_catalog_returns_the_gap_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(
                missing_close_intervals(Path(directory), BAR_TYPE, _close(5), _close(7)), [(_close(5), _close(7))],
            )


class DownloaderContractTests(unittest.TestCase):
    def test_downloaders_requery_gaps_with_closed_close_intervals(self) -> None:
        # pull_data receives closed intervals of missing close times; a downloader that queries again with
        # the left-open window query would drop the first bar.
        offenders = []
        for module, wanted in ((catalog_module, lambda name: name.startswith("_pull_")),
                               (deribit_rpc, lambda name: True)):
            tree = ast.parse(inspect.getsource(module))
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or not wanted(node.name):
                    continue
                for call in ast.walk(node):
                    if isinstance(call, ast.Call) and getattr(call.func, "id", None) == "missing_bar_intervals":
                        offenders.append(f"{module.__name__}.{node.name}:{call.lineno}")
        self.assertEqual(offenders, [])

    def test_downloaders_do_not_write_bars_around_the_shared_writer(self) -> None:
        # Only write_bars knows how to merge bars into existing files; calling write_data directly hits
        # overlapping intervals when filling a gap.
        offenders = []
        for module in (catalog_module, deribit_rpc):
            tree = ast.parse(inspect.getsource(module))
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for call in ast.walk(node):
                    if not (isinstance(call, ast.Call) and getattr(call.func, "attr", None) == "write_data"):
                        continue
                    argument = call.args[0] if call.args else None
                    instruments = isinstance(argument, ast.List) or (
                        isinstance(argument, ast.Call) and getattr(argument.func, "id", None) == "instruments_from_pyo3"
                    )
                    # Instrument definitions are not bars; the in-place normalization of old data for
                    # Binance/generic nodes rewrites each file over its original time span and fills no gaps.
                    if instruments or node.name in {"_normalize_binance_catalog_bars", "_normalize_downloaded_bars"}:
                        continue
                    offenders.append(f"{module.__name__}.{node.name}:{call.lineno}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
