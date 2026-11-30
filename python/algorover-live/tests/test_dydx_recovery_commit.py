"""Batch booking of historical real fills uses only an isolated journal; account verification stays pending."""

from copy import deepcopy
from contextlib import contextmanager
from decimal import Decimal
import asyncio
import fcntl
from dataclasses import replace
import json
import os
import sqlite3
import select
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from algorover.trading_engine.venue_specific.dydx.demo_session import DydxDemoSession
from algorover.trading_engine.venue_specific.dydx.client_ids import DydxClientIdError, DydxClientIdStore
from algorover.trading_engine.venue_specific.dydx.recovery_commit import _commit_verified_order_fills
from algorover.trading_engine.venue_specific.dydx.recovery_coordinator import (
    _coordinate_recovery,
    _recover_with_owned_lock,
)
from algorover.trading_engine.venue_specific.dydx import recovery_coordinator as coordinator
from algorover.trading_engine.venue_specific.dydx import recovery_runtime as recovery_runtime
from algorover.trading_engine.venue_specific.dydx import recovery_quarantine as recovery_quarantine
from algorover.trading_engine.venue_specific.dydx.recovery_preview import _local_snapshot, _local_snapshot_state
from algorover.trading_engine.store.journal import JournalUnavailable
from test_dydx_recovery_preview import sample
from test_trading_engine import EngineFixture
from algorover.trading_engine.venue_specific.dydx import engine as dydx_engine


class _TestObserver:
    """Simulates the watermark of one connection and the account events that may appear during a test."""

    def __init__(self, change_at=None, timeout_at=None):
        self.cursor = (1, 0)
        self.calls = 0
        self.change_at = change_at
        self.timeout_at = timeout_at
        self.closed = False

    async def barrier(self):
        self.calls += 1
        if self.calls == self.timeout_at:
            raise asyncio.TimeoutError()
        if self.calls == self.change_at:
            self.cursor = (self.cursor[0], self.cursor[1] + 1)
        return self.cursor

    async def close(self):
        self.closed = True


async def _isolated_coordinator(engine, fingerprint, store, observer, samples, *, change_before_commit=False,
                                chain_id="dydx-testnet-4", heads=(150, 151, 152), monotonic=(0, 60, 120),
                                header_ns=1_800_000_000_000_000_000,
                                walls=(1_800_000_000_000_000_000,) * 6):
    """Drive the real coordinator and an isolated journal with stand-in data sources; no venue connection."""
    if change_before_commit:
        observer.change_at = 8
    snapshots, heights, times, wall_times = iter(samples), iter(heads), iter(monotonic), iter(walls)
    async def capture():
        return deepcopy(next(snapshots))
    async def chain():
        return (chain_id, next(heights), header_ns)
    async def sleep(_seconds):
        return None
    return await _coordinate_recovery(engine, fingerprint, store, observer, capture, chain,
                                      clock=lambda: next(times), wall_clock_ns=lambda: next(wall_times), sleep=sleep)


class RecoveryCommitTests(EngineFixture):
    def setUp(self):
        super().setUp()
        self.engine = self.make_engine(venue="DYDX", key="ta_" + "4" * 32)
        patcher = patch("algorover.trading_engine.venue_specific.dydx.recovery_coordinator.default_store_root",
                        return_value=self.root / "isolated-dydx-id-store")
        patcher.start()
        self.addCleanup(patcher.stop)
        lease_root = patch("algorover.trading_engine.venue_specific.dydx.client_ids.default_store_root",
                           return_value=self.root / "isolated-dydx-id-store")
        lease_root.start()
        self.addCleanup(lease_root.stop)
        identity = {"wallet_address": "dydx1test", "subaccount": 0, "signer_address": "dydx1signer"}
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=identity):
            ref = self.command("instance.prepare", "prepare-" + "x" * 16, mode="demo", venue="DYDX", preset="default")["result"]["prepared_ref"]
            self.instance = self.command("instance.start", "start-" + "x" * 16, prepared_ref=ref)["result"]["instance_id"]
        template, self.rounds = sample()
        self.fingerprint = template["fingerprint"]
        self.session = DydxDemoSession(self.engine, self.fingerprint, SimpleNamespace())
        self.session.account_frozen = True
        old_node = self.engine.node
        self.engine.node = None
        self.addCleanup(lambda: setattr(self.engine, "node", old_node))
        self.engine.ledger.register_intent({"client_order_id": "local", "instance_id": self.instance,
                                     "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY", "order_type": "MARKET",
                                     "quantity": "0.0001", "price": None, "reduce_only": False, "origin": "strategy"})
        with self.engine.journal.transaction() as tx:
            strategy = tx.one("SELECT * FROM instances WHERE instance_id=?", (self.instance,))
            spec = {**strategy["spec"], "instruments": ["BTC-USD-PERP.DYDX"]}
            tx.update("instances", "instance_id", self.instance, {"spec": spec})
            tx.execute("UPDATE intents SET state='unresolved' WHERE client_order_id='local'")
            current = tx.one("SELECT * FROM intents WHERE client_order_id='local'")
            mapping, prepared = template["mapping"], template["prepared"]
            mapping["intent_id"] = prepared["intent_id"] = current["intent_id"]
            self.store = DydxClientIdStore.acquire(self.root / "isolated-dydx-id-store", "dydx-testnet-4", self.fingerprint)
            self.addCleanup(self.store.close)
            self.store.initialize([], observation_complete=True)
            numeric, metadata = self.store.reserve(current["intent_id"], "local")
            mapping["numeric_id"], mapping["metadata"] = numeric, metadata
            prepared["details"]["client_order_id"], prepared["details"]["client_metadata"] = numeric, metadata
            # Old versions did not store the raw proto; a real environment must still verify the chain, the
            # ID store and the private stream independently.
            tx.set_meta("venue_account_id", self.fingerprint)
            tx.set_meta(f"dydx_client_id:{current['intent_id']}", json.dumps(mapping))
            tx.set_meta(f"dydx_prepared:{current['intent_id']}", json.dumps(prepared))
        for row in self.rounds:
            row["orders"][0]["numeric_id"], row["orders"][0]["client_metadata"] = numeric, metadata
            row["fills"][0]["client_metadata"] = metadata
            first = row["fills"][0]
            first["quantity"] = "0.00003"
            second = {**first, "trade_id": "trade-2", "quantity": "0.00005", "commission": "-0.001 USDC"}
            row["fills"].append(second)
            row["fill_ids"].append("trade-2")
            row["report_ids"].append("trade-2")
        self.local = _local_snapshot(self.engine)
        self.assertIsNotNone(self.local)

    def test_partial_cancel_fills_commit_atomically_and_replay_without_thaw(self):
        self.assertTrue(_commit_verified_order_fills(self.engine, self.fingerprint, self.store, self.local, self.rounds))
        fills = self.engine.journal.query_all("SELECT trade_id, quantity, commission FROM fills ORDER BY trade_id")
        self.assertEqual(fills, [{"trade_id": "trade", "quantity": "0.00003", "commission": "0.01 USDC"},
                                 {"trade_id": "trade-2", "quantity": "0.00005", "commission": "-0.001 USDC"}])
        intent = self.engine.journal.query_one("SELECT state, venue_order_id, filled_quantity FROM intents WHERE client_order_id='local'")
        self.assertEqual(intent, {"state": "cancelled", "venue_order_id": "venue", "filled_quantity": "0.00008"})
        # Simulate resampling after a restart; check the real order and fill identity rather than whether the sample time is the same.
        latest = _local_snapshot(self.engine)
        self.assertIsNotNone(latest)
        rounds = deepcopy(self.rounds)
        for row in rounds:
            row["checked_at_ns"] += 300_000_000_000
            row["indexer_height"] += 10
        restarted_session = DydxDemoSession(self.engine, self.fingerprint, SimpleNamespace())
        restarted_session.account_frozen = True
        self.assertFalse(_commit_verified_order_fills(self.engine, self.fingerprint, self.store, latest, rounds))
        conflicting = deepcopy(rounds)
        for row in conflicting:
            row["fills"][0]["commission"] = "0.02 USDC"
        with self.assertRaises(JournalUnavailable):
            _commit_verified_order_fills(self.engine, self.fingerprint, self.store, latest, conflicting)
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 2)
        with self.engine.journal.transaction() as tx:
            self.assertFalse(self.session._local_ready(tx, require_bound=True))
            restarted = DydxDemoSession(self.engine, self.fingerprint, SimpleNamespace())
            self.assertFalse(restarted._local_ready(tx, require_bound=True))
        self.assertTrue(self.session.account_frozen)
        marker = self.engine.journal.query_one("SELECT value FROM meta WHERE key LIKE 'dydx_recovery_pending:%'")
        self.assertEqual(json.loads(marker["value"])["prepared_provenance"], "legacy_public_fields")

    def test_failure_rolls_back_order_fills_and_pending_marker(self):
        original = dydx_engine.insert_fill_tx
        def fail_on_second(engine, tx, fill):
            if fill["trade_id"] == "trade-2":
                raise RuntimeError("injected second fill failure")
            return original(engine, tx, fill)
        with patch.object(dydx_engine, "insert_fill_tx", side_effect=fail_on_second), self.assertRaises(RuntimeError):
            _commit_verified_order_fills(self.engine, self.fingerprint, self.store, self.local, self.rounds)
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])
        intent = self.engine.journal.query_one("SELECT state, venue_order_id, filled_quantity FROM intents WHERE client_order_id='local'")
        self.assertEqual(intent, {"state": "unresolved", "venue_order_id": None, "filled_quantity": "0"})
        self.assertIsNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key LIKE 'dydx_recovery_pending:%'"))
        self.assertTrue(self.session.account_frozen)

    def test_fill_recovery_with_unavailable_or_changing_account_evidence_stays_pending(self):
        rounds = deepcopy(self.rounds)
        rounds[0]["funding"] = None
        rounds[1]["funding"] = {"total_results": 100_001, "payments": None}
        rounds[1]["positions"][0]["net_funding"] = "-9"
        rounds[1]["assets"][0]["size"] = "1"
        rounds[2]["positions"], rounds[2]["assets"] = None, None
        rounds[2]["equity"], rounds[2]["free_collateral"] = None, None
        first = asyncio.run(_isolated_coordinator(self.engine, self.fingerprint, self.store, _TestObserver(), rounds))
        self.assertEqual(first, {"status": "account_pending", "reason": "fills_recorded"})
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 2)
        self.assertIsNotNone(self.engine.journal.query_one("SELECT 1 FROM meta WHERE key LIKE 'dydx_recovery_pending:%'"))
        with self.engine.journal.transaction() as tx:
            self.assertFalse(self.session._local_ready(tx, require_bound=True))
        replay = deepcopy(rounds)
        for row in replay:
            row["checked_at_ns"] += 300_000_000_000
            row["indexer_height"] += 10
        self.assertFalse(_commit_verified_order_fills(self.engine, self.fingerprint, self.store,
                                                       _local_snapshot(self.engine), replay))
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 2)
        self.assertTrue(self.session.account_frozen)

    def test_missing_journal_fills_are_inserted_before_existing_total_is_reconciled(self):
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET filled_quantity='0.00008' WHERE client_order_id='local'")
            tx.update("instances", "instance_id", self.instance, {"desired": "stopped", "actual": "failed"})
        self.local = _local_snapshot(self.engine)
        self.assertTrue(_commit_verified_order_fills(self.engine, self.fingerprint, self.store, self.local, self.rounds))
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 2)
        self.assertEqual(self.engine.journal.query_one("SELECT state, filled_quantity FROM intents WHERE client_order_id='local'"),
                         {"state": "cancelled", "filled_quantity": "0.00008"})
        instance = self.engine.journal.query_one("SELECT desired, actual FROM instances WHERE instance_id=?", (self.instance,))
        self.assertEqual(instance, {"desired": "stopped", "actual": "failed"})

    def test_first_commit_rejects_when_all_real_fills_already_journaled(self):
        from datetime import datetime, timezone
        # If ordinary reconciliation writes the fills first after sampling, no permanent account pending should be created.
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET venue_order_id='venue' WHERE client_order_id='local'")
            for fill in self.rounds[-1]["fills"]:
                row = {key: fill[key] for key in ("trade_id", "venue_order_id", "instrument_id", "side", "quantity",
                                                   "price", "commission", "liquidity_side")}
                dydx_engine.insert_fill_tx(self.engine, tx, {**row, "venue": "DYDX", "client_order_id": "local",
                    "instance_id": self.instance, "order_type": "MARKET",
                    "ts_event": datetime.fromtimestamp(fill["ts_event_ns"] / 1e9, timezone.utc).isoformat()})
            tx.execute("UPDATE intents SET filled_quantity='0.00008' WHERE client_order_id='local'")
        local = _local_snapshot(self.engine)
        with self.assertRaises(JournalUnavailable):
            _commit_verified_order_fills(self.engine, self.fingerprint, self.store, local, self.rounds)
        self.assertIsNone(self.engine.journal.query_one("SELECT 1 FROM meta WHERE key LIKE 'dydx_recovery_pending:%'"))

    def test_other_historical_lifecycle_with_same_numeric_id_is_not_assumed_identical(self):
        for row in self.rounds:
            old = {**row["orders"][0], "venue_order_id": "older-venue", "client_metadata": 1, "good_til_block": 90}
            row["orders"].append(old)
        self.assertTrue(_commit_verified_order_fills(self.engine, self.fingerprint, self.store, self.local, self.rounds))

    def test_replay_with_changed_strategy_spec_cannot_reuse_receipt(self):
        self.assertTrue(_commit_verified_order_fills(self.engine, self.fingerprint, self.store, self.local, self.rounds))
        with self.engine.journal.transaction() as tx:
            instance = tx.one("SELECT * FROM instances WHERE instance_id=?", (self.instance,))
            tx.update("instances", "instance_id", self.instance, {"spec": {**instance["spec"], "changed": True}})
        latest = _local_snapshot(self.engine)
        with self.assertRaises(JournalUnavailable):
            _commit_verified_order_fills(self.engine, self.fingerprint, self.store, latest, self.rounds)
        self.assertTrue(self.session.account_frozen)

    def test_instance_change_after_snapshot_cannot_be_committed(self):
        with self.engine.journal.transaction() as tx:
            tx.update("instances", "instance_id", self.instance, {"deleted_at": "2026-10-31T00:00:00Z"})
        with self.assertRaises(JournalUnavailable):
            _commit_verified_order_fills(self.engine, self.fingerprint, self.store, self.local, self.rounds)
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])
        self.assertIsNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key LIKE 'dydx_recovery_pending:%'"))

    def test_unowned_exposure_cannot_be_attributed_to_recovered_fills(self):
        with self.engine.journal.transaction() as tx:
            tx.insert("exposures", {"instrument_id": "BTC-USD-PERP.DYDX", "state": "syncing", "instance_id": None,
                                    "position_qty": "0.5", "open_orders": 0, "unconfirmed_cycles": 0,
                                    "detail": {}, "updated_at": "t"})
        self.local = _local_snapshot(self.engine)
        with self.assertRaises(JournalUnavailable):
            _commit_verified_order_fills(self.engine, self.fingerprint, self.store, self.local, self.rounds)
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])

    def test_existing_fill_with_conflicting_commission_rolls_back_batch(self):
        remote = self.rounds[0]["fills"][0]
        with self.engine.journal.transaction() as tx:
            tx.insert("fills", {"venue": "DYDX", "trade_id": remote["trade_id"], "client_order_id": "local",
                                "instance_id": self.instance, "instrument_id": remote["instrument_id"],
                                "side": remote["side"], "quantity": remote["quantity"], "price": remote["price"],
                                "commission": "0.02 USDC", "order_type": "MARKET", "liquidity_side": "TAKER",
                                "ts_event": "2026-10-30T00:00:00Z"})
            tx.execute("UPDATE intents SET filled_quantity='0.00003' WHERE client_order_id='local'")
        self.local = _local_snapshot(self.engine)
        with self.assertRaises(JournalUnavailable):
            _commit_verified_order_fills(self.engine, self.fingerprint, self.store, self.local, self.rounds)
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 1)
        self.assertIsNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key LIKE 'dydx_recovery_pending:%'"))

    def test_listener_failure_after_commit_still_leaves_restart_blocked(self):
        def fail_listener(events):
            if any(event["type"] == "dydx.recovery.fills_recorded" for event in events):
                raise RuntimeError("injected post-commit failure")
        self.engine.journal.add_listener(fail_listener)
        with self.assertRaises(RuntimeError):
            _commit_verified_order_fills(self.engine, self.fingerprint, self.store, self.local, self.rounds)
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 2)
        restarted = DydxDemoSession(self.engine, self.fingerprint, SimpleNamespace())
        with self.engine.journal.transaction() as tx:
            self.assertFalse(restarted._local_ready(tx, require_bound=True))
        self.assertFalse(restarted.allows_new_order())

    def test_isolated_end_to_end_requires_lock_chain_and_stream_fences(self):
        # Use a real file lock and a temporary ID store to simulate independent recovery after the node is
        # destroyed; no external service is connected.
        root = self.root / "isolated-dydx-id-store"
        store = self.store
        with self.assertRaises(DydxClientIdError):
            DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint)
        for options in ({"chain_id": "dydx-mainnet-1"}, {"heads": (149, 151, 152)},
                        {"monotonic": (0, 59, 120)}, {"change_before_commit": True},
                        {"header_ns": 1_800_000_000_000_000_001},
                        {"header_ns": 1_799_999_939_999_999_999},
                        {"walls": (1_800_000_000_000_000_000, 1_800_000_031_000_000_000)},
                        {"walls": (1_800_000_000_000_000_001, 1_800_000_000_000_000_000)}):
            with self.subTest(options=options):
                observer = _TestObserver()
                result = asyncio.run(_isolated_coordinator(self.engine, self.fingerprint, store, observer,
                                                           self.rounds, **options))
                self.assertEqual(result["status"], "pending")
                self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])
        observer = _TestObserver()
        result = asyncio.run(_isolated_coordinator(self.engine, self.fingerprint, store, observer, self.rounds))
        self.assertEqual(result, {"status": "account_pending", "reason": "fills_recorded"})
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 2)
        self.assertIsNotNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key LIKE 'dydx_recovery_pending:%'"))
        self.assertIsNone(self.engine.node)

    def test_fixed_native_sources_run_isolated_engine_and_account_lock(self):
        # The native interfaces use stand-ins; the journal, account lock and coordinator transaction use real isolated implementations.
        base = 1_793_318_400_000_000_000
        current, calls = [0], []
        observer = _TestObserver()
        network = object()
        class Http:
            def __init__(self, **kwargs):
                calls.append(("http", kwargs))
            async def fetch_and_cache_instruments(self):
                calls.append(("instruments",))
            async def request_testnet_chain_header(self):
                calls.append(("header",))
                return "dydx-testnet-4", 150 + current[0] // 60, base + current[0] * 1_000_000_000
        class Attempt:
            def __init__(self, url, address, subaccount, chain, proxy):
                calls.append(("observer", url, address, subaccount, chain, proxy))
            def start(self):
                calls.append(("start",))
            async def wait(self):
                return "connected"
            async def barrier(self):
                return await observer.barrier()
            async def close(self):
                return await observer.close()
        native = SimpleNamespace(DydxNetwork=SimpleNamespace(TESTNET=network), DydxHttpClient=Http,
                                 DydxRecoveryConnectAttempt=Attempt,
                                 get_dydx_ws_url=lambda value: "wss://test" if value is network else "wrong")
        original_wrapper = coordinator._recover_with_owned_lock
        async def accelerated(engine, fingerprint, observer_factory, capture, chain_head, **options):
            async def sleep(seconds):
                current[0] += seconds
            return await original_wrapper(engine, fingerprint, observer_factory, capture, chain_head,
                clock=lambda: current[0], wall_clock_ns=lambda: base + current[0] * 1_000_000_000, sleep=sleep,
                **options)
        async def capture(http, address, subaccount, *, fill_only=False, include_funding=False):
            # Fill backfill fetches fills only; the thaw sample fetches the full account and funding.
            self.assertNotEqual(fill_only, include_funding)
            calls.append(("capture" if fill_only else "account", address, subaccount))
            row = deepcopy(self.rounds[min(current[0] // 60, 2)])
            row["checked_at_ns"] = base + current[0] * 1_000_000_000
            if not fill_only:
                # Thaw samples keep sampling after the third round, and the height must keep increasing.
                row["indexer_height"] += current[0] // 60 - 2
            return row
        self.store.close()
        with patch.object(coordinator, "_load_native", return_value=native), \
             patch.object(coordinator, "_recover_with_owned_lock", side_effect=accelerated), \
             patch.object(coordinator, "_capture_round", side_effect=capture), \
             patch.object(coordinator, "_strict_recovery_proxy", return_value="http://proxy.invalid:8080"):
            result = asyncio.run(coordinator._recover_with_native_sources(self.engine, self.fingerprint))
        # The sample account still holds a position, so after the fills are booked the thaw fails and the marker stays.
        self.assertEqual(result, {"status": "account_pending", "reason": "account_not_flat"})
        self.assertEqual(calls[0], ("http", {"network": network, "proxy_url": "http://proxy.invalid:8080"}))
        self.assertIn(("observer", "wss://test", self.local["prepared"]["details"]["account_address"],
                       0, "dydx-testnet-4", "http://proxy.invalid:8080"), calls)
        self.assertEqual(sum(row[0] == "capture" for row in calls), 3)
        self.assertEqual(sum(row[0] == "account" for row in calls), 3)
        self.assertTrue(observer.closed)
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 2)
        with self.engine.journal.transaction() as tx:
            self.assertFalse(self.session._local_ready(tx, require_bound=True))

    def test_native_sources_reject_missing_interface_and_other_venues(self):
        for proxy, native in (("http://proxy.invalid:8080", None), (None, SimpleNamespace())):
            with self.subTest(proxy=proxy), patch.object(coordinator, "_load_native", return_value=native), \
                 patch.object(coordinator, "_strict_recovery_proxy", return_value=proxy):
                result = asyncio.run(coordinator._recover_with_native_sources(self.engine, self.fingerprint))
                self.assertEqual(result, {"status": "pending", "reason": "recovery_dependencies_unavailable"})
        self.engine.config = replace(self.engine.config, venue="BINANCE")
        try:
            with patch.object(coordinator, "_load_native") as load:
                result = asyncio.run(coordinator._recover_with_native_sources(self.engine, self.fingerprint))
                self.assertEqual(result, {"status": "pending", "reason": "account_unavailable"})
                load.assert_not_called()
        finally:
            self.engine.config = replace(self.engine.config, venue="DYDX")
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])

    def test_recovery_proxy_rejects_socks_and_unselected_proxy_without_leaking_address(self):
        cases = ({"HTTPS_PROXY": "socks5://user:secret@proxy.invalid:1080"},
                 {"ALL_PROXY": "http://proxy.invalid:8080"},
                 {"ALGOROVER_PROXY_URL": "socks5://user:secret@proxy.invalid:1080"})
        for environment in cases:
            with self.subTest(keys=list(environment)), patch.dict(os.environ, environment, clear=True), \
                 patch.object(coordinator, "_load_native") as native:
                result = asyncio.run(coordinator._recover_with_native_sources(self.engine, self.fingerprint))
                self.assertEqual(result, {"status": "pending", "reason": "recovery_dependencies_unavailable"})
                self.assertNotIn("secret", str(result))
                self.assertNotIn("proxy.invalid", str(result))
                native.assert_not_called()
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.invalid:8080"}, clear=True):
            self.assertEqual(coordinator._strict_recovery_proxy(), "http://proxy.invalid:8080")
        with self.assertRaises(ValueError):
            coordinator._NativeRecoverySources("socks5://user:secret@proxy.invalid:1080")

    def test_recovery_proxy_validates_endpoint_and_configuration_precedence(self):
        for value in ("http://proxy.invalid:notaport", "http://proxy.invalid:99999",
                      "http://proxy.invalid:0", "http://proxy.invalid:", "http://proxy.invalid/path",
                      "http://proxy.invalid?", "http://proxy.invalid/#fragment", "http://user:secret@/",
                      "http://proxy.invalid:80 bad"):
            with self.subTest(value=value), patch.dict(os.environ, {"HTTPS_PROXY": value}, clear=True):
                with self.assertRaises(ValueError) as error:
                    coordinator._strict_recovery_proxy()
                self.assertEqual(str(error.exception), "dYdX recovery proxy unsupported")
        for environment, expected in (
            ({"ALGOROVER_PROXY_URL": "http://one:80", "HTTPS_PROXY": "http://two:80"}, "http://one:80"),
            ({"ALGOROVER_PROXY_URL": "http://one:80", "ALL_PROXY": "socks5://ignored:1080"}, "http://one:80"),
            ({"https_proxy": "https://one:443", "HTTPS_PROXY": "http://two:80"}, "https://one:443"),
            ({"HTTPS_PROXY": "http://one:80", "NO_PROXY": "*", "no_proxy": "*"}, "http://one:80"),
            ({"ALGOROVER_PROXY_MODE": "direct", "ALGOROVER_SYSTEM_PROXY_URL": "http://one:80"}, None),
            ({"ALGOROVER_PROXY_MODE": "direct", "HTTPS_PROXY": "http://one:80"}, "http://one:80"),
            ({}, None),
        ):
            with self.subTest(keys=list(environment)), patch.dict(os.environ, environment, clear=True):
                self.assertEqual(coordinator._strict_recovery_proxy(), expected)
        for name in ("ALL_PROXY", "all_proxy"):
            with self.subTest(name=name), patch.dict(os.environ, {name: "http://proxy.invalid:80"}, clear=True):
                with self.assertRaises(ValueError):
                    coordinator._strict_recovery_proxy()

    def test_stream_change_after_commit_remains_pending_and_cannot_start(self):
        observer = _TestObserver(change_at=9)
        result = asyncio.run(_isolated_coordinator(self.engine, self.fingerprint, self.store, observer, self.rounds))
        self.assertEqual(result, {"status": "pending", "reason": "stream_changed_after_commit"})
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 2)
        with self.engine.journal.transaction() as tx:
            self.assertFalse(self.session._local_ready(tx, require_bound=True))

    def test_advancing_realistic_timestamps_and_delayed_chain_head(self):
        # Simulate REST, the block head and the monotonic clock advancing together; no real Indexer or chain node is accessed.
        base_ns = 1_793_318_400_000_000_000

        async def run(delay):
            now = [0]
            sampled, headers = [], []
            async def capture():
                row = deepcopy(self.rounds[len(sampled)])
                row["checked_at_ns"] = base_ns + now[0] * 1_000_000_000
                sampled.append((row["checked_at_ns"], row["indexer_height"]))
                return row
            async def chain():
                now[0] += delay
                header = ("dydx-testnet-4", 150 + len(headers),
                          base_ns + (now[0] - 2) * 1_000_000_000)
                headers.append(header)
                return header
            async def sleep(seconds):
                now[0] += seconds
            result = await _coordinate_recovery(
                self.engine, self.fingerprint, self.store, _TestObserver(), capture, chain,
                clock=lambda: now[0], wall_clock_ns=lambda: base_ns + now[0] * 1_000_000_000,
                sleep=sleep,
            )
            return result, sampled, headers

        # The response takes too long; even if it spans a sampling cycle it cannot count as valid three-round evidence.
        for delay in (31, 65):
            with self.subTest(delay=delay):
                result, sampled, headers = asyncio.run(run(delay))
                self.assertEqual(result, {"status": "pending", "reason": "chain_or_indexer_unverified"})
                self.assertEqual(len(sampled), 1)
                self.assertEqual(len(headers), 1)
                self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])

        result, sampled, headers = asyncio.run(run(20))
        self.assertEqual(result, {"status": "account_pending", "reason": "fills_recorded"})
        self.assertEqual(sampled, [(base_ns, 150), (base_ns + 80_000_000_000, 151),
                                   (base_ns + 160_000_000_000, 152)])
        self.assertEqual([header[1] for header in headers], [150, 151, 152])
        self.assertEqual([header[2] for header in headers],
                         [base_ns + n * 1_000_000_000 for n in (18, 98, 178)])
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 2)
        with self.engine.journal.transaction() as tx:
            self.assertFalse(self.session._local_ready(tx, require_bound=True))

    def test_chain_tls_and_proxy_failures_remain_diagnostic_without_leaking_details(self):
        async def capture():
            return deepcopy(self.rounds[0])
        async def run(message):
            async def chain():
                raise RuntimeError(message)
            return await _coordinate_recovery(self.engine, self.fingerprint, self.store, _TestObserver(), capture, chain)
        for message, reason in (("certificate verify failed secret", "chain_tls_unverified"),
                                ("testnet chain header connection or TLS validation failed", "chain_connection_or_tls_unverified"),
                                ("proxy unavailable secret", "chain_proxy_unavailable"),
                                ("connection failed secret", "chain_header_unavailable")):
            with self.subTest(reason=reason):
                result = asyncio.run(run(message))
                self.assertEqual(result, {"status": "pending", "reason": reason})
                self.assertNotIn("secret", str(result))
                self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])

    def test_new_late_fill_is_not_silently_replayed_or_auto_thawed(self):
        first = asyncio.run(_isolated_coordinator(self.engine, self.fingerprint, self.store, _TestObserver(), self.rounds))
        self.assertEqual(first["status"], "account_pending")
        late = deepcopy(self.rounds)
        for sample in late:
            sample["orders"][0]["total_filled"] = "0.00009"
            sample["fills"].append({**sample["fills"][0], "trade_id": "late", "quantity": "0.00001"})
            sample["fill_ids"].append("late")
            sample["report_ids"].append("late")
        result = asyncio.run(_isolated_coordinator(self.engine, self.fingerprint, self.store, _TestObserver(), late))
        self.assertEqual(result["status"], "pending")
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 2)
        with self.engine.journal.transaction() as tx:
            self.assertFalse(self.session._local_ready(tx, require_bound=True))

    def test_barrier_timeout_after_commit_preserves_pending_marker(self):
        result = asyncio.run(_isolated_coordinator(self.engine, self.fingerprint, self.store,
                                                    _TestObserver(timeout_at=9), self.rounds))
        self.assertEqual(result, {"status": "pending", "reason": "stream_unavailable_after_commit"})
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 2)
        with self.engine.journal.transaction() as tx:
            self.assertFalse(self.session._local_ready(tx, require_bound=True))

    def test_closed_account_lease_cannot_commit(self):
        self.store.close()
        result = asyncio.run(_isolated_coordinator(self.engine, self.fingerprint, self.store, _TestObserver(), self.rounds))
        self.assertEqual(result["status"], "pending")
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])

    def test_owned_wrapper_refuses_old_node_lock_and_missing_store(self):
        called = []
        async def observer_factory(*_):
            called.append(True)
            return _TestObserver()
        async def unavailable():
            raise AssertionError("账户锁未取得时不能发起网络查询")
        root = self.root / "isolated-dydx-id-store"
        result = asyncio.run(_recover_with_owned_lock(self.engine, self.fingerprint,
                                                       observer_factory, unavailable, unavailable))
        self.assertEqual(result["status"], "pending")
        with self.engine.journal.transaction() as tx:
            tx.set_meta("venue_account_id", "b" * 64)
        result = asyncio.run(_recover_with_owned_lock(self.engine, self.fingerprint,
                                                       observer_factory, unavailable, unavailable))
        self.assertEqual(result, {"status": "pending", "reason": "local_snapshot_unavailable"})
        with self.engine.journal.transaction() as tx:
            tx.set_meta("venue_account_id", self.fingerprint)
        missing = self.root / "missing-id-store"
        with patch("algorover.trading_engine.venue_specific.dydx.recovery_coordinator.default_store_root", return_value=missing):
            result = asyncio.run(_recover_with_owned_lock(self.engine, self.fingerprint,
                                                           observer_factory, unavailable, unavailable))
        self.assertEqual(result["status"], "pending")
        self.assertFalse(missing.exists())
        self.assertEqual(called, [])
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])

    def test_owned_wrapper_does_not_block_event_loop_on_busy_initialization_lock(self):
        root = self.root / "isolated-dydx-id-store"
        self.store.close()
        fd = os.open(root / "init.lock", os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        async def unused(*_):
            raise AssertionError("初始化锁繁忙时不能发起请求")
        async def run():
            ticked = asyncio.Event()
            async def tick():
                await asyncio.sleep(0)
                ticked.set()
            request = asyncio.create_task(_recover_with_owned_lock(self.engine, self.fingerprint, unused, unused, unused))
            heartbeat = asyncio.create_task(tick())
            result = await asyncio.wait_for(request, timeout=1)
            await asyncio.wait_for(heartbeat, timeout=1)
            self.assertEqual(result["status"], "pending")
            self.assertTrue(ticked.is_set())
        try:
            asyncio.run(run())
        finally:
            os.close(fd)
        store = DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
        store.close()

    def test_owned_wrapper_reopens_existing_mapping_without_modifying_store(self):
        root, database = self.root / "isolated-dydx-id-store", self.store._directory / "ids.sqlite3"
        self.store.close()
        before = database.read_bytes()
        observer = _TestObserver()
        snapshots, heads, times = iter(self.rounds), iter((150, 151, 152)), iter((0, 60, 120))
        async def factory(address, subaccount):
            self.assertEqual((address, subaccount), (self.rounds[0]["address"], 0))
            return observer
        async def capture():
            return deepcopy(next(snapshots))
        async def chain():
            return ("dydx-testnet-4", next(heads), 1_800_000_000_000_000_000)
        async def sleep(_):
            return None
        result = asyncio.run(_recover_with_owned_lock(self.engine, self.fingerprint, factory, capture, chain,
                                                      clock=lambda: next(times), wall_clock_ns=lambda: 1_800_000_000_000_000_000, sleep=sleep))
        self.assertEqual(result, {"status": "account_pending", "reason": "fills_recorded"})
        self.assertTrue(observer.closed)
        self.assertEqual(database.read_bytes(), before)
        store = DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
        try:
            store.open_existing_readonly()
            mapping = self.local["mapping"]
            self.assertTrue(store.verify_reserved_mapping(self.local["intent"]["intent_id"], "local",
                                                          mapping["numeric_id"], mapping["metadata"]))
        finally:
            store.close()

    def test_owned_wrapper_rejects_changed_reserved_mapping_without_allocating(self):
        root, database = self.root / "isolated-dydx-id-store", self.store._directory / "ids.sqlite3"
        self.store.close()
        before = database.read_bytes()
        intent_id = self.local["intent"]["intent_id"]
        with self.engine.journal.transaction() as tx:
            mapping = json.loads(tx.meta(f"dydx_client_id:{intent_id}"))
            mapping["numeric_id"] += 1
            tx.set_meta(f"dydx_client_id:{intent_id}", json.dumps(mapping))
        async def unused(*_):
            raise AssertionError("编号未核实不能创建观察器或请求网络")
        result = asyncio.run(_recover_with_owned_lock(self.engine, self.fingerprint, unused, unused, unused))
        self.assertEqual(result, {"status": "pending", "reason": "reserved_identity_mismatch"})
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])

    def test_owned_wrapper_cancellation_releases_store_and_observer(self):
        root = self.root / "isolated-dydx-id-store"
        self.store.close()
        observer = _TestObserver()
        async def run():
            waiting = asyncio.Event()
            never = asyncio.Event()
            async def factory(*_):
                return observer
            async def capture():
                return deepcopy(self.rounds[0])
            async def chain():
                return ("dydx-testnet-4", 150, 1_800_000_000_000_000_000)
            async def sleep(_):
                waiting.set()
                await never.wait()
            task = asyncio.create_task(_recover_with_owned_lock(self.engine, self.fingerprint, factory,
                                                                capture, chain, wall_clock_ns=lambda: 1_800_000_000_000_000_000, sleep=sleep))
            await asyncio.wait_for(waiting.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        asyncio.run(run())
        self.assertTrue(observer.closed)
        store = DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
        store.close()
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])

    def test_invalid_observer_factory_returns_pending_and_holds_lock(self):
        root = self.root / "isolated-dydx-id-store"
        self.store.close()
        async def factory(*_):
            return None
        async def unused():
            raise AssertionError("无有效观察器时不能采样")
        held = []
        with patch.object(coordinator, "quarantine", side_effect=lambda store, observer, closing: held.append(store)):
            result = asyncio.run(_recover_with_owned_lock(self.engine, self.fingerprint, factory, unused, unused))
        self.assertEqual(result["status"], "pending")
        with self.assertRaises(DydxClientIdError):
            DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
        held[0].close()
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])

    def test_observer_factory_exception_returns_pending_and_holds_lock(self):
        root = self.root / "isolated-dydx-id-store"
        self.store.close()
        async def unused():
            raise AssertionError("观察器构造失败时不能采样")
        for error in (AttributeError("observer unavailable"), RuntimeError("observer unavailable"), asyncio.TimeoutError()):
            async def factory(*_):
                raise error
            with self.subTest(error=type(error).__name__):
                held = []
                with patch.object(coordinator, "quarantine", side_effect=lambda store, observer, closing: held.append(store)):
                    result = asyncio.run(_recover_with_owned_lock(self.engine, self.fingerprint, factory, unused, unused))
                self.assertEqual(result["status"], "pending")
                with self.assertRaises(DydxClientIdError):
                    DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
                held[0].close()

    def test_observer_close_requires_explicit_success_contract(self):
        self.store.close()
        class BadClose(_TestObserver):
            async def barrier(self):
                return None
            async def close(self):
                return "unfinished"
        async def factory(*_):
            return BadClose()
        async def unused():
            raise AssertionError("观察器未就绪时不能采样")
        held = []
        with patch.object(coordinator, "quarantine", side_effect=lambda store, observer, closing: held.append(store)):
            result = asyncio.run(_recover_with_owned_lock(self.engine, self.fingerprint, factory, unused, unused))
        self.assertEqual(result, {"status": "pending", "reason": "observer_close_failed"})
        held[0].close()

    def test_fully_filled_ioc_commits_as_filled(self):
        # After backfill a fully filled IOC ends locally as filled, and a replay is idempotent.
        for row in self.rounds:
            row["orders"][0].update(status="FILLED", total_filled="0.0001")
            venue = row["orders"][0]["venue_order_id"]
            own = [fill for fill in row["fills"] if fill["venue_order_id"] == venue]
            # Top the fills up so their total equals the order quantity.
            others = sum(Decimal(fill["quantity"]) for fill in own[1:])
            own[0]["quantity"] = str(Decimal("0.0001") - others)
        self.assertTrue(_commit_verified_order_fills(self.engine, self.fingerprint, self.store, self.local, self.rounds))
        intent = self.engine.journal.query_one("SELECT state, filled_quantity FROM intents WHERE client_order_id='local'")
        self.assertEqual((intent["state"], intent["filled_quantity"]), ("filled", "0.0001"))
        from algorover.trading_engine.venue_specific.dydx.recovery_guard import recovery_journal_access
        with recovery_journal_access(self.engine):
            latest = _local_snapshot(self.engine)
        self.assertFalse(_commit_verified_order_fills(self.engine, self.fingerprint, self.store, latest, self.rounds))

    def test_fully_filled_ioc_reported_canceled_commits_as_filled(self):
        # Observed on testnet: a fully filled IOC is later reported as CANCELED by the Indexer; locally it should still be recorded as filled.
        for row in self.rounds:
            row["orders"][0].update(status="CANCELED", total_filled="0.0001")
            venue = row["orders"][0]["venue_order_id"]
            own = [fill for fill in row["fills"] if fill["venue_order_id"] == venue]
            others = sum(Decimal(fill["quantity"]) for fill in own[1:])
            own[0]["quantity"] = str(Decimal("0.0001") - others)
        self.assertTrue(_commit_verified_order_fills(self.engine, self.fingerprint, self.store, self.local, self.rounds))
        intent = self.engine.journal.query_one("SELECT state, filled_quantity FROM intents WHERE client_order_id='local'")
        self.assertEqual((intent["state"], intent["filled_quantity"]), ("filled", "0.0001"))
        from algorover.trading_engine.venue_specific.dydx.recovery_guard import recovery_journal_access
        with recovery_journal_access(self.engine):
            latest = _local_snapshot(self.engine)
        self.assertFalse(_commit_verified_order_fills(self.engine, self.fingerprint, self.store, latest, self.rounds))

    def test_thaw_clears_pending_marker_when_account_flat(self):
        # Thaw after a real commit: with a flat account, terminal orders and an unchanged private stream the
        # marker is cleared, and the external close only goes into the event diagnostics.
        from algorover.trading_engine.venue_specific.dydx.recovery_thaw import thaw_after_recovery
        from test_dydx_recovery_thaw import flat_rounds
        self.assertTrue(_commit_verified_order_fills(self.engine, self.fingerprint, self.store, self.local, self.rounds))
        _, account_rounds = flat_rounds()
        samples, times = iter(account_rounds), iter((0, 60, 120))
        async def capture_account():
            return deepcopy(next(samples))
        async def sleep(_seconds):
            return None
        fills_before = self.engine.journal.query_all("SELECT * FROM fills")
        result = asyncio.run(thaw_after_recovery(self.engine, self.fingerprint, _TestObserver(), capture_account,
                                                 clock=lambda: next(times), sleep=sleep))
        self.assertEqual(result, {"status": "thawed", "reason": "account_flat_verified"})
        self.assertIsNone(self.engine.journal.query_one("SELECT 1 FROM meta WHERE key LIKE 'dydx_recovery_pending:%'"))
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), fills_before)
        events = [event for event in self.engine.journal.events_since(0, types=("dydx.recovery.account_thawed",))]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["external_fill_count"], 1)
        # The external close is registered as seen history, so the later flat baseline will not take it for an unknown new fill.
        history = json.loads(self.engine.journal.query_one(
            "SELECT value FROM meta WHERE key = 'dydx_history_seen'")["value"])
        self.assertEqual(history["fingerprint"], self.fingerprint)
        self.assertIn("external", history["fill_ids"])
        self.assertNotIn("trade", history["fill_ids"])
        # The backfilled fills have been checked against the flat account, so the later baseline will not
        # treat them as an unbooked net-position delta again.
        for row in self.engine.journal.query_all("SELECT filled_quantity, reconciled_filled FROM intents"):
            self.assertEqual(row["reconciled_filled"], row["filled_quantity"])
        session = DydxDemoSession(self.engine, self.fingerprint, SimpleNamespace())
        with self.engine.journal.transaction() as tx:
            self.assertTrue(session._local_ready(tx, require_bound=True))
            # None means the net position cannot be explained; a flat account must be explainable.
            self.assertIsNotNone(session._position_updates(tx, []))

    def test_thaw_keeps_marker_when_stream_changes(self):
        from algorover.trading_engine.venue_specific.dydx.recovery_thaw import thaw_after_recovery
        from test_dydx_recovery_thaw import flat_rounds
        self.assertTrue(_commit_verified_order_fills(self.engine, self.fingerprint, self.store, self.local, self.rounds))
        _, account_rounds = flat_rounds()
        samples, times = iter(account_rounds), iter((0, 60, 120))
        async def capture_account():
            return deepcopy(next(samples))
        async def sleep(_seconds):
            return None
        result = asyncio.run(thaw_after_recovery(self.engine, self.fingerprint, _TestObserver(change_at=4),
                                                 capture_account, clock=lambda: next(times), sleep=sleep))
        self.assertEqual(result, {"status": "account_pending", "reason": "stream_changed"})
        self.assertIsNotNone(self.engine.journal.query_one("SELECT 1 FROM meta WHERE key LIKE 'dydx_recovery_pending:%'"))

    def test_native_unit_close_result_releases_lock(self):
        # PyO3 turns the native close's Ok(()) into an empty tuple; this must count as a confirmed close and
        # must not quarantine the account lock.
        root = self.root / "isolated-dydx-id-store"
        self.store.close()
        class NativeClose(_TestObserver):
            async def barrier(self):
                return None
            async def close(self):
                self.closed = True
                return ()
        observer = NativeClose()
        async def factory(*_):
            return observer
        async def unused():
            raise AssertionError("观察器未就绪时不能采样")
        with (patch.object(coordinator, "_INITIAL_BARRIER_INTERVAL", 0),
              patch.object(coordinator, "quarantine", side_effect=AssertionError("不应隔离"))):
            result = asyncio.run(_recover_with_owned_lock(self.engine, self.fingerprint, factory, unused, unused))
        self.assertEqual(result, {"status": "pending", "reason": "stream_unavailable"})
        self.assertTrue(observer.closed)
        DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True).close()

    def test_quarantine_accepts_native_unit_close_result(self):
        self.assertTrue(recovery_quarantine.close_confirmed(None))
        self.assertTrue(recovery_quarantine.close_confirmed(()))
        self.assertFalse(recovery_quarantine.close_confirmed("unfinished"))
        self.assertFalse(recovery_quarantine.close_confirmed((0, 1)))

    def test_initial_barrier_waits_for_subscription_snapshot(self):
        class LateCursor(_TestObserver):
            async def barrier(self):
                if self.calls < 2:
                    self.calls += 1
                    return None
                return await super().barrier()
        with patch.object(coordinator, "_INITIAL_BARRIER_INTERVAL", 0):
            result = asyncio.run(_isolated_coordinator(self.engine, self.fingerprint, self.store, LateCursor(),
                                                       self.rounds))
        self.assertEqual(result, {"status": "account_pending", "reason": "fills_recorded"})

    def test_second_cancellation_waits_for_observer_close_and_releases_lock(self):
        root = self.root / "isolated-dydx-id-store"
        self.store.close()
        async def run():
            sampling, close_started, release_close = asyncio.Event(), asyncio.Event(), asyncio.Event()
            class SlowClose(_TestObserver):
                async def close(self):
                    close_started.set()
                    await release_close.wait()
                    self.closed = True
            observer = SlowClose()
            async def factory(*_):
                return observer
            async def capture():
                return deepcopy(self.rounds[0])
            async def chain():
                return ("dydx-testnet-4", 150, 1_800_000_000_000_000_000)
            async def sleep(_):
                sampling.set()
                await asyncio.Event().wait()
            task = asyncio.create_task(_recover_with_owned_lock(self.engine, self.fingerprint, factory,
                                                                capture, chain, wall_clock_ns=lambda: 1_800_000_000_000_000_000, sleep=sleep))
            await asyncio.wait_for(sampling.wait(), timeout=2)
            task.cancel()
            await asyncio.wait_for(close_started.wait(), timeout=2)
            task.cancel()
            await asyncio.sleep(0)
            release_close.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(observer.closed)
        asyncio.run(run())
        store = DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
        store.close()
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])

    def test_cancel_after_commit_preserves_pending_and_releases_resources(self):
        root = self.root / "isolated-dydx-id-store"
        self.store.close()
        async def run():
            post_barrier = asyncio.Event()
            class PausedObserver(_TestObserver):
                async def barrier(self):
                    self.calls += 1
                    if self.calls == 9:
                        post_barrier.set()
                        await asyncio.Event().wait()
                    return self.cursor
            observer = PausedObserver()
            samples, heads, times = iter(self.rounds), iter((150, 151, 152)), iter((0, 60, 120))
            async def factory(*_):
                return observer
            async def capture():
                return deepcopy(next(samples))
            async def chain():
                return ("dydx-testnet-4", next(heads), 1_800_000_000_000_000_000)
            async def sleep(_):
                return None
            task = asyncio.create_task(_recover_with_owned_lock(self.engine, self.fingerprint, factory, capture, chain,
                clock=lambda: next(times), wall_clock_ns=lambda: 1_800_000_000_000_000_000, sleep=sleep))
            await asyncio.wait_for(post_barrier.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(observer.closed)
        asyncio.run(run())
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 2)
        with self.engine.journal.transaction() as tx:
            self.assertFalse(self.session._local_ready(tx, require_bound=True))
        store = DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
        store.close()

    def test_close_timeout_reports_pending_and_quarantines_lock(self):
        root = self.root / "isolated-dydx-id-store"
        self.store.close()
        async def run():
            release = asyncio.Event()
            class ResistantObserver(_TestObserver):
                async def close(self):
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        await release.wait()
                    self.closed = True
            observer = ResistantObserver()
            async def factory(*_):
                return observer
            async def capture():
                return deepcopy(self.rounds[0])
            async def wrong_chain():
                return ("dydx-mainnet-1", 150, 1_800_000_000_000_000_000)
            held = []
            with patch("algorover.trading_engine.venue_specific.dydx.recovery_coordinator._OBSERVER_CLOSE_TIMEOUT", 0.01), \
                 patch.object(coordinator, "quarantine", side_effect=lambda store, value, closing: held.append(store)):
                result = await _recover_with_owned_lock(self.engine, self.fingerprint, factory, capture, wrong_chain,
                                                         wall_clock_ns=lambda: 1_800_000_000_000_000_000)
            self.assertEqual(result, {"status": "pending", "reason": "observer_close_failed"})
            self.assertFalse(observer.closed)
            with self.assertRaises(DydxClientIdError):
                DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
            release.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertTrue(observer.closed)
            held[0].close()
        asyncio.run(run())

    def test_quarantine_retains_flock_until_close_confirmed(self):
        # A real flock in an isolated directory simulates the race between the old Engine exiting and the new Engine restarting.
        root = self.root / "isolated-dydx-id-store"
        reached, allow = threading.Event(), threading.Event()
        attempts = []
        class FlakyObserver:
            async def close(self):
                attempts.append(1)
                if len(attempts) >= 3:
                    reached.set()
                if not allow.is_set():
                    raise RuntimeError("清理尚未完成")
                return None
        with patch.object(recovery_quarantine, "_RETRY_SECONDS", 0.01):
            try:
                recovery_quarantine.quarantine(self.store, FlakyObserver())
                self.assertTrue(reached.wait(2))
                with self.assertRaises(DydxClientIdError):
                    DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
                # The faulty account does not hold the flock of other subaccounts.
                other = DydxClientIdStore.acquire(root, "dydx-testnet-4", "b" * 64)
                other.close()
            finally:
                allow.set()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                with recovery_quarantine._lock:
                    pending = id(self.store) in recovery_quarantine._entries
                if not pending:
                    break
                time.sleep(0.01)
            self.assertFalse(pending)
        restarted = DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
        restarted.close()
        with self.assertRaises(ValueError):
            recovery_quarantine.quarantine(self.store, FlakyObserver())

    def test_quarantine_without_handle_keeps_lock_for_process_lifetime(self):
        root = self.root / "isolated-dydx-id-store"
        recovery_quarantine.quarantine(self.store, None)
        try:
            with recovery_quarantine._lock:
                self.assertIs(recovery_quarantine._entries[id(self.store)][0], self.store)
            with self.assertRaises(DydxClientIdError):
                DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
        finally:
            # Only the test teardown cleans the isolated directory; in production an unknown connection must hold the lock until the process ends.
            with recovery_quarantine._lock:
                recovery_quarantine._entries.pop(id(self.store), None)
            self.store.close()

    def test_quarantine_terminal_uncertainty_stops_retry_but_keeps_lock(self):
        root = self.root / "isolated-dydx-id-store"
        status_checked = threading.Event()
        class UncertainOwner:
            async def close(self):
                raise RuntimeError("清理结果未知")
            def status(self):
                status_checked.set()
                return "failed_uncertain"
        recovery_quarantine.quarantine(self.store, UncertainOwner())
        try:
            self.assertTrue(status_checked.wait(2))
            with self.assertRaises(DydxClientIdError):
                DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
            with recovery_quarantine._lock:
                self.assertIn(id(self.store), recovery_quarantine._entries)
        finally:
            # Only cleans the isolated test directory; a real unknown state must wait for the process to exit.
            with recovery_quarantine._lock:
                recovery_quarantine._entries.pop(id(self.store), None)
            self.store.close()

    def test_quarantine_conflicting_observers_never_release_account(self):
        root = self.root / "isolated-dydx-id-store"
        entered, release = threading.Event(), threading.Event()
        class Observer:
            async def close(self):
                entered.set()
                release.wait(2)
                return None
        first, second = Observer(), Observer()
        threads_before = set(threading.enumerate())
        recovery_quarantine.quarantine(self.store, first)
        try:
            self.assertTrue(entered.wait(2))
            worker = next(thread for thread in threading.enumerate()
                          if thread not in threads_before and thread.name == "algorover-dydx-quarantine")
            recovery_quarantine.quarantine(self.store, first)  # Replaying the same observer is idempotent.
            recovery_quarantine.quarantine(self.store, second)
            release.set()
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
            with self.assertRaises(DydxClientIdError):
                DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
            with recovery_quarantine._lock:
                self.assertIn(id(self.store), recovery_quarantine._conflicts)
        finally:
            release.set()
            with recovery_quarantine._lock:
                recovery_quarantine._conflicts.pop(id(self.store), None)
                recovery_quarantine._entries.pop(id(self.store), None)
            self.store.close()

    def test_cancel_during_observer_factory_quarantines_unknown_connection(self):
        root = self.root / "isolated-dydx-id-store"
        self.store.close()
        held = []
        async def run():
            started = asyncio.Event()
            async def factory(*_):
                started.set()
                await asyncio.Event().wait()
            async def unused():
                raise AssertionError("观察器未连接时不能采样")
            task = asyncio.create_task(_recover_with_owned_lock(self.engine, self.fingerprint, factory, unused, unused))
            await asyncio.wait_for(started.wait(), timeout=2)
            task.cancel()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        with patch.object(coordinator, "quarantine", side_effect=lambda store, observer, closing: held.append((store, observer))):
            asyncio.run(run())
        self.assertIsNone(held[0][1])
        with self.assertRaises(DydxClientIdError):
            DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
        held[0][0].close()

    def test_native_source_before_ws_failure_or_cancellation_releases_lock(self):
        # When Indexer initialization has not triggered the WS yet, neither an ordinary failure nor a
        # cancellation should quarantine the account permanently.
        root = self.root / "isolated-dydx-id-store"
        self.store.close()
        class Http:
            failure = RuntimeError("indexer unavailable")
            def __init__(self, **_):
                pass
            async def fetch_and_cache_instruments(self):
                raise self.failure
            async def request_testnet_chain_header(self):
                raise AssertionError("尚未采样")
        native = SimpleNamespace(DydxNetwork=SimpleNamespace(TESTNET=1), DydxHttpClient=Http,
                                 DydxRecoveryConnectAttempt=object, get_dydx_ws_url=lambda _: "wss://test")
        with patch.object(coordinator, "_load_native", return_value=native), \
             patch.object(coordinator, "_strict_recovery_proxy", return_value=None), \
             patch.object(coordinator, "quarantine") as quarantine:
            for failure in (RuntimeError("indexer unavailable"), asyncio.TimeoutError()):
                Http.failure = failure
                with self.subTest(failure=type(failure).__name__):
                    result = asyncio.run(coordinator._recover_with_native_sources(self.engine, self.fingerprint))
                    self.assertEqual(result["status"], "pending")
                    quarantine.assert_not_called()
                    store = DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
                    store.close()

        async def run_cancel():
            entered = asyncio.Event()
            class SlowHttp(Http):
                async def fetch_and_cache_instruments(self):
                    entered.set()
                    await asyncio.Event().wait()
            native.DydxHttpClient = SlowHttp
            task = asyncio.create_task(coordinator._recover_with_native_sources(self.engine, self.fingerprint))
            await asyncio.wait_for(entered.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        with patch.object(coordinator, "_load_native", return_value=native), \
             patch.object(coordinator, "_strict_recovery_proxy", return_value=None), \
             patch.object(coordinator, "quarantine") as quarantine:
            asyncio.run(run_cancel())
            quarantine.assert_not_called()
            store = DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
            store.close()

    def test_native_ws_connect_failure_and_cancel_keep_unknown_actor_locked(self):
        root = self.root / "isolated-dydx-id-store"
        self.store.close()
        class Http:
            def __init__(self, **_):
                pass
            async def fetch_and_cache_instruments(self):
                pass
            async def request_testnet_chain_header(self):
                raise AssertionError("尚未采样")
        class FailedAttempt:
            def __init__(self, *_):
                pass
            def start(self):
                pass
            async def wait(self):
                raise RuntimeError("连接失败但 actor 状态未知")
            async def close(self):
                raise RuntimeError("actor 尚未结束")
        native = SimpleNamespace(DydxNetwork=SimpleNamespace(TESTNET=1), DydxHttpClient=Http,
                                 DydxRecoveryConnectAttempt=FailedAttempt, get_dydx_ws_url=lambda _: "wss://test")
        held = []
        with patch.object(coordinator, "_load_native", return_value=native), \
             patch.object(coordinator, "_strict_recovery_proxy", return_value=None), \
             patch.object(coordinator, "quarantine", side_effect=lambda store, observer, closing: held.append(store)):
            result = asyncio.run(coordinator._recover_with_native_sources(self.engine, self.fingerprint))
            self.assertEqual(result["status"], "pending")
            with self.assertRaises(DydxClientIdError):
                DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
            held.pop().close()

            async def run_cancel():
                entered = asyncio.Event()
                class SlowAttempt(FailedAttempt):
                    async def wait(self):
                        entered.set()
                        await asyncio.Event().wait()
                native.DydxRecoveryConnectAttempt = SlowAttempt
                task = asyncio.create_task(coordinator._recover_with_native_sources(self.engine, self.fingerprint))
                await asyncio.wait_for(entered.wait(), timeout=2)
                task.cancel()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            asyncio.run(run_cancel())
            with self.assertRaises(DydxClientIdError):
                DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
            held.pop().close()

    def test_native_owner_clean_and_uncertain_connect_outcomes(self):
        root = self.root / "isolated-dydx-id-store"
        self.store.close()
        class Http:
            def __init__(self, **_):
                pass
            async def fetch_and_cache_instruments(self):
                pass
            async def request_testnet_chain_header(self):
                raise AssertionError("尚未采样")
        class Attempt:
            status = "failed_clean"
            close_success = True
            fail_start = False
            closed = 0
            def __init__(self, *_):
                pass
            def start(self):
                if self.fail_start:
                    raise RuntimeError("启动结果未知")
            async def wait(self):
                return self.status
            async def close(self):
                type(self).closed += 1
                if not self.close_success:
                    raise RuntimeError("尚未清理")
                return None
        native = SimpleNamespace(DydxNetwork=SimpleNamespace(TESTNET=1), DydxHttpClient=Http,
                                 DydxRecoveryConnectAttempt=Attempt, get_dydx_ws_url=lambda _: "wss://test")
        cases = (("failed_clean", True, False), ("failed_clean", False, False),
                 ("failed_uncertain", True, False), ("failed_uncertain", False, False),
                 ("failed_uncertain", False, True))
        with patch.object(coordinator, "_load_native", return_value=native), \
             patch.object(coordinator, "_strict_recovery_proxy", return_value=None):
            for status, close_success, fail_start in cases:
                with self.subTest(status=status, close_success=close_success, fail_start=fail_start):
                    Attempt.status, Attempt.close_success, Attempt.fail_start, Attempt.closed = status, close_success, fail_start, 0
                    held = []
                    with patch.object(coordinator, "quarantine", side_effect=lambda store, owner, closing: held.append((store, owner))):
                        result = asyncio.run(coordinator._recover_with_native_sources(self.engine, self.fingerprint))
                    self.assertEqual(result["status"], "pending")
                    self.assertEqual(Attempt.closed, 1)
                    if close_success:
                        self.assertEqual(held, [])
                        store = DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
                        store.close()
                    else:
                        self.assertIsInstance(held[0][1], Attempt)
                        with self.assertRaises(DydxClientIdError):
                            DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
                        held[0][0].close()

    def test_native_owner_construction_failure_is_before_network_and_releases_lock(self):
        root = self.root / "isolated-dydx-id-store"
        self.store.close()
        class Http:
            def __init__(self, **_):
                pass
            async def fetch_and_cache_instruments(self):
                pass
            async def request_testnet_chain_header(self):
                raise AssertionError("尚未采样")
        class BadAttempt:
            def __init__(self, *_):
                raise ValueError("owner 参数无效，尚未发起网络连接")
        native = SimpleNamespace(DydxNetwork=SimpleNamespace(TESTNET=1), DydxHttpClient=Http,
                                 DydxRecoveryConnectAttempt=BadAttempt, get_dydx_ws_url=lambda _: "wss://test")
        with patch.object(coordinator, "_load_native", return_value=native), \
             patch.object(coordinator, "_strict_recovery_proxy", return_value=None), \
             patch.object(coordinator, "quarantine") as quarantine:
            result = asyncio.run(coordinator._recover_with_native_sources(self.engine, self.fingerprint))
            self.assertEqual(result["status"], "pending")
            quarantine.assert_not_called()
        store = DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
        store.close()

    def test_native_owner_wait_double_cancel_keeps_lock_until_close_completes(self):
        root = self.root / "isolated-dydx-id-store"
        self.store.close()
        async def run():
            waiting, closing, allow_close = asyncio.Event(), asyncio.Event(), asyncio.Event()
            class Http:
                def __init__(self, **_):
                    pass
                async def fetch_and_cache_instruments(self):
                    pass
                async def request_testnet_chain_header(self):
                    raise AssertionError("尚未采样")
            class Attempt:
                def __init__(self, *_):
                    pass
                def start(self):
                    pass
                async def wait(self):
                    waiting.set()
                    await asyncio.Event().wait()
                async def close(self):
                    closing.set()
                    await allow_close.wait()
            native = SimpleNamespace(DydxNetwork=SimpleNamespace(TESTNET=1), DydxHttpClient=Http,
                                     DydxRecoveryConnectAttempt=Attempt, get_dydx_ws_url=lambda _: "wss://test")
            with patch.object(coordinator, "_load_native", return_value=native), \
                 patch.object(coordinator, "_strict_recovery_proxy", return_value=None), \
                 patch.object(coordinator, "quarantine") as quarantine:
                task = asyncio.create_task(coordinator._recover_with_native_sources(self.engine, self.fingerprint))
                await asyncio.wait_for(waiting.wait(), timeout=2)
                task.cancel()
                await asyncio.wait_for(closing.wait(), timeout=2)
                task.cancel()
                with self.assertRaises(DydxClientIdError):
                    DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
                allow_close.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                quarantine.assert_not_called()
        asyncio.run(run())
        store = DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
        store.close()

    def test_quarantine_keeps_lock_while_original_close_task_is_alive(self):
        root = self.root / "isolated-dydx-id-store"
        class ClosedObserver:
            async def close(self):
                return None
        async def run():
            release = asyncio.Event()
            original = asyncio.create_task(release.wait())
            with patch.object(recovery_quarantine, "_RETRY_SECONDS", 0.01):
                recovery_quarantine.quarantine(self.store, ClosedObserver(), original)
                try:
                    await asyncio.sleep(0.05)
                    self.assertFalse(original.done())
                    with self.assertRaises(DydxClientIdError):
                        DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
                finally:
                    release.set()
                    await original
                for _ in range(200):
                    with recovery_quarantine._lock:
                        pending = id(self.store) in recovery_quarantine._entries
                    if not pending:
                        break
                    await asyncio.sleep(0.01)
                self.assertFalse(pending)
        asyncio.run(run())
        restarted = DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
        restarted.close()

    def test_store_cleanup_error_does_not_claim_flock_remains_held(self):
        root = self.root / "isolated-dydx-id-store"
        class BrokenConnection:
            def close(self):
                raise RuntimeError("sqlite close failed")
        class ClosedObserver:
            async def close(self):
                return None
        self.store._connection.close()
        self.store._connection = BrokenConnection()
        with patch.object(recovery_quarantine, "_RETRY_SECONDS", 0.01):
            recovery_quarantine.quarantine(self.store, ClosedObserver())
            for _ in range(200):
                with recovery_quarantine._lock:
                    pending = id(self.store) in recovery_quarantine._entries
                if not pending:
                    break
                time.sleep(0.01)
            self.assertFalse(pending)
        # DydxClientIdStore closes the fd in finally; a SQLite error cannot pass for the flock still being held.
        restarted = DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
        restarted.close()

    def test_readonly_store_rejects_nonempty_wal_or_missing_uniqueness(self):
        root, directory = self.root / "isolated-dydx-id-store", self.store._directory
        self.store.close()
        wal = directory / "ids.sqlite3-wal"
        wal.write_bytes(b"uncheckpointed")
        os.chmod(wal, 0o600)
        store = DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
        try:
            with self.assertRaises(DydxClientIdError):
                store.open_existing_readonly()
        finally:
            store.close()
        wal.unlink()
        connection = sqlite3.connect(directory / "ids.sqlite3")
        try:
            connection.execute("ALTER TABLE used_ids RENAME TO old_ids")
            connection.execute("CREATE TABLE used_ids (numeric_id INTEGER PRIMARY KEY, intent_id TEXT, local_id TEXT, metadata INTEGER)")
            connection.execute("INSERT INTO used_ids SELECT * FROM old_ids")
            connection.execute("DROP TABLE old_ids")
            connection.commit()
        finally:
            connection.close()
        store = DydxClientIdStore.acquire(root, "dydx-testnet-4", self.fingerprint, existing_only=True)
        try:
            with self.assertRaises(DydxClientIdError):
                store.open_existing_readonly()
        finally:
            store.close()

    def test_node_start_cannot_cross_short_recovery_commit_gate(self):
        started = threading.Event()
        def start():
            self.engine._start_node([])
            started.set()
        with self.engine._dydx_order_gate:
            thread = threading.Thread(target=start)
            thread.start()
            self.assertFalse(started.wait(0.05))
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertTrue(started.is_set())
        self.engine._stop_node()

    def test_node_start_after_stopping_token_is_rejected(self):
        entered = threading.Event()
        def start():
            entered.set()
            self.engine._start_node([])
        with patch.object(self.engine, "_node_host_factory") as factory:
            with self.engine._dydx_order_gate:
                thread = threading.Thread(target=start)
                thread.start()
                self.assertTrue(entered.wait(2))
                self.engine._stopping.set()
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            factory.assert_not_called()
            self.assertIsNone(self.engine.node)
        self.engine._stopping.clear()

    def test_node_start_during_sampling_prevents_commit(self):
        samples, heads, times = iter(self.rounds), iter((150, 151, 152)), iter((0, 60, 120))
        observer = _TestObserver()
        started = []
        async def capture():
            return deepcopy(next(samples))
        async def chain():
            return ("dydx-testnet-4", next(heads), 1_800_000_000_000_000_000)
        async def sleep(_):
            if not started:
                thread = threading.Thread(target=self.engine._start_node, args=([],))
                thread.start()
                thread.join(timeout=3)
                self.assertFalse(thread.is_alive())
                started.append(True)
        result = asyncio.run(_coordinate_recovery(self.engine, self.fingerprint, self.store, observer, capture, chain,
                                                   clock=lambda: next(times), wall_clock_ns=lambda: 1_800_000_000_000_000_000, sleep=sleep))
        self.assertEqual(result["status"], "pending")
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])
        self.assertIsNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key LIKE 'dydx_recovery_pending:%'"))
        self.engine._stop_node()

    def test_engine_stopping_during_sampling_prevents_commit(self):
        engine = self.engine
        class StoppingObserver(_TestObserver):
            async def barrier(self):
                cursor = await super().barrier()
                if self.calls == 8:
                    engine._stopping.set()
                return cursor
        try:
            result = asyncio.run(_isolated_coordinator(self.engine, self.fingerprint, self.store,
                                                       StoppingObserver(), self.rounds))
            self.assertEqual(result["status"], "pending")
            self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])
            self.assertIsNone(self.engine.journal.query_one(
                "SELECT value FROM meta WHERE key LIKE 'dydx_recovery_pending:%'"))
        finally:
            self.engine._stopping.clear()

    def _mark_runtime_test_pending(self):
        # Lifecycle tests simulate the pending-verification marker; the real marker is created only by the backfill transaction.
        with self.engine.journal.transaction() as tx:
            intent = tx.one("SELECT intent_id FROM intents WHERE client_order_id='local'")
            tx.set_meta(f"dydx_recovery_pending:{intent['intent_id']}", "{}")

    def test_ordinary_unresolved_does_not_block_node_reconciliation(self):
        # Not past GTB, accepted but still unresolved, zero fills, and a missing prepared record: none of
        # these means a historical backfill incident.
        for label, filled, remove_prepared in (("open", "0", False), ("accepted", "0", False),
                                                ("before_gtb", "0", False), ("missing_prepared", "0", True),
                                                ("partial_unconfirmed", "0.00003", False)):
            with self.subTest(label=label):
                with self.engine.journal.transaction() as tx:
                    tx.execute("UPDATE intents SET state='unresolved', filled_quantity=? WHERE client_order_id='local'", (filled,))
                    if remove_prepared:
                        tx.execute("DELETE FROM meta WHERE key LIKE 'dydx_prepared:%'")
                if label in {"open", "accepted"}:
                    # Record through the real state machine that it was accepted, then enter ordinary unresolved reconciliation.
                    self.engine.ledger.intent_event("local", "accepted", venue_order_id="venue-ordinary")
                    self.engine.ledger.intent_event("local", "unresolved")
                runtime = recovery_runtime.RecoveryRuntime(self.engine)
                try:
                    # Keep the ordinary unresolved test from starting a real read-only network task.
                    with patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.RecoveryPreview.poll_candidate", return_value=None), \
                         patch.object(recovery_runtime, "_recover_with_native_sources") as recover:
                        self.assertFalse(runtime.tick())
                        recover.assert_not_called()
                        self.assertIsNone(runtime._thread)
                finally:
                    runtime.close()

    def test_orphan_pending_marker_is_fail_closed(self):
        with self.engine.journal.transaction() as tx:
            tx.set_meta("dydx_recovery_pending:missing-intent", "{}")
        runtime = recovery_runtime.RecoveryRuntime(self.engine)
        try:
            self.assertTrue(runtime.tick())
            self.assertIsNone(runtime._thread)
        finally:
            runtime.close()

    def test_valid_and_orphan_pending_markers_do_not_start_sampling(self):
        self._mark_runtime_test_pending()
        with self.engine.journal.transaction() as tx:
            tx.set_meta("dydx_recovery_pending:missing-intent", "{}")
        runtime = recovery_runtime.RecoveryRuntime(self.engine)
        try:
            with patch.object(recovery_runtime, "_recover_with_native_sources") as recover:
                self.assertTrue(runtime.tick())
                self.assertIsNone(runtime._thread)
                recover.assert_not_called()
        finally:
            runtime.close()

    def test_engine_restarts_node_for_ordinary_multiple_unresolved(self):
        # Two ordinary unresolved orders are queried one by one by the existing node and do not enter the
        # recoverer, which only supports the partially-filled terminal state.
        self.engine.ledger.register_intent({"client_order_id": "ordinary-two", "instance_id": self.instance,
            "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY", "order_type": "MARKET",
            "quantity": "0.0001", "price": None, "reduce_only": False, "origin": "strategy"})
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state='unresolved' WHERE client_order_id='ordinary-two'")
        self.engine.phase = "connecting"
        with patch.object(recovery_runtime, "_recover_with_native_sources") as recover, \
             patch.object(self.engine, "needs_node", return_value=True), \
             patch.object(self.engine, "_apply_decisions", return_value=False), \
             patch.object(self.engine, "_drive_risk_cancels"), \
             patch.object(self.engine.operations, "run", return_value=False), \
             patch.object(self.engine, "_start_node") as start:
            self.engine.tick()
            start.assert_called_once()
            recover.assert_not_called()

    def test_engine_ticks_throttle_preview_and_recheck_clock_changes(self):
        from algorover.trading_engine.venue_specific.dydx.recovery_preview import RecoveryPreview
        preview = RecoveryPreview()
        preview._inflight = True  # The test only checks the read frequency and starts no child process.
        self.engine._dydx_recovery_preview = preview
        self.engine.phase = "connecting"
        now = [100.0]
        with patch("algorover.trading_engine.venue_specific.dydx.recovery_preview._local_snapshot", wraps=_local_snapshot) as snapshot, \
             patch("time.monotonic", side_effect=lambda: now[0]), \
             patch.object(self.engine, "needs_node", return_value=True), \
             patch.object(self.engine, "_apply_decisions", return_value=False), \
             patch.object(self.engine, "_drive_risk_cancels"), \
             patch.object(self.engine.operations, "run", return_value=False), \
             patch.object(self.engine, "_start_node"):
            self.engine.tick()
            self.assertEqual(snapshot.call_count, 1)
            now[0] = 100.5
            self.engine.tick()
            self.assertEqual(snapshot.call_count, 1)
            now[0] = 400.0
            self.engine.tick()
            self.assertEqual(snapshot.call_count, 2)
            now[0] = 50.0  # When the stand-in monotonic clock moves back it checks again and must not wait on the old time forever.
            self.engine.tick()
            self.assertEqual(snapshot.call_count, 3)
            # Once the background produces a candidate, it can be checked without waiting out the throttle interval.
            preview._candidate = deepcopy(preview._local)
            preview._candidate_at = now[0]
            self.engine._dydx_evidence_lock.acquire()
            try:
                now[0] += 0.5
                self.engine.tick()
                self.assertEqual(snapshot.call_count, 4)
            finally:
                self.engine._dydx_evidence_lock.release()

    def test_pending_cooldown_skips_full_snapshot_but_remains_blocked(self):
        self._mark_runtime_test_pending()
        runtime = recovery_runtime.RecoveryRuntime(self.engine)
        runtime._account_pending = True
        try:
            with patch.object(recovery_runtime, "_local_snapshot_state", wraps=_local_snapshot_state) as snapshot:
                self.assertTrue(runtime.tick())
                self.assertTrue(runtime.tick())
                snapshot.assert_not_called()
        finally:
            runtime.close()

    def test_standby_then_new_unresolved_does_not_wait_for_preview_throttle(self):
        from algorover.trading_engine.node.node_host import NodeSession
        from algorover.trading_engine.venue_specific.dydx.recovery_preview import RecoveryPreview
        preview = RecoveryPreview()
        self.engine._dydx_recovery_preview = preview
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state='cancelled' WHERE client_order_id='local'")
        self.engine.phase = "standby"
        now = [100.0]
        try:
            with patch.object(preview, "poll_candidate", return_value=None) as poll, \
                 patch("time.monotonic", side_effect=lambda: now[0]), \
                 patch.object(self.engine, "needs_node", return_value=False), \
                 patch.object(self.engine, "_apply_decisions", return_value=False), \
                 patch.object(self.engine, "_drive_risk_cancels"), \
                 patch.object(self.engine.operations, "run", return_value=False):
                self.engine.tick()
                poll.assert_not_called()
                with self.engine.journal.transaction() as tx:
                    tx.execute("UPDATE intents SET state='unresolved', updated_at='2026-10-31T00:00:01Z' WHERE client_order_id='local'")
                session = NodeSession(SimpleNamespace(), self.engine)
                session._state = "building"
                self.engine.node = session
                self.engine.node_phase("connecting", "node_failed")
                session._finish("node_failed")
                now[0] = 101.0
                self.engine.tick()
                poll.assert_called_once()
                self.assertIsNone(self.engine.node)
        finally:
            dydx_engine.stop_recovery(self.engine)

    def test_new_pending_marker_after_check_blocks_node_start(self):
        # When a concurrent backfill happens after the first lightweight check, it is checked again inside
        # the same order gate before the real start.
        runtime = recovery_runtime.RecoveryRuntime(self.engine)
        with patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.RecoveryPreview.poll_candidate", return_value=None):
            self.assertFalse(runtime.tick())
        self._mark_runtime_test_pending()
        with patch.object(self.engine, "_node_host_factory") as factory:
            self.engine._start_node([])
            factory.assert_not_called()
        self.assertIsNone(self.engine.node)
        runtime.close()

    def test_first_incident_preview_then_independent_locked_recovery(self):
        # The whole chain uses an isolated journal and a stand-in network; the preview books nothing, and
        # the recheck commits only after resampling.
        from algorover.trading_engine.venue_specific.dydx.recovery_preview import RecoveryPreview
        from algorover.trading_engine.node.node_host import NodeSession
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET filled_quantity='0.00008' WHERE client_order_id='local'")
        self.store.close()
        session = NodeSession(SimpleNamespace(), self.engine)
        session._state = "building"
        self.engine.node = session
        self.engine.node_phase("connecting", "node_failed")
        session._finish("node_failed")
        preview = RecoveryPreview()
        self.engine._dydx_recovery_preview = preview
        completed = threading.Event()
        refresh = preview._refresh
        def observed_refresh(*args):
            try:
                refresh(*args)
            finally:
                completed.set()
        observer = _TestObserver()
        samples, heads, ticks = iter(self.rounds), iter((150, 151, 152)), iter((0, 60, 120))
        async def factory(address, subaccount):
            return observer
        async def capture():
            return deepcopy(next(samples))
        async def chain():
            return "dydx-testnet-4", next(heads), 1_800_000_000_000_000_000
        async def sleep(_):
            return None
        async def recover(engine, fingerprint):
            return await _recover_with_owned_lock(engine, fingerprint, factory, capture, chain,
                clock=lambda: next(ticks), wall_clock_ns=lambda: 1_800_000_000_000_000_000, sleep=sleep)
        try:
            with patch.object(preview, "_refresh", side_effect=observed_refresh), \
                 patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.subprocess.run",
                       return_value=SimpleNamespace(stdout=json.dumps(self.rounds))), \
                 patch.object(recovery_runtime, "_recover_with_native_sources", side_effect=recover), \
                 patch.object(self.engine, "needs_node", return_value=True), \
                 patch.object(self.engine, "_apply_decisions", return_value=False), \
                 patch.object(self.engine, "_drive_risk_cancels"), \
                 patch.object(self.engine.operations, "run", return_value=False), \
                 patch.object(self.engine, "_start_node") as start:
                self.engine.tick()
                self.assertTrue(completed.wait(2))
                start.assert_not_called()
                self.assertIsNone(self.engine.journal.query_one("SELECT 1 FROM meta WHERE key LIKE 'dydx_recovery_pending:%'"))
                self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])
                self.assertTrue(preview.has_candidate())
                self.engine.tick()
                self.engine._dydx_recovery_runtime._thread.join(timeout=5)
                self.assertFalse(self.engine._dydx_recovery_runtime._thread.is_alive())
                self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills")), 2)
                self.assertIsNotNone(self.engine.journal.query_one("SELECT 1 FROM meta WHERE key LIKE 'dydx_recovery_pending:%'"))
                self.assertTrue(observer.closed)
        finally:
            dydx_engine.stop_recovery(self.engine)

    def test_preview_candidate_never_bypasses_changed_independent_evidence(self):
        from algorover.trading_engine.venue_specific.dydx.recovery_preview import RecoveryPreview
        local = _local_snapshot(self.engine)
        preview = RecoveryPreview()
        preview._local = preview._candidate = deepcopy(local)
        preview._candidate_at = time.monotonic()
        self.engine._dydx_recovery_preview = preview
        self.engine.phase = "failed"
        changed = deepcopy(self.rounds)
        for row in changed:
            row["orders"][0]["status"] = "OPEN"
        samples, heads, ticks = iter(changed), iter((150, 151, 152)), iter((0, 60, 120))
        observer = _TestObserver()
        async def factory(_address, _subaccount): return observer
        async def capture(): return deepcopy(next(samples))
        async def chain(): return "dydx-testnet-4", next(heads), 1_800_000_000_000_000_000
        async def sleep(_): return None
        async def recover(engine, fingerprint):
            return await _recover_with_owned_lock(engine, fingerprint, factory, capture, chain,
                clock=lambda: next(ticks), wall_clock_ns=lambda: 1_800_000_000_000_000_000, sleep=sleep)
        self.store.close()
        try:
            with patch.object(preview, "poll_candidate", return_value=self.fingerprint), \
                 patch.object(recovery_runtime, "_recover_with_native_sources", side_effect=recover):
                self.assertTrue(dydx_engine.wait_for_recovery(self.engine))
                self.engine._dydx_recovery_runtime._thread.join(timeout=5)
                self.assertFalse(self.engine._dydx_recovery_runtime._thread.is_alive())
                self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])
                self.assertIsNone(self.engine.journal.query_one("SELECT 1 FROM meta WHERE key LIKE 'dydx_recovery_pending:%'"))
                self.assertTrue(observer.closed)
        finally:
            dydx_engine.stop_recovery(self.engine)

    def test_candidate_scheduled_after_real_node_session_finish_in_connecting_phase(self):
        from algorover.trading_engine.node.node_host import NodeSession
        started = threading.Event()
        async def recover(_engine, _fingerprint):
            started.set()
            await asyncio.Event().wait()
        preview = SimpleNamespace(has_candidate=lambda: True, poll_candidate=lambda _: self.fingerprint,
                                  consume_candidate=lambda _: True)
        self.engine._dydx_recovery_preview = preview
        session = NodeSession(SimpleNamespace(), self.engine)
        session._state = "building"
        self.engine.node = session
        self.engine.node_phase("connecting", "node_failed")
        # _finish is the completion callback used after the real teardown; the Engine phase is still connecting.
        session._finish("node_failed")
        self.assertEqual(self.engine.phase, "connecting")
        try:
            with patch.object(recovery_runtime, "_recover_with_native_sources", side_effect=recover), \
                 patch.object(self.engine, "needs_node", return_value=True), \
                 patch.object(self.engine, "_apply_decisions", return_value=False), \
                 patch.object(self.engine, "_drive_risk_cancels"), \
                 patch.object(self.engine.operations, "run", return_value=False), \
                 patch.object(self.engine, "_start_node") as start:
                self.engine.tick()
                self.assertTrue(started.wait(2))
                start.assert_not_called()
                self.assertIsNone(self.engine.node)
        finally:
            dydx_engine.stop_recovery(self.engine)

    def test_runtime_schedules_pending_recheck_and_cancels(self):
        self.assertTrue(_commit_verified_order_fills(self.engine, self.fingerprint, self.store, self.local, self.rounds))
        runtime = recovery_runtime.RecoveryRuntime(self.engine)
        started, cancelled = threading.Event(), threading.Event()
        async def recover(engine, fingerprint):
            self.assertEqual(fingerprint, self.fingerprint)
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        with patch.object(recovery_runtime, "_recover_with_native_sources", side_effect=recover):
            self.assertTrue(runtime.tick())
            self.assertTrue(started.wait(2))
            self.assertTrue(runtime.tick())
            runtime.close()
            self.assertTrue(cancelled.wait(2))
            self.assertTrue(self.engine._dydx_evidence_lock.acquire(blocking=False))
            self.engine._dydx_evidence_lock.release()
        started.clear()
        second = recovery_runtime.RecoveryRuntime(self.engine)
        with patch.object(recovery_runtime, "_recover_with_native_sources", side_effect=recover):
            self.assertTrue(second.tick())
            self.assertTrue(started.wait(2))
            second.close()

    def test_runtime_waits_for_preview_and_old_node_before_recovery(self):
        self._mark_runtime_test_pending()
        runtime = recovery_runtime.RecoveryRuntime(self.engine)
        self.engine._dydx_evidence_lock.acquire()
        try:
            with patch.object(recovery_runtime, "_recover_with_native_sources") as run:
                self.assertTrue(runtime.tick())
                run.assert_not_called()
        finally:
            self.engine._dydx_evidence_lock.release()
        runtime._next_attempt = 0
        self.engine.node = object()
        try:
            with patch.object(recovery_runtime, "_recover_with_native_sources") as run:
                self.assertTrue(runtime.tick())
                run.assert_not_called()
        finally:
            self.engine.node = None
            runtime.close()

    def test_runtime_multiple_or_mixed_hazards_never_start_node(self):
        self.engine.ledger.register_intent({"client_order_id": "local-two", "instance_id": self.instance,
            "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY", "order_type": "MARKET",
            "quantity": "0.0001", "price": None, "reduce_only": False, "origin": "strategy"})
        runtime = recovery_runtime.RecoveryRuntime(self.engine)
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state='unresolved' WHERE client_order_id='local-two'")
        self.assertEqual(_local_snapshot_state(self.engine), (2, None))
        self.assertFalse(runtime.tick())
        self.assertIsNone(runtime._thread)
        with self.engine.journal.transaction() as tx:
            row = tx.one("SELECT intent_id FROM intents WHERE client_order_id='local-two'")
            tx.execute("UPDATE intents SET state='cancelled' WHERE client_order_id='local-two'")
            tx.set_meta(f"dydx_recovery_pending:{row['intent_id']}", "{}")
        self.assertEqual(_local_snapshot_state(self.engine), (2, None))
        self.assertTrue(runtime.tick())
        self.assertIsNone(runtime._thread)
        with self.engine.journal.transaction() as tx:
            tx.execute("DELETE FROM meta WHERE key LIKE 'dydx_recovery_pending:%'")
            tx.execute("UPDATE intents SET state='cancelled'")
        self.assertEqual(_local_snapshot_state(self.engine), (0, None))
        self.assertFalse(runtime.tick())
        runtime.close()

    def test_runtime_blocks_node_until_old_worker_exits_even_if_candidate_disappears(self):
        self._mark_runtime_test_pending()
        runtime = recovery_runtime.RecoveryRuntime(self.engine)
        started = threading.Event()
        async def recover(_engine, _fingerprint):
            started.set()
            await asyncio.Event().wait()
        try:
            with patch.object(recovery_runtime, "_recover_with_native_sources", side_effect=recover):
                self.assertTrue(runtime.tick())
                self.assertTrue(started.wait(2))
                with self.engine.journal.transaction() as tx:
                    tx.execute("UPDATE intents SET state='cancelled' WHERE client_order_id='local'")
                    tx.execute("DELETE FROM meta WHERE key LIKE 'dydx_recovery_pending:%'")
                self.assertEqual(_local_snapshot_state(self.engine), (0, None))
                self.assertTrue(runtime.tick())
        finally:
            runtime.close()

    def test_engine_schedules_only_after_ended_node_teardown(self):
        self._mark_runtime_test_pending()
        started = threading.Event()
        async def recover(_engine, _fingerprint):
            started.set()
            await asyncio.Event().wait()
        previous = SimpleNamespace(running=False, stop=lambda **_: None)
        self.engine.node = previous
        self.engine.phase = "connecting"
        try:
            with patch.object(recovery_runtime, "_recover_with_native_sources", side_effect=recover), \
                 patch.object(self.engine, "needs_node", return_value=True), \
                 patch.object(self.engine, "_apply_decisions", return_value=False), \
                 patch.object(self.engine, "_drive_risk_cancels"), \
                 patch.object(self.engine.operations, "run", return_value=False), \
                 patch.object(self.engine, "_start_node") as start:
                self.engine.tick()
                self.assertTrue(started.wait(2))
                self.assertIsNone(self.engine.node)
                self.engine.tick()
                start.assert_not_called()
        finally:
            dydx_engine.stop_recovery(self.engine)

    def test_engine_does_not_run_recovery_for_active_node(self):
        self.engine.node = SimpleNamespace(running=True)
        self.engine.phase = "connecting"
        try:
            with patch.object(self.engine, "_apply_decisions", return_value=False), \
                 patch.object(self.engine, "_drive_risk_cancels"), \
                 patch.object(self.engine.operations, "run", return_value=False):
                self.engine.tick()
            self.assertIsNone(self.engine._dydx_recovery_runtime)
        finally:
            self.engine.node = None

    def test_failed_engine_still_schedules_unresolved_recovery(self):
        self._mark_runtime_test_pending()
        started = threading.Event()
        async def recover(_engine, _fingerprint):
            started.set()
            await asyncio.Event().wait()
        self.engine.phase = "failed"
        self.engine.phase_reason = "reconcile_failed"
        try:
            with patch.object(recovery_runtime, "_recover_with_native_sources", side_effect=recover):
                self.engine.tick()
                self.assertTrue(started.wait(2))
        finally:
            dydx_engine.stop_recovery(self.engine)

    def test_recovery_waits_for_node_teardown_after_stop_timeout(self):
        self._mark_runtime_test_pending()
        started, stopped = threading.Event(), threading.Event()
        async def recover(_engine, _fingerprint):
            started.set()
            await asyncio.Event().wait()
        node = SimpleNamespace(running=True, stop=lambda: stopped.set())
        self.engine.node = node
        self.engine.phase = "failed"
        self.engine.phase_reason = "reconcile_failed"
        try:
            with patch.object(recovery_runtime, "_recover_with_native_sources", side_effect=recover):
                self.engine.tick()
                self.assertTrue(stopped.is_set())
                self.assertFalse(started.wait(0.05))
                self.assertIs(self.engine._retiring_dydx_node, node)
                node.running = False
                self.engine.tick()
                self.assertTrue(started.wait(2))
        finally:
            dydx_engine.stop_recovery(self.engine)

    def test_rebuild_does_not_overlap_retiring_node(self):
        node = SimpleNamespace(running=True, stop=lambda: None)
        self.engine.node = node
        with patch.object(self.engine, "_node_host_factory") as factory:
            self.engine._rebuild()
            factory.assert_not_called()
            self.assertIsNone(self.engine.node)
            self.assertIs(self.engine._retiring_dydx_node, node)
            # The old node is still running: another attempt must not start a new node either.
            self.engine._start_node([])
            factory.assert_not_called()
            node.running = False
            with self.engine._dydx_order_gate:
                self.assertFalse(dydx_engine.retiring_pending(self.engine))
            self.assertIsNone(self.engine._retiring_dydx_node)
            # A new node may start only after the old node is confirmed to have exited.
            self.engine._start_node([])
            factory.assert_called_once()
        self.engine.node = None

    def test_stop_exception_retains_node_until_confirmed_ended(self):
        ended = threading.Event()
        def fail_stop():
            raise RuntimeError("模拟节点 stop 失败")
        node = SimpleNamespace(running=True, stop=fail_stop, _ended=ended)
        self.engine.node = node
        with self.assertRaises(RuntimeError):
            self.engine._stop_node()
        self.assertIs(self.engine._retiring_dydx_node, node)
        with patch.object(self.engine, "_node_host_factory") as factory:
            self.engine._start_node([])
            factory.assert_not_called()
        self.assertIs(self.engine._retiring_dydx_node, node)
        node.running = False
        with self.engine._dydx_order_gate:
            self.assertTrue(dydx_engine.retiring_pending(self.engine))
        ended.set()
        with self.engine._dydx_order_gate:
            self.assertFalse(dydx_engine.retiring_pending(self.engine))
        self.assertIsNone(self.engine._retiring_dydx_node)

    def test_other_venue_stop_exception_preserves_existing_risk(self):
        # Anything other than dYdX demo keeps the original behavior: the stop exception propagates, the
        # session risk state is not cleared, and no retiring old node is registered.
        original_config = self.engine.config
        try:
            for venue, mode in (("BINANCE", "demo"), ("DYDX", "live")):
                with self.subTest(venue=venue, mode=mode):
                    self.engine.config = replace(original_config, venue=venue, mode=mode)
                    self.engine.node = SimpleNamespace(stop=lambda: (_ for _ in ()).throw(RuntimeError("stop failed")))
                    with patch.object(self.engine, "_clear_session_risk") as clear_risk:
                        with self.assertRaisesRegex(RuntimeError, "stop failed"):
                            self.engine._stop_node()
                        clear_risk.assert_not_called()
                    self.assertIsNone(self.engine._retiring_dydx_node)
        finally:
            self.engine.config = original_config

    def test_concurrent_stop_cannot_leave_untracked_node(self):
        entered, release = threading.Event(), threading.Event()
        node = SimpleNamespace(running=True)
        def stop():
            entered.set()
            release.wait(2)
            node.running = False
        node.stop = stop
        self.engine.node = node
        thread = threading.Thread(target=self.engine._stop_node)
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertIsNone(self.engine.node)
            self.assertIs(self.engine._retiring_dydx_node, node)
            with patch.object(self.engine, "_node_host_factory") as factory:
                self.engine._start_node([])
                factory.assert_not_called()
            self.assertIs(self.engine._retiring_dydx_node, node)
        finally:
            release.set()
            thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(self.engine._retiring_dydx_node)

    def test_engine_shutdown_detaches_resistant_recovery_from_closed_journal(self):
        self._mark_runtime_test_pending()
        started, release, done = threading.Event(), threading.Event(), threading.Event()
        results = []
        async def resistant(engine, fingerprint):
            samples, heights, times = iter(self.rounds), iter((150, 151, 152)), iter((0, 60, 120))
            async def capture():
                started.set()
                while not release.is_set():
                    try:
                        await asyncio.sleep(0.01)
                    except asyncio.CancelledError:
                        pass
                return deepcopy(next(samples))
            async def chain():
                return "dydx-testnet-4", next(heights), 1_800_000_000_000_000_000
            async def sleep(_):
                pass
            try:
                try:
                    results.append(await _coordinate_recovery(engine, fingerprint, self.store, _TestObserver(),
                        capture, chain, clock=lambda: next(times), wall_clock_ns=lambda: 1_800_000_000_000_000_000, sleep=sleep))
                except asyncio.CancelledError:
                    # Even if a faulty caller swallows the cancellation and tries to commit late, the closed
                    # journal must not be accessed.
                    try:
                        _commit_verified_order_fills(engine, fingerprint, self.store, self.local, self.rounds)
                    except JournalUnavailable:
                        results.append({"status": "pending", "reason": "evidence_or_journal_unavailable"})
            finally:
                done.set()
            return results[-1]
        with patch.object(recovery_runtime, "_recover_with_native_sources", side_effect=resistant), \
             patch.object(recovery_runtime, "_STOP_TIMEOUT", 0.01):
            self.assertTrue(dydx_engine.wait_for_recovery(self.engine))
            self.assertTrue(started.wait(2))
            self.engine.close()
            try:
                self.assertFalse(done.is_set())
                self.assertIsNotNone(self.engine.journal.query_one("SELECT intent_id FROM intents LIMIT 1"))
                # After the resources are released, let the unresponsive network task return late; the real
                # coordinator must not access the journal again.
                self.engine.journal.close()
            finally:
                release.set()
            self.assertTrue(done.wait(2))
            self.assertEqual(results, [{"status": "pending", "reason": "evidence_or_journal_unavailable"}])

    def test_engine_gate_timeout_still_stops_node_and_preserves_journal(self):
        stopped = threading.Event()
        self.engine.node = SimpleNamespace(running=False, stop=lambda: stopped.set())
        self.engine._dydx_recovery_runtime = SimpleNamespace(close=lambda: None)
        try:
            with self.engine._dydx_recovery_journal_gate, \
                 patch("algorover.trading_engine.venue_specific.dydx.engine._RECOVERY_GATE_TIMEOUT", 0.01):
                with self.assertRaises(JournalUnavailable):
                    self.engine.close()
            self.assertTrue(stopped.is_set())
            self.assertIsNotNone(self.engine.journal.query_one("SELECT intent_id FROM intents LIMIT 1"))
        finally:
            self.engine._dydx_recovery_runtime = None
            self.engine._stopping.clear()

    def test_server_gate_failure_closes_listener_but_not_journal(self):
        from algorover.trading_engine.server import _close_engine_resources
        stopped, listener_closed, node_closed = threading.Event(), threading.Event(), threading.Event()
        self.engine.node = SimpleNamespace(running=False, stop=lambda: node_closed.set())
        self.engine._dydx_recovery_runtime = SimpleNamespace(close=lambda: None)
        identity = SimpleNamespace(venue="DYDX", mode="demo")
        server = SimpleNamespace(close=lambda: listener_closed.set())
        try:
            with self.engine._dydx_recovery_journal_gate, \
                 patch("algorover.trading_engine.venue_specific.dydx.engine._RECOVERY_GATE_TIMEOUT", 0.01):
                with self.assertRaises(JournalUnavailable):
                    _close_engine_resources(identity, self.engine, server, stopped, self.engine.journal)
            self.assertTrue(stopped.is_set())
            self.assertTrue(listener_closed.is_set())
            self.assertTrue(node_closed.is_set())
            self.assertIsNotNone(self.engine.journal.query_one("SELECT intent_id FROM intents LIMIT 1"))
        finally:
            self.engine._dydx_recovery_runtime = None
            self.engine._stopping.clear()

    def test_runtime_close_tolerates_already_closed_loop(self):
        runtime = recovery_runtime.RecoveryRuntime(self.engine)
        loop = asyncio.new_event_loop()
        loop.close()
        runtime._loop = loop
        runtime._task = SimpleNamespace(cancel=lambda: None)
        runtime.close()

    def test_local_candidate_and_count_share_one_concurrent_snapshot(self):
        journal = self.engine.journal
        selected, written = threading.Event(), threading.Event()
        original_reading = journal.reading
        @contextmanager
        def coordinated_reading():
            with original_reading() as db:
                class Proxy:
                    def execute(self, sql, parameters=()):
                        result = db.execute(sql, parameters)
                        if sql.startswith("SELECT * FROM intents i WHERE"):
                            selected.set()
                            if not written.wait(2):
                                raise RuntimeError("并发写入未完成")
                        return result
                yield Proxy()
        def write_second():
            if not selected.wait(2):
                return
            self.engine.ledger.register_intent({"client_order_id": "concurrent", "instance_id": self.instance,
                "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY", "order_type": "MARKET",
                "quantity": "0.0001", "price": None, "reduce_only": False, "origin": "strategy"})
            with journal.transaction() as tx:
                tx.execute("UPDATE intents SET state='unresolved' WHERE client_order_id='concurrent'")
            written.set()
        writer = threading.Thread(target=write_second)
        writer.start()
        with patch.object(journal, "reading", side_effect=coordinated_reading):
            count, old = _local_snapshot_state(self.engine)
        writer.join(timeout=2)
        self.assertFalse(writer.is_alive())
        self.assertEqual(count, 1)
        self.assertEqual(_local_snapshot_state(self.engine), (2, None))
        # An unresolved order added after sampling must be rejected by the transaction CAS; nothing may be written from the old snapshot.
        with self.assertRaises(JournalUnavailable):
            _commit_verified_order_fills(self.engine, self.fingerprint, self.store, old, self.rounds)
        self.assertEqual(journal.query_all("SELECT * FROM fills"), [])

    def test_preview_and_recovery_sampling_are_mutually_exclusive_across_processes(self):
        self._mark_runtime_test_pending()
        root = self.root / "isolated-dydx-id-store"
        script = ("import sys; from pathlib import Path; "
                  "import algorover.trading_engine.venue_specific.dydx.client_ids as ids; "
                  "ids.default_store_root=lambda: Path(sys.argv[1]); "
                  "lease=ids.acquire_evidence_lease(sys.argv[2]); "
                  "print('locked',flush=True); sys.stdin.readline(); lease.close()")
        env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.environ.get("PYTHONPATH", "")}
        child = subprocess.Popen([sys.executable, "-c", script, str(root), self.fingerprint],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 env=env, text=True)
        try:
            self.assertTrue(select.select([child.stdout], [], [], 5)[0])
            self.assertEqual(child.stdout.readline().strip(), "locked")
            runtime = recovery_runtime.RecoveryRuntime(self.engine)
            self.assertTrue(runtime.tick())
            self.assertIsNone(runtime._thread)
            runtime.close()
        finally:
            if child.poll() is None:
                child.stdin.write("\n")
                child.stdin.flush()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
            child.stdin.close()
            child.stdout.close()
            child.stderr.close()
        self.assertEqual(child.returncode, 0)
        from algorover.trading_engine.venue_specific.dydx.client_ids import acquire_evidence_lease
        lease = acquire_evidence_lease(self.fingerprint)
        lease.close()

    def test_inherited_preview_lease_survives_parent_fd_close_until_child_exit(self):
        from algorover.trading_engine.venue_specific.dydx.client_ids import acquire_evidence_lease
        lease = acquire_evidence_lease(self.fingerprint)
        script = "import os,sys; os.fstat(int(sys.argv[1])); print('holding',flush=True); sys.stdin.readline()"
        child = subprocess.Popen([sys.executable, "-c", script, str(lease.fileno())],
                                 pass_fds=(lease.fileno(),), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, env={"PATH": os.environ.get("PATH", "")})
        try:
            self.assertTrue(select.select([child.stdout], [], [], 5)[0])
            self.assertEqual(child.stdout.readline().strip(), "holding")
            lease.close()
            with self.assertRaises(DydxClientIdError):
                acquire_evidence_lease(self.fingerprint)
        finally:
            lease.close()
            if child.poll() is None:
                child.stdin.write("\n")
                child.stdin.flush()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
            child.stdin.close()
            child.stdout.close()
            child.stderr.close()
        self.assertEqual(child.returncode, 0)
        after = acquire_evidence_lease(self.fingerprint)
        after.close()

    def test_timed_out_preview_child_is_reaped_before_lease_release(self):
        from algorover.trading_engine.venue_specific.dydx.client_ids import acquire_evidence_lease
        lease = acquire_evidence_lease(self.fingerprint)
        try:
            with self.assertRaises(subprocess.TimeoutExpired):
                subprocess.run([sys.executable, "-c", "import time; time.sleep(10)"],
                               pass_fds=(lease.fileno(),), timeout=0.1, check=True,
                               env={"PATH": os.environ.get("PATH", "")})
        finally:
            lease.close()
        # subprocess.run kills and reaps the child process before returning on timeout, so its inherited fd no longer holds the lock.
        after = acquire_evidence_lease(self.fingerprint)
        after.close()

    def test_runtime_retries_thaw_after_account_pending_on_rate_limit(self):
        # When the thaw fails the node stays blocked, but it is verified again once the rate limit ends
        # rather than stopping permanently within this process.
        self.assertTrue(_commit_verified_order_fills(self.engine, self.fingerprint, self.store, self.local, self.rounds))
        runtime = recovery_runtime.RecoveryRuntime(self.engine)
        async def recover(_engine, _fingerprint):
            return {"status": "account_pending", "reason": "account_not_flat"}
        try:
            with patch.object(recovery_runtime, "_recover_with_native_sources", side_effect=recover) as run:
                self.assertTrue(runtime.tick())
                runtime._thread.join(timeout=2)
                self.assertFalse(runtime._thread.is_alive())
                # During the rate limit there is no repeated sampling, and the node start is still blocked.
                self.assertTrue(runtime.tick())
                self.assertEqual(run.call_count, 1)
                runtime._next_attempt = 0
                self.assertTrue(runtime.tick())
                runtime._thread.join(timeout=2)
                self.assertEqual(run.call_count, 2)
        finally:
            runtime.close()

    def test_runtime_slow_cancellation_cannot_prove_thread_stopped(self):
        self._mark_runtime_test_pending()
        # The prototype cannot be wired into production: when the source coroutine shields cancellation,
        # the thread is still alive after the bounded join.
        runtime = recovery_runtime.RecoveryRuntime(self.engine)
        started, release = threading.Event(), threading.Event()
        async def resistant(_engine, _fingerprint):
            started.set()
            while not release.is_set():
                try:
                    await asyncio.sleep(0.01)
                except asyncio.CancelledError:
                    pass
            return {"status": "pending", "reason": "cancelled_late"}
        try:
            with patch.object(recovery_runtime, "_recover_with_native_sources", side_effect=resistant), \
                 patch.object(recovery_runtime, "_STOP_TIMEOUT", 0.01):
                self.assertTrue(runtime.tick())
                self.assertTrue(started.wait(2))
                runtime.close()
                self.assertTrue(runtime._thread.is_alive())
        finally:
            release.set()
            if runtime._thread is not None:
                runtime._thread.join(timeout=2)
                self.assertFalse(runtime._thread.is_alive())

    def test_recovery_pending_keeps_existing_unresolved_risk(self):
        with self.engine.journal.transaction() as tx:
            self.engine._refresh_unresolved_risk_tx(tx)
        self.assertTrue(any(item["code"] == "order_unresolved" for item in self.engine.instances.risk_for(self.instance).to_list()))
        self.local = _local_snapshot(self.engine)
        self.assertTrue(_commit_verified_order_fills(self.engine, self.fingerprint, self.store, self.local, self.rounds))
        with self.engine.journal.transaction() as tx:
            self.engine._refresh_unresolved_risk_tx(tx)
        self.assertTrue(any(item["code"] == "order_unresolved" for item in self.engine.instances.risk_for(self.instance).to_list()))

    def test_conflicting_evidence_and_other_exchange_fail_closed(self):
        for failure in ("fee", "trade", "instance", "account", "order", "venue"):
            local, rounds = deepcopy(self.local), deepcopy(self.rounds)
            if failure == "fee": rounds[1]["fills"][0]["commission"] = "999 USDC"
            if failure == "trade": rounds[1]["fills"][0]["trade_id"] = "other"
            if failure == "instance": local["intent"]["instance_id"] = "other"
            if failure == "account": local["fingerprint"] = "other"
            if failure == "order": rounds[1]["orders"][0]["status"] = "OPEN"
            if failure == "venue": self.engine.config = replace(self.engine.config, venue="BINANCE")
            with self.subTest(failure=failure), self.assertRaises(JournalUnavailable):
                _commit_verified_order_fills(self.engine, self.fingerprint, self.store, local, rounds)
            if failure == "venue": self.engine.config = replace(self.engine.config, venue="DYDX")
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills"), [])


if __name__ == "__main__":
    unittest.main()
