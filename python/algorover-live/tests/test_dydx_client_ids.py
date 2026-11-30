from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import patch

from algorover.trading_engine.venue_specific.dydx.client_ids import (
    CLIENT_METADATA,
    DydxClientIdError,
    DydxClientIdStore,
    MAX_CLIENT_ID,
)


class DydxClientIdStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "ids"
        self.fingerprint = "a" * 64

    def open(self, *, observed=(1, 3), complete=True, chain="testnet") -> DydxClientIdStore:
        return DydxClientIdStore.open(self.root, chain, self.fingerprint, observed, complete)

    def test_acquire_fences_observation_before_initialization(self) -> None:
        store = DydxClientIdStore.acquire(self.root, "testnet", self.fingerprint)
        self.addCleanup(store.close)
        with self.assertRaises(DydxClientIdError):
            store.reserve("intent", "order")
        with self.assertRaises(DydxClientIdError):
            store.lookup("intent", "order")
        with self.assertRaises(DydxClientIdError):
            DydxClientIdStore.acquire(self.root, "testnet", self.fingerprint)
        with self.assertRaises(DydxClientIdError):
            store.initialize((1,), False)
        # Invalid evidence must not release the lock; after rereading, the caller can finish initialization within the same lock.
        with self.assertRaises(DydxClientIdError):
            DydxClientIdStore.acquire(self.root, "testnet", self.fingerprint)
        store.initialize((1, 3), True)
        store.reserve("intent", "order")
        with self.assertRaises(DydxClientIdError):
            store.initialize((1, 3), True)

    def test_observed_ids_are_skipped_and_committed_reservations_survive_restart(self) -> None:
        with patch("algorover.trading_engine.venue_specific.dydx.client_ids.secrets.randbelow", return_value=0):
            store = self.open()
        self.assertEqual(store.reserve("intent-a", "order-a"), (2, CLIENT_METADATA))
        self.assertEqual(store.reserve("intent-a", "order-a"), (2, CLIENT_METADATA))
        self.assertEqual(store.reserve("intent-b", "order-b"), (4, CLIENT_METADATA))
        store.close()
        store = self.open(observed=(1, 3, 5))
        self.addCleanup(store.close)
        self.assertEqual(store.lookup("intent-a", "order-a"), (2, CLIENT_METADATA))
        self.assertEqual(store.reserve("intent-c", "order-c"), (6, CLIENT_METADATA))
        with self.assertRaises(DydxClientIdError):
            store.reserve("intent-a", "different-order")
        with self.assertRaises(DydxClientIdError):
            store.reserve("other-intent", "order-a")
        with self.assertRaises(DydxClientIdError):
            store.lookup("absent", "order")

    def test_same_account_is_exclusive_and_other_network_is_independent(self) -> None:
        first = self.open()
        self.addCleanup(first.close)
        with self.assertRaises(DydxClientIdError):
            self.open()
        other = self.open(chain="mainnet")
        self.addCleanup(other.close)
        first.close()
        reopened = self.open()
        reopened.close()

    def test_incomplete_or_invalid_observation_never_initializes(self) -> None:
        for values, complete in [((1,), False), ((-1,), True), ((True,), True), ((1, True), True), ((2**32,), True)]:
            with self.subTest(values=values, complete=complete), self.assertRaises(DydxClientIdError):
                self.open(observed=values, complete=complete)
        self.assertFalse(self.root.exists())

    def test_missing_database_is_not_recreated(self) -> None:
        store = self.open()
        store.reserve("intent", "order")
        store.close()
        database = next(self.root.glob("*/ids.sqlite3"))
        database.unlink()
        with self.assertRaises(DydxClientIdError):
            self.open()
        self.assertFalse(database.exists())

    def test_process_crash_preserves_committed_reservation_and_releases_lock(self) -> None:
        # The child process force-exits after commit, simulating a crash that never ran close.
        script = """
import os, sys
from pathlib import Path
from algorover.trading_engine.venue_specific.dydx.client_ids import DydxClientIdStore
s = DydxClientIdStore.open(Path(sys.argv[1]), 'testnet', 'a' * 64, [1, 3], True)
s.reserve('crashed-intent', 'crashed-order')
os._exit(0)
"""
        subprocess.run([sys.executable, "-c", script, str(self.root)], check=True, timeout=15)
        store = self.open()
        self.addCleanup(store.close)
        previous = store.lookup("crashed-intent", "crashed-order")
        self.assertNotEqual(store.reserve("next-intent", "next-order")[0], previous[0])

    def test_concurrent_intents_cannot_receive_the_same_number(self) -> None:
        store = self.open()
        self.addCleanup(store.close)
        with ThreadPoolExecutor(max_workers=8) as executor:
            futures = [executor.submit(store.reserve, f"intent-{i}", f"order-{i}") for i in range(32)]
            allocated = [future.result()[0] for future in futures]
        self.assertEqual(len(set(allocated)), len(allocated))

    def test_incremental_external_ids_are_persistent_and_skipped(self) -> None:
        with patch("algorover.trading_engine.venue_specific.dydx.client_ids.secrets.randbelow", return_value=0):
            store = self.open()
        self.assertEqual(store.reserve("intent-a", "order-a")[0], 2)
        store.record_observed_ids([1, 2, 4, 5], [(2, "intent-a", "order-a")])
        store.close()
        store = self.open()
        self.addCleanup(store.close)
        self.assertEqual(store.reserve("intent-b", "order-b")[0], 6)

    def test_incremental_collision_is_atomic_and_requires_verified_order_identity(self) -> None:
        with patch("algorover.trading_engine.venue_specific.dydx.client_ids.secrets.randbelow", return_value=0):
            store = self.open()
        self.addCleanup(store.close)
        self.assertEqual(store.reserve("intent-a", "order-a")[0], 2)
        for verified in ([], [(2, "other-intent", "order-a")], [(2, "intent-a", "other-order")]):
            with self.subTest(verified=verified), self.assertRaises(DydxClientIdError):
                store.record_observed_ids([2, 4], verified)
            # External tombstones must not be committed early when the same batch has a conflict.
            self.assertIsNone(store._connection.execute("SELECT 1 FROM used_ids WHERE numeric_id = 4").fetchone())
        self.assertEqual(store.lookup("intent-a", "order-a")[0], 2)
        store.record_observed_ids([2, 4], [(2, "intent-a", "order-a")])
        self.assertEqual(store.reserve("intent-b", "order-b")[0], 5)

    def test_incremental_evidence_cannot_fabricate_existing_local_mapping(self) -> None:
        store = self.open()
        self.addCleanup(store.close)
        for values, verified in [([1], [(1, "intent", "order")]),
                                 ([5], [(5, "intent", "order")]),
                                 ([1], [(2, "intent", "order")]),
                                 ([1, True], [])]:
            with self.subTest(values=values, verified=verified), self.assertRaises(DydxClientIdError):
                store.record_observed_ids(values, verified)

    def test_incremental_observations_and_reservations_serialize(self) -> None:
        with patch("algorover.trading_engine.venue_specific.dydx.client_ids.secrets.randbelow", return_value=0):
            store = self.open()
        self.addCleanup(store.close)
        # First confirm the external observations are persisted; then no concurrent allocation may get any of those numbers.
        store.record_observed_ids(range(4, 40), [])
        with ThreadPoolExecutor(max_workers=8) as executor:
            futures = [executor.submit(store.reserve, f"intent-{i}", f"order-{i}") for i in range(16)]
            allocated = [future.result()[0] for future in futures]
        self.assertEqual(len(set(allocated)), len(allocated))
        self.assertFalse(set(allocated) & set(range(4, 40)))

    def test_first_initialization_rejects_fabricated_local_mapping(self) -> None:
        store = DydxClientIdStore.acquire(self.root, "testnet", self.fingerprint)
        self.addCleanup(store.close)
        with self.assertRaises(DydxClientIdError):
            store.initialize([1, 4], True, verified_local_mappings=[(4, "intent", "order")])
        # A wrong local mapping must not create the database; within the same lock it can be initialized again with the correct history.
        self.assertFalse(list(self.root.glob("*/ids.sqlite3")))
        store.initialize([1, 4], True)
        self.assertEqual(store.reserve("intent", "order")[1], CLIENT_METADATA)

    def test_restart_rejects_unverified_collision_and_rolls_back_entire_migration(self) -> None:
        with patch("algorover.trading_engine.venue_specific.dydx.client_ids.secrets.randbelow", return_value=0):
            store = self.open()
        self.assertEqual(store.reserve("intent-a", "order-a")[0], 2)
        # Simulate a v1 database; after a collision the version upgrade and the new tombstones must roll back together.
        store._connection.execute("DROP TABLE demo_one_shot_quota")
        store._connection.execute("UPDATE identity SET version = 1")
        store.close()
        store = DydxClientIdStore.acquire(self.root, "testnet", self.fingerprint)
        self.addCleanup(store.close)
        for verified in ([], [(2, "other-intent", "order-a")], [(2, "intent-a", "other-order")]):
            with self.subTest(verified=verified), self.assertRaises(DydxClientIdError):
                store.initialize([1, 2, 4], True, verified_local_mappings=verified)
            database = next(self.root.glob("*/ids.sqlite3"))
            with sqlite3.connect(database) as read:
                self.assertEqual(read.execute("SELECT version FROM identity").fetchone(), (1,))
                self.assertIsNone(read.execute("SELECT 1 FROM used_ids WHERE numeric_id = 4").fetchone())
                self.assertIsNone(read.execute("SELECT 1 FROM sqlite_master WHERE name = 'demo_one_shot_quota'").fetchone())
        # Only after the caller has verified the remote order identity can the same mapping be restored and newly observed IDs registered.
        store.initialize([1, 2, 4], True, verified_local_mappings=[(2, "intent-a", "order-a")])
        self.assertEqual(store.lookup("intent-a", "order-a")[0], 2)
        self.assertEqual(store.reserve("intent-b", "order-b")[0], 5)

    def test_new_database_preserves_legacy_v2_contract_and_reservations_survive_restart(self) -> None:
        with patch("algorover.trading_engine.venue_specific.dydx.client_ids.secrets.randbelow", return_value=0):
            store = self.open()
        self.assertEqual(store._connection.execute("SELECT version FROM identity").fetchone(), (2,))
        # The old initialization reads these columns and foreign keys; the empty table must satisfy their v2 contract.
        self.assertEqual(store._connection.execute(
            "SELECT singleton, authorization_id, intent_id, local_id, numeric_id FROM demo_one_shot_quota").fetchall(), [])
        self.assertEqual(store._connection.execute("PRAGMA foreign_key_check").fetchall(), [])
        first = store.reserve("intent-a", "order-a")
        second = store.reserve("intent-b", "order-b")
        store.close()
        reopened = self.open()
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.lookup("intent-a", "order-a"), first)
        self.assertNotIn(reopened.reserve("intent-c", "order-c")[0], {first[0], second[0], 1, 3})

    def test_legacy_quota_never_blocks_id_reservation_and_is_preserved(self) -> None:
        for case in ("valid", "inconsistent", "dangling", "missing", "malformed"):
            with self.subTest(case=case):
                chain = "legacy-" + case
                with patch("algorover.trading_engine.venue_specific.dydx.client_ids.secrets.randbelow", return_value=0):
                    store = self.open(chain=chain)
                previous = store.reserve("intent-old", "order-old")
                store._connection.execute("UPDATE identity SET version = 2")
                store._connection.execute("DROP TABLE demo_one_shot_quota")
                if case == "malformed":
                    store._connection.execute("CREATE TABLE demo_one_shot_quota (legacy TEXT)")
                    store._connection.execute("INSERT INTO demo_one_shot_quota VALUES ('untouched')")
                elif case != "missing":
                    store._connection.execute("CREATE TABLE demo_one_shot_quota ("
                        "singleton INTEGER PRIMARY KEY CHECK (singleton = 1), "
                        "authorization_id TEXT NOT NULL, intent_id TEXT NOT NULL, local_id TEXT NOT NULL, "
                        "numeric_id INTEGER NOT NULL REFERENCES used_ids(numeric_id))")
                    if case == "dangling":
                        store._connection.execute("PRAGMA foreign_keys=OFF")
                    number = 999999 if case == "dangling" else previous[0]
                    local_id = "unrelated" if case == "inconsistent" else "order-old"
                    store._connection.execute("INSERT INTO demo_one_shot_quota VALUES (1, ?, ?, ?, ?)",
                                              ("historic-confirmation", "intent-old", local_id, number))
                old_schema = store._connection.execute("SELECT sql FROM sqlite_master WHERE name = 'demo_one_shot_quota'").fetchone()
                old_rows = (store._connection.execute("SELECT * FROM demo_one_shot_quota").fetchall()
                            if old_schema else None)
                store.close()
                reopened = self.open(chain=chain)
                self.addCleanup(reopened.close)
                self.assertEqual(reopened._connection.execute("SELECT version FROM identity").fetchone(), (2,))
                self.assertEqual(reopened.lookup("intent-old", "order-old"), previous)
                self.assertEqual(reopened._connection.execute(
                    "SELECT sql FROM sqlite_master WHERE name = 'demo_one_shot_quota'").fetchone(), old_schema)
                if old_schema:
                    self.assertEqual(reopened._connection.execute("SELECT * FROM demo_one_shot_quota").fetchall(), old_rows)
                # Whatever the old quota state, old numeric order IDs must never be returned, overwritten or reused.
                allocated = [reopened.reserve(f"new-intent-{i}", f"new-order-{i}")[0] for i in range(2)]
                self.assertEqual(len(set(allocated)), 2)
                self.assertFalse(set(allocated) & {previous[0], 1, 3})
                reopened.close()

    def test_version_one_without_quota_upgrades_with_legacy_structure(self) -> None:
        store = self.open()
        original = store.reserve("intent", "order")
        store._connection.execute("DROP TABLE demo_one_shot_quota")
        store._connection.execute("UPDATE identity SET version = 1")
        store.close()
        reopened = self.open()
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.lookup("intent", "order"), original)
        self.assertEqual(reopened._connection.execute("SELECT version FROM identity").fetchone(), (2,))
        self.assertEqual(reopened._connection.execute(
            "SELECT singleton, authorization_id, intent_id, local_id, numeric_id FROM demo_one_shot_quota").fetchall(), [])

    def test_version_one_with_existing_quota_preserves_its_rows(self) -> None:
        store = self.open()
        original = store.reserve("intent", "order")
        store._connection.execute("INSERT INTO demo_one_shot_quota VALUES (1, ?, ?, ?, ?)",
                                  ("old-authorization", "intent", "order", original[0]))
        store._connection.execute("UPDATE identity SET version = 1")
        store.close()
        reopened = self.open()
        self.addCleanup(reopened.close)
        self.assertEqual(reopened._connection.execute("SELECT version FROM identity").fetchone(), (2,))
        self.assertEqual(reopened._connection.execute("SELECT * FROM demo_one_shot_quota").fetchall(),
                         [(1, "old-authorization", "intent", "order", original[0])])
        self.assertEqual(reopened.lookup("intent", "order"), original)

    def test_other_process_cannot_acquire_same_account(self) -> None:
        store = DydxClientIdStore.acquire(self.root, "testnet", self.fingerprint)
        self.addCleanup(store.close)
        script = """
import sys
from pathlib import Path
from algorover.trading_engine.venue_specific.dydx.client_ids import DydxClientIdError, DydxClientIdStore
try:
    DydxClientIdStore.acquire(Path(sys.argv[1]), 'testnet', 'a' * 64)
except DydxClientIdError:
    sys.exit(0)
sys.exit(1)
"""
        subprocess.run([sys.executable, "-c", script, str(self.root)], check=True, timeout=15)

    def test_crash_after_acquire_before_initialize_allows_safe_retry(self) -> None:
        script = """
import os, sys
from pathlib import Path
from algorover.trading_engine.venue_specific.dydx.client_ids import DydxClientIdStore
DydxClientIdStore.acquire(Path(sys.argv[1]), 'testnet', 'a' * 64)
os._exit(0)
"""
        subprocess.run([sys.executable, "-c", script, str(self.root)], check=True, timeout=15)
        store = DydxClientIdStore.acquire(self.root, "testnet", self.fingerprint)
        self.addCleanup(store.close)
        store.initialize((1, 3), True)
        self.assertEqual(store.reserve("intent", "order")[1], CLIENT_METADATA)

    def test_legacy_database_upgrade_and_missing_legacy_database(self) -> None:
        store = self.open()
        store.reserve("intent", "order")
        store.close()
        directory = next(self.root.glob("*/ids.sqlite3")).parent
        (directory / "initialization_started").unlink()
        (directory / "uninitialized").unlink()
        store = self.open()
        self.assertEqual(store.lookup("intent", "order")[1], CLIENT_METADATA)
        store.close()
        (directory / "initialization_started").unlink()
        (directory / "ids.sqlite3").unlink()
        with self.assertRaises(DydxClientIdError):
            self.open()

    def test_exhaustion_never_wraps(self) -> None:
        store = self.open()
        self.addCleanup(store.close)
        store._connection.execute("UPDATE identity SET next_id = ?", (MAX_CLIENT_ID,))
        self.assertEqual(store.reserve("last", "last"), (MAX_CLIENT_ID, CLIENT_METADATA))
        with self.assertRaises(DydxClientIdError):
            store.reserve("next", "next")

    @unittest.skipUnless(os.name == "posix", "需要 POSIX 权限检查")
    def test_insecure_root_is_rejected(self) -> None:
        self.root.mkdir(mode=0o755)
        self.root.chmod(0o755)
        with self.assertRaises(DydxClientIdError):
            self.open()
