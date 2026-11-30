"""On-disk cache of exchange instrument listings (PRD 4.7, AC-09)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

from algorover.venues import listing_cache as cache

NOW = datetime(2026, 10, 24, 12, 0, tzinfo=timezone.utc)


class ListingCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.path = cache.listing_path(self.root, "okx", "demo")

    def write(self, value: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(value), encoding="utf-8")

    def test_one_file_per_venue_and_mode(self) -> None:
        self.assertEqual(self.path, self.root / "venue-listings" / "OKX-demo.json")
        self.assertNotEqual(self.path, cache.listing_path(self.root, "OKX", "live"))

    def test_a_written_listing_reads_back_as_a_set_of_strings_only(self) -> None:
        self.write(cache.listing_record("OKX", "demo", ["B-USDT-SWAP.OKX", "A-USDT-SWAP.OKX", "A-USDT-SWAP.OKX"], NOW))
        listing = cache.read_listing(self.path, "OKX", "demo")
        self.assertEqual(listing.instrument_ids, frozenset({"A-USDT-SWAP.OKX", "B-USDT-SWAP.OKX"}))
        self.assertEqual(set(json.loads(self.path.read_text())), {"schema", "venue", "mode", "fetched_at", "instrument_ids"})

    def test_a_listing_is_fresh_for_24_hours(self) -> None:
        self.write(cache.listing_record("OKX", "demo", ["A-USDT-SWAP.OKX"], NOW))
        listing = cache.read_listing(self.path, "OKX", "demo")
        self.assertTrue(listing.fresh(NOW + timedelta(hours=23, minutes=59)))
        self.assertFalse(listing.fresh(NOW + timedelta(hours=24)))

    def test_a_missing_unreadable_or_foreign_file_counts_as_missing(self) -> None:
        self.assertIsNone(cache.read_listing(self.path, "OKX", "demo"))
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json")
        self.assertIsNone(cache.read_listing(self.path, "OKX", "demo"))
        good = cache.listing_record("OKX", "demo", ["A-USDT-SWAP.OKX"], NOW)
        for broken in ({**good, "schema": "other"}, {**good, "venue": "BINANCE"}, {**good, "mode": "live"},
                       {**good, "fetched_at": "yesterday"}, {**good, "instrument_ids": []},
                       {**good, "instrument_ids": [1]}):
            self.write(broken)
            self.assertIsNone(cache.read_listing(self.path, "OKX", "demo"), broken)

    def test_a_failure_is_read_from_the_sibling_file(self) -> None:
        self.assertIsNone(cache.read_failure(self.path, "OKX", "demo"))
        error = cache.error_path(self.path)
        error.parent.mkdir(parents=True)
        error.write_text(json.dumps(cache.failure_record("OKX", "demo", "network_unreachable", "timed out", NOW)))
        failure = cache.read_failure(self.path, "OKX", "demo")
        self.assertEqual((failure.code, failure.detail, failure.failed_at), ("network_unreachable", "timed out", NOW))
        self.assertIsNone(cache.read_failure(self.path, "OKX", "live"))
        self.assertIsNone(cache.read_listing(self.path, "OKX", "demo"))


class WriteTests(unittest.TestCase):
    def test_a_write_replaces_the_file_whole_and_leaves_no_temporary_file(self) -> None:
        path = Path(tempfile.mkdtemp()) / "venue-listings" / "OKX-live.json"
        cache.write_json_atomic(path, cache.listing_record("OKX", "live", ["A-USDT-SWAP.OKX"], NOW))
        cache.write_json_atomic(path, cache.listing_record("OKX", "live", ["B-USDT-SWAP.OKX"], NOW))
        self.assertEqual(cache.read_listing(path, "OKX", "live").instrument_ids, frozenset({"B-USDT-SWAP.OKX"}))
        self.assertEqual([item.name for item in path.parent.iterdir()], ["OKX-live.json"])


if __name__ == "__main__":
    unittest.main()
