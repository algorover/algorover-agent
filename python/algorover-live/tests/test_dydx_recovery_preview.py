"""The read-only preview of abnormal orders must not trigger trading or change the journal."""

from copy import deepcopy
from contextlib import nullcontext, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import subprocess
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid5

from algorover.trading_engine.venue_specific.dydx.recovery_preview import (
    _capture_round,
    _compare_position_evidence,
    _fetch,
    _local_snapshot,
    _main,
    _preview,
    RecoveryPreview,
)
from algorover.trading_engine.venue_specific.dydx.demo_session import _anchor_record
from algorover.trading_engine.venue_specific.dydx.recovery_evidence import (
    compare_anchor_observations,
    compare_journal_fills,
    historical_baseline_candidate,
)
from test_trading_engine import EngineFixture


def sample():
    # Fixed test address; it matches no real account or user credential.
    wallet = "dydx10xcqpzrky6eff2g52qdye53xkk9jxkvrge5cq5"
    fingerprint = hashlib.sha256(f"{wallet}:0".encode()).hexdigest()
    details = {"account_address": wallet, "subaccount_number": 0, "instrument_id": "BTC-USD-PERP.DYDX",
               "client_order_id": 123, "client_metadata": 4294967295, "order_flags": 0,
               "submission_block_height": 100, "good_til_block": 140, "clob_pair_id": 0,
               "side": 1, "quantums": 1000000, "subticks": 1010000, "quantity": "0.0001",
               "reduce_only": False, "price": "101", "size": "0.0001", "atomic_resolution": -10,
               "quantum_conversion_exponent": -8, "time_in_force": 1}
    intent = {"intent_id": "intent", "instance_id": "instance", "client_order_id": "local", "venue_order_id": None,
              "state": "unresolved", "order_type": "MARKET", "instrument_id": "BTC-USD-PERP.DYDX",
              "side": "BUY", "quantity": "0.0001", "reduce_only": 0, "filled_quantity": "0",
              "reconciled_filled": "0"}
    mapping = {"intent_id": "intent", "local_id": "local", "fingerprint": fingerprint,
               "numeric_id": 123, "metadata": 4294967295}
    local = {"fingerprint": fingerprint, "intent": intent, "mapping": mapping, "fills": [],
             "prepared": {"intent_id": "intent", "local_id": "local", "fingerprint": fingerprint, "details": details}}
    order = {"numeric_id": 123, "client_metadata": 4294967295, "subaccount_number": 0,
             "subaccount_id": str(uuid5(UUID("0f9da948-a6fb-4c45-9edc-4685c3f3317d"), wallet + "-0")),
             "venue_order_id": "venue", "market": "BTC-USD", "side": "BUY", "order_type": "LIMIT",
             "clob_pair_id": 0, "order_flags": 0, "good_til_block": 140, "reduce_only": False,
             "size": "0.0001", "price": "101", "post_only": False, "time_in_force": "IOC",
             "created_at_height": 101, "updated_at_height": 102, "status": "CANCELED", "total_filled": "0.00008"}
    fill = {"trade_id": "trade", "venue_order_id": "venue", "instrument_id": "BTC-USD-PERP.DYDX",
            "side": "BUY", "quantity": "0.00008", "price": "100", "commission": "0.01 USDC",
            "liquidity_side": "TAKER", "ts_event_ns": 1793318400000000000,
            "created_at_height": 101, "subaccount_number": 0, "client_metadata": 4294967295,
            "fill_type": "LIMIT", "builder_fee": None, "order_router_fee": None}
    account = {"address": wallet, "subaccount_number": 0, "indexer_height": 150, "age": 0,
               "checked_at_ns": 1793318400000000000,
               "positions": [{"market": "BTC-USD", "status": "OPEN", "side": "LONG", "size": "0.00008",
                              "net_funding": "-0.01", "entry_price": "100", "created_at_height": 101}],
               "assets": [{"asset_id": "0", "symbol": "USDC", "side": "LONG", "size": "50"}],
               "equity": "100", "free_collateral": "90",
               "funding": {"address": wallet, "subaccount_number": 0, "response_age_seconds": 0,
                           "total_results": 0, "payments": []},
               "orders": [order], "fills": [fill], "fill_ids": ["trade"], "report_ids": ["trade"]}
    second = deepcopy(account)
    second["checked_at_ns"] += 60_000_000_000
    second["indexer_height"] += 1
    third = deepcopy(second)
    third["checked_at_ns"] += 60_000_000_000
    third["indexer_height"] += 1
    return local, [account, second, third]


class PreviewTests(unittest.TestCase):
    def setUp(self):
        # Unit tests of the pure preview logic use a stand-in lock; the cross-process flock is covered
        # separately by the recovery lifecycle tests.
        proxy_env = patch.dict("os.environ", {name: "" for name in ("ALL_PROXY", "all_proxy", "HTTPS_PROXY", "HTTP_PROXY",
            "https_proxy", "http_proxy", "ALGOROVER_PROXY_URL", "ALGOROVER_SYSTEM_PROXY_URL", "ALGOROVER_PROXY_MODE")})
        proxy_env.start()
        self.addCleanup(proxy_env.stop)
        lease = patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.acquire_evidence_lease",
                      return_value=SimpleNamespace(close=lambda: None, fileno=lambda: 4))
        lease.start()
        self.addCleanup(lease.stop)
        guard = patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.recovery_journal_access",
                      side_effect=lambda _: nullcontext())
        guard.start()
        self.addCleanup(guard.stop)

    def test_position_evidence_independently_compares_cost_and_lifecycle(self):
        local, rounds = sample()
        self.assertEqual(_compare_position_evidence(rounds, local["fingerprint"]), "matched")
        for case in ("entry_changed", "height_changed", "entry_missing", "height_missing", "entry_nan",
                     "entry_zero", "height_bool", "height_future", "size_nan", "wrong_sign", "wrong_side"):
            with self.subTest(case=case):
                changed = deepcopy(rounds)
                position = changed[1]["positions"][0]
                if case == "entry_changed": position["entry_price"] = "101"
                if case == "height_changed": position["created_at_height"] = 102
                if case == "entry_missing": position.pop("entry_price")
                if case == "height_missing": position.pop("created_at_height")
                if case == "entry_nan": position["entry_price"] = "NaN"
                if case == "entry_zero": position["entry_price"] = "0"
                if case == "height_bool": position["created_at_height"] = True
                if case == "height_future": position["created_at_height"] = 999
                if case == "size_nan": position["size"] = "NaN"
                if case == "wrong_sign": position["size"] = "-0.00008"
                if case == "wrong_side": position["side"] = "SHORT"
                expected = "mismatch" if case in {"entry_changed", "height_changed"} else "unknown"
                self.assertEqual(_compare_position_evidence(changed, local["fingerprint"]), expected)
                # Fill backfill uses only the original account fields and does not treat missing position evidence as verified.
                if case in {"entry_changed", "height_changed", "entry_missing", "height_missing", "entry_nan"}:
                    self.assertTrue(_preview(local, changed)["matched"])
        shorts = deepcopy(rounds)
        for round_ in shorts:
            round_["positions"][0].update(side="SHORT", size="-0.00008", entry_price="1e2")
        self.assertEqual(_compare_position_evidence(shorts, local["fingerprint"]), "matched")
        changed = deepcopy(rounds)
        changed[1]["address"] = "other"
        self.assertEqual(_compare_position_evidence(changed, local["fingerprint"]), "unknown")
        changed = deepcopy(rounds)
        changed[1]["age"] = None
        self.assertEqual(_compare_position_evidence(changed, local["fingerprint"]), "unknown")
    def test_historical_baseline_candidate_is_only_a_readonly_observation(self):
        local, reports = sample()
        first, second = deepcopy(reports[:2])
        for row in (first, second):
            # Matches the FillReport projection that capture_account_reconciliation_round actually persists.
            fields = ("trade_id", "venue_order_id", "instrument_id", "side", "quantity", "price", "commission", "ts_event_ns")
            row["fills"] = [{key: fill[key] for key in fields} for fill in row["fills"]]
            row.update({"asset_positions": row["assets"], "open_positions": [], "open_orders": [],
                        "open_position_count": 0, "open_order_count": 0, "chain_height": row["indexer_height"],
                        "chain_head_age_ns": 0, "account_verified": True, "history_complete": True,
                        "response_age_seconds": row["age"], "observed_order_identities": row["orders"]})
        evidence = {"account_fingerprint": local["fingerprint"], "chain_id": "dydx-testnet-4",
                    "cursor_before": [3, 7], "cursor_after_first": [3, 7], "cursor_after_second": [3, 7],
                    "observed_numeric_ids": [[123, 4294967295]], "observed_fill_ids": ["trade"],
                    "rounds": [first, second]}
        stamp = datetime.fromtimestamp(second["checked_at_ns"] / 1e9, timezone.utc) + timedelta(seconds=1)
        subject = "demo-account"
        provisional = {"seq": 1, "type": "dydx.baseline.provisional", "subject": subject,
                       "ts": stamp.isoformat(), "payload": deepcopy(evidence)}
        baseline = {"fingerprint": local["fingerprint"], "cursor": [3, 7], "evidence": deepcopy(evidence),
                    "committed_at": (stamp + timedelta(seconds=1)).isoformat(), "previous_syncing": []}
        committed = {"seq": 3, "type": "dydx.baseline.committed", "subject": subject,
                     "ts": (stamp + timedelta(seconds=2)).isoformat(), "payload": json.dumps(baseline)}
        invalidated = {"seq": 5, "type": "dydx.baseline.invalidated", "subject": subject,
                       "ts": (stamp + timedelta(seconds=3)).isoformat(), "payload": {"reason": "disconnect"}}
        before = deepcopy((provisional, committed, invalidated))
        def check(p=provisional, c=committed, i=invalidated, fingerprint=local["fingerprint"]):
            interval = [p, {"seq": 2, "type": "exposure.changed", "subject": subject}, c,
                        {"seq": 4, "type": "intent.changed", "subject": subject}, i]
            return historical_baseline_candidate(interval, incident_seq=5, fingerprint=fingerprint, subject=subject)
        self.assertEqual(check(), {"status": "candidate", "executable": False, "cursor": [3, 7],
                                   "observed_fill_ids": ["trade"]})
        self.assertEqual((provisional, committed, invalidated), before)
        for failure in ("missing", "order", "time", "subject", "fingerprint", "cursor", "chain", "snapshot", "history", "duplicate", "fill", "missing_fill_field", "orders", "identity"):
            p, c, i = deepcopy((provisional, committed, invalidated))
            c["payload"] = json.loads(c["payload"])
            if failure == "missing": del p["payload"]["rounds"]
            if failure == "order": i["seq"] = 2
            if failure == "time": i["ts"] = p["ts"]
            if failure == "subject": i["subject"] = "other"
            if failure == "cursor": p["payload"]["cursor_after_first"] = [3, 8]
            if failure == "chain": p["payload"]["chain_id"] = "dydx-mainnet-1"
            if failure == "snapshot": p["payload"]["rounds"][0]["open_positions"] = [{"market": "BTC-USD"}]
            if failure == "history": p["payload"]["observed_fill_ids"] = []
            if failure == "duplicate": p["payload"]["observed_fill_ids"] = ["trade", "trade"]
            if failure == "fill": p["payload"]["rounds"][0]["fills"][0]["commission"] = "NaN USDC"
            if failure == "missing_fill_field": del p["payload"]["rounds"][0]["fills"][0]["commission"]
            if failure == "orders": p["payload"]["rounds"][0]["open_orders"] = [{"id": "open"}]
            if failure == "identity": p["payload"]["rounds"][0]["address"] = "other"
            # Apart from the evidence conflict itself the two events carry the same data, so each negative
            # case hits its own field check.
            c["payload"]["evidence"] = deepcopy(p["payload"])
            with self.subTest(failure=failure):
                self.assertEqual(check(p, c, i, "wrong" if failure == "fingerprint" else local["fingerprint"])["status"], "unavailable")
        gap = [provisional, committed, invalidated]
        self.assertEqual(historical_baseline_candidate(gap, incident_seq=5, fingerprint=local["fingerprint"], subject=subject)["status"], "unavailable")
        intervening = [provisional, {"seq": 2, "type": "dydx.baseline.invalidated", "subject": subject}, committed,
                       {"seq": 4, "type": "intent.changed", "subject": subject}, invalidated]
        self.assertEqual(historical_baseline_candidate(intervening, incident_seq=5, fingerprint=local["fingerprint"], subject=subject)["status"], "unavailable")

    def test_shared_fill_comparison_reports_missing_and_rejects_conflicts(self):
        _, rounds = sample()
        remote = rounds[0]["fills"]
        fill = remote[0]
        journal = [{**fill, "client_order_id": "local", "instance_id": "instance", "ts_event": datetime.fromtimestamp(fill["ts_event_ns"] / 1e9, timezone.utc).isoformat()}]
        def compare(local, remote):
            return compare_journal_fills(local, remote, local_id="local", venue_id="venue", instance_id="instance",
                                         instrument_id="BTC-USD-PERP.DYDX", side="BUY")
        before = deepcopy((journal, remote))
        self.assertEqual(compare([], remote)["missing_ids"], ["trade"])
        self.assertEqual(compare(journal, remote)["matched_ids"], ["trade"])
        self.assertEqual((journal, remote), before)
        for field, value in (("commission", "0.01 BTC"), ("liquidity_side", "MAKER"),
                             ("quantity", "NaN"), ("price", "Infinity"), ("ts_event", "2020-01-01"),
                             ("client_order_id", "other"), ("instance_id", "other")):
            broken = deepcopy(journal)
            broken[0][field] = value
            with self.subTest(field=field):
                self.assertIsNone(compare(broken, remote))
        self.assertIsNone(compare(journal * 2, remote))
        self.assertIsNone(compare(journal, remote * 2))
        self.assertIsNone(compare(journal, []))
        self.assertIsNone(compare([], [{**fill, "commission": "NaN USDC"}]))
        self.assertIsNone(compare([], [{**fill, "venue_order_id": "other"}]))

    def test_anchor_comparison_is_readonly_and_old_instances_remain_unavailable(self):
        local, rounds = sample()
        first = rounds[0]
        account = {**first, "asset_positions": first["assets"], "open_positions": first["positions"]}
        record = _anchor_record(account, local["fingerprint"], (1, 2), "baseline", ["trade"])
        self.assertIsNotNone(record)
        before = deepcopy(rounds)
        self.assertEqual(compare_anchor_observations(None, local["fingerprint"], ["trade"], rounds), "unavailable")
        self.assertEqual(compare_anchor_observations(record[0], local["fingerprint"], ["trade"], rounds), "matched")
        self.assertEqual(rounds, before)
        for change in ("funding", "funding_payment", "asset", "fingerprint", "history", "late_fill", "missing_funding"):
            modified = deepcopy(rounds)
            fingerprint, ids = local["fingerprint"], ["trade"]
            if change == "funding": modified[1]["positions"][0]["net_funding"] = "-0.02"
            if change == "funding_payment":  # a payment that appears between samples: the history is still moving
                modified[1]["funding"] = {**modified[1]["funding"], "total_results": 1, "payments": [{
                    "subaccount_number": 0, "created_at": "2026-10-31T00:00:00Z", "created_at_height": 100,
                    "perpetual_id": 0, "ticker": "BTC-USD", "oracle_price": "100", "size": "1", "side": "LONG",
                    "rate": "0.0001", "payment": "-0.01", "funding_index": "0.01"}]}
                modified[2]["funding"] = deepcopy(modified[1]["funding"])
            if change == "asset": modified[1]["assets"][0]["size"] = "49"
            if change == "fingerprint": fingerprint = "wrong"
            if change == "history": ids = ["other"]
            if change == "late_fill": modified[1]["fill_ids"].append("late")
            if change == "missing_funding": del modified[1]["funding"]
            with self.subTest(change=change):
                self.assertEqual(compare_anchor_observations(record[0], fingerprint, ids, modified), "mismatch")

    def test_partial_fill_is_readonly_and_never_executable(self):
        local, rounds = sample()
        before = deepcopy((local, rounds))
        result = _preview(local, rounds)
        self.assertTrue(result["matched"])
        self.assertFalse(result["executable"])
        self.assertEqual(result["quantity"], "0.00008")
        self.assertEqual((local, rounds), before)

    def test_fully_filled_ioc_is_a_readonly_candidate(self):
        # A fully filled IOC ends in FILLED, and the cumulative fill must equal the order quantity.
        local, rounds = sample()
        for row in rounds:
            row["orders"][0].update(status="FILLED", total_filled="0.0001")
            row["fills"][0]["quantity"] = "0.0001"
        result = _preview(local, rounds)
        self.assertTrue(result["matched"])
        self.assertEqual((result["order_status"], result["quantity"]), ("FILLED", "0.0001"))
        # FILLED with a cumulative fill below the order quantity is self-contradictory and must be rejected.
        for row in rounds:
            row["orders"][0]["total_filled"] = "0.00008"
            row["fills"][0]["quantity"] = "0.00008"
        self.assertFalse(_preview(local, rounds)["matched"])

    def test_fill_total_does_not_round_away_small_real_fill(self):
        local, rounds = sample()
        for row in rounds:
            row["fills"].append({**row["fills"][0], "trade_id": "tiny", "quantity": "1e-40"})
            row["fill_ids"].append("tiny")
            row["report_ids"].append("tiny")
        self.assertFalse(_preview(local, rounds)["matched"])

    def test_different_lifecycle_duplicate_trade_and_changed_round_fail_closed(self):
        for failure in ("gtb", "uuid", "side", "missing", "duplicates", "change", "commission", "fee_currency", "liquidity", "fill_type", "builder_fee", "height", "fill_height", "metadata", "subaccount", "stale_height", "too_fast"):
            local, rounds = sample()
            for row in rounds:
                if failure == "gtb": row["orders"][0]["good_til_block"] = 141
                if failure == "uuid": row["orders"][0]["subaccount_id"] = "other"
                if failure == "side": row["fills"][0]["side"] = "SELL"
                if failure == "missing": row["fill_ids"] = []
                if failure == "duplicates": row["fill_ids"].append("trade")
                if failure == "commission": row["fills"][0]["commission"] = "None"
                if failure == "fee_currency": row["fills"][0]["commission"] = "0.01 BTC"
                if failure == "liquidity": row["fills"][0]["liquidity_side"] = "UNKNOWN"
                if failure == "fill_type": row["fills"][0]["fill_type"] = "LIQUIDATED"
                if failure == "builder_fee": row["fills"][0]["builder_fee"] = "NaN"
                if failure == "height": row["orders"][0]["created_at_height"] = 99
                if failure == "fill_height": row["fills"][0]["created_at_height"] = 141
                if failure == "metadata": row["fills"][0]["client_metadata"] = 3
                if failure == "subaccount": row["fills"][0]["subaccount_number"] = 1
                if failure == "stale_height": row["indexer_height"] = 150
            if failure == "change": rounds[1]["orders"][0]["status"] = "OPEN"
            if failure == "too_fast": rounds[1]["checked_at_ns"] = rounds[0]["checked_at_ns"] + 59_000_000_000
            with self.subTest(failure=failure):
                self.assertFalse(_preview(local, rounds)["matched"])

    def test_fill_only_ignores_unverified_account_evidence(self):
        local, rounds = sample()
        rounds[0]["funding"] = None
        rounds[1]["funding"] = {"total_results": 100_001, "payments": None}
        rounds[1]["positions"][0]["net_funding"] = "-0.02"
        rounds[1]["assets"][0]["size"] = "49"
        rounds[2]["positions"], rounds[2]["assets"] = None, None
        rounds[2]["equity"], rounds[2]["free_collateral"] = None, None
        result = _preview(local, rounds)
        self.assertTrue(result["matched"])
        self.assertFalse(result["executable"])
        self.assertEqual(_compare_position_evidence(rounds, local["fingerprint"]), "unknown")

    def test_journaled_fill_conflicts_are_rejected(self):
        local, rounds = sample()
        fill = rounds[0]["fills"][0]
        local["fills"] = [{**fill, "client_order_id": "local", "instance_id": "instance", "ts_event": datetime.fromtimestamp(fill["ts_event_ns"] / 1e9, timezone.utc).isoformat()}]
        local["intent"]["filled_quantity"] = "0.00008"
        self.assertTrue(_preview(local, rounds)["matched"])
        local["fills"][0]["commission"] = "0.0100 USDC"
        self.assertTrue(_preview(local, rounds)["matched"])
        local["fills"][0]["commission"] = "0.02 USDC"
        self.assertFalse(_preview(local, rounds)["matched"])
        local["fills"][0]["commission"] = "0.01 USDC"
        local["fills"][0]["liquidity_side"] = "MAKER"
        self.assertFalse(_preview(local, rounds)["matched"])

    def test_equity_can_change_without_position_or_asset_change(self):
        local, rounds = sample()
        rounds[1]["equity"] = "101"
        rounds[2]["free_collateral"] = "91"
        self.assertTrue(_preview(local, rounds)["matched"])

    def test_fill_collection_boundaries(self):
        for count in (1000, 1001, 26000, 26001):
            local, rounds = sample()
            # Only one fill in the large set belongs to the local order awaiting verification; the other
            # records are there to cover the paging boundary.
            extra = [{**rounds[0]["fills"][0], "trade_id": f"other-{i}", "venue_order_id": "other"}
                     for i in range(count - 1)]
            for row in rounds:
                row["fills"] = [row["fills"][0], *extra]
                row["fill_ids"] = ["trade", *(fill["trade_id"] for fill in extra)]
                row["report_ids"] = row["fill_ids"][:1000]
            with self.subTest(count=count):
                self.assertEqual(_preview(local, rounds)["matched"], count <= 26000)

    def test_target_fill_missing_from_standard_report_stays_unmatched(self):
        local, rounds = sample()
        for row in rounds:
            extra = [{**row["fills"][0], "trade_id": f"other-{i}", "venue_order_id": "other"}
                     for i in range(1000)]
            row["fills"].extend(extra)
            row["fill_ids"].extend(fill["trade_id"] for fill in extra)
            row["report_ids"] = row["fill_ids"][1:]
        self.assertFalse(_preview(local, rounds)["matched"])

    def test_stale_result_is_not_published(self):
        local, rounds = sample()
        preview = RecoveryPreview()
        preview._local, preview._inflight = local, True
        engine = SimpleNamespace(_stopping=SimpleNamespace(is_set=lambda: False), _dydx_evidence_lock=threading.Lock())
        response = SimpleNamespace(stdout=json.dumps(rounds))
        with patch("algorover.trading_engine.venue_specific.dydx.recovery_preview._local_snapshot", return_value=None), \
             patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.subprocess.run", return_value=response):
            preview._refresh(engine, local)
        self.assertIsNone(preview._result)
        self.assertFalse(preview._inflight)

    def test_internal_candidate_needs_real_terminal_fills_and_current_instance(self):
        # A candidate only allows starting an independent recheck; the public preview still does not claim
        # the missed fills have been booked.
        for case in ("valid", "open", "before_gtb", "zero_fills", "fully_recorded", "deleted_instance", "changed_snapshot"):
            with self.subTest(case=case):
                local, rounds = sample()
                local["intent"]["filled_quantity"] = "0.00008"
                local["instance"] = {"mode": "demo", "deleted_at": None,
                                     "spec": json.dumps({"instruments": ["BTC-USD-PERP.DYDX"]})}
                if case == "deleted_instance":
                    local["instance"]["deleted_at"] = "2026-01-01"
                if case == "fully_recorded":
                    fill = rounds[0]["fills"][0]
                    local["fills"] = [{**fill, "client_order_id": "local", "instance_id": "instance",
                                       "ts_event": datetime.fromtimestamp(fill["ts_event_ns"] / 1e9, timezone.utc).isoformat()}]
                for row in rounds:
                    if case == "open": row["orders"][0]["status"] = "OPEN"
                    if case == "before_gtb": row["indexer_height"] = 140
                    if case == "zero_fills": row["fills"] = row["fill_ids"] = row["report_ids"] = []
                preview = RecoveryPreview()
                preview._local, preview._inflight = deepcopy(local), True
                engine = SimpleNamespace(_stopping=SimpleNamespace(is_set=lambda: False), _dydx_evidence_lock=threading.Lock())
                current = None if case == "changed_snapshot" else local
                with patch("algorover.trading_engine.venue_specific.dydx.recovery_preview._local_snapshot", return_value=current), \
                     patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.subprocess.run",
                           return_value=SimpleNamespace(stdout=json.dumps(rounds))):
                    preview._refresh(engine, local)
                    self.assertEqual(preview.has_candidate(), case == "valid")
                    if case == "valid":
                        self.assertEqual(preview.position_evidence_status(engine), "matched")
                    if case == "changed_snapshot":
                        self.assertEqual(preview.position_evidence_status(engine), "unknown")
                if case == "valid":
                    self.assertFalse(preview._result["matched"])
                    self.assertFalse(preview._result["executable"])
                    self.assertTrue(preview.consume_candidate(local["fingerprint"]))
                    self.assertFalse(preview.has_candidate())

    def test_internal_candidate_expires_on_monotonic_time(self):
        local, _ = sample()
        preview = RecoveryPreview()
        preview._local = preview._candidate = deepcopy(local)
        preview._candidate_at = 100.0
        with patch("algorover.trading_engine.venue_specific.dydx.recovery_preview._local_snapshot", return_value=local), \
             patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.time.monotonic", return_value=401.0):
            self.assertFalse(preview.has_candidate())

    def test_position_evidence_status_expires_without_claiming_freshness(self):
        local, _ = sample()
        preview = RecoveryPreview()
        preview._local, preview._position_status, preview._position_at = deepcopy(local), "matched", 100.0
        with patch("algorover.trading_engine.venue_specific.dydx.recovery_preview._local_snapshot", return_value=local), \
             patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.time.monotonic", return_value=401.0):
            self.assertEqual(preview.position_evidence_status(object()), "unknown")

    def test_child_receives_no_trading_key(self):
        local, rounds = sample()
        preview = RecoveryPreview()
        preview._local, preview._inflight = local, True
        engine = SimpleNamespace(_stopping=SimpleNamespace(is_set=lambda: False), _dydx_evidence_lock=threading.Lock())
        response = SimpleNamespace(stdout=json.dumps(rounds))
        with patch.dict("os.environ", {"DYDX_PRIVATE_KEY": "test-only-secret"}), \
             patch("algorover.trading_engine.venue_specific.dydx.recovery_preview._local_snapshot", return_value=local), \
             patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.subprocess.run", return_value=response) as run:
            preview._refresh(engine, local)
        self.assertNotIn("DYDX_PRIVATE_KEY", run.call_args.kwargs["env"])
        self.assertNotIn(local["prepared"]["details"]["account_address"], " ".join(run.call_args.args[0]))
        self.assertTrue(preview._result["matched"])

    def test_preview_uses_same_strict_proxy_policy_as_recovery(self):
        for environment, allowed in (({"ALL_PROXY": "http://secret@proxy.invalid:8080"}, False),
                                     ({"HTTPS_PROXY": "socks5://secret@proxy.invalid:1080"}, False),
                                     ({"ALGOROVER_SYSTEM_PROXY_URL": "socks5://secret@proxy.invalid:1080"}, False),
                                     ({"ALGOROVER_PROXY_URL": "http://proxy.invalid:8080",
                                       "ALL_PROXY": "socks5://ignored:1080"}, True)):
            with self.subTest(keys=list(environment)), patch.dict("os.environ", environment, clear=True):
                local, rounds = sample()
                preview = RecoveryPreview()
                preview._local, preview._inflight = local, True
                engine = SimpleNamespace(_stopping=SimpleNamespace(is_set=lambda: False), _dydx_evidence_lock=threading.Lock())
                with patch("algorover.trading_engine.venue_specific.dydx.recovery_preview._local_snapshot", return_value=local), \
                     patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.subprocess.run",
                           return_value=SimpleNamespace(stdout=json.dumps(rounds))) as run:
                    preview._refresh(engine, local)
                    self.assertEqual(run.called, allowed)
                    self.assertNotIn("secret", str(preview._result))
                    if allowed:
                        self.assertEqual(run.call_args.kwargs["env"]["ALGOROVER_PROXY_URL"], "http://proxy.invalid:8080")

    def test_preview_does_not_run_while_recovery_owns_evidence_lock(self):
        local, _ = sample()
        preview = RecoveryPreview()
        preview._local, preview._inflight = local, True
        lock = threading.Lock()
        engine = SimpleNamespace(_stopping=SimpleNamespace(is_set=lambda: False), _dydx_evidence_lock=lock)
        with lock, patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.subprocess.run") as child:
            preview._refresh(engine, local)
        child.assert_not_called()
        self.assertFalse(preview._inflight)

    def test_account_mismatch_does_not_query_network(self):
        local, _ = sample()
        local["fingerprint"] = "another-account"
        preview = RecoveryPreview()
        preview._local, preview._inflight = local, True
        engine = SimpleNamespace(_stopping=SimpleNamespace(is_set=lambda: False), _dydx_evidence_lock=threading.Lock())
        with patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.subprocess.run") as run:
            preview._refresh(engine, local)
        run.assert_not_called()
        self.assertFalse(preview._result["executable"])

    def test_timeout_is_readonly_and_uses_bounded_backoff(self):
        local, _ = sample()
        preview = RecoveryPreview()
        preview._local, preview._inflight = local, True
        engine = SimpleNamespace(_stopping=SimpleNamespace(is_set=lambda: False), _dydx_evidence_lock=threading.Lock())
        with patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.subprocess.run",
                   side_effect=subprocess.TimeoutExpired("preview", 250)):
            preview._refresh(engine, local)
        self.assertFalse(preview._result["executable"])
        self.assertEqual(preview._delay, 600.0)
        self.assertFalse(preview._inflight)

    def test_repeated_market_reads_are_rate_limited(self):
        local, _ = sample()
        preview = RecoveryPreview()
        with patch("algorover.trading_engine.venue_specific.dydx.recovery_preview._local_snapshot", return_value=local), \
             patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.time.monotonic", side_effect=[100, 100, 200, 401, 401]), \
             patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.threading.Thread") as thread:
            preview.get(object())
            preview._inflight = False
            preview.get(object())
            self.assertEqual(thread.call_count, 1)
            preview.get(object())
            self.assertEqual(thread.call_count, 2)

    def test_thread_start_failure_does_not_break_market_read(self):
        local, _ = sample()
        preview = RecoveryPreview()
        with patch("algorover.trading_engine.venue_specific.dydx.recovery_preview._local_snapshot", return_value=local), \
             patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.threading.Thread") as thread:
            thread.return_value.start.side_effect = RuntimeError("offline resource limit")
            result = preview.get(object())
        self.assertFalse(preview._inflight)
        self.assertFalse(result["executable"])
        self.assertEqual(preview._delay, 600.0)

    def test_child_parses_stdin_and_rejects_query_injection(self):
        local, rounds = sample()
        address = local["prepared"]["details"]["account_address"]
        output = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps({"address": address, "subaccount": 0}))), \
             patch("algorover.trading_engine.venue_specific.dydx.recovery_preview._fetch", AsyncMock(return_value=rounds)) as fetch, \
             redirect_stdout(output):
            _main()
        fetch.assert_awaited_once_with(address, 0)
        self.assertEqual(json.loads(output.getvalue()), rounds)
        with patch("sys.stdin", io.StringIO(json.dumps({"address": address + "&limit=1", "subaccount": 0}))), \
             patch("algorover.trading_engine.venue_specific.dydx.recovery_preview._fetch", AsyncMock()) as fetch, \
             self.assertRaises(SystemExit):
            _main()
        fetch.assert_not_awaited()


class FetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_fill_only_uses_identity_without_parsing_account_or_funding(self):
        import nautilus_trader.execution.reports  # Load the real Cython module first, then replace the native shell.
        local, rounds = sample()
        address = local["prepared"]["details"]["account_address"]
        identity = {"address": address, "subaccount_number": 0, "latest_processed_block_height": 150,
                    "response_age_seconds": 0}
        client = SimpleNamespace(request_all_order_identities=AsyncMock(return_value=[]),
                                 request_all_fill_ids=AsyncMock(return_value=[]),
                                 request_all_fill_evidence=AsyncMock(return_value=[]),
                                 request_fill_reports=AsyncMock(return_value=[]),
                                 request_account_identity_evidence=AsyncMock(return_value=identity),
                                 request_account_snapshot_evidence=AsyncMock(side_effect=AssertionError("must not fetch account")))
        with patch("nautilus_trader.core.nautilus_pyo3", SimpleNamespace(AccountId=lambda value: value)):
            observed = await _capture_round(client, address, 0, fill_only=True)
            self.assertIsNone(observed["positions"])
            self.assertIsNone(observed["assets"])
            self.assertIsNone(observed["funding"])
            client.request_account_snapshot_evidence.assert_not_awaited()
            from algorover.trading_engine.venue_specific.dydx.recovery_coordinator import _NativeRecoverySources
            sources = object.__new__(_NativeRecoverySources)
            sources.http, sources.address, sources.subaccount = client, address, 0
            self.assertEqual((await sources.capture())["address"], address)
            client.request_account_snapshot_evidence.assert_not_awaited()
            client.request_account_identity_evidence.return_value = {**identity, "address": "other"}
            with self.assertRaisesRegex(ValueError, "invalid_account_identity"):
                await _capture_round(client, address, 0, fill_only=True)
            client.request_account_identity_evidence.side_effect = RuntimeError("identity unavailable")
            with self.assertRaisesRegex(RuntimeError, "identity unavailable"):
                await _capture_round(client, address, 0, fill_only=True)
            client.request_account_snapshot_evidence.assert_not_awaited()

    async def test_account_evidence_can_explicitly_request_real_funding(self):
        import nautilus_trader.execution.reports  # Load the real Cython module first, then replace the native shell.
        local, rounds = sample()
        row = rounds[0]
        account = {"address": row["address"], "subaccount_number": 0, "latest_processed_block_height": 150,
                   "response_age_seconds": 0, "equity": "100", "free_collateral": "90",
                   "open_position_count": 0, "open_positions": [], "asset_positions": []}
        client = SimpleNamespace(request_all_order_identities=AsyncMock(return_value=[]),
                                 request_all_fill_ids=AsyncMock(return_value=[]),
                                 request_all_fill_evidence=AsyncMock(return_value=[]),
                                 request_fill_reports=AsyncMock(return_value=[]),
                                 request_account_snapshot_evidence=AsyncMock(return_value=account),
                                 request_funding_payments_evidence=AsyncMock(return_value=row["funding"]))
        native = SimpleNamespace(AccountId=lambda value: value)
        with patch("nautilus_trader.core.nautilus_pyo3", native):
            observed = await _capture_round(client, local["prepared"]["details"]["account_address"], 0, include_funding=True)
        self.assertEqual(observed["funding"], row["funding"])
        client.request_funding_payments_evidence.assert_awaited_once()

    async def test_three_rounds_compare_raw_reports_without_network_or_waiting(self):
        # Load the Cython dependencies first, then replace the specific conversion module, so the fake
        # module does not contaminate imports of the real dependencies.
        import algorover.venues.environment

        local, rounds = sample()
        row = rounds[0]
        raw = deepcopy(row["fills"][0])
        report = SimpleNamespace(trade_id="trade", venue_order_id="venue", instrument_id=raw["instrument_id"],
                                 order_side="BUY", liquidity_side="TAKER", last_qty=raw["quantity"],
                                 last_px=raw["price"], commission="0.0100 USDC", ts_event=raw["ts_event_ns"])
        account = {"address": row["address"], "subaccount_number": 0, "latest_processed_block_height": 150,
                   "response_age_seconds": 0, "equity": "100", "free_collateral": "90",
                   "open_position_count": 1, "open_positions": row["positions"], "asset_positions": row["assets"]}
        accounts = []
        for i in range(3):
            current = deepcopy(account)
            current["latest_processed_block_height"] += i
            accounts.append(current)
        client = SimpleNamespace(fetch_and_cache_instruments=AsyncMock(),
                                 request_all_order_identities=AsyncMock(return_value=row["orders"]),
                                 request_all_fill_ids=AsyncMock(return_value=row["fill_ids"]),
                                 request_all_fill_evidence=AsyncMock(return_value=[raw]),
                                 request_fill_reports=AsyncMock(return_value=[report]),
                                 request_funding_payments_evidence=AsyncMock(return_value=row["funding"]),
                                 request_account_snapshot_evidence=AsyncMock(side_effect=accounts))
        # Simulate an old native layer without the funding API; fill evidence must still be obtained independently.
        del client.request_funding_payments_evidence
        native = SimpleNamespace(DydxHttpClient=lambda **_: client, DydxNetwork=SimpleNamespace(TESTNET=1),
                                 AccountId=lambda value: value)
        modules = {"nautilus_trader.execution.reports": SimpleNamespace(FillReport=SimpleNamespace(from_pyo3=lambda value: value)),
                   "nautilus_trader.model.functions": SimpleNamespace(order_side_to_str=lambda value: value,
                                                                      liquidity_side_to_str=lambda value: value)}
        with patch("nautilus_trader.core.nautilus_pyo3", native), patch.dict(sys.modules, modules), \
             patch("algorover.venues.environment.resolve_proxy_url", return_value=None), \
             patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.time.time_ns",
                   side_effect=[row["checked_at_ns"] + i * 60_000_000_000 for i in range(6)]), \
             patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.asyncio.sleep", new_callable=AsyncMock) as sleep:
            observed = await _fetch(row["address"], 0)
            client.request_account_snapshot_evidence.side_effect = None
            client.request_account_snapshot_evidence.return_value = account
            single = await _capture_round(client, row["address"], 0)
            self.assertEqual({k: v for k, v in single.items() if k != "checked_at_ns"},
                             {k: v for k, v in observed[0].items() if k != "checked_at_ns"})
            self.assertEqual(single["positions"][0]["entry_price"], "100")
            # The current native projection does not expose the lifecycle height; when missing it must stay
            # unknown and the Indexer height cannot stand in for it.
            without_height = deepcopy(account)
            without_height["open_positions"][0].pop("created_at_height")
            client.request_account_snapshot_evidence.return_value = without_height
            unknown = await _capture_round(client, row["address"], 0)
            self.assertIsNone(unknown["positions"][0]["created_at_height"])
            self.assertEqual(_compare_position_evidence([unknown] * 3, local["fingerprint"]), "unknown")
            without_account = deepcopy(account)
            for key in ("open_positions", "open_position_count", "asset_positions"):
                without_account.pop(key)
            client.request_account_snapshot_evidence.return_value = without_account
            unavailable = await _capture_round(client, row["address"], 0)
            self.assertIsNone(unavailable["positions"])
            self.assertIsNone(unavailable["assets"])
            self.assertIsNone(unavailable["funding"])
            client.request_account_snapshot_evidence.return_value = account
            # When any key field of the raw fill and the standard report conflict, no candidate result is published.
            raw["price"] = "99"
            with self.assertRaisesRegex(ValueError, "fill_reports_conflict"):
                await _fetch(row["address"], 0)
            raw["price"] = "100"
        self.assertEqual(sleep.await_count, 2)
        self.assertEqual([call.args for call in sleep.await_args_list], [(60,), (60,)])
        self.assertEqual(client.request_all_fill_evidence.await_count, 7)
        self.assertFalse(hasattr(client, "request_funding_payments_evidence"))
        self.assertFalse(hasattr(client, "request_account_identity_evidence"))
        self.assertGreater(client.request_account_snapshot_evidence.await_count, 0)
        self.assertTrue(all(row["funding"] is None for row in observed))
        self.assertTrue(_preview(local, observed)["matched"])
        self.assertFalse(_preview(local, observed)["executable"])

    async def test_paginated_raw_matches_single_report_page_and_rejects_excess(self):
        import algorover.venues.environment

        _, rounds = sample()
        row = rounds[0]
        modules = {"nautilus_trader.execution.reports": SimpleNamespace(FillReport=SimpleNamespace(from_pyo3=lambda value: value)),
                   "nautilus_trader.model.functions": SimpleNamespace(order_side_to_str=lambda value: value,
                                                                      liquidity_side_to_str=lambda value: value)}
        for count in (1000, 1001, 26000, 26001):
            raw = [{**row["fills"][0], "trade_id": f"trade-{i}"} for i in range(count)]
            reports = [SimpleNamespace(trade_id=fill["trade_id"], venue_order_id=fill["venue_order_id"],
                       instrument_id=fill["instrument_id"], order_side=fill["side"],
                       liquidity_side=fill["liquidity_side"], last_qty=fill["quantity"], last_px=fill["price"],
                       commission=fill["commission"], ts_event=fill["ts_event_ns"]) for fill in raw[:1000]]
            account = {"address": row["address"], "subaccount_number": 0, "latest_processed_block_height": 150,
                       "response_age_seconds": 0, "equity": "100", "free_collateral": "90", "open_position_count": 1,
                       "open_positions": row["positions"], "asset_positions": row["assets"]}
            client = SimpleNamespace(fetch_and_cache_instruments=AsyncMock(),
                request_all_order_identities=AsyncMock(return_value=row["orders"]),
                request_all_fill_ids=AsyncMock(return_value=[f["trade_id"] for f in raw]),
                request_all_fill_evidence=AsyncMock(return_value=raw), request_fill_reports=AsyncMock(return_value=reports),
                request_funding_payments_evidence=AsyncMock(return_value=row["funding"]),
                request_account_snapshot_evidence=AsyncMock(return_value=account))
            native = SimpleNamespace(DydxHttpClient=lambda **_: client, DydxNetwork=SimpleNamespace(TESTNET=1),
                                     AccountId=lambda value: value)
            with self.subTest(count=count), patch("nautilus_trader.core.nautilus_pyo3", native), \
                 patch.dict(sys.modules, modules), patch("algorover.venues.environment.resolve_proxy_url", return_value=None), \
                 patch("algorover.trading_engine.venue_specific.dydx.recovery_preview.asyncio.sleep", new_callable=AsyncMock):
                if count > 26000:
                    with self.assertRaisesRegex(ValueError, "invalid_fill_collection"):
                        await _fetch(row["address"], 0)
                else:
                    result = await _fetch(row["address"], 0)
                    self.assertEqual([len(item["fills"]) for item in result], [count] * 3)


class PreviewMarketTests(EngineFixture):
    def test_snapshot_reads_prepared_metadata_without_writing(self):
        engine = self.make_engine(venue="DYDX", key="ta_" + "d" * 32)
        local, _ = sample()
        engine.ledger.register_intent({"client_order_id": "local", "instance_id": None,
                                "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY",
                                "order_type": "MARKET", "quantity": "0.0001", "price": None,
                                "reduce_only": False, "origin": "strategy"})
        engine.ledger.intent_event("local", "unresolved")
        intent = engine.journal.query_one("SELECT * FROM intents WHERE client_order_id = 'local'")
        local["intent"] = intent
        local["mapping"]["intent_id"] = local["prepared"]["intent_id"] = intent["intent_id"]
        with engine.journal.transaction() as tx:
            tx.set_meta("venue_account_id", local["fingerprint"])
            tx.set_meta(f"dydx_prepared:{intent['intent_id']}", json.dumps(local["prepared"]))
            tx.set_meta(f"dydx_client_id:{intent['intent_id']}", json.dumps(local["mapping"]))
        local["instance"], local["exposure"] = None, None
        before = engine.journal.query_all("SELECT * FROM events")
        self.assertEqual(_local_snapshot(engine), local)
        self.assertEqual(engine.journal.query_all("SELECT * FROM events"), before)

    def test_existing_diagnostic_detail_exposes_readonly_result_without_journal_write(self):
        engine = self.make_engine(venue="DYDX", key="ta_" + "c" * 32)
        # The order recovery preview only makes sense for accounts still awaiting reconciliation.
        engine.ledger.register_intent({"client_order_id": "local", "instance_id": None,
                                "instrument_id": "BTC-USD-PERP.DYDX", "side": "BUY",
                                "order_type": "MARKET", "quantity": "0.0001", "price": None,
                                "reduce_only": False, "origin": "strategy"})
        engine.ledger.intent_event("local", "unresolved")
        engine._dydx_readonly = SimpleNamespace(get=lambda _: (None, None))
        result = {"matched": True, "instrument_id": "BTC-USD-PERP.DYDX", "quantity": "0.00008",
                  "order_status": "CANCELED", "reason": "私流和资金费水位不可用，无法自动恢复"}
        def get_preview(_engine):
            self.assertFalse(engine._dydx_order_gate._is_owned())
            return result
        engine._dydx_recovery_preview = SimpleNamespace(get=get_preview)
        before = engine.journal.query_all("SELECT * FROM events")
        view = engine.handle_request("market.view", {}, None)
        self.assertTrue(view["reconcile"]["pending"])
        self.assertIn("0.00008", view["reconcile"]["problem"]["detail"])
        self.assertIn("无法自动恢复", view["reconcile"]["problem"]["detail"])
        self.assertEqual(engine.journal.query_all("SELECT * FROM events"), before)

    def test_other_venues_and_live_never_start_preview(self):
        for index, (venue, mode) in enumerate((("DYDX", "live"), ("BINANCE", "demo")), 10):
            engine = self.make_engine(venue=venue, mode=mode, key="ta_" + format(index, "x") * 32)
            engine._dydx_recovery_preview = SimpleNamespace(get=lambda _: self.fail("unexpected preview"))
            engine.handle_request("market.view", {}, None)
            self.assertIsNone(_local_snapshot(engine))

    def test_preview_detail_does_not_mutate_engine_or_later_market_reads(self):
        engine = self.make_engine(venue="DYDX", key="ta_" + "e" * 32)
        engine.node = SimpleNamespace(_dydx_demo_session=SimpleNamespace(allows_new_order=lambda: True),
                                      stop=lambda: None)
        engine._reconciled = {"at": datetime.now(timezone.utc).isoformat(), "healthy": False,
                              "problem": {"step": "account_snapshot", "code": "snapshot_unavailable",
                                          "detail": "原始诊断"}}
        original = deepcopy(engine._reconciled)
        self.assertEqual(original["problem"]["code"], "snapshot_unavailable")
        responses = iter(({"matched": False, "reason": "只读证据未就绪"}, None))
        engine._dydx_recovery_preview = SimpleNamespace(get=lambda _: next(responses))
        first = engine.handle_request("market.view", {}, None)
        self.assertIn("原始诊断", first["reconcile"]["problem"]["detail"])
        self.assertIn("只读证据未就绪", first["reconcile"]["problem"]["detail"])
        self.assertEqual(engine._reconciled, original)
        second = engine.handle_request("market.view", {}, None)
        self.assertEqual(second["reconcile"]["problem"], original["problem"])
        self.assertEqual(engine._reconciled, original)
