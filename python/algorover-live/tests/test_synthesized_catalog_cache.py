"""EP-387: real Parquet cache and aggregator; only the external download boundary is replaced, no network."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from nautilus_trader.model.data import Bar
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from algorover.backtesting import download as module
from algorover.venues.market_data_availability import NoBarsReturnedError
from algorover.venues.bar_synthesis import history_source_bar_type
from algorover.venues.dydx import history as dydx_history

START = datetime(2026, 1, 1, tzinfo=timezone.utc)


class SynthesizedCacheTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.catalog = ParquetDataCatalog(str(self.root))
        self.calls = []

    def bar(self, kind, seconds, *, late_init=False):
        stamp = int((START + timedelta(seconds=seconds)).timestamp()) * 1_000_000_000
        return Bar.from_dict({"type": "Bar", "bar_type": kind, "open": "100.0", "high": "102.0",
                              "low": "99.0", "close": "101.0", "volume": "1.0", "ts_event": stamp,
                              "ts_init": stamp + (86400_000_000_000 if late_init else 0)})

    def pull(self, venue="DYDX", spec="3-MINUTE", *, download=None, start=START, end=None):
        target = f"X.{venue}-{spec}-LAST-EXTERNAL"
        args = dict(catalog_path=self.root, adapter=SimpleNamespace(name=venue), instrument_id=f"X.{venue}",
                    data_type="bars", start=start, end=end or START + timedelta(minutes=6),
                    bar_type=target, adapter_options={})
        original = module.pull_data

        def boundary(**kwargs):
            if kwargs.get("synthesize", True):
                return original(**kwargs)
            self.calls.append(kwargs)
            if download is not None:
                download(kwargs)

        with patch.object(module, "pull_data", side_effect=boundary):
            original(**args)
        return target

    def test_complete_cache_needs_no_source_or_download_and_is_unchanged(self):
        target = "X.DYDX-3-MINUTE-LAST-EXTERNAL"
        self.catalog.write_data([self.bar(target, s, late_init=True) for s in (0, 180, 360)])
        before = [Bar.to_dict(b) for b in self.catalog.bars(bar_types=[target])]
        self.pull(download=lambda _: self.fail("complete target cache must not download"))
        self.assertEqual(self.calls, [])
        self.assertEqual([Bar.to_dict(b) for b in self.catalog.bars(bar_types=[target])], before)

    def test_partial_cache_adds_only_the_missing_target(self):
        target = "X.DYDX-3-MINUTE-LAST-EXTERNAL"
        # Leave a gap between the two separate cache segments, honoring the contract that Parquet file intervals do not overlap.
        for seconds in (0, 360):
            self.catalog.write_data([self.bar(target, seconds)])
        source = history_source_bar_type("DYDX", target)
        self.catalog.write_data([self.bar(source, s) for s in range(-120, 361, 60)])
        self.pull()
        actual = self.catalog.bars(bar_types=[target])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(actual), 3)
        added = next(b for b in actual if b.ts_event == self.bar(target, 180).ts_event)
        self.assertEqual(str(added.volume), "3.0")
        self.calls.clear()
        self.pull()
        self.assertEqual(self.calls, [])
        self.assertEqual(len(self.catalog.bars(bar_types=[target])), 3)

    def test_empty_and_incomplete_cache_without_source_still_fail(self):
        target = "X.DYDX-3-MINUTE-LAST-EXTERNAL"
        for seed in (False, True):
            with self.subTest(partial=seed):
                if seed:
                    self.catalog.write_data([self.bar(target, 180)])
                with self.assertRaises(NoBarsReturnedError):
                    self.pull()

    def test_missing_source_candle_does_not_fabricate_a_complete_target(self):
        target = "X.DYDX-3-MINUTE-LAST-EXTERNAL"
        source = history_source_bar_type("DYDX", target)
        # The middle window is missing one minute, so only the complete windows at both ends can form target bars.
        self.catalog.write_data([self.bar(source, seconds) for seconds in range(-120, 361, 60) if seconds != 120])
        self.pull()
        stamps = {b.ts_event for b in self.catalog.bars(bar_types=[target])}
        self.assertEqual(stamps, {self.bar(target, s).ts_event for s in (0, 360)})
        with self.assertRaises(NoBarsReturnedError):
            self.pull()

    def test_complete_target_created_during_download_is_reused(self):
        target = "X.DYDX-3-MINUTE-LAST-EXTERNAL"
        def download(_):
            self.catalog.write_data([self.bar(target, s) for s in (0, 180, 360)])
        self.pull(download=download)
        self.assertEqual(len(self.catalog.bars(bar_types=[target])), 3)

    def test_download_error_is_not_swallowed(self):
        error = ConnectionError("offline fixture")
        def download(_):
            raise error
        with self.assertRaises(ConnectionError) as caught:
            self.pull(download=download)
        self.assertIs(caught.exception, error)

    def test_only_matching_type_range_and_epoch_grid_can_hit(self):
        target = "X.DYDX-3-MINUTE-LAST-EXTERNAL"
        self.catalog.write_data([self.bar("OTHER.DYDX-3-MINUTE-LAST-EXTERNAL", s) for s in (0, 180, 360)])
        self.catalog.write_data([self.bar(target, s) for s in (-180, 1, 181, 361, 540)])
        with self.assertRaises(NoBarsReturnedError):
            self.pull()

    def test_inclusive_single_close_hits_but_window_without_close_does_not(self):
        target = "X.DYDX-3-MINUTE-LAST-EXTERNAL"
        self.catalog.write_data([self.bar(target, 0)])
        self.pull(end=START)
        self.assertEqual(self.calls, [])
        with self.assertRaises(NoBarsReturnedError):
            self.pull(start=START + timedelta(seconds=1), end=START + timedelta(seconds=2))

    def test_other_venues_use_the_same_complete_cache_path(self):
        # The real interval-capability derivation decides whether the shared branch is taken; the cache is not special-cased by venue name.
        for venue, spec, seconds in (
            ("COINBASE_INTL", "2-HOUR", 7200), ("COINBASE_INTL", "1-DAY", 86400),
            ("GATEIO", "3-MINUTE", 180), ("BITGET", "2-HOUR", 7200),
            ("KRAKEN", "2-HOUR", 7200),
            ("LIGHTER", "3-MINUTE", 180), ("KALSHI", "1-DAY", 86400),
            ("BITHUMB", "2-HOUR", 7200), ("UPBIT", "2-HOUR", 7200),
        ):
            with self.subTest(venue=venue, spec=spec):
                target = f"X.{venue}-{spec}-LAST-EXTERNAL"
                self.assertIsNotNone(history_source_bar_type(venue, target))
                self.catalog.write_data([self.bar(target, s) for s in (0, seconds)])
                self.calls.clear()
                self.pull(venue, spec, end=START + timedelta(seconds=seconds))
                self.assertEqual(self.calls, [])

    def test_native_interval_download_keeps_its_original_path(self):
        error = ConnectionError("native fixture")
        with patch.object(dydx_history, "_pull_dydx_bars", AsyncMock(side_effect=error)) as native:
            with self.assertRaises(ConnectionError) as caught:
                module.pull_data(catalog_path=self.root, adapter=SimpleNamespace(name="DYDX"),
                                 instrument_id="X.DYDX", data_type="bars", start=START, end=START,
                                 bar_type="X.DYDX-1-MINUTE-LAST-EXTERNAL", adapter_options={})
        self.assertIs(caught.exception, error)
        native.assert_awaited_once()
