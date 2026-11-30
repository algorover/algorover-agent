"""The testnet two-round baseline, persistent IDs and prebuilt messages open up only when trusted evidence is complete."""

import asyncio
import base64
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import threading
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid5

from algorover.trading_engine.venue_specific.dydx.demo_session import (
    DydxDemoSession,
    _account_signature,
    _prepared_amounts_match,
)
from algorover.trading_engine.venue_specific.dydx.client_ids import DydxClientIdError
from algorover.trading_engine.node.gateway import IntentGateway
from algorover.trading_engine.rules.reconcile import Snapshot
from test_trading_engine import EngineFixture


class _Prepared:
    """Stands in for the native immutable prebuilt handle in isolated tests only."""
    def __init__(self, details):
        self._details = deepcopy(details)
    def details(self):
        return deepcopy(self._details)


def _with_order_proto(details):
    # The test bytes are a minimal protobuf sample and do not represent a real prebuilt order.
    return {**details, "order_proto_base64": base64.b64encode(b"\x0a\x00").decode("ascii")}


class _Store:
    def __init__(self):
        self.pairs = {}
        self.closed = False
    def reserve(self, intent_id, local_id):
        self.pairs[(intent_id, local_id)] = (123 + len(self.pairs), 4294967295)
        return self.pairs[(intent_id, local_id)]
    def initialize(self, observed_client_ids, observation_complete, *, verified_local_mappings=()):
        assert observation_complete is True
    def record_observed_ids(self, observed_client_ids, verified_local_mappings):
        self.observed = list(observed_client_ids)
        self.verified = list(verified_local_mappings)
    def lookup(self, intent_id, local_id):
        return self.pairs[(intent_id, local_id)]
    def close(self):
        self.closed = True


class _Client:
    def __init__(self):
        self.cursor = (3, 7)
        self.change_on_commit = False
        self.invalidated = False
        self._account_refresh_pending = False
    def current_stream_cursor(self):
        return self.cursor
    def commit_dydx_baseline(self, expected):
        if self.cursor != expected:
            raise ValueError("cursor")
        if self.change_on_commit:
            self.cursor = (3, 8)
    def invalidate_dydx_baseline(self, reason):
        self.invalidated = True

    async def capture_account_reconciliation_round(self, cursor, minimum_height):
        self.round_count += 1
        fills = self.owner_engine.journal.query_all(
            "SELECT f.*, i.venue_order_id FROM fills f JOIN intents i ON f.client_order_id=i.client_order_id WHERE f.venue='DYDX'")
        reports = [{"trade_id": f["trade_id"], "venue_order_id": f["venue_order_id"],
                    "instrument_id": f["instrument_id"], "side": f["side"], "quantity": f["quantity"],
                    "price": f["price"], "commission": f["commission"], "liquidity_side": f["liquidity_side"],
                    "ts_event_ns": int(datetime.fromisoformat(f["ts_event"].replace("Z", "+00:00")).timestamp() * 1e9)}
                   for f in fills]
        identities = []
        for fill in fills:
            intent = self.owner_engine.journal.query_one("SELECT * FROM intents WHERE client_order_id = ?",
                                                         (fill["client_order_id"],))
            raw = self.owner_engine.journal.query_one("SELECT value FROM meta WHERE key = ?",
                (f"dydx_prepared:{intent['intent_id']}",))
            details = json.loads(raw["value"])["details"]
            identities.append({"numeric_id": details["client_order_id"], "client_metadata": details["client_metadata"],
                "subaccount_number": 0, "subaccount_id": str(uuid5(UUID("0f9da948-a6fb-4c45-9edc-4685c3f3317d"),
                                                                     "dydx1test-0")),
                "venue_order_id": intent["venue_order_id"],
                "market": "BTC-USD", "side": intent["side"], "order_type": "MARKET",
                "clob_pair_id": details["clob_pair_id"], "order_flags": details["order_flags"],
                "good_til_block": details["good_til_block"], "reduce_only": details["reduce_only"],
                "size": intent["quantity"], "price": details["price"], "time_in_force": "IOC",
                "post_only": False, "created_at_height": 101, "updated_at_height": 102,
                "status": "FILLED", "total_filled": intent["filled_quantity"]})
        return {"address": "dydx1test", "subaccount_number": 0, "indexer_height": 105, "chain_height": 105,
                "chain_head_age_ns": 0, "response_age_seconds": None, "checked_at_ns": self.round_count * 1_000_000_000,
                "account_verified": True, "history_complete": True, "open_order_count": 0, "open_position_count": 1,
                "equity": "100", "free_collateral": "90", "open_orders": [],
                "asset_positions": [{"asset_id": "0", "symbol": "USDC", "side": "LONG", "size": "50"}],
                "open_positions": [{"market": "BTC-USD", "status": "OPEN", "side": "LONG", "size": self.quantity,
                                    "net_funding": "0"}],
                "observed_fill_ids": [f["trade_id"] for f in reports],
                "observed_numeric_ids": [(o["numeric_id"], o["client_metadata"]) for o in identities],
                "observed_order_identities": identities, "fills": reports}


class DydxDemoSessionTests(EngineFixture):
    def setUp(self):
        super().setUp()
        patcher = patch("algorover.trading_engine.venue_specific.dydx.demo_session._native_prepared_order_type", return_value=_Prepared)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.engine = self.make_engine(venue="DYDX", key="ta_" + "2" * 32)
        self.engine._dydx_readonly = SimpleNamespace(get=lambda _: (None, None))
        identity = {"wallet_address": "dydx1test", "subaccount": 0, "signer_address": "dydx1signer"}
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=identity):
            ref = self.command("instance.prepare", "prepare-" + "x" * 16, mode="demo", venue="DYDX",
                               preset="default")["result"]["prepared_ref"]
            self.instance = self.command("instance.start", "start-" + "x" * 16, prepared_ref=ref)["result"]["instance_id"]
        self.fingerprint = hashlib.sha256(b"dydx1test:0").hexdigest()
        self.client = _Client()
        self.session = DydxDemoSession(self.engine, self.fingerprint, self.client)
        # The test advances the engine clock explicitly, so there is no real wait for the three-round network visibility window.
        self.session._absence_monotonic = lambda: self.engine.clock().timestamp()
        self.store = _Store()
        self.evidence = {"account_fingerprint": self.fingerprint, "chain_id": "dydx-testnet-4",
                         "cursor_before": (3, 7), "cursor_after_first": (3, 7), "cursor_after_second": (3, 7),
                         "observed_numeric_ids": [(20, 1)], "observed_fill_ids": [],
                         "rounds": [{"checked_at_ns": 1, "indexer_height": 100, "account_verified": True,
                                     "chain_height": 100, "chain_head_age_ns": 0, "response_age_seconds": 0,
                                     "history_complete": True, "open_order_count": 0, "open_position_count": 0,
                                     "open_orders": [], "open_positions": [], "fills": [],
                                     "observed_order_identities": [{"numeric_id": 20, "client_metadata": 1,
                                         "subaccount_number": 0, "subaccount_id": "subaccount"}]},
                                    {"checked_at_ns": 1000000001, "indexer_height": 101, "account_verified": True,
                                     "chain_height": 101, "chain_head_age_ns": 0, "response_age_seconds": 0,
                                     "history_complete": True, "open_order_count": 0, "open_position_count": 0,
                                     "open_orders": [], "open_positions": [], "fills": [],
                                     "observed_order_identities": [{"numeric_id": 20, "client_metadata": 1,
                                         "subaccount_number": 0, "subaccount_id": "subaccount"}]}]}
        # The baseline must contain real account snapshot fields before the later reconciliation anchor can be established.
        for snapshot in self.evidence["rounds"]:
            snapshot.update({"address": "dydx1test", "subaccount_number": 0,
                             "equity": "100", "free_collateral": "100",
                             "asset_positions": [{"asset_id": "0", "symbol": "USDC",
                                                  "side": "LONG", "size": "100"}]})

    def _provisional(self):
        with patch("algorover.trading_engine.venue_specific.dydx.demo_session.DydxClientIdStore.acquire", return_value=self.store):
            if self.session.store is None and not self.session.begin_baseline():
                return False
        return self.session.confirm_baseline(self.evidence)

    def _finalize(self):
        self.assertTrue(self._provisional())
        self.assertTrue(self.engine.bind_venue_account(self.fingerprint))
        self.assertTrue(self.session.finalize())

    def _initial_cursor(self):
        # On the first WebSocket connection both the valid generation and the sequence number may be 0.
        self.client.cursor = (0, 0)
        for field in ("cursor_before", "cursor_after_first", "cursor_after_second"):
            self.evidence[field] = (0, 0)

    def test_pending_stop_operation_does_not_block_baseline(self):
        # A stop issued while the node is not connected can only advance after the node starts; the
        # baseline readiness check must not block it in return.
        with self.engine.journal.transaction() as tx:
            op = self.engine.operations.begin(tx, "stop_keep", instance_id=self.instance)
            tx.update("operations", "operation_id", op["operation_id"], {"state": "waiting"})
            self.assertFalse(self.session._local_ready(tx, require_bound=False))
            self.assertTrue(self.session._local_ready(tx, require_bound=False, allow_stop_operations=True))
            # Other unfinished operations such as a flatten still block.
            self.engine.operations.begin(tx, "flatten_instrument", instrument_id="BTC-USD-PERP.DYDX")
            self.assertFalse(self.session._local_ready(tx, require_bound=False, allow_stop_operations=True))

    def _expired_flatten(self):
        """Build a persistent job whose trading actions have ended and that only waits for the account check."""
        with self.engine.journal.transaction() as tx:
            op = self.engine.operations.begin(tx, "flatten_instrument", instrument_id="BTC-USD-PERP.DYDX")
        self.engine.operations._expire_flatten_wait(op)
        return op["operation_id"]

    def test_expired_flatten_allows_verified_empty_baseline_without_replaying_orders(self):
        operation_id = self._expired_flatten()
        self._finalize()
        self.engine.node = SimpleNamespace(_dydx_demo_session=self.session, stop=lambda: None)
        self.engine.reconciler.apply_snapshot(Snapshot((), {}, frozenset(), True, ("BTC-USD-PERP.DYDX",), account_clear=True))
        self.assertEqual(self.engine.journal.query_one(
            "SELECT state FROM operations WHERE operation_id=?", (operation_id,))["state"], "done")

    def test_expired_flatten_does_not_release_when_baseline_commit_cursor_changes(self):
        operation_id = self._expired_flatten()
        self.assertTrue(self._provisional())
        self.assertTrue(self.engine.bind_venue_account(self.fingerprint))
        self.client.change_on_commit = True
        self.assertFalse(self.session.finalize())
        self.engine.node = SimpleNamespace(_dydx_demo_session=self.session, stop=lambda: None)
        self.engine.reconciler.apply_snapshot(Snapshot((), {}, frozenset(), True, ("BTC-USD-PERP.DYDX",), account_clear=True))
        self.assertEqual(self.engine.journal.query_one(
            "SELECT state FROM operations WHERE operation_id=?", (operation_id,))["state"], "exhausted")

    def test_expired_flatten_with_fill_history_uses_verified_projection_only(self):
        self._prepared_fill_order()
        self._record_fill_for_check("past-fill", "0.0001")
        self.engine.ledger.intent_event("fill-order", "filled", filled="0.0001", venue_order_id="venue-order")
        instrument = "BTC-USD-PERP.DYDX"
        # Build a position already booked by the dedicated reconciliation and verify an ordinary empty snapshot cannot overwrite it.
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET reconciled_filled = filled_quantity")
            tx.execute("INSERT OR REPLACE INTO exposures "
                       "(instrument_id,state,position_qty,open_orders,unconfirmed_cycles,detail,updated_at) "
                       "VALUES (?, 'owned', '0.0001', 0, 0, '{}', 'now')", (instrument,))
        operation_id = self._expired_flatten()
        self.engine.node = SimpleNamespace(_dydx_demo_session=self.session, stop=lambda: None)
        snapshot = Snapshot((), {}, frozenset(), True, (instrument,), account_clear=True)
        self.engine.reconciler.apply_snapshot(snapshot)
        self.assertEqual(self.engine.journal.query_one("SELECT position_qty FROM exposures")["position_qty"], "0.0001")
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM operations")["state"], "exhausted")
        # After the dedicated reconciliation confirms the external close, it must still wait for the
        # private stream's pending-verification state to clear.
        with self.engine.journal.transaction() as tx:
            tx.update("exposures", "instrument_id", instrument, {"state": "flat", "position_qty": "0"})
        self.client._account_refresh_pending = True
        self.engine.reconciler.apply_snapshot(snapshot)
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM operations")["state"], "exhausted")
        self.client._account_refresh_pending = False
        self.engine.reconciler.apply_snapshot(snapshot)
        self.assertEqual(self.engine.journal.query_one(
            "SELECT state FROM operations WHERE operation_id=?", (operation_id,))["state"], "done")

    def test_initial_zero_cursor_confirms_and_finalizes(self):
        self._initial_cursor()
        self.assertTrue(self._provisional())
        self.assertTrue(self.engine.bind_venue_account(self.fingerprint))
        self.assertTrue(self.session.finalize())
        row = self.engine.journal.query_one("SELECT value FROM meta WHERE key = 'dydx_demo_baseline'")
        self.assertEqual(json.loads(row["value"])["cursor"], [0, 0])
        self.assertTrue(self.session.allows_new_order())

    def test_initial_zero_cursor_cannot_confirm_after_epoch_changes_during_observation(self):
        self._initial_cursor()
        self.evidence["cursor_after_second"] = (1, 0)
        self.client.cursor = (1, 0)
        self.assertFalse(self._provisional())
        self.assertIsNone(self.session.evidence)
        self.assertFalse(self.session.allows_new_order())

    def test_initial_zero_cursor_cannot_finalize_after_reconnect(self):
        self._initial_cursor()
        self.assertTrue(self._provisional())
        self.assertTrue(self.engine.bind_venue_account(self.fingerprint))
        self.client.cursor = (1, 0)
        self.assertFalse(self.session.finalize())
        self.assertTrue(self.client.invalidated)
        self.assertFalse(self.session.allows_new_order())
        self.assertIsNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key = 'dydx_demo_baseline'"))

    def test_initial_zero_cursor_cannot_finalize_after_dirty_event(self):
        self._initial_cursor()
        self.assertTrue(self._provisional())
        self.assertTrue(self.engine.bind_venue_account(self.fingerprint))
        self.session.invalidate("private stream changed")
        self.assertFalse(self.session.finalize())
        self.assertFalse(self.session.allows_new_order())
        self.assertIsNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key = 'dydx_demo_baseline'"))

    def test_baseline_without_valid_anchor_cannot_enable_trading(self):
        self.assertTrue(self._provisional())
        self.assertTrue(self.engine.bind_venue_account(self.fingerprint))
        # When real snapshot fields exceed the limits, the anchor must not be persisted and no tradable baseline may be committed.
        for snapshot in self.evidence["rounds"]:
            snapshot["asset_positions"][0]["symbol"] = "X" * 257
        self.assertFalse(self.session.finalize())
        self.assertFalse(self.session.committed)
        self.assertFalse(self.session.allows_new_order())
        self.assertTrue(self.client.invalidated)
        self.assertIsNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key='dydx_demo_baseline'"))
        self.assertIsNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key='dydx_verified_anchor'"))

    def test_historical_candidate_accepts_real_emitted_journal_events_without_writing(self):
        from algorover.trading_engine.venue_specific.dydx.recovery_evidence import historical_baseline_candidate
        subaccount_id = str(uuid5(UUID("0f9da948-a6fb-4c45-9edc-4685c3f3317d"), "dydx1test-0"))
        self.evidence["observed_fill_ids"] = ["historical-trade"]
        historical_fill = {"trade_id": "historical-trade", "venue_order_id": "venue-old",
                           "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY", "quantity": "0.1",
                           "price": "100", "commission": "0.01 USDC", "ts_event_ns": 1}
        for snapshot in self.evidence["rounds"]:
            snapshot["observed_order_identities"][0]["subaccount_id"] = subaccount_id
            snapshot["fills"] = [historical_fill.copy()]
        self._finalize()
        self.session.invalidate("disconnect")
        baseline_events = self.engine.journal.query_all("SELECT * FROM events WHERE type LIKE 'dydx.baseline.%' ORDER BY seq")
        selected = {row["type"]: row for row in baseline_events}
        start = selected["dydx.baseline.provisional"]["seq"]
        incident = selected["dydx.baseline.invalidated"]["seq"]
        events = self.engine.journal.query_all("SELECT * FROM events WHERE seq BETWEEN ? AND ? ORDER BY seq", (start, incident))
        count = self.engine.journal.query_one("SELECT COUNT(*) AS count FROM events")["count"]
        result = historical_baseline_candidate(events, incident_seq=incident, fingerprint=self.fingerprint,
                                               subject=self.engine.config.trading_account_key)
        self.assertEqual(result["status"], "candidate")
        self.assertEqual(result["observed_fill_ids"], ["historical-trade"])
        self.assertFalse(result["executable"])
        self.assertEqual(self.engine.journal.query_one("SELECT COUNT(*) AS count FROM events")["count"], count)
        self.assertFalse(self.session.allows_new_order())

    def test_two_phase_baseline_preserves_then_commits_zero_syncing(self):
        with self.engine.journal.transaction() as tx:
            tx.execute("INSERT INTO exposures (instrument_id,state,position_qty,open_orders,unconfirmed_cycles,detail,updated_at) "
                       "VALUES ('BTC-USD-PERP.DYDX','syncing','0',0,0,'{}','now')")
        self.assertTrue(self._provisional())
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM exposures")["state"], "syncing")
        self.assertTrue(self.engine.bind_venue_account(self.fingerprint))
        self.assertTrue(self.session.finalize())
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM exposures")["state"], "flat")
        self.assertIsNotNone(self.engine.journal.query_one("SELECT * FROM events WHERE type = 'dydx.baseline.committed'"))

    def test_unverified_existing_numeric_id_blocks_startup(self):
        # An equal number is not enough to claim an old order; after a conflict the baseline must not be committed.
        self.store.initialize = lambda *_, **__: (_ for _ in ()).throw(DydxClientIdError("conflict"))
        self.assertFalse(self._provisional())
        self.assertIsNone(self.session.evidence)
        self.assertFalse(self.session.committed)

    def test_subaccount_uuid_matches_indexer_vector(self):
        self.assertEqual(str(uuid5(UUID("0f9da948-a6fb-4c45-9edc-4685c3f3317d"), "dydx1test-0")),
                         "6521308f-bed2-5e11-bbc6-4e240a04b4b8")

    def test_prepared_proto_amounts_require_exact_scales_and_ioc(self):
        details = {"quantums": 1000000, "subticks": 1010000, "atomic_resolution": -10,
                   "quantum_conversion_exponent": -8, "time_in_force": 1,
                   "quantity": "0.0001", "size": "0.0001", "price": "101"}
        self.assertTrue(_prepared_amounts_match(details))
        for changed in ({"price": "102"}, {"size": "0.001"}, {"atomic_resolution": -9},
                        {"quantum_conversion_exponent": -7}, {"time_in_force": 2}):
            self.assertFalse(_prepared_amounts_match({**details, **changed}))

    def test_cursor_change_rolls_back_syncing_and_blocks(self):
        with self.engine.journal.transaction() as tx:
            tx.execute("INSERT INTO exposures (instrument_id,state,position_qty,open_orders,unconfirmed_cycles,detail,updated_at) "
                       "VALUES ('BTC-USD-PERP.DYDX','syncing','0',0,0,'{}','now')")
        self.assertTrue(self._provisional())
        self.assertTrue(self.engine.bind_venue_account(self.fingerprint))
        self.client.change_on_commit = True
        self.assertFalse(self.session.finalize())
        self.assertTrue(self.client.invalidated)
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM exposures")["state"], "syncing")
        self.assertIsNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key = 'dydx_demo_baseline'"))

    def test_missing_evidence_or_new_session_cannot_provision(self):
        self.evidence.pop("observed_fill_ids")
        self.assertFalse(self._provisional())
        self.evidence["observed_fill_ids"] = []
        self.client.cursor = (3, 8)
        self.assertFalse(self._provisional())

    def test_cached_or_untyped_account_evidence_is_not_admitted(self):
        self.evidence["rounds"][0]["response_age_seconds"] = 6
        self.assertFalse(self._provisional())
        self.evidence["rounds"][0]["response_age_seconds"] = 0
        self.evidence["rounds"][0]["open_order_count"] = False
        self.assertFalse(self._provisional())

    def test_historical_tombstones_do_not_authorize_new_external_fills(self):
        self.evidence["observed_fill_ids"] = ["old-fill"]
        for row in self.evidence["rounds"]:
            row["fills"] = [{"trade_id": "old-fill"}]
        self._finalize()
        changed = {**self.evidence, "observed_fill_ids": ["old-fill", "new-external"]}
        changed["rounds"] = [{**row, "fills": [{"trade_id": "old-fill"}, {"trade_id": "new-external"}]}
                             for row in self.evidence["rounds"]]
        with self.engine.journal.transaction() as tx:
            self.assertTrue(self.session._history_matches(tx, self.evidence, []))
            self.assertFalse(self.session._history_matches(tx, changed, []))

    def test_unknown_cache_age_requires_fresh_chain(self):
        for row in self.evidence["rounds"]:
            row["response_age_seconds"] = None
        self.evidence["rounds"][0]["chain_height"] = 111
        self.assertFalse(self._provisional())
        self.evidence["rounds"][0]["chain_height"] = 100
        self.evidence["rounds"][0]["chain_head_age_ns"] = 60_000_000_001
        self.assertFalse(self._provisional())
        self.evidence["rounds"][0]["chain_head_age_ns"] = 0
        self.evidence["rounds"][0]["response_age_seconds"] = True
        self.assertFalse(self._provisional())
        self.evidence["rounds"][0]["response_age_seconds"] = None
        self.assertTrue(self._provisional())
        self.assertIsNone(self.session.evidence["rounds"][0]["response_age_seconds"])

    def test_reserved_id_and_prepared_proto_are_durable_and_not_reused(self):
        self._finalize()
        self.engine.ledger.register_intent({"client_order_id": "order-1", "instance_id": self.instance,
                                     "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY",
                                     "order_type": "MARKET", "quantity": "0.0001", "price": None,
                                     "reduce_only": False, "origin": "strategy"})
        self.assertEqual(self.session.reserve("order-1"), (123, 4294967295))
        self.engine.ledger.intent_event("order-1", "submitting")
        self.assertEqual(self.session.resolve_pair("order-1"), (123, 4294967295))
        details = {"account_address": "dydx1test", "subaccount_number": 0, "instrument_id": "BTC-USD-PERP.DYDX",
                   "client_order_id": 123, "client_metadata": 4294967295, "order_flags": 0,
                   "submission_block_height": 100, "good_til_block": 140, "clob_pair_id": 0,
                   "side": 1, "quantums": 1000000, "subticks": 1010000,
                   "quantity": "0.0001", "reduce_only": False, "price": "101", "size": "0.0001",
                   "atomic_resolution": -10, "quantum_conversion_exponent": -8, "time_in_force": 1}
        details = _with_order_proto(details)
        prepared = _Prepared(details)
        for changes in ({"client_order_id": 124}, {"order_flags": 64}, {"good_til_block": 141}, {"unexpected": "value"}):
            invalid = {**details, **changes}
            self.assertFalse(self.session.record_prepared("order-1", invalid, _Prepared(invalid)))
        # Changed bytes, a different object or an invalid encoding cannot pass as the same native handle.
        self.assertFalse(self.session.record_prepared("order-1", {**details, "order_proto_base64": "CgE="}, prepared))
        self.assertFalse(self.session.record_prepared("order-1", details, object()))
        legacy_details = dict(details)
        legacy_details.pop("order_proto_base64")
        self.assertFalse(self.session.record_prepared("order-1", legacy_details, _Prepared(legacy_details)))
        invalid = {**details, "order_proto_base64": "not-base64"}
        self.assertFalse(self.session.record_prepared("order-1", invalid, _Prepared(invalid)))
        self.assertTrue(self.session.record_prepared("order-1", details, prepared))
        # The original record cannot authorize a second broadcast even with identical content; changed bytes are rejected too.
        self.assertFalse(self.session.record_prepared("order-1", details, prepared))
        changed = {**details, "order_proto_base64": "CgE="}
        self.assertFalse(self.session.record_prepared("order-1", changed, _Prepared(changed)))
        with self.engine.journal.transaction() as tx:
            intent = tx.one("SELECT intent_id FROM intents WHERE client_order_id = ?", ("order-1",))
            saved = json.loads(tx.meta(f"dydx_prepared:{intent['intent_id']}"))
        self.assertEqual(saved["details"], details)
        self.assertIsNotNone(self.engine.journal.query_one("SELECT * FROM events WHERE type = 'dydx.order.prepared'"))

    def test_gateway_does_not_forward_when_reservation_fails(self):
        engine = SimpleNamespace(config=SimpleNamespace(venue="DYDX", mode="demo"), journal_failed=lambda: errors.append("blocked"),
            ledger=SimpleNamespace(register_intent=lambda _: None))
        gateway = SimpleNamespace(engine=engine, _strict_journal=False, _reserve_order_id=None,
                                  _intent_payload=lambda *args: {})
        errors = []
        reason = IntentGateway._journal(gateway, [SimpleNamespace(client_order_id="order")], None, None)
        self.assertEqual(reason, "journal_unavailable")
        self.assertEqual(errors, ["blocked"])

    def test_old_prepared_record_is_not_backfilled_or_rebroadcast(self):
        self._finalize()
        local = "old-order"
        self.engine.ledger.register_intent({"client_order_id": local, "instance_id": self.instance,
                                     "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY",
                                     "order_type": "MARKET", "quantity": "0.0001", "price": None,
                                     "reduce_only": False, "origin": "strategy"})
        self.session.reserve(local)
        self.engine.ledger.intent_event(local, "submitting")
        details = _with_order_proto({"account_address": "dydx1test", "subaccount_number": 0,
                   "instrument_id": "BTC-USD-PERP.DYDX", "client_order_id": 123,
                   "client_metadata": 4294967295, "order_flags": 0, "submission_block_height": 100,
                   "good_til_block": 140, "clob_pair_id": 0, "side": 1, "quantums": 1000000,
                   "subticks": 1010000, "quantity": "0.0001", "reduce_only": False,
                   "price": "101", "size": "0.0001", "atomic_resolution": -10,
                   "quantum_conversion_exponent": -8, "time_in_force": 1})
        with self.engine.journal.transaction() as tx:
            intent = tx.one("SELECT intent_id FROM intents WHERE client_order_id = ?", (local,))
            key = f"dydx_prepared:{intent['intent_id']}"
            legacy = json.dumps({"intent_id": intent["intent_id"], "local_id": local,
                                 "fingerprint": self.fingerprint, "details": {"quantity": "0.0001"}})
            tx.set_meta(key, legacy)
        self.assertFalse(self.session.record_prepared(local, details, _Prepared(details)))
        with self.engine.journal.transaction() as tx:
            self.assertEqual(tx.meta(key), legacy)
        self.assertNotIn(local, self.session._prepared_handles)

    def test_other_venues_and_live_do_not_construct_demo_session(self):
        for venue, mode in (("BINANCE", "demo"), ("DYDX", "live")):
            with self.subTest(venue=venue, mode=mode), self.assertRaises(ValueError):
                DydxDemoSession(SimpleNamespace(config=SimpleNamespace(venue=venue, mode=mode)),
                                self.fingerprint, self.client)

    def test_terminal_identity_is_confirmed_only_after_journal_and_fills_match(self):
        self._finalize()
        self.engine.ledger.register_intent({"client_order_id": "terminal", "instance_id": self.instance,
                                     "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY",
                                     "order_type": "MARKET", "quantity": "1", "price": None,
                                     "reduce_only": False, "origin": "strategy"})
        self.session.reserve("terminal")
        self.assertFalse(self.session.confirm_order_terminal("terminal", "venue"))
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET venue_order_id='venue', state='cancelled' WHERE client_order_id='terminal'")
        self.assertFalse(self.session.confirm_order_terminal("terminal", None))
        self.assertFalse(self.session.confirm_order_terminal("terminal", "different"))
        self.assertTrue(self.session.confirm_order_terminal("terminal", "venue"))
        for terminal_state in ("rejected", "expired", "cancelled"):
            with self.engine.journal.transaction() as tx:
                tx.execute("UPDATE intents SET state=? WHERE client_order_id='terminal'", (terminal_state,))
            self.assertTrue(self.session.confirm_order_terminal("terminal", "venue"))
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET filled_quantity='1' WHERE client_order_id='terminal'")
        self.assertFalse(self.session.confirm_order_terminal("terminal", "venue"))
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET filled_quantity='0', state='unresolved' WHERE client_order_id='terminal'")
        self.assertFalse(self.session.confirm_order_terminal("terminal", "venue"))

    def _prepared_fill_order(self):
        self._finalize()
        self.client._wallet_address = "dydx1test"
        self.client._subaccount = 0
        self.client.account_id = "DYDX-dydx1test-0"
        self.engine.ledger.register_intent({"client_order_id": "fill-order", "instance_id": self.instance,
                                     "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY",
                                     "order_type": "MARKET", "quantity": "0.0001", "price": None,
                                     "reduce_only": False, "origin": "strategy"})
        self.session.reserve("fill-order")
        self.engine.ledger.intent_event("fill-order", "submitting")
        details = {"account_address": "dydx1test", "subaccount_number": 0, "instrument_id": "BTC-USD-PERP.DYDX",
                   "client_order_id": 123, "client_metadata": 4294967295, "order_flags": 0,
                   "submission_block_height": 100, "good_til_block": 140, "clob_pair_id": 0,
                   "side": 1, "quantums": 1000000, "subticks": 1010000,
                   "quantity": "0.0001", "reduce_only": False, "price": "101", "size": "0.0001",
                   "atomic_resolution": -10, "quantum_conversion_exponent": -8, "time_in_force": 1}
        details = _with_order_proto(details)
        self.assertTrue(self.session.record_prepared("fill-order", details, _Prepared(details)))
        self.engine.ledger.intent_event("fill-order", "accepted", venue_order_id="venue-order")

    def _record_fill_for_check(self, trade_id, quantity):
        self.engine.ledger.fill_recorded({"venue": "DYDX", "trade_id": trade_id,
                                   "instrument_id": "BTC-USD-PERP.DYDX", "client_order_id": "fill-order",
                                   "venue_order_id": "venue-order", "instance_id": self.instance, "side": "BUY",
                                   "quantity": quantity, "price": "100", "commission": "0 USDC",
                                   "order_type": "MARKET", "liquidity_side": "TAKER", "ts_event": "2026-10-30T00:00:00Z"})

    def test_terminal_waits_for_each_fill_to_commit_to_the_journal(self):
        self._prepared_fill_order()
        check = self.session.are_order_fills_committed
        self.assertTrue(check("fill-order", "venue-order", "0", ()))
        self.assertFalse(check("fill-order", "venue-order", "0.00004", ("trade-one",)))
        self._record_fill_for_check("trade-one", "0.00004")
        self.assertTrue(check("fill-order", "venue-order", "0.00004", ("trade-one",)))
        self.assertFalse(check("fill-order", "venue-order", "0.00004", ("other-trade",)))
        self.assertFalse(check("fill-order", "venue-order", "0.00004", ("trade-one", "trade-one")))
        self.assertFalse(check("fill-order", "venue-order", "0.0001", ("trade-one", "trade-two")))
        self._record_fill_for_check("trade-two", "0.00006")
        self.assertTrue(check("fill-order", "venue-order", "0.0001", ("trade-two", "trade-one")))
        self.assertFalse(check("fill-order", "venue-order", "0.00004", ("trade-one",)))

    def _zero_fill_account(self):
        # The baseline, order identity and both rounds of account reports are built in an isolated database; no venue connection.
        account = {"address": "dydx1test", "subaccount_number": 0, "equity": "100", "free_collateral": "100",
                   "asset_positions": [{"asset_id": "0", "symbol": "USDC", "side": "LONG", "size": "100"}],
                   "open_positions": []}
        for row in self.evidence["rounds"]:
            row.update(deepcopy(account))
        self._prepared_fill_order()
        self.engine.ledger.intent_event("fill-order", "cancelled")
        self.session.freeze_account()
        self.client._account_refresh_pending = True
        raw_order = {"numeric_id": 123, "client_metadata": 4294967295, "subaccount_number": 0,
                     "subaccount_id": str(uuid5(UUID("0f9da948-a6fb-4c45-9edc-4685c3f3317d"), "dydx1test-0")),
                     "venue_order_id": "venue-order", "market": "BTC-USD", "side": "BUY", "order_type": "LIMIT",
                     "clob_pair_id": 0, "order_flags": 0, "good_til_block": 140, "reduce_only": False,
                     "size": "0.0001", "price": "101", "post_only": False, "time_in_force": "IOC",
                     "created_at_height": 101, "updated_at_height": 140, "status": "CANCELED", "total_filled": "0"}
        report = {**account, "indexer_height": 141, "chain_height": 141, "chain_head_age_ns": 0,
                  "response_age_seconds": None, "checked_at_ns": 1, "account_verified": True,
                  "history_complete": True, "open_order_count": 0, "open_position_count": 0,
                  "open_orders": [], "fills": [], "observed_fill_ids": [],
                  "observed_numeric_ids": [(123, 4294967295)], "observed_order_identities": [raw_order]}
        return report

    def _verify_zero_rounds(self, first, second):
        reports = iter((first, second))
        async def capture(_cursor, minimum):
            self.assertEqual(minimum, 141)
            return deepcopy(next(reports))
        async def no_delay(_seconds):
            return None
        self.client.capture_account_reconciliation_round = capture
        with patch("algorover.trading_engine.venue_specific.dydx.demo_session.asyncio.sleep", no_delay):
            return asyncio.run(self.session.verify_zero_fill_account((3, 7), "fill-order", "venue-order"))

    def test_zero_fill_cancel_reconciles_stable_account_without_inventing_fill(self):
        report = self._zero_fill_account()
        self.assertIs(self._verify_zero_rounds(report, {**report, "checked_at_ns": 1_000_000_001}), True)
        self.assertTrue(self.session.thaw_account((3, 7)))
        self.client._account_refresh_pending = False
        self.assertTrue(self.session.allows_new_order())
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills WHERE venue = 'DYDX'"), [])
        self.assertEqual(self.engine.journal.query_one("SELECT state, filled_quantity FROM intents WHERE client_order_id='fill-order'"),
                         {"state": "cancelled", "filled_quantity": "0"})

    def test_verified_account_anchor_roundtrip_and_reconciled_commit(self):
        from algorover.trading_engine.venue_specific.dydx.demo_session import _read_anchor_record
        report = self._zero_fill_account()
        raw = self.engine.journal.query_one("SELECT value FROM meta WHERE key='dydx_verified_anchor'")["value"]
        parsed = _read_anchor_record(raw, self.fingerprint, [])
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[0]["source"], "baseline")
        self.assertEqual(parsed[1], self.session._verified_account_anchor)
        self.assertEqual(parsed[0]["account"]["asset_positions"][0]["size"], "100")
        self.assertNotIn("private_key", raw)
        updated = {**report, "equity": "101.25", "free_collateral": "99.75", "checked_at_ns": 1_000_000_001}
        self.assertIs(self._verify_zero_rounds(report, updated), True)
        self.assertTrue(self.session.thaw_account((3, 7)))
        raw_after = self.engine.journal.query_one("SELECT value FROM meta WHERE key='dydx_verified_anchor'")["value"]
        restarted = _read_anchor_record(raw_after, self.fingerprint, [])
        self.assertIsNotNone(restarted)
        self.assertEqual(restarted[0]["source"], "reconciled")
        self.assertEqual(restarted[0]["cursor"], [3, 7])
        self.assertEqual(restarted[0]["account"]["equity"], "101.25")
        self.assertEqual(restarted[1], self.session._verified_account_anchor)
        self.assertIsNone(_read_anchor_record(None, self.fingerprint, []))  # What an old version is missing cannot be fabricated.
        with self.engine.journal.transaction() as tx:
            self.assertIsNotNone(self.session._read_committed_anchor(tx))
            original_history = tx.meta("dydx_history_seen")
            changed_history = json.loads(original_history)
            changed_history["fill_ids"].append("unexpected-fill")
            tx.set_meta("dydx_history_seen", json.dumps(changed_history))
            self.assertIsNone(self.session._read_committed_anchor(tx))
            tx.set_meta("dydx_history_seen", original_history)
        for field, value in (("version", 2), ("fingerprint", "0" * 64), ("cursor", [3, -1]),
                             ("indexer_height", 0)):
            invalid = json.loads(raw_after)
            invalid[field] = value
            with self.subTest(field=field):
                self.assertIsNone(_read_anchor_record(json.dumps(invalid), self.fingerprint, []))
        invalid = json.loads(raw_after)
        invalid["account"]["asset_positions"][0]["size"] = "NaN"
        self.assertIsNone(_read_anchor_record(json.dumps(invalid), self.fingerprint, []))
        self.assertIsNone(_read_anchor_record("x" * 262145, self.fingerprint, []))

    def test_verified_anchor_preserves_decimal_and_funding_exactly(self):
        from algorover.trading_engine.venue_specific.dydx.demo_session import _anchor_record, _read_anchor_record
        report = self._zero_fill_account()
        report["open_positions"] = [{"market": "BTC-USD", "status": "OPEN", "side": "LONG",
                                     "size": "1.000000000000000001e-8", "net_funding": "-3.000000000000000001e-20"}]
        result = _anchor_record(report, self.fingerprint, (3, 7), "reconciled", ["trade-1"])
        self.assertIsNotNone(result)
        decoded = _read_anchor_record(result[0], self.fingerprint, ["trade-1"])
        self.assertEqual(decoded[0]["account"]["open_positions"][0]["size"], "1.000000000000000001e-8")
        self.assertEqual(decoded[0]["account"]["open_positions"][0]["net_funding"], "-3.000000000000000001e-20")
        self.assertIsNone(_read_anchor_record(result[0], self.fingerprint, ["other-trade"]))

    def test_verified_account_anchor_rolls_back_with_account_group(self):
        from algorover.trading_engine.store.journal import Tx
        report = self._zero_fill_account()
        original_raw = self.engine.journal.query_one("SELECT value FROM meta WHERE key='dydx_verified_anchor'")["value"]
        self.assertIs(self._verify_zero_rounds(report, {**report, "equity": "102", "checked_at_ns": 1_000_000_001}), True)
        original_set = Tx.set_meta
        def fail_after_anchor(tx, key, value):
            if key == "dydx_history_seen":
                # At this point the new account and new anchor are written in the same transaction; simulate a failure before commit.
                raise RuntimeError("injected transaction failure")
            return original_set(tx, key, value)
        with patch.object(Tx, "set_meta", new=fail_after_anchor):
            with self.assertRaisesRegex(RuntimeError, "injected transaction failure"):
                self.session.thaw_account((3, 7))
        saved = self.engine.journal.query_one("SELECT value FROM meta WHERE key='dydx_verified_anchor'")["value"]
        self.assertEqual(saved, original_raw)
        self.assertTrue(self.session.account_frozen)

    def test_candidate_without_created_height_requires_three_rounds_and_real_terminal(self):
        report = self._zero_fill_account()
        venue = "b0936465-a364-4fc6-b9c1-663b72f47d28"
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state='unresolved', venue_order_id=NULL WHERE client_order_id='fill-order'")
            intent_id = tx.one("SELECT intent_id FROM intents WHERE client_order_id='fill-order'")["intent_id"]
        report["observed_order_identities"][0].update({"venue_order_id": venue, "created_at_height": None})
        self.client._demo_order_candidates = {"fill-order": {"venue_order_id": venue, "cursor": (3, 7), "status": "CANCELED", "total_filled_present": True, "explicit_zero_filled": True, "observed_fields_sha256": "b" * 64}}
        self.client._pending_demo_candidates = {}
        self.client._demo_candidate_conflicts = set()
        self.client._unverified_order_candidate = True
        monotonic = [0.0]
        self.session._absence_monotonic = lambda: monotonic[0]
        calls = []
        async def capture(_cursor, _minimum):
            calls.append(True)
            return {**deepcopy(report), "checked_at_ns": len(calls) * 1_000_000_000}
        async def no_delay(_seconds):
            return None
        self.client.capture_account_reconciliation_round = capture
        async def check(phase):
            with patch("algorover.trading_engine.venue_specific.dydx.demo_session.asyncio.sleep", no_delay):
                return await self.session.verify_candidate_terminal(self.client.cursor, "fill-order", venue, phase)
        for field, bad_value in (("side", "SELL"), ("price", "102"), ("size", "0.0002"),
                                 ("status", "FILLED"), ("total_filled", "0.0001"),
                                 ("subaccount_number", 1), ("good_til_block", 141),
                                 ("venue_order_id", "6e0304d3-6899-4f87-9bda-6d56f77e04bf")):
            previous = report["observed_order_identities"][0][field]
            report["observed_order_identities"][0][field] = bad_value
            with self.subTest(field=field):
                self.assertEqual(asyncio.run(check("prove")), "retry")
            report["observed_order_identities"][0][field] = previous
        original_order = deepcopy(report["observed_order_identities"][0])
        report["observed_order_identities"].append(deepcopy(original_order))
        report["observed_numeric_ids"].append((123, 4294967295))
        self.assertEqual(asyncio.run(check("prove")), "retry")  # A reused historical numeric ID cannot be attributed.
        report["observed_order_identities"].pop()
        report["observed_numeric_ids"].pop()
        self.client._demo_candidate_conflicts.add("fill-order")
        self.assertEqual(asyncio.run(check("prove")), "retry")
        self.client._demo_candidate_conflicts.clear()
        self.client._demo_order_candidates["another"] = {"venue_order_id": venue, "cursor": (3, 7)}
        self.assertEqual(asyncio.run(check("prove")), "retry")  # Multiple candidates must wait for the full group proof.
        self.client._demo_order_candidates.pop("another")
        with self.engine.journal.transaction() as tx:
            baseline = tx.meta("dydx_demo_baseline")
            changed = json.loads(baseline)
            changed["evidence"]["observed_numeric_ids"].append([123, 1])
            tx.set_meta("dydx_demo_baseline", json.dumps(changed))
        self.assertEqual(asyncio.run(check("prove")), "retry")  # A number already used in the baseline history cannot be claimed.
        with self.engine.journal.transaction() as tx:
            tx.set_meta("dydx_demo_baseline", baseline)
            prepared_key = f"dydx_prepared:{intent_id}"
            prepared = tx.meta(prepared_key)
            truncated = json.loads(prepared)
            truncated["details"].pop("order_proto_base64")
            tx.set_meta(prepared_key, json.dumps(truncated))
        self.assertEqual(asyncio.run(check("prove")), "retry")
        with self.engine.journal.transaction() as tx:
            tx.set_meta(prepared_key, prepared)
            original_history = tx.meta("dydx_history_seen")
            history = json.loads(original_history)
            history["fill_ids"].append("legacy-fill")
            tx.set_meta("dydx_history_seen", json.dumps(history))
        report["observed_fill_ids"] = ["legacy-fill"]
        report["fills"] = [{"trade_id": "legacy-fill", "venue_order_id": venue}]
        self.assertEqual(asyncio.run(check("prove")), "retry")  # An old fill tombstone cannot be taken as zero fills either.
        report["observed_fill_ids"] = []
        report["fills"] = []
        with self.engine.journal.transaction() as tx:
            tx.set_meta("dydx_history_seen", original_history)
        async def concurrent():
            return await asyncio.gather(check("prove"), check("prove"))
        self.assertEqual(asyncio.run(concurrent()), ["retry", "retry"])
        self.assertEqual(self.session._candidate_rounds["fill-order"]["count"], 1)  # Concurrent calls cannot count as two rounds.
        monotonic[0] += 60
        self.assertEqual(asyncio.run(check("prove")), "retry")
        monotonic[0] += 60
        self.assertIs(asyncio.run(check("prove")), True)
        pending_key = f"dydx_terminal_pending:{intent_id}"
        self.assertIsNotNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key=?", (pending_key,)))
        restarted = DydxDemoSession(self.engine, self.fingerprint, self.client)
        with self.engine.journal.transaction() as tx:
            self.assertFalse(restarted._local_ready(tx, require_bound=True))
        self.assertEqual(asyncio.run(check("account")), "retry")
        # This state stands for a real external report written back through the normal engine path; the
        # Host does not synthesize state or fills.
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state='cancelled', venue_order_id=? WHERE client_order_id='fill-order'", (venue,))
        self.client.cursor = (3, 8)
        self.assertEqual(asyncio.run(check("account")), "retry")  # Once the watermark advances the old proof cannot be committed.
        monotonic[0] += 60
        self.assertEqual(asyncio.run(check("account")), "retry")
        monotonic[0] += 60
        self.assertEqual(asyncio.run(check("account")), "retry")
        self.assertIs(asyncio.run(check("account")), True)
        self.assertTrue(self.session.thaw_account((3, 8)))
        self.assertIsNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key=?", (pending_key,)))
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills WHERE venue='DYDX'"), [])
        with self.engine.journal.transaction() as tx:
            self.assertIsNotNone(tx.meta(f"dydx_terminal_verified:{intent_id}"))
            self.assertIsNotNone(restarted._verified_local_ids(tx, report["observed_numeric_ids"],
                                                               report["observed_order_identities"]))
            changed = [{**report["observed_order_identities"][0], "price": "102"}]
            self.assertIsNone(restarted._verified_local_ids(tx, report["observed_numeric_ids"], changed))

    def test_zero_fill_cancel_never_accepts_unexplained_account_or_order_changes(self):
        report = self._zero_fill_account()
        for changed in ({"equity": "NaN"}, {"free_collateral": "NaN"},
                        {"asset_positions": [{"asset_id": "0", "symbol": "USDC", "side": "LONG", "size": "99"}]},
                        {"open_positions": [{"market": "BTC-USD", "status": "OPEN", "side": "LONG", "size": "1", "net_funding": "0"}],
                         "open_position_count": 1},
                        {"indexer_height": 140},
                        {"observed_order_identities": [{**report["observed_order_identities"][0], "status": "FILLED"}]}):
            with self.subTest(changed=changed):
                self.assertEqual(self._verify_zero_rounds(report, {**report, **changed, "checked_at_ns": 1_000_000_001}), "retry")
                self.assertFalse(self.session.thaw_account((3, 7)))
                self.assertFalse(self.session.allows_new_order())

    def test_zero_fill_with_owned_position_allows_mark_price_equity_change(self):
        report = self._zero_fill_account()
        position = {"market": "BTC-USD", "status": "OPEN", "side": "LONG", "size": "0.3", "net_funding": "-0.5"}
        # This case simulates a previously verified position anchor; position ownership is not derived from the new zero fills.
        anchor_report = {**report, "open_positions": [position], "open_position_count": 1}
        self.session._verified_account_anchor = _account_signature(anchor_report)
        with self.engine.journal.transaction() as tx:
            tx.execute("INSERT INTO exposures (instrument_id, state, instance_id, position_qty, open_orders, detail, updated_at) "
                       "VALUES (?, 'owned', ?, '0.3', 0, '{}', ?)",
                       ("BTC-USD-PERP.DYDX", self.instance, "2026-10-31T00:00:00Z"))
        first = {**anchor_report, "equity": "101", "free_collateral": "90"}
        second = {**anchor_report, "equity": "102", "free_collateral": "91", "checked_at_ns": 1_000_000_001}
        for funding in ("-0.6", "NaN", None):
            with self.subTest(funding=funding):
                changed = {**position, "net_funding": funding}
                altered = {**first, "open_positions": [changed]}
                self.assertEqual(self._verify_zero_rounds(altered, {**altered, "checked_at_ns": 1_000_000_001}), "retry")
                self.assertFalse(self.session.allows_new_order())
        self.assertIs(self._verify_zero_rounds(first, second), True)
        self.assertTrue(self.session.thaw_account((3, 7)))
        exposure = self.engine.journal.query_one("SELECT position_qty, instance_id FROM exposures")
        self.assertEqual(exposure, {"position_qty": "0.3", "instance_id": self.instance})

    def test_zero_fill_rechecks_account_and_cursor_before_thaw(self):
        report = self._zero_fill_account()
        self.assertIs(self._verify_zero_rounds(report, {**report, "checked_at_ns": 1_000_000_001}), True)
        # An account identity change before commit must not consume the old snapshot and let it through.
        self.client.account_id = "DYDX-other-0"
        self.assertFalse(self.session.thaw_account((3, 7)))
        self.assertFalse(self.session.allows_new_order())
        self.client.account_id = "DYDX-dydx1test-0"
        self.assertIs(self._verify_zero_rounds(report, {**report, "checked_at_ns": 1_000_000_001}), True)
        self.client.cursor = (3, 8)
        self.assertFalse(self.session.thaw_account((3, 7)))
        self.assertFalse(self.session.allows_new_order())

    def test_zero_fill_cannot_bypass_unverified_candidate_or_absence_group(self):
        report = self._zero_fill_account()
        self.client._unverified_order_candidate = True
        self.assertEqual(self._verify_zero_rounds(report, {**report, "checked_at_ns": 1_000_000_001}), "retry")
        self.client._unverified_order_candidate = False
        self.session._absence_reproof.add("other")
        self.assertEqual(self._verify_zero_rounds(report, {**report, "checked_at_ns": 1_000_000_001}), "retry")
        self.assertFalse(self.session.allows_new_order())

    def test_zero_fill_rejects_unknown_anchor_and_other_unresolved_intent(self):
        report = self._zero_fill_account()
        saved = self.session._verified_account_anchor
        self.session._verified_account_anchor = None
        self.assertEqual(self._verify_zero_rounds(report, {**report, "checked_at_ns": 1_000_000_001}), "retry")
        self.session._verified_account_anchor = saved
        self.engine.ledger.register_intent({"client_order_id": "unresolved", "instance_id": self.instance,
                                     "instrument_id": "ETH-USD-PERP.DYDX", "side": "BUY", "order_type": "MARKET",
                                     "quantity": "1", "price": None, "reduce_only": False, "origin": "strategy"})
        self.engine.ledger.intent_event("unresolved", "unresolved")
        self.assertEqual(self._verify_zero_rounds(report, {**report, "checked_at_ns": 1_000_000_001}), "retry")
        self.assertFalse(self.session.allows_new_order())

    def test_absent_ioc_uses_real_multicycle_not_found_then_verified_account(self):
        report = self._zero_fill_account()
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state='unresolved', venue_order_id=NULL WHERE client_order_id='fill-order'")
        report.update({"observed_numeric_ids": [], "observed_order_identities": []})
        now = [datetime(2026, 10, 31, tzinfo=timezone.utc)]
        self.engine.clock = lambda: now[0]
        monotonic = [100.0]
        self.session._absence_monotonic = lambda: monotonic[0]
        calls = []
        async def capture(_cursor, minimum):
            self.assertEqual(minimum, 141)
            calls.append(True)
            return {**deepcopy(report), "checked_at_ns": len(calls) * 1_000_000_000}
        async def no_delay(_seconds):
            return None
        self.client.capture_account_reconciliation_round = capture
        async def run(phase):
            with patch("algorover.trading_engine.venue_specific.dydx.demo_session.asyncio.sleep", no_delay):
                return await self.session.verify_absent_ioc((3, 7), "fill-order", phase)
        self.assertEqual(asyncio.run(run("prove")), "retry")
        self.assertEqual(asyncio.run(run("prove")), "retry")
        self.assertEqual(len(calls), 2)  # No repeated request within the same cycle.
        now[0] += timedelta(seconds=120)  # A forward wall-clock jump cannot shorten the real observation interval.
        self.assertEqual(asyncio.run(run("prove")), "retry")
        self.assertEqual(len(calls), 2)
        now[0] -= timedelta(seconds=120)
        now[0] += timedelta(seconds=60)
        monotonic[0] += 60
        self.assertEqual(asyncio.run(run("prove")), "retry")
        now[0] += timedelta(seconds=60)
        monotonic[0] += 60
        self.assertIs(asyncio.run(run("prove")), True)
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM intents WHERE client_order_id='fill-order'")["state"], "unresolved")
        # After the adapter gets the not_found inference it records rejected through the normal event
        # chain; the Host does not fake a venue cancel.
        self.engine.ledger.intent_event("fill-order", "rejected", reason="not_found_at_venue")
        # Even if the session process is rebuilt, a local rejection whose account group is not yet verified
        # cannot be treated as a recovered baseline.
        restarted = DydxDemoSession(self.engine, self.fingerprint, self.client)
        with self.engine.journal.transaction() as tx:
            self.assertFalse(restarted._local_ready(tx, require_bound=True))
        self.assertIs(asyncio.run(run("account")), True)
        self.assertTrue(self.session.thaw_account((3, 7)))
        with self.engine.journal.transaction() as tx:
            self.assertTrue(restarted._local_ready(tx, require_bound=True))
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills WHERE venue='DYDX'"), [])

    def test_candidate_expiry_is_local_inference_and_requires_real_journal_reason(self):
        report = self._zero_fill_account()
        explicit_zero = getattr(self, "_candidate_test_explicit_zero", False)
        raw_status = getattr(self, "_candidate_test_raw_status", "BEST_EFFORT_CANCELED")
        venue = "b0936465-a364-4fc6-b9c1-663b72f47d28"
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state='unresolved', venue_order_id=NULL WHERE client_order_id='fill-order'")
            intent_id = tx.one("SELECT intent_id FROM intents WHERE client_order_id='fill-order'")["intent_id"]
        report.update({"observed_numeric_ids": [], "observed_order_identities": []})
        self.client._demo_order_candidates = {"fill-order": {"venue_order_id": venue, "cursor": (3, 7),
                                                               "status": raw_status, "explicit_zero_filled": explicit_zero,
                                                               "total_filled_present": explicit_zero, "observed_fields_sha256": "a" * 64}}
        self.client._pending_demo_candidates = {}
        self.client._demo_candidate_conflicts = set()
        self.client._unverified_order_candidate = True
        now = [datetime(2026, 10, 31, tzinfo=timezone.utc)]
        self.engine.clock = lambda: now[0]
        calls = []
        async def capture(_cursor, _minimum):
            calls.append(True)
            return {**deepcopy(report), "checked_at_ns": len(calls) * 1_000_000_000}
        async def no_delay(_seconds):
            return None
        self.client.capture_account_reconciliation_round = capture
        async def check(phase):
            with patch("algorover.trading_engine.venue_specific.dydx.demo_session.asyncio.sleep", no_delay):
                return await self.session.verify_candidate_expiry(self.client.cursor, "fill-order", venue, phase)
        if raw_status == "CANCELED" and explicit_zero:
            async def terminal_probe():
                with patch("algorover.trading_engine.venue_specific.dydx.demo_session.asyncio.sleep", no_delay):
                    return await self.session.verify_candidate_terminal(self.client.cursor, "fill-order", venue, "prove")
            if getattr(self, "_candidate_test_network_error", False):
                async def failed_capture(_cursor, _minimum):
                    raise ConnectionError("injected network failure")
                self.client.capture_account_reconciliation_round = failed_capture
                self.assertEqual(asyncio.run(terminal_probe()), "retry")  # A network error must not be treated as no_row.
                self.session._absence_retry_after = 0.0
                self.client.capture_account_reconciliation_round = capture
            self.assertEqual(asyncio.run(terminal_probe()), "no_row")
            self.assertIsNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key=?", (f"dydx_terminal_pending:{intent_id}",)))
        candidate = self.client._demo_order_candidates["fill-order"]
        candidate.update({"total_filled_present": True, "explicit_zero_filled": False})
        self.assertEqual(asyncio.run(check("prove")), "retry")  # A raw non-zero or invalid value cannot be inferred as empty.
        candidate.update({"total_filled_present": explicit_zero, "explicit_zero_filled": explicit_zero})
        self.client._demo_candidate_conflicts.add("fill-order")
        self.assertEqual(asyncio.run(check("prove")), "retry")
        self.client._demo_candidate_conflicts.clear()
        report["observed_numeric_ids"] = [(123, 4294967295)]
        report["observed_order_identities"] = [{"numeric_id": 123}]
        self.assertEqual(asyncio.run(check("prove")), "retry")  # A historical row with that numeric ID cannot count as not found.
        report["observed_numeric_ids"] = []
        report["observed_order_identities"] = []
        self.assertEqual(asyncio.run(check("prove")), "retry")
        for _ in range(2):
            now[0] += timedelta(seconds=60)
            result = asyncio.run(check("prove"))
        self.assertIs(result, True)
        pending_key = f"dydx_absence_pending:{intent_id}"
        pending = json.loads(self.engine.journal.query_one("SELECT value FROM meta WHERE key=?", (pending_key,))["value"])
        self.assertEqual((pending["source"], pending["venue_unverified"], pending["observed_raw_status"]),
                         ("local_inference", True, raw_status))
        self.assertIs(pending["observed_explicit_zero_filled"], explicit_zero)
        self.assertIs(pending["observed_total_filled_present"], explicit_zero)
        self.assertEqual(pending["candidate_origin_cursor"], [3, 7])
        self.assertEqual(pending["observed_fields_sha256"], "a" * 64)
        self.assertEqual(self.engine.journal.query_one("SELECT state, venue_order_id FROM intents WHERE client_order_id='fill-order'"),
                         {"state": "unresolved", "venue_order_id": None})
        restarted = DydxDemoSession(self.engine, self.fingerprint, self.client)
        with self.engine.journal.transaction() as tx:
            self.assertFalse(restarted._local_ready(tx, require_bound=True))
        self.assertEqual(asyncio.run(check("account")), "retry")  # The journal has no real engine event written.
        if getattr(self, "_candidate_test_bad_reason", False):
            self.engine.ledger.intent_event("fill-order", "rejected", reason="venue_rejected")
            self.assertEqual(asyncio.run(check("account")), "retry")
            self.assertFalse(self.session.thaw_account((3, 7)))
            self.assertIsNotNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key=?", (pending_key,)))
            return
        self.engine.ledger.intent_event("fill-order", "rejected", reason="client_inferred_gtb_expired_no_fills")
        if getattr(self, "_candidate_test_status_change", False):
            # When a new raw status for the same UUID arrives after the local rejection, the old proof must not be committed directly.
            self.client.cursor = (3, 8)
            candidate.update({"cursor": (3, 8), "status": "CANCELED", "total_filled_present": True,
                              "explicit_zero_filled": True, "observed_fields_sha256": "b" * 64})
            self.assertEqual(asyncio.run(check("account")), "retry")  # Invalidates the whole group at the old cursor.
            for elapsed in (0, 60, 60):
                now[0] += timedelta(seconds=elapsed)
                self.assertEqual(asyncio.run(check("account")), "retry")
            pending = json.loads(self.engine.journal.query_one("SELECT value FROM meta WHERE key=?", (pending_key,))["value"])
            self.assertEqual((pending["observed_raw_status"], pending["candidate_origin_cursor"]), ("CANCELED", [3, 8]))
        self.assertIs(asyncio.run(check("account")), True)
        self.assertTrue(self.session.thaw_account(self.client.cursor))
        self.assertIsNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key=?", (pending_key,)))
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills WHERE venue='DYDX'"), [])
        tombstone_key = f"dydx_candidate_tombstone:{intent_id}"
        tombstone = self.engine.journal.query_one("SELECT value FROM meta WHERE key=?", (tombstone_key,))
        self.assertIsNotNone(tombstone)
        # Even if a late fill is wrongly listed as an old fill, a fill with the candidate's UUID must not be swallowed.
        late = {"trade_id": "late-fill", "venue_order_id": venue}
        with self.engine.journal.transaction() as tx:
            history = json.loads(tx.meta("dydx_history_seen"))
            history["fill_ids"].append("late-fill")
            tx.set_meta("dydx_history_seen", json.dumps(history))
            evidence = {"observed_fill_ids": ["late-fill"], "rounds": [{}, {"fills": [late]}]}
            self.assertFalse(restarted._history_matches(tx, evidence, []))
            self.assertIsNone(restarted._verified_local_ids(tx, [(123, 4294967295)],
                              [{"numeric_id": 123, "client_metadata": 4294967295, "venue_order_id": venue}]))

    def test_candidate_expiry_with_explicit_zero_preserves_raw_evidence(self):
        self._candidate_test_explicit_zero = True
        self.test_candidate_expiry_is_local_inference_and_requires_real_journal_reason()

    def test_candidate_canceled_with_no_indexer_row_restarts_full_expiry_proof(self):
        self._candidate_test_explicit_zero = True
        self._candidate_test_raw_status = "CANCELED"
        self.test_candidate_expiry_is_local_inference_and_requires_real_journal_reason()

    def test_candidate_terminal_network_failure_is_not_no_row(self):
        self._candidate_test_explicit_zero = True
        self._candidate_test_raw_status = "CANCELED"
        self._candidate_test_network_error = True
        self.test_candidate_expiry_is_local_inference_and_requires_real_journal_reason()

    def test_candidate_order_row_appeared_switches_only_before_local_rejection(self):
        report = self._zero_fill_account()
        venue = "b0936465-a364-4fc6-b9c1-663b72f47d28"
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state='unresolved', venue_order_id=NULL WHERE client_order_id='fill-order'")
            intent_id = tx.one("SELECT intent_id FROM intents WHERE client_order_id='fill-order'")["intent_id"]
        real_order = {**report["observed_order_identities"][0], "venue_order_id": venue, "created_at_height": None}
        report.update({"observed_numeric_ids": [], "observed_order_identities": []})
        self.client._demo_order_candidates = {"fill-order": {"venue_order_id": venue, "cursor": (3, 7),
            "status": "CANCELED", "explicit_zero_filled": True, "total_filled_present": True,
            "observed_fields_sha256": "c" * 64}}
        self.client._pending_demo_candidates = {}
        self.client._demo_candidate_conflicts = set()
        self.client._unverified_order_candidate = True
        now = [datetime(2026, 10, 31, tzinfo=timezone.utc)]
        self.engine.clock = lambda: now[0]
        calls = []
        async def capture(_cursor, _minimum):
            calls.append(True)
            return {**deepcopy(report), "checked_at_ns": len(calls) * 1_000_000_000}
        async def no_delay(_seconds):
            return None
        self.client.capture_account_reconciliation_round = capture
        async def expiry():
            with patch("algorover.trading_engine.venue_specific.dydx.demo_session.asyncio.sleep", no_delay):
                return await self.session.verify_candidate_expiry((3, 7), "fill-order", venue, "prove")
        for elapsed in (0, 60, 60):
            now[0] += timedelta(seconds=elapsed)
            result = asyncio.run(expiry())
        self.assertIs(result, True)
        pending_key = f"dydx_absence_pending:{intent_id}"
        self.assertIsNotNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key=?", (pending_key,)))
        report.update({"observed_numeric_ids": [(123, 4294967295)],
                       "observed_order_identities": [{**real_order, "price": "102"}]})
        self.assertEqual(asyncio.run(expiry()), "retry")  # A conflicting row cannot trigger the switch or clear the pending credential.
        self.assertIsNotNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key=?", (pending_key,)))
        report["observed_order_identities"] = [real_order]
        self.assertEqual(asyncio.run(expiry()), "order_row_appeared")
        self.assertIsNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key=?", (pending_key,)))
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM intents WHERE client_order_id='fill-order'")["state"], "unresolved")
        self.assertFalse(self.session.allows_new_order())

    def test_candidate_expiry_rejects_wrong_journal_reason(self):
        self._candidate_test_bad_reason = True
        self.test_candidate_expiry_is_local_inference_and_requires_real_journal_reason()

    def test_candidate_expiry_status_change_after_local_rejection_requires_reproof(self):
        self._candidate_test_status_change = True
        self.test_candidate_expiry_is_local_inference_and_requires_real_journal_reason()

    def test_absence_clock_rollback_and_restart_discard_old_cycles(self):
        report = self._zero_fill_account()
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state='unresolved', venue_order_id=NULL WHERE client_order_id='fill-order'")
            intent_id = tx.one("SELECT intent_id FROM intents WHERE client_order_id='fill-order'")["intent_id"]
        report.update({"observed_numeric_ids": [], "observed_order_identities": []})
        now = [datetime(2026, 10, 31, tzinfo=timezone.utc)]
        monotonic = [10.0]
        self.engine.clock = lambda: now[0]
        self.session._absence_monotonic = lambda: monotonic[0]
        calls = []
        async def capture(_cursor, _minimum):
            calls.append(True)
            return {**deepcopy(report), "checked_at_ns": len(calls) * 1_000_000_000}
        async def no_delay(_seconds):
            return None
        self.client.capture_account_reconciliation_round = capture
        async def check(session):
            with patch("algorover.trading_engine.venue_specific.dydx.demo_session.asyncio.sleep", no_delay):
                return await session.verify_absent_ioc((3, 7), "fill-order", "prove")
        def cycles():
            row = self.engine.journal.query_one("SELECT value FROM meta WHERE key=?", (f"dydx_absence:{intent_id}",))
            return json.loads(row["value"])["absent_cycles"]
        self.assertEqual(asyncio.run(check(self.session)), "retry")
        now[0] += timedelta(seconds=60)
        monotonic[0] += 60
        self.assertEqual(asyncio.run(check(self.session)), "retry")
        self.assertEqual(cycles(), 2)
        now[0] -= timedelta(seconds=120)
        monotonic[0] += 60
        self.assertEqual(asyncio.run(check(self.session)), "retry")
        self.assertEqual(cycles(), 1)  # After the wall clock moves back the previous two rounds cannot be inherited.
        now[0] += timedelta(seconds=60)
        monotonic[0] += 60
        self.assertEqual(asyncio.run(check(self.session)), "retry")
        self.assertEqual(cycles(), 2)
        restarted = DydxDemoSession(self.engine, self.fingerprint, self.client)
        restarted.store = self.store
        restarted.committed = True
        restarted.account_frozen = True
        restarted._verified_account_anchor = self.session._verified_account_anchor
        restarted._absence_monotonic = lambda: monotonic[0]
        now[0] += timedelta(seconds=60)
        monotonic[0] += 60
        self.assertEqual(asyncio.run(check(restarted)), "retry")
        self.assertEqual(cycles(), 1)  # A restart cannot inherit the previous process's monotonic timing.

    def test_absent_ioc_group_requires_individual_proofs_before_any_rejection(self):
        report = self._zero_fill_account()
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state='unresolved', venue_order_id=NULL WHERE client_order_id='fill-order'")
            row = tx.one("SELECT * FROM intents WHERE client_order_id='fill-order'")
            original = json.loads(tx.meta(f"dydx_prepared:{row['intent_id']}"))["details"]
        # Simulate another real submission in the same frozen group that then becomes unresolved, without any venue call.
        self.session.account_frozen = False
        self.client._account_refresh_pending = False
        self.engine.ledger.register_intent({"client_order_id": "second", "instance_id": self.instance,
                                     "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY", "order_type": "MARKET",
                                     "quantity": "0.0001", "price": None, "reduce_only": False, "origin": "strategy"})
        self.assertEqual(self.session.reserve("second"), (124, 4294967295))
        self.engine.ledger.intent_event("second", "submitting")
        prepared = {**original, "client_order_id": 124}
        self.assertTrue(self.session.record_prepared("second", prepared, _Prepared(prepared)))
        self.engine.ledger.intent_event("second", "unresolved")
        self.session.freeze_account()
        report.update({"observed_numeric_ids": [], "observed_order_identities": []})
        now = [datetime(2026, 10, 31, tzinfo=timezone.utc)]
        self.engine.clock = lambda: now[0]
        calls = []
        pages = []
        async def capture(_cursor, _minimum):
            calls.append(True)
            # Simulate each round needing several pages: concurrent members must reuse the same two rounds
            # rather than each requesting every page.
            pages.extend(range(26))
            return {**deepcopy(report), "checked_at_ns": len(calls) * 1_000_000_000}
        async def no_delay(_seconds):
            return None
        self.client.capture_account_reconciliation_round = capture
        async def check(local_id, phase="prove"):
            with patch("algorover.trading_engine.venue_specific.dydx.demo_session.asyncio.sleep", no_delay):
                return await self.session.verify_absent_ioc(self.client.cursor, local_id, phase)
        for elapsed in (0, 60, 60):
            now[0] += timedelta(seconds=elapsed)
            first = asyncio.run(check("fill-order"))
            second = asyncio.run(check("second"))
        self.assertEqual((len(calls), len(pages)), (6, 156))
        self.assertEqual(first, "retry")
        self.assertIs(second, True)
        self.assertIs(asyncio.run(check("fill-order")), True)
        self.engine.ledger.intent_event("fill-order", "rejected", reason="not_found_at_venue")
        self.assertEqual(asyncio.run(check("fill-order", "account")), "retry")
        # The cursor changes after a partial rejection; the rejected member must still be re-proven at the
        # new cursor, and checking only the other order is not enough.
        self.client.cursor = (3, 8)
        self.assertEqual(asyncio.run(check("fill-order", "account")), "retry")
        self.assertIn("fill-order", self.session._absence_reproof)
        self.assertEqual(asyncio.run(check("second")), "retry")
        # If a read then fails, the whole new group is invalidated again, and the rejected member must not be lost either.
        with self.engine.journal.transaction() as tx:
            first_id = tx.one("SELECT intent_id FROM intents WHERE client_order_id='fill-order'")["intent_id"]
        self.session._reset_absence(f"dydx_absence:{first_id}", "fill-order")
        self.assertIn("fill-order", self.session._absence_reproof)
        with self.engine.journal.transaction() as tx:
            self.assertIsNotNone(tx.meta(f"dydx_absence_pending:{first_id}"))
        for elapsed in (0, 60, 60):
            now[0] += timedelta(seconds=elapsed)
            first = asyncio.run(check("fill-order", "account"))
            second = asyncio.run(check("second"))
        self.assertEqual(first, "retry")
        self.assertIs(second, True)
        self.engine.ledger.intent_event("second", "rejected", reason="not_found_at_venue")
        self.assertIs(asyncio.run(check("fill-order", "account")), True)
        self.assertTrue(self.session.thaw_account((3, 8)))
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM fills WHERE venue='DYDX'"), [])

    def test_absence_cursor_advance_discards_observations_and_restarts_window(self):
        report = self._zero_fill_account()
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state='unresolved', venue_order_id=NULL WHERE client_order_id='fill-order'")
            intent_id = tx.one("SELECT intent_id FROM intents WHERE client_order_id='fill-order'")["intent_id"]
        report.update({"observed_numeric_ids": [], "observed_order_identities": []})
        now = [datetime(2026, 10, 31, tzinfo=timezone.utc)]
        self.engine.clock = lambda: now[0]
        calls = []
        async def capture(_cursor, _minimum):
            calls.append(True)
            return {**deepcopy(report), "checked_at_ns": len(calls) * 1_000_000_000}
        async def no_delay(_seconds):
            return None
        self.client.capture_account_reconciliation_round = capture
        async def check(cursor):
            with patch("algorover.trading_engine.venue_specific.dydx.demo_session.asyncio.sleep", no_delay):
                return await self.session.verify_absent_ioc(cursor, "fill-order", "prove")
        self.assertEqual(asyncio.run(check((3, 7))), "retry")
        self.client.cursor = (3, 8)
        now[0] += timedelta(seconds=60)
        self.assertEqual(asyncio.run(check((3, 8))), "retry")
        self.assertIsNone(self.session._absence_group)
        self.assertEqual(asyncio.run(check((3, 8))), "retry")
        raw = self.engine.journal.query_one("SELECT value FROM meta WHERE key = ?", (f"dydx_absence:{intent_id}",))
        self.assertEqual(json.loads(raw["value"])["absent_cycles"], 1)
        self.assertFalse(self.session.allows_new_order())

    def test_absence_rate_limit_failure_backs_off_and_resets_evidence(self):
        self._zero_fill_account()
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state='unresolved', venue_order_id=NULL WHERE client_order_id='fill-order'")
        calls = []
        async def limited(_cursor, _minimum):
            calls.append(True)
            raise ValueError("HTTP 429")
        self.client.capture_account_reconciliation_round = limited
        async def check():
            return await self.session.verify_absent_ioc((3, 7), "fill-order", "prove")
        self.assertEqual(asyncio.run(check()), "retry")
        self.assertEqual(asyncio.run(check()), "retry")
        self.assertEqual(len(calls), 1)
        self.assertIsNone(self.session._absence_group)
        self.assertFalse(self.session.allows_new_order())

    def test_concurrent_absence_group_shares_one_multipage_snapshot(self):
        self._zero_fill_account()
        calls, pages = [], []
        original_sleep = asyncio.sleep
        async def capture(_cursor, _minimum):
            calls.append(True)
            for page in range(26):
                pages.append(page)
                await original_sleep(0)  # Make the two calls overlap in a real event loop.
            return {"checked_at_ns": len(calls) * 1_000_000_000, "chain_head_age_ns": 0, "response_age_seconds": None}
        async def no_delay(_seconds):
            await original_sleep(0)
        self.client.capture_account_reconciliation_round = capture
        async def run():
            with patch("algorover.trading_engine.venue_specific.dydx.demo_session.asyncio.sleep", no_delay):
                group = [{"local_id": "one"}, {"local_id": "two"}]
                return await asyncio.gather(*(self.session._capture_absence_rounds((3, 7), 141, group, share=True)
                                              for _ in range(2)))
        one, two = asyncio.run(run())
        self.assertEqual(one, two)
        self.assertEqual((len(calls), len(pages)), (2, 52))

    def test_absence_group_cursor_rebuild_waits_for_bound_order_to_reach_terminal(self):
        report = self._zero_fill_account()
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state='unresolved', venue_order_id=NULL WHERE client_order_id='fill-order'")
            row = tx.one("SELECT * FROM intents WHERE client_order_id='fill-order'")
            original = json.loads(tx.meta(f"dydx_prepared:{row['intent_id']}"))["details"]
        self.session.account_frozen = False
        self.engine.ledger.register_intent({"client_order_id": "second", "instance_id": self.instance,
                                     "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY", "order_type": "MARKET",
                                     "quantity": "0.0001", "price": None, "reduce_only": False, "origin": "strategy"})
        self.session.reserve("second")
        self.engine.ledger.intent_event("second", "submitting")
        prepared = {**original, "client_order_id": 124}
        self.assertTrue(self.session.record_prepared("second", prepared, _Prepared(prepared)))
        self.engine.ledger.intent_event("second", "unresolved")
        self.session.freeze_account()
        report.update({"observed_numeric_ids": [], "observed_order_identities": []})
        now = [datetime(2026, 10, 31, tzinfo=timezone.utc)]
        self.engine.clock = lambda: now[0]
        calls = []
        async def capture(_cursor, _minimum):
            calls.append(True)
            return {**deepcopy(report), "checked_at_ns": len(calls) * 1_000_000_000}
        async def no_delay(_seconds):
            return None
        self.client.capture_account_reconciliation_round = capture
        async def check():
            with patch("algorover.trading_engine.venue_specific.dydx.demo_session.asyncio.sleep", no_delay):
                return await self.session.verify_absent_ioc(self.client.cursor, "fill-order", "prove")
        self.assertEqual(asyncio.run(check()), "retry")
        self.engine.ledger.intent_event("second", "accepted", venue_order_id="venue-second")
        self.client.cursor = (3, 8)
        self.assertEqual(asyncio.run(check()), "retry")  # Invalidate the old group.
        self.assertEqual(asyncio.run(check()), "retry")  # The second order has not reached a terminal state yet.
        self.assertFalse(self.session.allows_new_order())
        self.engine.ledger.intent_event("second", "cancelled")
        raw = {**report, "numeric_id": 124, "client_metadata": 4294967295,
               "subaccount_number": 0, "subaccount_id": str(uuid5(UUID("0f9da948-a6fb-4c45-9edc-4685c3f3317d"), "dydx1test-0")),
               "venue_order_id": "venue-second", "market": "BTC-USD", "side": "BUY", "order_type": "LIMIT",
               "clob_pair_id": 0, "order_flags": 0, "good_til_block": 140, "reduce_only": False,
               "size": "0.0001", "price": "101", "post_only": False, "time_in_force": "IOC",
               "created_at_height": 101, "updated_at_height": 140, "status": "CANCELED", "total_filled": "0"}
        report.update({"observed_numeric_ids": [(124, 4294967295)], "observed_order_identities": [raw]})
        for elapsed in (0, 60, 60):
            now[0] += timedelta(seconds=elapsed)
            result = asyncio.run(check())
        self.assertIs(result, True)

    def test_absent_and_real_fill_group_reconciles_atomically(self):
        report = self._zero_fill_account()
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state='unresolved', venue_order_id=NULL WHERE client_order_id='fill-order'")
            row = tx.one("SELECT * FROM intents WHERE client_order_id='fill-order'")
            original = json.loads(tx.meta(f"dydx_prepared:{row['intent_id']}"))["details"]
        self.session.account_frozen = False
        self.engine.ledger.register_intent({"client_order_id": "filled-order", "instance_id": self.instance,
                                     "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY", "order_type": "MARKET",
                                     "quantity": "0.0001", "price": None, "reduce_only": False, "origin": "strategy"})
        self.session.reserve("filled-order")
        self.engine.ledger.intent_event("filled-order", "submitting")
        prepared = {**original, "client_order_id": 124}
        self.assertTrue(self.session.record_prepared("filled-order", prepared, _Prepared(prepared)))
        self.engine.ledger.intent_event("filled-order", "accepted", venue_order_id="venue-filled")
        self.engine.ledger.fill_recorded({"venue": "DYDX", "trade_id": "real-fill", "instrument_id": "BTC-USD-PERP.DYDX",
                                   "client_order_id": "filled-order", "venue_order_id": "venue-filled",
                                   "instance_id": self.instance, "side": "BUY", "quantity": "0.0001", "price": "100",
                                   "commission": "0.1 USDC", "order_type": "MARKET", "liquidity_side": "TAKER",
                                   "ts_event": "2026-10-30T00:00:00Z"})
        self.session.freeze_account()
        raw = {**report["observed_order_identities"][0], "numeric_id": 124, "venue_order_id": "venue-filled",
               "status": "FILLED", "total_filled": "0.0001"}
        stamp = int(datetime(2026, 10, 30, tzinfo=timezone.utc).timestamp() * 1e9)
        report.update({"equity": "99.9", "free_collateral": "99.8",
            "asset_positions": [{"asset_id": "0", "symbol": "USDC", "side": "LONG", "size": "99.9"}],
            "open_positions": [{"market": "BTC-USD", "status": "OPEN", "side": "LONG", "size": "0.0001", "net_funding": "0"}],
            "open_position_count": 1, "observed_numeric_ids": [(124, 4294967295)], "observed_order_identities": [raw],
            "observed_fill_ids": ["real-fill"], "fills": [{"trade_id": "real-fill", "venue_order_id": "venue-filled",
                "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY", "quantity": "0.0001", "price": "100",
                "commission": "1e-1 USDC", "liquidity_side": "TAKER", "ts_event_ns": stamp}]})
        evidence = {"minimum_height": 141, "position_updates": [],
                    "asset_updates": [{"address": "dydx1test", "subaccount_number": 0, "asset_id": "0",
                                       "symbol": "USDC", "side": "LONG", "size": "99.9"}],
                    "verified_fills": [{"trade_id": "real-fill", "venue_order_id": "venue-filled", "created_at_height": 104}]}
        now = [datetime(2026, 10, 31, tzinfo=timezone.utc)]
        self.engine.clock = lambda: now[0]
        calls = []
        async def capture(_cursor, _minimum):
            calls.append(True)
            return {**deepcopy(report), "checked_at_ns": len(calls) * 1_000_000_000}
        async def no_delay(_seconds):
            return None
        self.client.capture_account_reconciliation_round = capture
        async def check(phase, proof):
            with patch("algorover.trading_engine.venue_specific.dydx.demo_session.asyncio.sleep", no_delay):
                return await self.session.verify_absent_ioc((3, 7), "fill-order", phase, proof)
        bad = {**evidence, "asset_updates": [{**evidence["asset_updates"][0], "size": "99.8"}]}
        self.assertEqual(asyncio.run(check("prove", bad)), "retry")
        # Missing asset-update evidence, a position that disagrees with the fills, or a funding change all fail the group verification.
        self.assertEqual(asyncio.run(check("prove", {**evidence, "asset_updates": []})), "retry")
        for field, value in (("size", "0.0002"), ("net_funding", "0.01")):
            original_value = report["open_positions"][0][field]
            report["open_positions"][0][field] = value
            with self.subTest(field=field):
                self.assertEqual(asyncio.run(check("prove", evidence)), "retry")
            report["open_positions"][0][field] = original_value
        missing_fill = {**evidence, "verified_fills": [{**evidence["verified_fills"][0], "trade_id": "missing"}]}
        self.assertEqual(asyncio.run(check("prove", missing_fill)), "retry")
        for field, value in (("commission", "0.2 USDC"), ("commission", "0.1 USDT"),
                             ("commission", "NaN USDC"), ("liquidity_side", "MAKER"),
                             ("liquidity_side", None)):
            previous = report["fills"][0][field]
            report["fills"][0][field] = value
            with self.subTest(field=field, value=value):
                self.assertEqual(asyncio.run(check("prove", evidence)), "retry")
            report["fills"][0][field] = previous
        for elapsed in (0, 60, 60):
            now[0] += timedelta(seconds=elapsed)
            result = asyncio.run(check("prove", evidence))
        self.assertIs(result, True)
        self.engine.ledger.intent_event("fill-order", "rejected", reason="not_found_at_venue")
        self.assertIs(asyncio.run(check("account", evidence)), True)
        self.assertTrue(self.session.thaw_account((3, 7)))
        self.assertEqual(self.engine.journal.query_one("SELECT position_qty FROM exposures")["position_qty"], "0.0001")
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM fills WHERE venue='DYDX'")), 1)
        self.assertEqual(self.engine.journal.query_one("SELECT reconciled_filled FROM intents WHERE client_order_id='filled-order'")["reconciled_filled"], "0.0001")

    def test_dydx_commission_decimal_and_rebate(self):
        from algorover.trading_engine.venue_specific.dydx.demo_session import _same_dydx_commission
        self.assertTrue(_same_dydx_commission("-0.00100 USDC", "-1e-3 USDC"))
        for value in ("0.001 USDC", "-0.001 USDT", "NaN USDC", "Infinity USDC", "-0.001", None):
            with self.subTest(value=value):
                self.assertFalse(_same_dydx_commission("-0.001 USDC", value))

    def test_mixed_full_close_without_funding_history_stays_pending(self):
        from algorover.trading_engine.venue_specific.dydx.demo_session import (
            _account_signature,
            _mixed_account_evidence,
        )
        account = self._zero_fill_account()
        account["open_positions"] = [{"market": "BTC-USD", "status": "OPEN", "side": "LONG",
                                       "size": "0.0001", "net_funding": "0"}]
        anchor = _account_signature(account)
        closed = {**account, "open_positions": []}
        # Once the OPEN row is gone the funding of the same lifecycle cannot be proven, and zero funding cannot be guessed either.
        self.assertFalse(_mixed_account_evidence(anchor, closed, {"asset_updates": []}))

    def test_terminal_fill_check_rejects_identity_and_quantity_conflicts(self):
        self._prepared_fill_order()
        self._record_fill_for_check("trade-one", "0.00004")
        check = self.session.are_order_fills_committed
        for local, venue, quantity in (("other", "venue-order", "0.00004"),
                                       ("fill-order", "other", "0.00004"),
                                       ("fill-order", "", "0.00004"),
                                       ("fill-order", "venue-order", "NaN"),
                                       ("fill-order", "venue-order", "-1"),
                                       ("fill-order", "venue-order", "0.0002")):
            with self.subTest(local=local, venue=venue, quantity=quantity):
                self.assertFalse(check(local, venue, quantity, ("trade-one",)))
        self.client.account_id = "DYDX-another-0"
        self.assertFalse(check("fill-order", "venue-order", "0.00004", ("trade-one",)))
        self.client.account_id = "DYDX-dydx1test-0"
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE fills SET side='SELL' WHERE trade_id='trade-one'")
        self.assertFalse(check("fill-order", "venue-order", "0.00004", ("trade-one",)))
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE fills SET side='BUY' WHERE trade_id='trade-one'")
            tx.execute("UPDATE intents SET filled_quantity='0.00005' WHERE client_order_id='fill-order'")
        self.assertFalse(check("fill-order", "venue-order", "0.00004", ("trade-one",)))

    def test_terminal_fill_check_fails_closed_on_journal_error(self):
        self._prepared_fill_order()
        with patch.object(self.engine.journal, "transaction", side_effect=RuntimeError("unavailable")):
            self.assertFalse(self.session.are_order_fills_committed("fill-order", "venue-order", "0", ()))

    def test_terminal_fill_check_requires_same_frozen_account_and_prepared_order(self):
        self._prepared_fill_order()
        check = self.session.are_order_fills_committed
        self.assertTrue(check("fill-order", "venue-order", "0", ()))
        with self.engine.journal.transaction() as tx:
            spec = tx.one("SELECT spec FROM instances WHERE instance_id = ?", (self.instance,))["spec"]
            wrong = {**spec, "dydx_account": {**spec["dydx_account"], "subaccount": 1}}
            tx.update("instances", "instance_id", self.instance, {"spec": wrong})
        self.assertFalse(check("fill-order", "venue-order", "0", ()))
        with self.engine.journal.transaction() as tx:
            tx.update("instances", "instance_id", self.instance, {"spec": spec})
            intent_id = tx.one("SELECT intent_id FROM intents WHERE client_order_id='fill-order'")["intent_id"]
            tx.set_meta(f"dydx_prepared:{intent_id}", "{}")
        self.assertFalse(check("fill-order", "venue-order", "0", ()))

    def test_terminal_fill_check_waits_for_fill_transaction(self):
        self._prepared_fill_order()
        started, finished = threading.Event(), threading.Event()
        results = []
        def verify():
            started.set()
            results.append(self.session.are_order_fills_committed("fill-order", "venue-order", "0.00004", ("trade-one",)))
            finished.set()
        # The callback and the fill write share the account gate, so the callback cannot observe a
        # half-committed state between the fill and the cumulative intent.
        with self.engine._dydx_order_gate:
            worker = threading.Thread(target=verify, daemon=True)
            worker.start()
            self.assertTrue(started.wait(1))
            self._record_fill_for_check("trade-one", "0.00004")
            self.assertFalse(finished.is_set())
        self.assertTrue(finished.wait(2))
        worker.join(timeout=1)
        self.assertEqual(results, [True])

    def test_position_reconciliation_validates_signed_indexer_sizes(self):
        class Tx:
            def all(self, sql):
                if "FROM exposures" in sql:
                    return [{"instrument_id": "BTC-USD-PERP.DYDX", "position_qty": "0",
                             "instance_id": None, "state": "flat"}]
                if "FROM intents" in sql:
                    return [{"client_order_id": "order", "venue_order_id": "venue", "instrument_id": "BTC-USD-PERP.DYDX",
                             "instance_id": "instance", "side": self.side, "quantity": "2", "filled_quantity": "1",
                             "reconciled_filled": "0"}]
                return [{"client_order_id": "order", "instrument_id": "BTC-USD-PERP.DYDX", "instance_id": "instance",
                         "side": self.side, "quantity": "1"}]

        tx = Tx()
        for side, position_side, size in [("BUY", "LONG", "1"), ("SELL", "SHORT", "-1")]:
            tx.side = side
            row = {"market": "BTC-USD", "status": "OPEN", "side": position_side, "size": size}
            result = self.session._position_updates(tx, [row])
            self.assertEqual(result[0]["position_qty"], size)
            # The account signature and the net-position reconciliation must accept the same real side.
            account = {"address": "dydx1test", "subaccount_number": 0, "equity": "10", "free_collateral": "10",
                       "asset_positions": [], "open_positions": [{**row, "net_funding": "0"}]}
            self.assertIsNotNone(_account_signature(account))
            for invalid_size in ("0", "-1" if size == "1" else "1"):
                invalid = {**row, "size": invalid_size}
                self.assertIsNone(self.session._position_updates(tx, [invalid]))
                account["open_positions"] = [{**invalid, "net_funding": "0"}]
                self.assertIsNone(_account_signature(account))

    def test_position_reconciliation_preserves_tiny_fill_remainders(self):
        class Tx:
            def all(self, sql):
                if "FROM exposures" in sql:
                    return []
                if "FROM intents" in sql:
                    return [{"client_order_id": "order", "venue_order_id": "venue", "instrument_id": "BTC-USD-PERP.DYDX",
                             "instance_id": "instance", "side": "BUY", "quantity": "2",
                             "filled_quantity": "1.000000000000000000000000000001", "reconciled_filled": "0"}]
                return [{"client_order_id": "order", "instrument_id": "BTC-USD-PERP.DYDX", "instance_id": "instance",
                         "side": "BUY", "quantity": value} for value in ("1", "0.000000000000000000000000000001")]

        tx = Tx()
        remote = {"market": "BTC-USD", "status": "OPEN", "side": "LONG", "size": "1"}
        # The default 28-digit precision would swallow the second fill and wrongly accept a remote position of exactly 1.
        self.assertIsNone(self.session._position_updates(tx, [remote]))
        remote["size"] = "1.000000000000000000000000000001"
        self.assertEqual(self.session._position_updates(tx, [remote])[0]["position_qty"], remote["size"])
        remote["size"] = "1e-257"
        self.assertIsNone(self.session._position_updates(tx, [remote]))

    def test_known_open_order_is_preserved_and_unknown_order_is_not_claimed(self):
        self._finalize()
        self.engine.ledger.register_intent({"client_order_id": "open", "instance_id": self.instance,
                                     "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY",
                                     "order_type": "LIMIT", "quantity": "1", "price": "100",
                                     "time_in_force": "GTC", "post_only": False,
                                     "reduce_only": False, "origin": "strategy"})
        self.engine.ledger.intent_event("open", "submitting")
        self.engine.ledger.intent_event("open", "accepted", venue_order_id="venue-open")
        order = {"client_order_id": "open", "venue_order_id": "venue-open", "status": "ACCEPTED",
                 "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY", "order_type": "LIMIT",
                 "time_in_force": "GTC", "quantity": "1", "filled_quantity": "0",
                 "price": "100", "reduce_only": False, "post_only": False}
        with self.engine.journal.transaction() as tx:
            matched = self.session._open_order_info(tx, [order])
            self.assertIsNotNone(matched)
            updates = self.session._position_updates(tx, [], matched)
            self.assertEqual(updates[0]["open_orders"], 1)
            self.assertEqual(updates[0]["instance_id"], self.instance)
            self.assertIsNone(self.session._open_order_info(tx, [{**order, "venue_order_id": "foreign"}]))
            self.assertIsNone(self.session._open_order_info(tx, []))

    def test_multiple_fills_update_position_and_thaw(self):
        self._finalize()
        with self.engine.journal.transaction() as tx:
            tx.update("instances", "instance_id", self.instance, {"actual": "starting"})
        self.session.gateway = SimpleNamespace(_stopping=set())
        self.client._wallet_address = "dydx1test"
        self.client._subaccount = 0
        self.client._observed_block_height = 105
        self.client._observed_block_time_ns = 100
        self.client._clock = SimpleNamespace(timestamp_ns=lambda: 101)
        self.engine.node = SimpleNamespace(_dydx_demo_session=self.session, stop=lambda: None)
        self.engine._market = {"positions": [], "updated_at": "2026-10-30T00:00:00Z"}
        self.client.owner_engine = self.engine
        self.client.round_count = 0
        self.client.quantity = "0.0001"
        for index in (1, 2):
            local, venue = f"order-{index}", f"venue-{index}"
            self.engine.ledger.register_intent({"client_order_id": local, "instance_id": self.instance,
                                         "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY",
                                         "order_type": "MARKET", "quantity": "0.0001", "price": None,
                                         "reduce_only": False, "origin": "strategy"})
            self.session.reserve(local)
            self.engine.ledger.intent_event(local, "submitting")
            details = {"account_address": "dydx1test", "subaccount_number": 0, "instrument_id": "BTC-USD-PERP.DYDX",
                       "client_order_id": 122 + index, "client_metadata": 4294967295, "order_flags": 0,
                       "submission_block_height": 100, "good_til_block": 140, "clob_pair_id": 0,
                       "side": 1, "quantums": 1000000, "subticks": 1010000,
                       "quantity": "0.0001", "reduce_only": False, "price": "101", "size": "0.0001",
                       "atomic_resolution": -10, "quantum_conversion_exponent": -8, "time_in_force": 1}
            details = _with_order_proto(details)
            prepared = _Prepared(details)
            self.assertTrue(self.session.record_prepared(local, details, prepared))
            with self.assertRaisesRegex(ValueError, "handle unavailable"):
                with self.session.broadcast_guard(local, details, _Prepared(details)):
                    self.fail("相同字节的不同句柄不能获得广播授权")
            with self.assertRaisesRegex(ValueError, "handle unavailable"):
                with self.session.broadcast_guard(local, {**details, "order_proto_base64": "CgE="}, prepared):
                    self.fail("预构字节改变不能获得广播授权")
            with self.session.broadcast_guard(local, details, prepared):
                self.engine.ledger.intent_event(local, "submitting")
            with self.assertRaisesRegex(ValueError, "handle unavailable"):
                with self.session.broadcast_guard(local, details, prepared):
                    self.fail("已消费的句柄不能再次获得广播授权")
            self.engine.ledger.intent_event(local, "accepted", venue_order_id=venue)
            if index == 1:
                # The same number and metadata are not enough to claim; the real order lifecycle and the
                # persisted proto must match.
                raw_order = {"numeric_id": 123, "client_metadata": 4294967295, "subaccount_number": 0,
                             "subaccount_id": str(uuid5(UUID("0f9da948-a6fb-4c45-9edc-4685c3f3317d"), "dydx1test-0")),
                             "venue_order_id": venue, "market": "BTC-USD",
                             "side": "BUY", "order_type": "MARKET", "clob_pair_id": 0, "order_flags": 0,
                             "good_til_block": 140, "reduce_only": False, "size": "0.0001", "price": "101",
                             "post_only": False, "time_in_force": "IOC", "created_at_height": 101,
                             "updated_at_height": 102, "status": "OPEN", "total_filled": "0"}
                with self.engine.journal.transaction() as tx:
                    intent_id = tx.one("SELECT intent_id FROM intents WHERE client_order_id = ?", (local,))["intent_id"]
                    self.assertEqual(self.session._verified_local_ids(tx, [(123, 4294967295)], [raw_order]),
                                     [(123, intent_id, local)])
                    self.assertEqual(self.session._verified_local_ids(tx, [(123, 4294967295)],
                        [{**raw_order, "order_type": "LIMIT"}]), [(123, intent_id, local)])
                    self.assertIsNone(self.session._verified_local_ids(tx, [(123, 4294967295)],
                        [{**raw_order, "good_til_block": 141}]))
                    for bad in ({"price": "102"}, {"subaccount_id": "wrong"}, {"created_at_height": 99},
                                {"time_in_force": "GTT"}, {"total_filled": "0.0001"}, {"status": "FILLED"}):
                        self.assertIsNone(self.session._verified_local_ids(tx, [(123, 4294967295)],
                                                                         [{**raw_order, **bad}]))
                    self.assertIsNone(self.session._verified_local_ids(tx, [(123, 4294967295)] * 2,
                        [raw_order, raw_order]))
                    # A fully filled IOC may later be re-reported as CANCELED by the Indexer; when the
                    # cumulative fill equals the order quantity it still counts as the same terminal state.
                    savepoint = tx.one("SELECT state, filled_quantity FROM intents WHERE client_order_id = ?", (local,))
                    tx.execute("UPDATE intents SET state = 'filled', filled_quantity = '0.0001' WHERE client_order_id = ?",
                               (local,))
                    filled_order = {**raw_order, "total_filled": "0.0001"}
                    for status in ("FILLED", "CANCELED"):
                        self.assertEqual(self.session._verified_local_ids(tx, [(123, 4294967295)],
                            [{**filled_order, "status": status}]), [(123, intent_id, local)])
                    tx.execute("UPDATE intents SET filled_quantity = '0.00005' WHERE client_order_id = ?", (local,))
                    self.assertIsNone(self.session._verified_local_ids(tx, [(123, 4294967295)],
                        [{**raw_order, "status": "CANCELED", "total_filled": "0.00005"}]))
                    tx.execute("UPDATE intents SET state = ?, filled_quantity = ? WHERE client_order_id = ?",
                               (savepoint["state"], savepoint["filled_quantity"], local))
                    open_order = {"client_order_id": local, "venue_order_id": venue, "status": "ACCEPTED",
                                  "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY", "order_type": "LIMIT",
                                  "time_in_force": "IOC", "quantity": "0.0001", "filled_quantity": "0",
                                  "price": "101", "reduce_only": False, "post_only": False}
                    self.assertIsNotNone(self.session._open_order_info(tx, [open_order]))
                    self.assertIsNone(self.session._open_order_info(tx, [{**open_order, "price": "102"}]))
                    self.assertIsNone(self.session._open_order_info(tx, [{**open_order, "time_in_force": "GTC"}]))
            self.engine.ledger.fill_recorded({"venue": "DYDX", "trade_id": f"trade-{index}",
                                       "instrument_id": "BTC-USD-PERP.DYDX", "client_order_id": local,
                                       "venue_order_id": venue, "instance_id": self.instance, "side": "BUY",
                                       "quantity": "0.0001", "price": "100", "commission": "0 USDC",
                                       "order_type": "MARKET", "liquidity_side": "TAKER", "ts_event": "2026-10-30T00:00:00Z"})
            if index == 1:
                with self.engine.journal.transaction() as tx:
                    self.assertIsNone(self.session._verified_local_ids(tx, [], []))
            # The adapter confirms the terminal state before calling thaw; the fill being stored is enough
            # to confirm, and booking the net position is left to thaw (after a testnet fill the two once
            # waited on each other until timeout because of this).
            self.assertTrue(self.session.confirm_order_terminal(local, venue))
            intent = self.engine.journal.query_one("SELECT * FROM intents WHERE client_order_id = ?", (local,))
            self.assertNotEqual(intent["reconciled_filled"], intent["filled_quantity"])
            self.client.quantity = str(index * 0.0001)
            self.session.freeze_account()
            self.assertFalse(self.session.allows_new_order())
            self.assertFalse(self.engine.handle_request("market.view", {}, None)["reconcile"]["healthy"])
            event = {"minimum_height": 104, "position_updates": [{"address": "dydx1test", "subaccount_number": 0,
                     "market": "BTC-USD", "status": "OPEN", "side": "LONG", "size": self.client.quantity}],
                     "asset_updates": [{"address": "dydx1test", "subaccount_number": 0, "asset_id": "0",
                                        "symbol": "USDC", "side": "LONG", "size": "50"}],
                     "verified_fills": [{"trade_id": f"trade-{index}",
                     "venue_order_id": venue, "created_at_height": 104}]}
            if index == 1:
                mismatch = {**event, "asset_updates": [{**event["asset_updates"][0], "size": "51"}]}
                self.assertEqual(asyncio.run(self.session.verify_account_change((3, 7), mismatch)), "retry")
                self.assertFalse(self.session.allows_new_order())
                # A partial fill may arrive with only the real fill push; positions and assets come from
                # the two rounds of REST reports and the local fill verification.
                fills_only = {**event, "position_updates": [], "asset_updates": []}
                self.assertIs(asyncio.run(self.session.verify_account_change((3, 7), fills_only)), True)
            self.assertIs(asyncio.run(self.session.verify_account_change((3, 7), event)), True)
            if index == 1:
                # When committing the tombstone fails, the position must not be updated and the account
                # freeze must not be lifted; a retry is allowed only after the evidence is verified again.
                with patch.object(self.store, "record_observed_ids", side_effect=DydxClientIdError("conflict")):
                    self.assertFalse(self.session.thaw_account((3, 7)))
                self.assertFalse(self.session.allows_new_order())
                self.assertIsNone(self.engine.journal.query_one("SELECT * FROM exposures"))
                self.assertIs(asyncio.run(self.session.verify_account_change((3, 7), event)), True)
            self.assertTrue(self.session.thaw_account((3, 7)))
            self.assertEqual(self.store.observed, [123 + offset for offset in range(index)])
            self.assertEqual({entry[0] for entry in self.store.verified}, set(self.store.observed))
            self.assertTrue(self.session.allows_new_order())
            self.assertTrue(self.session.confirm_order_terminal(local, venue))
            self.assertEqual(self.engine.journal.query_one("SELECT position_qty FROM exposures")["position_qty"],
                             str(index * 0.0001))
            self.assertEqual(self.engine.handle_request("market.view", {}, None)["positions"][0]["quantity"],
                             str(index * 0.0001))
        report_time = int(datetime(2026, 10, 30, tzinfo=timezone.utc).timestamp() * 1e9)
        reports = [{"trade_id": f"trade-{index}", "venue_order_id": f"venue-{index}",
                    "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY", "quantity": "0.0001",
                    "price": "100", "commission": "0 USDC", "liquidity_side": "TAKER", "ts_event_ns": report_time} for index in (1, 2)]
        recovery = {"observed_fill_ids": ["trade-1", "trade-2"], "rounds": [{}, {"fills": reports}]}
        with self.engine.journal.transaction() as tx:
            self.assertTrue(self.session._history_matches(tx, recovery, [{"market": "BTC-USD"}]))
            # Adapter baseline fills carry no liquidity side; when it is missing the other fields must
            # still match exactly, and when it is provided it must be equal.
            adapter = [{key: value for key, value in report.items() if key != "liquidity_side"} for report in reports]
            from_adapter = {"observed_fill_ids": ["trade-1", "trade-2"], "rounds": [{}, {"fills": adapter}]}
            self.assertTrue(self.session._history_matches(tx, from_adapter, [{"market": "BTC-USD"}]))
            adapter[0]["price"] = "101"
            self.assertFalse(self.session._history_matches(tx, from_adapter, [{"market": "BTC-USD"}]))
            reports[1]["liquidity_side"] = "MAKER"
            self.assertFalse(self.session._history_matches(tx, recovery, [{"market": "BTC-USD"}]))
            reports[1]["liquidity_side"] = "TAKER"
            reports[0]["venue_order_id"] = "wrong-order"
            self.assertFalse(self.session._history_matches(tx, recovery, [{"market": "BTC-USD"}]))

    def test_unexplained_position_does_not_thaw(self):
        self._finalize()
        self.client._wallet_address, self.client._subaccount = "dydx1test", 0
        self.client._observed_block_height, self.client._observed_block_time_ns = 105, 100
        self.client._clock = SimpleNamespace(timestamp_ns=lambda: 101)
        self.client.owner_engine, self.client.round_count, self.client.quantity = self.engine, 0, "1"
        self.session.freeze_account()
        event = {"minimum_height": 104, "position_updates": [{"address": "dydx1test", "subaccount_number": 0,
                 "market": "BTC-USD", "status": "OPEN", "side": "LONG", "size": "1"}],
                 "asset_updates": [], "verified_fills": [{"trade_id": "unknown", "venue_order_id": "unknown",
                                                            "created_at_height": 104}]}
        self.assertEqual(asyncio.run(self.session.verify_account_change((3, 7), event)), "retry")
        self.assertFalse(self.session.thaw_account((3, 7)))
        self.assertFalse(self.session.allows_new_order())

    def test_independent_asset_change_and_moving_cursor_cannot_thaw(self):
        self._finalize()
        self.session.freeze_account()
        change = {"minimum_height": 104, "position_updates": [],
                  "asset_updates": [{"address": "dydx1test", "subaccount_number": 0,
                                     "asset_id": "0", "symbol": "USDC", "side": "LONG", "size": "50"}],
                  "verified_fills": []}
        self.assertEqual(asyncio.run(self.session.verify_account_change((3, 7), change)), "retry")
        change["verified_fills"] = [{"trade_id": "unknown", "venue_order_id": "unknown", "created_at_height": 104}]
        async def move_cursor(_cursor, _height):
            self.client.cursor = (3, 8)
            raise RuntimeError("dYdX private stream changed during snapshot")
        self.client.capture_account_reconciliation_round = move_cursor
        self.assertEqual(asyncio.run(self.session.verify_account_change((3, 7), change)), "retry")
        self.assertFalse(self.session.thaw_account((3, 7)))
        self.assertFalse(self.session.allows_new_order())
