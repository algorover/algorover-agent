"""Engine controller and command tests against a deterministic fake node host."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from algorover_core.trading.protocol import ProtocolError

from algorover.trading_engine.app import engine as engine_module
from algorover.trading_engine.app import operations as operations_module
from algorover.trading_engine.rules import risk as risk_module
from algorover.trading_engine.app.engine import Engine, EngineConfig
from algorover.trading_engine.store.journal import Journal, Tx
from algorover.trading_engine.rules.reconcile import Snapshot, VenueOrder
from entitlement_fixtures import entitlement, open_entitlement
from algorover.trading_engine.app import fill_ledger
from algorover.trading_engine.app.instances import Instances
from algorover.trading_engine import errors as trading_engine_errors

class _Commission:
    def __init__(self, trade_id: str, commission: str) -> None:
        self.trade_id = trade_id
        self.commission = commission


BTC = "BTCUSDT-PERP.BINANCE"
ACCOUNT = "a" * 64
KEY = "ta_" + "1" * 32


class FakeVenue:
    def __init__(self) -> None:
        self.orders: dict[str, dict] = {}
        self.positions: dict[str, Decimal] = {}
        self.healthy = True
        self.problem = None  # why the node reports an unhealthy cycle
        # Closed session: the venue accepts a market order and holds it until the session opens (EP-410).
        self.market_open = True
        self.close_submissions: list[str] = []  # instrument of every platform close order sent

    def snapshot(self) -> Snapshot:
        open_orders = tuple(VenueOrder(coid, "V-" + coid, o["instrument"], o["side"], o["qty"], "0", o["reduce_only"], "ACCEPTED")
                            for coid, o in self.orders.items() if o["open"])
        positions = {k: str(v) for k, v in self.positions.items() if v != 0}
        return Snapshot(open_orders, positions, frozenset(), self.healthy, ())


class FakeNode:
    def __init__(self, engine: Engine, venue: FakeVenue, *, flatten_ok=True, cancel_ok=True, admit=True,
                 startup_failure: str | None = None, reject_closes=()) -> None:
        self.engine = engine
        self.venue = venue
        self.running = False
        self.instance_ids = frozenset()
        self.flatten_ok = flatten_ok
        self.cancel_ok = cancel_ok
        self.startup_failure = startup_failure
        self.reject_closes = set(reject_closes)  # instruments whose next close order the venue refuses
        self.stopped_instances: list[tuple[str, str]] = []

    def start(self, instances):
        self.instance_ids = frozenset(row["instance_id"] for row in instances)
        if self.startup_failure:
            # Like NodeSession: the failed step reports its reason, then the session ends.
            self.engine.node_phase("connecting", self.startup_failure,
                                   {"detail": "execution client OKX: no answer within 30 s at `connect()`"})
            self.engine.node_stopped(self.startup_failure)
            return
        self.running = True
        self.engine.node_phase("syncing")
        admitted = set(self.engine.node_admission(self.venue.snapshot()))
        for row in instances:
            if row["actual"] == "starting" and row["instance_id"] in admitted:
                self.engine.instances.instance_started(row["instance_id"])
        self.engine.node_phase("ready")

    def stop(self, *, timeout=30.0):
        self.running = False

    def stop_strategy(self, instance_id):
        self.stopped_instances.append((instance_id, "stop"))
        return True

    def _cancel(self, client_order_ids, keep=frozenset()):
        if not self.cancel_ok:
            return False
        for client_order_id in client_order_ids:
            if client_order_id in keep:
                continue
            order = self.venue.orders.get(client_order_id)
            if order is not None and order["open"]:
                order["open"] = False
                self.engine.ledger.intent_event(client_order_id, "cancelled")
        return True

    def cancel_orders(self, client_order_ids, instance_id, command_id):
        self.stopped_instances.append((instance_id, "cancel"))
        return self._cancel(client_order_ids)

    def cancel_instrument_orders(self, instruments, instance_id, command_id, keep=frozenset()):
        self.stopped_instances.append((instance_id, "cancel_all"))
        return self._cancel([coid for coid, order in self.venue.orders.items() if order["instrument"] in instruments],
                            keep)

    def close_positions(self, instruments, instance_id, command_id):
        self.stopped_instances.append((instance_id, "close"))
        if not self.flatten_ok:
            return False
        refused = []
        for instrument in instruments:
            quantity = self.venue.positions.get(instrument, Decimal(0))
            if quantity == 0:
                continue
            if instrument in self.reject_closes:
                # The real node reports the refused market by name and still sends the others.
                self.reject_closes.discard(instrument)
                refused.append(instrument)
                continue
            # Like the gateway: a platform intent for the instance (or for no instance), then its fill.
            client_order_id = f"P-CLOSE-{len(self.venue.close_submissions)}"
            self.venue.close_submissions.append(instrument)
            side = "SELL" if quantity > 0 else "BUY"
            self.engine.ledger.register_intent({"client_order_id": client_order_id, "instance_id": instance_id,
                                         "command_id": command_id, "instrument_id": instrument,
                                         "side": side, "order_type": "MARKET",
                                         "quantity": str(abs(quantity)), "reduce_only": True, "origin": "platform"})
            self.engine.ledger.intent_event(client_order_id, "submitting")
            if self.venue.market_open:
                self.engine.ledger.intent_event(client_order_id, "filled", filled=str(abs(quantity)))
                self.venue.positions[instrument] = Decimal(0)
            else:
                self.engine.ledger.intent_event(client_order_id, "accepted")
                self.venue.orders[client_order_id] = {"instrument": instrument, "side": side, "qty": str(abs(quantity)),
                                                      "reduce_only": True, "open": True, "close": True}
        if refused:
            raise operations_module.StepFailed("positions were not closed: " + ", ".join(refused))
        return True

    def reconcile_snapshot(self):
        # Like NodeSession: the snapshot covers the node's instruments, flat ones included.
        snapshot = self.venue.snapshot()
        return Snapshot(snapshot.open_orders, snapshot.positions, snapshot.fills_client_order_ids, snapshot.healthy,
                        tuple(self.engine.node_instruments()), snapshot.account,
                        None if snapshot.healthy else self.venue.problem,
                        account_clear=(snapshot.healthy and not snapshot.open_orders
                                       and all(Decimal(qty) == 0 for qty in snapshot.positions.values())))

    def query_order(self, client_order_id, instrument_id):
        order = self.venue.orders.get(client_order_id)
        if order is None:
            return None
        return {"state": "accepted" if order["open"] else "cancelled", "filled": "0"}

    def order_absence_authoritative(self):
        # Like an adapter that has not declared its lookups answer None only for a missing order.
        return False


class Preparer:
    def __init__(self) -> None:
        self.digest = "sha256:pkg"
        self.resume = "auto"
        self.adopt = False
        self.instruments = [BTC]

    def prepare(self, arguments):
        if arguments.get("preset") == "broken":
            raise ProtocolError("configuration_invalid", "bad preset")
        return {"strategy_slug": "trend", "strategy_version": "1.0.0", "package_digest": self.digest,
                "instruments": list(self.instruments), "resume": self.resume, "adopt_external_position": self.adopt,
                "record": {"markets": [{"instrument_id": instrument} for instrument in self.instruments]},
                "summary": {"strategy": "trend"}}

    def installed_digest(self, slug, version):
        return self.digest

    def access_slug(self, slug):
        return slug


# Commands that run a strategy carry an entitlement; tests that are not about them deploy an open strategy.
OPEN_ENTITLEMENT = open_entitlement("trend")


class EngineFixture(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.venue = FakeVenue()
        self.preparer = Preparer()
        self.nodes: list[FakeNode] = []
        self.node_options: dict = {}
        # Operations wait between attempts and venue checks; tests drive ticks without time passing.
        for name, value in (("OPERATION_BACKOFF", (0.0, 0.0, 0.0)), ("CONFIRM_INTERVAL", 0.0)):
            patcher = patch.object(operations_module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.engine = self.make_engine()

    def make_engine(self, mode="demo", venue="BINANCE", key=KEY, first_node_delay=0.0) -> Engine:
        journal = Journal(self.root / "tradingd" / "accounts" / key / "journal.sqlite3")
        self.addCleanup(journal.close)

        def factory(engine):
            node = FakeNode(engine, self.venue, **self.node_options)
            self.nodes.append(node)
            return node

        engine = Engine(EngineConfig("local", key, ACCOUNT, venue, mode, "sha256:" + "0" * 64,
                                     first_node_delay=first_node_delay), journal, self.preparer, factory)
        engine.start(run_controller=False)
        self.addCleanup(engine.close)
        return engine

    def command(self, name, key="key-" + "x" * 16, **arguments):
        if name == "instance.prepare" or (name == "instance.set_desired" and arguments.get("desired") == "running"):
            arguments.setdefault("strategy_entitlement", OPEN_ENTITLEMENT)
        return self.engine.handle_request(name, arguments, key)

    def deploy(self, key_suffix="a") -> str:
        prepared = self.command("instance.prepare", f"prepare-{key_suffix}-" + "x" * 16, mode="demo", venue="BINANCE",
                                preset="default")["result"]
        return self.command("instance.start", f"start-{key_suffix}-" + "x" * 16,
                            prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]

    def own(self, instance_id, quantity="0.5") -> None:
        self.venue.positions[BTC] = Decimal(quantity)
        with self.engine.journal.transaction() as tx:
            tx.execute("INSERT OR REPLACE INTO exposures (instrument_id, state, instance_id, position_qty, open_orders, "
                       "unconfirmed_cycles, detail, updated_at) VALUES (?, 'owned', ?, ?, 0, 0, '{}', 't')",
                       (BTC, instance_id, quantity))

    def settle(self, ticks=6) -> None:
        for _ in range(ticks):
            self.engine.tick()

    def instance(self, instance_id):
        return self.engine.journal.query_one("SELECT * FROM instances WHERE instance_id = ?", (instance_id,))

    def entry_order(self, instance_id, client_order_id="O-ENTRY", reduce_only=False) -> None:
        """A resting limit order of the strategy, journaled like the gateway does, open at the venue."""
        self.engine.ledger.register_intent({"client_order_id": client_order_id, "instance_id": instance_id, "instrument_id": BTC,
                                     "side": "BUY", "order_type": "LIMIT", "quantity": "1", "price": "100",
                                     "reduce_only": reduce_only, "origin": "strategy"})
        for state in ("submitting", "accepted"):
            self.engine.ledger.intent_event(client_order_id, state)
        self.venue.orders[client_order_id] = {"instrument": BTC, "side": "BUY", "qty": "1", "reduce_only": reduce_only,
                                              "open": True}

    def actions(self, instance_id):
        view = self.engine.handle_request("instance.get", {"instance_id": instance_id}, None)
        return [item["action"] for item in view["instance"]["actual"]["actions"]]

    def stop(self, instance_id, policy, key):
        return self.command("instance.set_desired", key + "-" + "x" * 16, instance_id=instance_id, desired="stopped",
                            stop_policy=policy)


class EngineTests(EngineFixture):
    def test_aster_rebind_is_refused_before_idempotent_replay_or_restart(self) -> None:
        engine = self.make_engine(venue="ASTER", key="ta_" + "2" * 32)
        engine._set_phase("failed", "venue_account_mismatch")
        with engine.journal.transaction() as tx:
            # Simulate a succeeded command left by an old version; the new entry must not replay archived=True.
            tx.insert("commands", {"command_id": "old", "name": "engine.archive_and_rebind",
                                   "arguments_digest": "unused", "arguments": {}, "state": "applied",
                                   "progress": {"archived": True}, "reason": None,
                                   "created_at": "t", "updated_at": "t"})
            tx.insert("idempotency", {"name": "engine.archive_and_rebind", "idempotency_key": "old-key",
                                      "command_id": "old", "expires_at": "2100-01-01T00:00:00Z"})
        old_count = len(engine.journal.query_all("SELECT * FROM commands"))
        with patch.object(engine_module.threading, "Timer") as timer:
            for key in ("old-key", "new-key"):
                with self.subTest(key=key), self.assertRaises(ProtocolError) as refused:
                    engine.handle_request("engine.archive_and_rebind", {}, key)
                self.assertEqual(refused.exception.code, "venue_capability_insufficient")
                self.assertEqual(refused.exception.parameters["capability"], "archive_and_rebind")
            timer.assert_not_called()
        self.assertEqual(len(engine.journal.query_all("SELECT * FROM commands")), old_count)
        self.assertIsNone(engine.journal.query_one("SELECT value FROM meta WHERE key='rebind_requested'"))
        self.assertEqual((engine.phase, engine.phase_reason), ("failed", "venue_account_mismatch"))

    def test_non_aster_rebind_still_schedules_archive(self) -> None:
        self.engine._set_phase("failed", "venue_account_mismatch")
        with patch.object(engine_module.threading, "Timer") as timer:
            result = self.engine.handle_request("engine.archive_and_rebind", {}, "rebind-test-key")
            timer.return_value.start.assert_called_once_with()
        self.assertEqual(result["result"], {"archived": True})
        self.assertIsNotNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key='rebind_requested'"))

    def test_deploy_builds_a_plain_node_then_rebuilds_with_the_strategy(self) -> None:
        instance_id = self.deploy()
        self.assertEqual(self.engine.phase, "standby")  # the controller acts on its next tick
        self.settle()
        self.assertEqual(self.instance(instance_id)["actual"], "running")
        self.assertEqual(self.engine.phase, "ready")
        self.assertEqual(self.nodes[0].instance_ids, frozenset())            # admission node
        self.assertEqual(self.nodes[-1].instance_ids, frozenset({instance_id}))  # rebuilt with the strategy
        self.assertIsNotNone(self.engine.node)

    def test_running_instance_rebuild_records_the_new_capital_segment(self) -> None:
        instance_id = self.deploy()
        self.settle()
        self.engine.instances.instance_started(instance_id, segment_id="segment-next", starting_equity="2500.0")
        segments = self.engine.journal.query_all(
            "SELECT * FROM instance_segments WHERE instance_id = ? ORDER BY started_at", (instance_id,))
        self.assertEqual(len(segments), 2)
        self.assertEqual(segments[-1]["segment_id"], "segment-next")
        self.assertEqual(segments[-1]["starting_equity"], "2500.0")
        self.assertIsNotNone(segments[0]["ended_at"])

    def test_commands_are_idempotent_and_detect_changed_arguments(self) -> None:
        first = self.command("instance.prepare", mode="demo", venue="BINANCE", preset="default")
        again = self.command("instance.prepare", mode="demo", venue="BINANCE", preset="default")
        self.assertEqual(first["command"]["command_id"], again["command"]["command_id"])
        with self.assertRaises(ProtocolError) as conflict:
            self.command("instance.prepare", mode="demo", venue="BINANCE", preset="other")
        self.assertEqual(conflict.exception.code, "idempotency_conflict")

    def test_prepare_validation(self) -> None:
        with self.assertRaises(ProtocolError) as mode:
            self.command("instance.prepare", mode="live", venue="BINANCE", preset="default")
        self.assertEqual(mode.exception.code, "arguments_invalid")
        with self.assertRaises(ProtocolError) as invalid:
            self.command("instance.prepare", mode="demo", venue="BINANCE", preset="broken")
        self.assertEqual(invalid.exception.code, "configuration_invalid")
        self.assertIsNone(self.engine.journal.query_one("SELECT * FROM commands"))  # rejected commands leave no row

    def test_live_on_an_unverified_adapter_is_not_refused_by_the_engine(self) -> None:
        # Unverified is not a gap (ADR 0024): the Preparer decides what is known against a venue.
        self.engine = self.make_engine(mode="live", venue="UPBIT", key="ta_" + "3" * 32)
        prepared = self.command("instance.prepare", mode="live", venue="UPBIT", preset="default")["result"]
        self.assertTrue(prepared["prepared_ref"])

    def test_instance_limit(self) -> None:
        self.deploy("a")
        with self.assertRaises(ProtocolError) as limit:
            self.deploy("b")
        self.assertEqual(limit.exception.code, "instance_limit_reached")

    def stopped_instance(self, key_suffix) -> str:
        instance_id = self.deploy(key_suffix)
        self.settle()
        self.stop(instance_id, "keep", f"stop-{key_suffix}")
        self.settle(12)
        self.assertEqual((self.instance(instance_id)["actual"], self.instance(instance_id)["desired"]), ("stopped", "stopped"))
        return instance_id

    def test_a_failed_holder_keeps_its_slot_and_the_block_says_it_failed(self) -> None:
        stopped = self.stopped_instance("a")
        running = self.deploy("b")
        self.settle()
        self.engine.instances.instance_failed(running, "strategy_error", {})
        self.assertEqual(self.instance(running)["actual"], "failed")
        holder = {"instance_id": running, "strategy": "trend", "state": "failed"}
        self.assertEqual(self.resume_action(stopped)["blocked"]["parameters"]["holders"], [holder])
        # An open page learns it from one account event: the holder's slot did not change hands.
        events = self.engine.handle_request("events.list", {"since_seq": 0, "limit": 500}, None)["events"]
        last = [e for e in events if e["type"] == "instance.admission_changed"][-1]
        self.assertEqual((last["payload"]["instance_ids"], last["payload"]["resume_blocked"]["parameters"]["holders"]),
                         ([stopped], [holder]))
        with self.assertRaises(ProtocolError) as refused:
            self.command("instance.set_desired", "resume-a-" + "x" * 16, instance_id=stopped, desired="running")
        self.assertEqual(refused.exception.parameters["holders"], [holder])

    def resume_action(self, instance_id):
        view = self.engine.handle_request("instance.get", {"instance_id": instance_id}, None)
        return next(item for item in view["instance"]["actual"]["actions"] if item["action"] == "resume")

    def test_resume_is_admitted_like_start(self) -> None:
        stopped = self.stopped_instance("a")
        self.assertIsNone(self.resume_action(stopped)["blocked"])
        running = self.deploy("b")
        self.settle()
        # The stopped instance's resume shows why it cannot run now (and one account event carried it).
        blocked = self.resume_action(stopped)["blocked"]
        holders = [{"instance_id": running, "strategy": "trend", "state": self.instance(running)["actual"]}]
        self.assertEqual(blocked, {"code": "instance_limit_reached",
                                   "parameters": {"limit": 1, "instance_ids": [running], "holders": holders}})
        events = self.engine.handle_request("events.list", {"since_seq": 0, "limit": 500}, None)["events"]
        last = [e for e in events if e["type"] == "instance.admission_changed"][-1]
        self.assertEqual(last["payload"]["instance_ids"], [stopped])
        self.assertEqual(last["payload"]["resume_blocked"]["parameters"]["instance_ids"], [running])
        # The engine refuses the resume itself, whatever the button showed: nothing changes, no node work.
        nodes = len(self.nodes)
        with self.assertRaises(ProtocolError) as refused:
            self.command("instance.set_desired", "resume-a-" + "x" * 16, instance_id=stopped, desired="running")
        self.assertEqual((refused.exception.code, refused.exception.parameters),
                         ("instance_limit_reached", {"limit": 1, "instance_ids": [running], "holders": holders}))
        self.settle(12)
        self.assertEqual((self.instance(stopped)["desired"], self.instance(stopped)["actual"]), ("stopped", "stopped"))
        self.assertEqual(len(self.nodes), nodes)
        self.assertIsNone(self.engine.journal.query_one("SELECT 1 FROM commands WHERE name = 'instance.set_desired' "
                                                        "AND arguments LIKE '%\"running\"%'"))
        # Once the running instance stopped, the same resume (same key) is admitted and only it runs.
        self.stop(running, "keep", "stop-b")
        self.settle(12)
        self.assertIsNone(self.resume_action(stopped)["blocked"])
        self.command("instance.set_desired", "resume-a-" + "x" * 16, instance_id=stopped, desired="running")
        self.settle(12)
        rows = self.engine.journal.query_all("SELECT instance_id, desired, actual FROM instances WHERE deleted_at IS NULL")
        self.assertEqual({row["instance_id"]: (row["desired"], row["actual"]) for row in rows},
                         {stopped: ("running", "running"), running: ("stopped", "stopped")})
        self.assertIsNotNone(self.resume_action(running)["blocked"])

    def stopped_history(self, count: int) -> list[str]:
        """``count`` stopped instances that gave up their slot, copied from one real instance row."""
        template = self.instance(self.stopped_instance("history"))
        columns = list(template)
        ids = [template["instance_id"]]
        with self.engine.journal.transaction() as tx:
            for index in range(count - 1):
                row = {**template, "instance_id": f"hist{index:08d}", "short_code": f"h{index:05d}"}
                tx.execute(f"INSERT INTO instances ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
                           tuple(json.dumps(row[c]) if isinstance(row[c], (dict, list)) else row[c] for c in columns))
                ids.append(row["instance_id"])
        return ids

    def instance_set_reads(self):
        """Counts reads of the account's whole instance set (by the engine's query threads and transactions)."""
        reads = {"count": 0}
        query_all, tx_all = Journal.query_all, Tx.all

        def counted(original):
            def read(journal, sql, parameters=()):
                if "FROM instances WHERE deleted_at IS NULL" in sql and "instance_id =" not in sql:
                    reads["count"] += 1
                return original(journal, sql, parameters)
            return read

        for target, name, original in ((Journal, "query_all", query_all), (Tx, "all", tx_all)):
            patcher = patch.object(target, name, counted(original))
            patcher.start()
            self.addCleanup(patcher.stop)
        return reads

    def test_stopped_history_costs_one_instance_read_per_snapshot_and_slot_change(self) -> None:
        # 300 stopped instances made a snapshot read the instance set once per stopped instance (O(n²),
        # past the Host's 5 s query timeout) and a slot change re-send every stopped instance's view.
        history = self.stopped_history(40)
        running = self.deploy("live")
        self.settle()
        reads = self.instance_set_reads()
        snapshot = self.engine.handle_request("state.snapshot", {}, None)
        self.assertEqual(reads["count"], 1)
        blocked = {"code": "instance_limit_reached", "parameters": {
            "limit": 1, "instance_ids": [running],
            "holders": [{"instance_id": running, "strategy": "trend", "state": self.instance(running)["actual"]}]}}
        resumes = {item["instance_id"]: next(a for a in item["actual"]["actions"] if a["action"] == "resume")["blocked"]
                   for item in snapshot["instances"] if item["instance_id"] != running}
        self.assertEqual(resumes, {instance_id: blocked for instance_id in history})
        # Stopping the running instance frees the slot: one account event for all stopped instances,
        # and each instance write reads the instance set at most twice (its own view, the slot event).
        seq = snapshot["seq"]
        per_write: list[int] = []
        emit = Instances._emit_instance

        def counted_emit(engine, *args, **kwargs):
            before = reads["count"]
            emit(engine, *args, **kwargs)
            per_write.append(reads["count"] - before)

        with patch.object(Instances, "_emit_instance", counted_emit):
            self.stop(running, "keep", "stop-live")
            self.settle(12)
        self.assertEqual((self.instance(running)["actual"], self.instance(running)["desired"]), ("stopped", "stopped"))
        self.assertTrue(per_write)
        self.assertLessEqual(max(per_write), 2)
        events = self.engine.handle_request("events.list", {"since_seq": seq, "limit": 500}, None)["events"]
        self.assertEqual({e["subject"] for e in events if e["type"] == "instance.state_changed"}, {running})
        admissions = [e["payload"] for e in events if e["type"] == "instance.admission_changed"]
        self.assertEqual([(item["resume_blocked"], sorted(item["instance_ids"])) for item in admissions], [(None, sorted(history))])
        self.assertIsNone(self.resume_action(history[-1])["blocked"])

    def test_engine_get_answers_the_engine_state_without_reading_instances(self) -> None:
        self.stopped_history(5)
        reads = self.instance_set_reads()
        answer = self.engine.handle_request("engine.get", {}, None)
        self.assertEqual(answer, {"engine": self.engine.engine_view(), "seq": self.engine.journal.last_event_seq()})
        self.assertEqual(reads["count"], 0)

    def test_an_idle_node_says_so_and_is_released_after_a_minute(self) -> None:
        instance_id = self.deploy("idle")
        self.settle()
        self.assertEqual((self.engine.phase, self.engine.phase_reason), ("ready", None))
        self.stop(instance_id, "flatten", "stop-idle")
        self.settle(12)
        self.assertEqual(self.instance(instance_id)["actual"], "stopped")
        # No work left: the node idles (kept for a redeploy on this account) and says so.
        self.assertEqual((self.engine.phase, self.engine.phase_reason), ("ready", "idle"))
        self.assertIsNotNone(self.engine.node)
        events = self.engine.handle_request("events.list", {"since_seq": 0, "limit": 500, "types": ["engine.state_changed"]},
                                            None)["events"]
        self.assertEqual(events[-1]["payload"]["reason"], {"code": "idle", "parameters": {}})
        with patch.object(engine_module, "IDLE_NODE_SECONDS", 0.0):
            self.settle(1)
        self.assertEqual((self.engine.phase, self.engine.node), ("standby", None))

    def test_new_work_clears_idle_without_an_extra_node_build(self) -> None:
        first = self.deploy("first")
        self.settle()
        self.stop(first, "keep", "stop-first")
        self.settle(12)
        self.assertEqual(self.engine.phase_reason, "idle")
        self.settle(4)  # the minute has not passed: the node stays for this account
        self.assertEqual((self.engine.phase, self.engine.phase_reason), ("ready", "idle"))
        nodes = len(self.nodes)
        second = self.deploy("second")
        self.settle()
        self.assertEqual(self.instance(second)["actual"], "running")
        self.assertEqual(self.engine.phase_reason, None)
        self.assertEqual(len(self.nodes), nodes + 1)  # one rebuild with the new strategy, no idle reconnect first

    def test_concurrent_resumes_admit_one(self) -> None:
        first, second = self.stopped_instance("a"), self.stopped_instance("b")
        outcomes: dict[str, str] = {}
        barrier = threading.Barrier(2)

        def resume(instance_id):
            barrier.wait()
            try:
                self.command("instance.set_desired", f"resume-{instance_id}-" + "x" * 16, instance_id=instance_id,
                             desired="running")
                outcomes[instance_id] = "applied"
            except ProtocolError as error:
                outcomes[instance_id] = error.code

        threads = [threading.Thread(target=resume, args=(item,)) for item in (first, second)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(outcomes.values()), ["applied", "instance_limit_reached"])
        self.settle(12)
        running = [row for row in self.engine.journal.query_all("SELECT * FROM instances WHERE desired = 'running'")]
        self.assertEqual(len(running), 1)
        self.assertEqual(running[0]["actual"], "running")

    def test_retry_of_a_failed_instance_needs_no_free_slot(self) -> None:
        instance_id = self.deploy()
        self.settle()
        with self.engine.journal.transaction() as tx:
            self.engine.instances._set_actual(tx, tx.one("SELECT * FROM instances WHERE instance_id = ?", (instance_id,)),
                                    "failed", "strategy_load_failed")
        # A failed instance keeps its slot: nothing else may start, and its own retry is admitted.
        with self.assertRaises(ProtocolError):
            self.deploy("b")
        retry = next(a for a in self.actions_full(instance_id) if a["action"] == "retry")
        self.assertIsNone(retry["blocked"])
        self.command("instance.set_desired", "retry-" + "x" * 16, instance_id=instance_id, desired="running")
        self.assertEqual(self.instance(instance_id)["desired"], "running")

    def actions_full(self, instance_id):
        return self.engine.handle_request("instance.get", {"instance_id": instance_id}, None)["instance"]["actual"]["actions"]

    def test_unattributed_exposure_blocks_start_until_flattened(self) -> None:
        self.venue.orders["MANUAL-1"] = {"instrument": BTC, "side": "BUY", "qty": "1", "reduce_only": False, "open": True}
        instance_id = self.deploy()
        self.settle()
        row = self.instance(instance_id)
        self.assertEqual((row["actual"], row["actual_reason"]), ("failed", "exposure_unattributed"))
        view = self.engine.handle_request("state.snapshot", {}, None)
        actions = [a["action"] for a in view["instances"][0]["actual"]["actions"]]
        self.assertEqual(actions, ["flatten_market", "stop"])  # the strategy does not adopt external positions
        self.assertEqual(view["exposures"][0]["detail"]["foreign_orders"][0]["client_order_id"], "MANUAL-1")
        with patch.object(engine_module, "IDLE_NODE_SECONDS", 0.0):
            self.settle()
        self.assertEqual(self.engine.phase, "standby")  # a conflict alone does not keep a node
        self.command("exposure.flatten", "flatten-" + "x" * 16, instrument_id=BTC)
        self.settle(10)
        self.assertEqual(self.instance(instance_id)["actual"], "running")
        flatten = self.engine.journal.query_one("SELECT state FROM commands WHERE name = 'exposure.flatten'")
        self.assertEqual(flatten["state"], "applied")

    def test_stop_keep_then_resume_adopts_own_position(self) -> None:
        instance_id = self.deploy()
        self.settle()
        self.own(instance_id)
        self.command("instance.set_desired", "stop-" + "x" * 16, instance_id=instance_id, desired="stopped",
                     stop_policy="keep")
        self.settle()
        row = self.instance(instance_id)
        self.assertEqual((row["actual"], row["actual_reason"]), ("stopped", "kept"))
        self.assertIn((instance_id, "stop"), self.nodes[-2].stopped_instances + self.nodes[-1].stopped_instances)
        self.command("instance.set_desired", "resume-" + "x" * 16, instance_id=instance_id, desired="running")
        self.settle(10)
        self.assertEqual(self.instance(instance_id)["actual"], "running")

    def test_flatten_retries_then_waits_for_the_user(self) -> None:
        instance_id = self.deploy()
        self.settle()
        self.node_options["flatten_ok"] = False
        self.nodes[-1].flatten_ok = False
        self.command("instance.set_desired", "stop-" + "x" * 16, instance_id=instance_id, desired="stopped",
                     stop_policy="flatten")
        self.settle(16)  # three attempts of stop_strategy, cancel_all, close
        row = self.instance(instance_id)
        self.assertEqual((row["actual"], row["actual_reason"]), ("flattening", "flatten_retry_exhausted"))
        view = self.engine.handle_request("instance.get", {"instance_id": instance_id}, None)
        self.assertEqual([a["action"] for a in view["instance"]["actual"]["actions"]], ["retry_flatten", "stop"])
        self.command("instance.set_desired", "keep-" + "x" * 16, instance_id=instance_id, desired="stopped",
                     stop_policy="keep")
        self.settle(6)
        self.assertEqual(self.instance(instance_id)["actual"], "stopped")

    def test_restart_recovers_in_flight_state_and_auto_resumes(self) -> None:
        instance_id = self.deploy()
        self.settle()
        self.engine.ledger.register_intent({"client_order_id": "O-9", "instance_id": instance_id, "instrument_id": BTC,
                                     "side": "BUY", "order_type": "LIMIT", "quantity": "1", "reduce_only": False,
                                     "origin": "strategy"})
        self.own(instance_id)
        # Simulated kill -9: the old engine object is abandoned without close().
        self.engine = self.make_engine()
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM intents")["state"], "unresolved")
        self.assertEqual(self.instance(instance_id)["actual"], "pending")
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM exposures")["state"], "syncing")
        self.settle(10)
        self.assertEqual(self.instance(instance_id)["actual"], "running")

    def test_resume_unsupported_strategy_does_not_auto_resume(self) -> None:
        self.preparer.resume = "none"
        instance_id = self.deploy()
        self.settle()
        self.own(instance_id)
        self.engine = self.make_engine()
        self.settle(10)
        row = self.instance(instance_id)
        self.assertEqual((row["actual"], row["actual_reason"]), ("failed", "resume_unsupported"))

    def keep_node_from_building(self) -> None:
        """The engine has work but no node yet (it waits out a backoff after a failed build)."""
        self.engine._next_node_start = float("inf")

    def test_the_first_node_waits_the_delay_the_supervisor_gave_and_no_longer(self) -> None:
        """ADR 0032: accounts that had work when the service starts build their first node spaced apart."""
        self.engine = self.make_engine(key="ta_" + "4" * 32, first_node_delay=0.3)
        self.deploy()
        self.settle()
        self.assertEqual((self.engine.phase, self.nodes), ("connecting", []))
        time.sleep(0.35)
        self.settle()
        self.assertEqual(self.engine.phase, "ready")
        # Only the first build waits: a rebuild (the strategy joining the node) followed at once.
        self.assertGreaterEqual(len(self.nodes), 2)

    def test_stop_and_delete_need_no_node_for_an_instance_that_never_started(self) -> None:
        self.keep_node_from_building()
        instance_id = self.deploy()
        self.settle()
        self.assertEqual(self.instance(instance_id)["actual"], "pending")
        self.command("instance.set_desired", "stop-" + "x" * 16, instance_id=instance_id, desired="stopped",
                     stop_policy="keep")
        self.settle(2)
        row = self.instance(instance_id)
        self.assertEqual((row["actual"], row["actual_reason"]), ("stopped", "never_started"))
        self.assertEqual(self.engine.phase, "standby")
        self.assertEqual(self.nodes, [])
        self.command("instance.delete", "delete-" + "x" * 16, instance_id=instance_id)
        self.assertIsNotNone(self.instance(instance_id)["deleted_at"])

    def test_stop_keep_of_a_waiting_instance_with_a_position_keeps_it_without_a_node(self) -> None:
        instance_id = self.deploy()
        self.settle()
        self.own(instance_id)
        self.engine = self.make_engine()        # restart: running -> pending, exposure -> syncing
        self.keep_node_from_building()
        self.command("instance.set_desired", "stop-" + "x" * 16, instance_id=instance_id, desired="stopped",
                     stop_policy="keep")
        self.settle(2)
        row = self.instance(instance_id)
        self.assertEqual((row["actual"], row["actual_reason"]), ("stopped", "kept"))

    def test_stop_flatten_of_a_waiting_instance_with_a_position_waits_for_the_node(self) -> None:
        instance_id = self.deploy()
        self.settle()
        self.own(instance_id)
        self.engine = self.make_engine()
        with patch.object(engine_module, "NODE_RESTART_BACKOFF", (0.0,)):
            self.node_options["startup_failure"] = "connection_failed"
            self.command("instance.set_desired", "stop-" + "x" * 16, instance_id=instance_id, desired="stopped",
                         stop_policy="flatten")
            self.settle(2)
            # The position needs the venue: the stop waits for the connection, visibly.
            row = self.instance(instance_id)
            self.assertEqual((row["actual"], row["actual_reason"]), ("flattening", "waiting_for_connection"))
            self.assertTrue(self.engine.needs_node())
            self.node_options["startup_failure"] = None
            self.settle(8)
        row = self.instance(instance_id)
        self.assertEqual((row["actual"], row["actual_reason"]), ("stopped", "flattened"))
        self.assertEqual(self.venue.positions[BTC], Decimal(0))

    def test_startup_failures_fail_a_new_instance_and_stop_rebuilding_the_node(self) -> None:
        self.node_options["startup_failure"] = "connection_failed"
        instance_id = self.deploy()
        with patch.object(engine_module, "NODE_RESTART_BACKOFF", (0.0,)):
            self.settle(8)
        row = self.instance(instance_id)
        self.assertEqual((row["actual"], row["actual_reason"]), ("failed", "connection_failed"))
        self.assertIn("no answer within 30 s", row["actual_parameters"]["detail"])
        # The failure says how many connects were tried, so the page can show "3 of 3".
        self.assertEqual((row["actual_parameters"]["startup_attempts"], row["actual_parameters"]["startup_limit"]), (3, 3))
        self.assertEqual(len(self.nodes), 3)                   # no automatic retry after the limit
        self.assertEqual(self.engine.phase, "standby")
        self.assertIsNone(self.engine.node)
        view = self.command("instance.get", instance_id=instance_id)
        self.assertIn("retry", [item["action"] for item in view["instance"]["actual"]["actions"]])
        # The user's retry connects again from pending.
        self.node_options["startup_failure"] = None
        self.command("instance.set_desired", "retry-" + "x" * 16, instance_id=instance_id, desired="running")
        self.assertEqual(self.instance(instance_id)["actual"], "pending")
        self.settle()
        self.assertEqual(self.instance(instance_id)["actual"], "running")

    def test_a_node_that_cannot_be_built_also_stops_retrying(self) -> None:
        self.node_options["startup_failure"] = "credentials_missing"
        instance_id = self.deploy()
        with patch.object(engine_module, "NODE_RESTART_BACKOFF", (0.0,)):
            self.settle(8)
        row = self.instance(instance_id)
        self.assertEqual((row["actual"], row["actual_reason"]), ("failed", "credentials_missing"))
        self.assertIsNone(self.engine.node)

    def test_an_instance_that_ran_before_keeps_retrying_after_startup_failures(self) -> None:
        instance_id = self.deploy()
        self.settle()
        self.node_options["startup_failure"] = "connection_failed"
        self.engine = self.make_engine()
        built = len(self.nodes)
        with patch.object(engine_module, "NODE_RESTART_BACKOFF", (0.0,)):
            self.settle(10)
        self.assertEqual(self.instance(instance_id)["actual"], "pending")
        self.assertGreater(len(self.nodes) - built, 3)
        self.assertEqual((self.engine.phase, self.engine.phase_reason), ("connecting", "connection_failed"))
        # While it retries, the engine's reason carries the attempt count the page shows beside it.
        self.assertGreaterEqual(self.engine.phase_parameters["startup_attempts"], 3)
        self.assertEqual(self.engine.phase_parameters["startup_limit"], 3)

    def test_resuming_an_instance_that_never_ran_is_bounded_by_the_startup_failure_limit(self) -> None:
        # QA 2026-11-02: stopped(never_started) resumed while the node keeps failing at startup stayed
        # stopped for good (the engine was never ready), rebuilt the node forever.
        instance_id = self.deploy()
        self.command("instance.set_desired", "stop-" + "x" * 16, instance_id=instance_id, desired="stopped",
                     stop_policy="keep")
        self.settle(2)
        self.assertEqual((self.instance(instance_id)["actual"], self.instance(instance_id)["actual_reason"]),
                         ("stopped", "never_started"))
        self.assertEqual(len(self.nodes), 0)
        self.assertFalse(self.engine.first_ready)
        self.node_options["startup_failure"] = "position_mode_unsupported"
        self.command("instance.set_desired", "resume-" + "x" * 16, instance_id=instance_id, desired="running")
        self.assertEqual(self.instance(instance_id)["actual"], "pending")  # trackable at once
        with patch.object(engine_module, "NODE_RESTART_BACKOFF", (0.0,)):
            self.settle(10)
        row = self.instance(instance_id)
        self.assertEqual((row["actual"], row["actual_reason"]), ("failed", "position_mode_unsupported"))
        self.assertEqual(len(self.nodes), 3)
        self.assertEqual(self.engine.phase, "standby")
        self.assertIsNone(self.engine.node)
        self.assertFalse(self.engine.needs_node())
        # The user's retry connects again from pending and runs once the venue is fixed.
        self.node_options["startup_failure"] = None
        self.command("instance.set_desired", "retry-" + "x" * 16, instance_id=instance_id, desired="running")
        self.assertEqual(self.instance(instance_id)["actual"], "pending")
        self.settle()
        self.assertEqual(self.instance(instance_id)["actual"], "running")

    def test_idle_node_is_released(self) -> None:
        instance_id = self.deploy()
        self.settle()
        self.command("instance.set_desired", "stop-" + "x" * 16, instance_id=instance_id, desired="stopped",
                     stop_policy="keep")
        with patch.object(engine_module, "IDLE_NODE_SECONDS", 0.0):
            self.settle(6)
        self.assertEqual(self.engine.phase, "standby")
        self.assertIsNone(self.engine.node)

    def strategy_market_order(self, instance_id, client_order_id, side, quantity) -> None:
        """The strategy's market order as the gateway journals it, then its fill event."""
        self.engine.ledger.register_intent({"client_order_id": client_order_id, "instance_id": instance_id, "instrument_id": BTC,
                                     "side": side, "order_type": "MARKET", "quantity": quantity, "reduce_only": False,
                                     "origin": "strategy"})
        for state in ("submitting", "accepted"):
            self.engine.ledger.intent_event(client_order_id, state)
        self.engine.ledger.intent_event(client_order_id, "filled", filled=quantity)
        self.venue.positions[BTC] = self.venue.positions.get(BTC, Decimal(0)) + Decimal(quantity) * (1 if side == "BUY" else -1)

    def exposure(self):
        return self.engine.journal.query_one("SELECT * FROM exposures WHERE instrument_id = ?", (BTC,))

    def test_a_filled_market_order_of_the_strategy_is_owned_by_it(self) -> None:
        instance_id = self.deploy()
        self.settle()
        self.engine.reconciler.reconcile_cycle()
        self.assertEqual(self.exposure()["state"], "flat")
        self.strategy_market_order(instance_id, "O-1-abc123-1", "BUY", "0.5")
        self.engine.reconciler.reconcile_cycle()
        self.assertEqual((self.exposure()["state"], self.exposure()["instance_id"]), ("owned", instance_id))
        # Closed, flat, then a new market entry: attributed again from the fills after the flat moment.
        self.strategy_market_order(instance_id, "O-1-abc123-2", "SELL", "0.5")
        for _ in range(2):
            self.engine.reconciler.reconcile_cycle()
        self.assertEqual(self.exposure()["state"], "flat")
        self.strategy_market_order(instance_id, "O-1-abc123-3", "SELL", "0.2")
        self.engine.reconciler.reconcile_cycle()
        self.assertEqual((self.exposure()["state"], self.exposure()["instance_id"]), ("owned", instance_id))

    def test_a_position_opened_outside_the_platform_stays_unattributed(self) -> None:
        instance_id = self.deploy()
        self.settle()
        self.engine.reconciler.reconcile_cycle()
        self.venue.positions[BTC] = Decimal("0.3")       # opened by hand at the exchange
        self.strategy_market_order(instance_id, "O-1-abc123-1", "BUY", "0.5")
        self.engine.reconciler.reconcile_cycle()
        self.assertEqual(self.exposure()["state"], "unattributed")

    def test_unresolved_intent_is_concluded_after_three_healthy_cycles(self) -> None:
        self.engine.ledger.register_intent({"client_order_id": "O-1", "instance_id": None, "instrument_id": BTC, "side": "BUY",
                                     "order_type": "MARKET", "quantity": "1", "reduce_only": False, "origin": "platform"})
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state = 'unresolved', created_at = '2020-01-01T00:00:00Z'")
        self.engine.node = FakeNode(self.engine, self.venue)
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for seconds, expected in ((0, "unresolved"), (59, "unresolved"), (60, "unresolved"), (120, "rejected")):
            self.engine.clock = lambda: start + timedelta(seconds=seconds)
            self.engine.reconciler.reconcile_cycle()
            self.assertEqual(self.engine.journal.query_one("SELECT state FROM intents")["state"], expected)

    def test_absence_evidence_survives_restart_and_exception_interrupts_it(self) -> None:
        self.engine.ledger.register_intent({"client_order_id": "O-1", "instance_id": None, "instrument_id": BTC, "side": "BUY",
                                     "order_type": "MARKET", "quantity": "1", "reduce_only": False, "origin": "platform"})
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state = 'unresolved'")
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.engine.clock = lambda: start
        self.engine.node = FakeNode(self.engine, self.venue)
        self.engine.reconciler.reconcile_cycle()
        self.engine.close()
        self.engine.journal.close()
        self.engine = self.make_engine()
        self.engine.clock = lambda: start + timedelta(seconds=60)
        self.engine.node = FakeNode(self.engine, self.venue)
        self.engine.reconciler.reconcile_cycle()
        row = self.engine.journal.query_one("SELECT state, absent_cycles, absence_first_at FROM intents")
        self.assertEqual((row["state"], row["absent_cycles"], row["absence_first_at"]), ("unresolved", 2, start.isoformat()))
        with patch.object(self.engine.node, "query_order", side_effect=trading_engine_errors.NodeUnavailable("offline")):
            with self.assertRaises(trading_engine_errors.NodeUnavailable):
                self.engine.reconciler.reconcile_cycle()
        row = self.engine.journal.query_one("SELECT state, absent_cycles, absence_first_at, absence_last_at FROM intents")
        self.assertEqual(row, {"state": "unresolved", "absent_cycles": 0, "absence_first_at": None, "absence_last_at": None})
        self.engine.clock = lambda: start + timedelta(seconds=120)
        self.engine.reconciler.reconcile_cycle()
        self.assertEqual(self.engine.journal.query_one("SELECT absent_cycles FROM intents")["absent_cycles"], 1)
        with patch.object(self.engine.node, "reconcile_snapshot", side_effect=trading_engine_errors.NodeUnavailable("offline")):
            with self.assertRaises(trading_engine_errors.NodeUnavailable):
                self.engine.reconciler.reconcile_cycle()
        self.assertEqual(self.engine.journal.query_one("SELECT absent_cycles FROM intents")["absent_cycles"], 0)

    def test_stale_absence_verdict_cannot_overwrite_new_evidence(self) -> None:
        self.engine.ledger.register_intent({"client_order_id": "O-1", "instance_id": None, "instrument_id": BTC, "side": "BUY",
                                     "order_type": "MARKET", "quantity": "1", "reduce_only": False, "origin": "platform"})
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state = 'unresolved', absent_cycles = 2, absence_first_at = ?, "
                       "absence_last_at = ?", (start.isoformat(), (start + timedelta(seconds=60)).isoformat()))
        self.engine.clock = lambda: start + timedelta(seconds=120)
        self.engine.node = FakeNode(self.engine, self.venue)

        def interrupt_sequence(*_args):
            # Simulate another cycle clearing the absence evidence during the query.
            with self.engine.journal.transaction() as tx:
                tx.execute("UPDATE intents SET absent_cycles = 0, absence_first_at = NULL, absence_last_at = NULL")
            return None

        with patch.object(self.engine.node, "query_order", side_effect=interrupt_sequence):
            self.engine.reconciler.reconcile_cycle()
        self.assertEqual(self.engine.journal.query_one("SELECT state, absent_cycles FROM intents"),
                         {"state": "unresolved", "absent_cycles": 0})

    def test_prepared_deployment_expires(self) -> None:
        """A3."""
        from datetime import datetime, timedelta, timezone

        prepared = self.command("instance.prepare", "prepare-late-" + "x" * 16, mode="demo", venue="BINANCE",
                                preset="default")["result"]
        self.engine.clock = lambda: datetime.now(timezone.utc) + timedelta(minutes=11)
        with self.assertRaises(ProtocolError) as expired:
            self.command("instance.start", "start-late-" + "x" * 16, prepared_ref=prepared["prepared_ref"])
        self.assertEqual(expired.exception.code, "prepared_intent_expired")
        self.assertIsNone(self.engine.journal.query_one("SELECT 1 FROM instances"))

    def test_the_frozen_intent_can_be_read_before_confirming(self) -> None:
        """P19: prepared.get gives the Host what the confirmation shows."""
        from datetime import datetime, timedelta, timezone

        prepared = self.command("instance.prepare", "prepare-show-" + "x" * 16, mode="demo", venue="BINANCE",
                                preset="default")["result"]
        shown = self.engine.handle_request("prepared.get", {"prepared_ref": prepared["prepared_ref"]}, None)["prepared"]
        self.assertEqual((shown["prepared_ref"], shown["mode"], shown["risk_digest"], shown["summary"]),
                         (prepared["prepared_ref"], "demo", prepared["risk_digest"], {"strategy": "trend"}))
        with self.assertRaises(ProtocolError) as missing:
            self.engine.handle_request("prepared.get", {"prepared_ref": "pi_unknown"}, None)
        self.assertEqual(missing.exception.code, "prepared_intent_not_found")
        self.engine.clock = lambda: datetime.now(timezone.utc) + timedelta(minutes=11)
        with self.assertRaises(ProtocolError) as expired:
            self.engine.handle_request("prepared.get", {"prepared_ref": prepared["prepared_ref"]}, None)
        self.assertEqual(expired.exception.code, "prepared_intent_expired")

    def test_journal_failure_on_the_node_thread_stops_trading(self) -> None:
        """C5: no intent can be submitted once the journal cannot be written."""
        instance_id = self.deploy()
        self.settle()
        self.engine.journal_failed()
        self.assertEqual(self.engine.platform_blocked(), "journal_unavailable")
        with patch.object(engine_module, "TICK_SECONDS", 0.01):
            self.engine._control_loop()  # returns after moving to failed
        self.assertEqual((self.engine.phase, self.engine.phase_reason), ("failed", "journal_unavailable"))
        self.assertIsNone(self.engine.node)
        last_event = self.engine.journal.last_event_seq()
        self.engine.node_phase("syncing")
        self.engine.node_phase("ready")
        self.assertEqual(self.engine.engine_view()["state"], "failed")
        self.assertEqual(self.engine.phase_reason, "journal_unavailable")
        self.assertEqual(self.engine.platform_blocked(), "journal_unavailable")
        self.assertEqual(self.engine.journal.last_event_seq(), last_event)
        self.assertEqual(self.instance(instance_id)["desired"], "running")  # desired survives for the restart

    def test_restart_during_flatten_continues_flattening(self) -> None:
        """C7."""
        instance_id = self.deploy()
        self.settle()
        self.own(instance_id)
        self.nodes[-1].flatten_ok = False
        self.node_options["flatten_ok"] = False
        self.command("instance.set_desired", "flatten-" + "x" * 16, instance_id=instance_id, desired="stopped",
                     stop_policy="flatten")
        self.settle(2)
        self.assertEqual(self.instance(instance_id)["actual"], "flattening")
        self.node_options["flatten_ok"] = True
        self.engine = self.make_engine()
        self.assertEqual(self.instance(instance_id)["actual"], "flattening")
        self.settle(10)
        row = self.instance(instance_id)
        self.assertEqual((row["actual"], row["actual_reason"]), ("stopped", "flattened"))
        self.assertEqual(self.venue.positions[BTC], Decimal(0))

    def test_reconciliation_is_journaled_only_when_its_health_changes(self) -> None:
        self.deploy()
        self.settle()
        since = self.engine.journal.last_event_seq()

        def health_events():
            return [e["payload"]["healthy"] for e in self.engine.journal.events_since(since) if e["type"] == "reconcile.completed"]

        for _ in range(3):
            self.engine.reconciler.reconcile_cycle()
        self.assertEqual(health_events(), [])
        status = self.engine.handle_request("market.view", {}, None)["reconcile"]
        self.assertEqual((status["healthy"], status["stale"]), (True, False))
        self.assertNotIn("problem", status)
        last_success = status["at"]
        self.venue.healthy = False
        for ref in ("aaaa0001", "aaaa0002"):
            self.venue.problem = {"step": "account_read", "stage": "running", "code": "network_unreachable",
                                  "venue_code": None, "detail": "HttpError: error sending request", "diagnostic_ref": ref}
            self.engine.reconciler.reconcile_cycle()
            self.assertEqual(self.engine.handle_request("market.view", {}, None)["reconcile"]["last_success_at"], last_success)
        # The page shows the latest cycle's cause; the event the first one's.
        status = self.engine.handle_request("market.view", {}, None)["reconcile"]
        self.assertEqual((status["healthy"], status["problem"]["diagnostic_ref"]), (False, "aaaa0002"))
        unhealthy = [e["payload"] for e in self.engine.journal.events_since(since) if e["type"] == "reconcile.completed"]
        self.assertEqual(unhealthy[0]["problem"]["diagnostic_ref"], "aaaa0001")
        self.venue.healthy = True
        self.engine.reconciler.reconcile_cycle()
        self.assertEqual(health_events(), [False, True])
        recovered = self.engine.handle_request("market.view", {}, None)["reconcile"]
        self.assertTrue(recovered["healthy"])
        self.assertNotIn("problem", recovered)
        self.assertNotIn("last_success_at", recovered)
        self.engine._stop_node()
        self.assertIsNone(self.engine.handle_request("market.view", {}, None)["reconcile"])

    def test_the_account_view_is_the_newest_read_of_the_running_node(self) -> None:
        """Between reconciliations the node reads the account alone (every 6 s); that read is kept in
        memory and shown instead of the journaled one of the last reconciliation."""
        rows = [{"currency": "USDT", "total": "930.92", "equity": "928.42", "unrealized_pnl": "-2.5"}]

        def account():
            return self.engine.handle_request("market.view", {}, None)["account"]

        def journal_account(ts, total):
            with self.engine.journal.transaction() as tx:
                tx.execute("INSERT OR REPLACE INTO account_snapshots (ts, payload) VALUES (?, ?)",
                           (ts, json.dumps([{"currency": "USDT", "total": total}])))

        self.engine.account_updated(rows)  # no node runs: nothing to show for it
        self.assertEqual(account()["rows"], [])
        self.deploy()
        self.settle()
        journal_account("2020-01-01T00:00:00.000Z", "900")
        self.assertEqual((account()["rows"][0]["total"], account()["stale"]), ("900", True))
        self.engine.account_updated(rows)
        view = account()
        self.assertEqual((view["rows"], view["stale"]), (rows, False))
        self.assertGreater(view["read_at"], "2020-01-01T00:00:00.000Z")
        self.assertEqual(self.engine.journal.query_one("SELECT COUNT(*) AS n FROM account_snapshots")["n"], 1)
        # A later reconciliation's journaled read wins over an older one in memory.
        journal_account("2999-01-01T00:00:00.000Z", "950")
        self.assertEqual(account()["rows"][0]["total"], "950")
        with self.engine.journal.transaction() as tx:
            tx.execute("DELETE FROM account_snapshots WHERE ts > '2100'")
        self.assertEqual(account()["rows"], rows)
        # The node is gone: what it read is no longer current, the journal's last reconciliation is shown as stale.
        self.engine._stop_node()
        self.assertEqual((account()["rows"][0]["total"], account()["stale"]), ("900", True))

    def test_resume_from_suspend_is_reduce_only_until_a_healthy_reconciliation(self) -> None:
        """F1 (engine side)."""
        instance_id = self.deploy()
        self.settle()
        self.engine.power_resumed()
        self.assertEqual((self.engine.phase, self.engine.phase_reason), ("degraded", "resumed_from_suspend"))
        self.assertIn("resync_pending", {r["code"] for r in self.instance(instance_id)["risk_reasons"]})
        self.assertEqual(self.instance(instance_id)["risk_mode"], "reduce_only")
        self.venue.healthy = False
        self.engine.reconciler.reconcile_cycle()
        self.assertEqual(self.engine.phase, "degraded")
        self.venue.healthy = True
        self.engine.reconciler.reconcile_cycle()
        self.assertEqual(self.engine.phase, "ready")
        self.assertEqual(self.instance(instance_id)["risk_reasons"], [])
        self.assertEqual(self.instance(instance_id)["actual"], "running")

    def test_halt_and_delete_send_the_instance_view_for_other_clients(self) -> None:
        instance_id = self.deploy()
        since = self.engine.journal.last_event_seq()
        self.command("instance.halt", "halt-" + "x" * 16, instance_id=instance_id)
        views = [event["payload"] for event in self.engine.journal.events_since(since)
                 if event["type"] == "instance.state_changed"]
        self.assertTrue(views)
        self.assertIn("release_halt", [action["action"] for action in views[-1]["actual"]["actions"]])
        self.command("instance.set_desired", "stop-" + "x" * 16, instance_id=instance_id, desired="stopped",
                     stop_policy="keep")
        with self.engine.journal.transaction() as tx:  # the node stopped it (fake node: set directly)
            tx.update("instances", "instance_id", instance_id, {"actual": "stopped"})
        since = self.engine.journal.last_event_seq()
        self.command("instance.delete", "delete-" + "x" * 16, instance_id=instance_id)
        deleted = [event["payload"] for event in self.engine.journal.events_since(since)
                   if event["type"] == "instance.state_changed"]
        self.assertEqual((deleted[-1]["instance_id"], deleted[-1]["deleted"]), (instance_id, True))

    def test_events_and_snapshot_share_one_sequence(self) -> None:
        self.deploy()
        snapshot = self.engine.handle_request("state.snapshot", {}, None)
        events = self.engine.handle_request("events.list", {"since_seq": 0, "limit": 500}, None)
        self.assertEqual(events["last_seq"], snapshot["seq"])
        self.assertTrue(any(e["type"] == "instance.state_changed" for e in events["events"]))

    def test_recent_events_of_some_types_are_not_crowded_out(self) -> None:
        self.deploy()
        with self.engine.journal.transaction() as tx:  # an hour of quiet reconcile cycles after the deploy
            for _ in range(60):
                tx.emit("reconcile.completed", self.engine.config.trading_account_key, {"healthy": True})
        top = self.engine.journal.last_event_seq() + 1
        types = ["engine.state_changed", "instance.state_changed"]
        page = self.engine.handle_request("events.list", {"before_seq": top, "types": types, "limit": 1}, None)
        self.assertEqual([e["type"] for e in page["events"]], ["instance.state_changed"])
        self.assertTrue(page["has_more"])
        older = self.engine.handle_request("events.list", {"before_seq": page["events"][0]["seq"], "types": types, "limit": 500}, None)
        self.assertEqual([e["type"] for e in older["events"]], ["engine.state_changed"])
        self.assertFalse(older["has_more"])
        both = self.engine.handle_request("events.list", {"before_seq": top, "types": types, "limit": 500}, None)
        self.assertEqual([e["type"] for e in both["events"]], types)  # oldest first, like since_seq pages
        with self.assertRaises(ProtocolError):
            self.engine.handle_request("events.list", {"before_seq": top, "since_seq": 0}, None)


class StopPathTests(EngineFixture):
    """Stops are judged by what the instance has at the venue and run as durable operations
    (docs/architecture/design/04 section 3.4–3.5). Each test was a dead end before."""

    def test_flattening_a_kept_position_flattens_it(self) -> None:
        """P3 (probe A): the flatten button of a kept stop did nothing yet reported applied."""
        instance_id = self.deploy()
        self.settle()
        self.own(instance_id)
        self.stop(instance_id, "keep", "keep")
        self.settle()
        self.assertEqual(self.instance(instance_id)["actual_reason"], "kept")
        self.stop(instance_id, "flatten", "flatten")
        self.settle(12)
        row = self.instance(instance_id)
        self.assertEqual((row["actual"], row["actual_reason"]), ("stopped", "flattened"))
        self.assertEqual(self.venue.positions[BTC], Decimal(0))
        self.assertEqual(self.actions(instance_id), ["resume", "delete"])

    def test_a_keep_stop_that_keeps_failing_waits_for_the_user_with_buttons(self) -> None:
        """P5 (probe B): after three failed attempts the instance was stuck without buttons."""
        instance_id = self.deploy()
        self.settle()
        self.entry_order(instance_id)
        self.nodes[-1].cancel_ok = False
        self.stop(instance_id, "keep", "keep")
        self.settle(12)
        row = self.instance(instance_id)
        self.assertEqual((row["actual"], row["actual_reason"]), ("stopping", "stop_retry_exhausted"))
        self.assertEqual(self.actions(instance_id), ["retry_stop", "stop_flatten"])
        self.nodes[-1].cancel_ok = True
        self.stop(instance_id, "keep", "retry")  # the retry button
        self.settle(6)
        self.assertEqual(self.instance(instance_id)["actual"], "stopped")
        self.assertFalse(self.venue.orders["O-ENTRY"]["open"])

    def test_resume_during_a_stop_is_refused(self) -> None:
        """P7 (probe C): resuming while stopping left the instance stuck for good."""
        instance_id = self.deploy()
        self.settle()
        self.entry_order(instance_id)
        self.nodes[-1].cancel_ok = False
        self.stop(instance_id, "keep", "keep")
        self.settle(1)
        self.assertEqual(self.instance(instance_id)["actual"], "stopping")
        with self.assertRaises(ProtocolError) as refused:
            self.command("instance.set_desired", "resume-" + "x" * 16, instance_id=instance_id, desired="running")
        self.assertEqual((refused.exception.code, refused.exception.parameters), ("instance_state_conflict",
                                                                                  {"actual": "stopping"}))

    def test_an_instance_still_owning_a_position_cannot_be_deleted_after_a_restart(self) -> None:
        """P12 (probe D): after a restart the exposure is syncing and deletion passed."""
        instance_id = self.deploy()
        self.settle()
        self.own(instance_id)
        self.stop(instance_id, "keep", "keep")
        self.settle()
        self.engine = self.make_engine()
        with self.assertRaises(ProtocolError) as refused:
            self.command("instance.delete", "delete-" + "x" * 16, instance_id=instance_id)
        self.assertEqual(refused.exception.code, "exposure_conflict")

    def test_a_failed_engine_stops_its_node(self) -> None:
        """P13 (probe E): a failed engine keeps no node."""
        instance_id = self.deploy()
        self.settle()
        self.entry_order(instance_id)
        self.engine.bind_venue_account("acct-1")
        self.assertFalse(self.engine.bind_venue_account("acct-2"))
        self.assertEqual((self.engine.phase, self.engine.phase_reason), ("failed", "venue_account_mismatch"))
        self.settle(1)
        self.assertIsNone(self.engine.node)
        self.assertIsNone(self.engine.node)

    def test_a_restarted_engine_with_only_a_syncing_flat_history_rebinds_automatically(self) -> None:
        """P13: syncing exposures of nothing no longer count as something left on the old account."""
        instance_id = self.deploy()
        self.settle()
        self.stop(instance_id, "keep", "keep")
        self.settle()
        self.engine.bind_venue_account("acct-1")
        with self.engine.journal.transaction() as tx:
            tx.execute("INSERT OR REPLACE INTO exposures (instrument_id, state, instance_id, position_qty, open_orders, "
                       "unconfirmed_cycles, detail, updated_at) VALUES (?, 'syncing', NULL, '0', 0, 0, '{}', 't')", (BTC,))
        restarted = []
        self.engine.restart_requested = lambda: restarted.append(True)
        self.assertFalse(self.engine.bind_venue_account("acct-2"))
        self.assertEqual(self.engine.phase_reason, "venue_account_rebinding")
        self.assertEqual(restarted, [True])

    def test_stopping_a_waiting_instance_with_an_entry_order_cancels_it_once_connected(self) -> None:
        """P4 (probe H): the entry order of a pending instance stayed open at the venue."""
        instance_id = self.deploy()
        self.settle()
        self.entry_order(instance_id)
        with patch.object(engine_module, "NODE_RESTART_BACKOFF", (0.0,)):
            self.node_options["startup_failure"] = "connection_failed"
            self.engine = self.make_engine()
            self.assertEqual(self.instance(instance_id)["actual"], "pending")
            self.stop(instance_id, "keep", "keep")
            self.settle(3)
            row = self.instance(instance_id)
            self.assertEqual((row["actual"], row["actual_reason"]), ("stopping", "waiting_for_connection"))
            self.assertEqual(row["actual_parameters"]["attempts"], 0)  # waiting does not use attempts
            self.assertTrue(self.venue.orders["O-ENTRY"]["open"])
            self.node_options["startup_failure"] = None
            self.settle(10)
        row = self.instance(instance_id)
        self.assertEqual((row["actual"], row["actual_reason"]), ("stopped", "closed"))
        self.assertFalse(self.venue.orders["O-ENTRY"]["open"])

    def test_a_kept_stop_leaves_protective_orders_and_the_node_watches_them(self) -> None:
        """Decision 4: reduce-only orders stay after a kept stop; the node keeps watching them."""
        instance_id = self.deploy()
        self.settle()
        self.own(instance_id)
        self.entry_order(instance_id, "O-STOP", reduce_only=True)
        self.stop(instance_id, "keep", "keep")
        self.settle(6)
        row = self.instance(instance_id)
        self.assertEqual((row["actual"], row["actual_reason"]), ("stopped", "kept"))
        self.assertTrue(self.venue.orders["O-STOP"]["open"])
        self.assertTrue(self.engine.needs_node())

    def test_a_platform_flatten_is_a_durable_operation_tied_to_its_command(self) -> None:
        with self.engine.journal.transaction() as tx:
            tx.execute("INSERT INTO exposures (instrument_id, state, instance_id, position_qty, open_orders, unconfirmed_cycles, "
                       "detail, updated_at) VALUES (?, 'unattributed', NULL, '0.3', 0, 0, '{}', 't')", (BTC,))
        self.venue.positions[BTC] = Decimal("0.3")
        result = self.command("exposure.flatten", "flat-" + "x" * 16, instrument_id=BTC)
        self.assertEqual(result["command"]["state"], "executing")
        with self.assertRaises(ProtocolError):
            self.command("exposure.flatten", "flat2-" + "x" * 16, instrument_id=BTC)
        self.settle(14)
        command = self.engine.handle_request("command.get", {"command_id": result["command"]["command_id"]}, None)
        self.assertEqual(command["command"]["state"], "applied")

    def test_unproven_exposure_cannot_be_flattened_or_adopted(self) -> None:
        instance_id = self.deploy()
        self.settle()
        detail = json.dumps({"ownership": "unproven", "reason": "rest_position_pending", "position": "0.13"})
        with self.engine.journal.transaction() as tx:
            tx.execute("INSERT OR REPLACE INTO exposures (instrument_id, state, instance_id, position_qty, open_orders, "
                       "unconfirmed_cycles, detail, updated_at) VALUES (?, 'unattributed', NULL, '0.13', 0, 0, ?, 't')",
                       (BTC, detail))
        view = self.engine.handle_request("state.snapshot", {}, None)
        self.assertEqual(view["exposures"][0]["actions"], [])
        with self.assertRaises(ProtocolError) as flattened:
            self.command("exposure.flatten", "flat-" + "u" * 16, instrument_id=BTC)
        self.assertEqual(flattened.exception.code, "exposure_conflict")
        with self.assertRaises(ProtocolError) as adopted:
            self.command("exposure.adopt", "adopt-" + "u" * 16, instrument_id=BTC, instance_id=instance_id)
        self.assertEqual(adopted.exception.code, "exposure_conflict")
        self.assertEqual(self.venue.positions.get(BTC, Decimal(0)), Decimal(0))


class ReconcileCheckTests(EngineFixture):
    """A venue view the journal does not expect waits for a second healthy look; only what
    our own fills cannot explain is a discrepancy (docs/architecture/design/07 sections 6, 7)."""

    def reconcile_events(self):
        return [(row["type"], row["payload"].get("result") or row["payload"].get("kind"))
                for row in self.engine.journal.events_since(0) if row["type"] in {"reconcile.check", "reconcile.discrepancy"}]

    def test_stop_and_flatten_shows_a_pending_check_then_the_confirmed_close(self) -> None:
        """The reported case: the first empty report after our close read as a discrepancy."""
        instance_id = self.deploy()
        self.settle()
        self.own(instance_id)
        self.stop(instance_id, "flatten", "flatten")
        self.settle(12)
        row = self.instance(instance_id)
        self.assertEqual((row["actual"], row["actual_reason"]), ("stopped", "flattened"))
        self.assertEqual(self.reconcile_events(), [("reconcile.check", "pending"), ("reconcile.check", "confirmed")])
        exposure = self.engine.journal.query_one("SELECT state, unconfirmed_cycles FROM exposures")
        self.assertEqual(exposure, {"state": "flat", "unconfirmed_cycles": 0})
        self.assertEqual(self.engine.journal.query_one("SELECT filled_quantity, reconciled_filled FROM intents "
                                                       "WHERE origin = 'platform'"),
                         {"filled_quantity": "0.5", "reconciled_filled": "0.5"})

    def test_a_stop_waits_for_the_second_look_even_with_only_orders(self) -> None:
        """Nothing in the footprint is left once the order is cancelled; the first empty report
        alone must still not finish the stop."""
        instance_id = self.deploy()
        self.settle()
        self.entry_order(instance_id)
        self.engine.reconciler.reconcile_cycle()
        self.stop(instance_id, "flatten", "flatten")
        self.settle(12)
        self.assertEqual(self.instance(instance_id)["actual"], "stopped")
        order = [(row["type"], row["payload"].get("result") or row["payload"].get("actual", {}).get("state"))
                 for row in self.engine.journal.events_since(0)
                 if row["type"] == "reconcile.check" or (row["type"] == "instance.state_changed"
                                                         and row["payload"]["actual"]["state"] == "stopped")]
        stopped = order.index(("instance.state_changed", "stopped"))
        self.assertEqual(order[:stopped + 1], [("reconcile.check", "pending"), ("reconcile.check", "confirmed"),
                                               ("instance.state_changed", "stopped")])

    def test_a_liquidation_while_running_is_reported_after_the_second_look(self) -> None:
        instance_id = self.deploy()
        self.settle()
        self.own(instance_id)
        self.venue.positions[BTC] = Decimal(0)  # closed at the venue, no fill of ours
        self.engine.reconciler.reconcile_cycle()
        self.assertEqual(self.reconcile_events(), [("reconcile.check", "pending")])
        self.engine.reconciler.reconcile_cycle()
        self.assertEqual(self.reconcile_events(), [("reconcile.check", "pending"),
                                                   ("reconcile.discrepancy", "position_closed_outside_platform")])
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM exposures")["state"], "flat")

    def test_adopting_a_position_takes_the_fills_so_far_as_part_of_it(self) -> None:
        self.preparer.adopt = True
        self.venue.positions[BTC] = Decimal("0.4")
        instance_id = self.deploy()
        self.settle()
        self.engine.ledger.register_intent({"client_order_id": "O-OLD", "instance_id": instance_id, "instrument_id": BTC,
                                     "side": "BUY", "order_type": "MARKET", "quantity": "0.1", "reduce_only": False,
                                     "origin": "strategy"})
        self.engine.ledger.intent_event("O-OLD", "submitting")
        self.engine.ledger.intent_event("O-OLD", "filled", filled="0.1")
        self.command("exposure.adopt", "adopt-" + "x" * 16, instance_id=instance_id, instrument_id=BTC)
        self.assertEqual(self.engine.journal.query_one("SELECT reconciled_filled FROM intents WHERE client_order_id = 'O-OLD'"),
                         {"reconciled_filled": "0.1"})
        self.engine.reconciler.reconcile_cycle()
        exposure = self.engine.journal.query_one("SELECT state, instance_id, position_qty FROM exposures")
        self.assertEqual(exposure, {"state": "owned", "instance_id": instance_id, "position_qty": "0.4"})
        self.assertEqual(self.reconcile_events(), [])


class RiskSourceTests(EngineFixture):
    """Risk reasons are owned by their source (docs/architecture/design/08 section 1.1)."""

    def reasons(self, instance_id):
        return sorted(item["code"] for item in self.instance(instance_id)["risk_reasons"])

    def running(self) -> str:
        instance_id = self.deploy()
        self.settle()
        self.assertEqual(self.instance(instance_id)["actual"], "running")
        return instance_id

    def test_a_rebuilt_node_is_not_left_halted_by_the_old_session(self) -> None:
        """P6 (probe F): after a degradation and a rebuild the instance stayed halted."""
        instance_id = self.running()
        self.engine.node_degraded("execution_disconnected", "execution_disconnected")
        self.engine.risk_event(None, "market_data_stale", BTC, True)
        self.assertEqual(self.instance(instance_id)["risk_mode"], "halted")
        self.engine._rebuild()
        self.settle(2)
        self.assertEqual(self.engine.phase, "ready")
        self.assertEqual((self.reasons(instance_id), self.instance(instance_id)["risk_mode"]), ([], "normal"))
        self.assertIsNone(self.engine.platform_blocked())

    def test_an_engine_restart_restores_only_the_users_halt(self) -> None:
        """P6 (probe G): session reasons came back from the journal after a restart."""
        instance_id = self.running()
        self.command("instance.halt", "halt-" + "x" * 16, instance_id=instance_id)
        self.engine.node_degraded("execution_disconnected", "execution_disconnected")
        self.engine = self.make_engine()
        self.assertEqual(self.reasons(instance_id), ["manual_halt"])
        self.settle()
        self.assertEqual(self.reasons(instance_id), ["manual_halt"])
        self.assertIsNone(self.engine.platform_blocked())

    def test_session_reasons_end_with_their_session(self) -> None:
        instance_id = self.running()
        self.engine.risk_event(None, "instrument_not_trading", BTC, True)
        self.engine._stop_node()
        self.assertEqual(self.reasons(instance_id), [])

    def test_l3_halt_cancels_opening_orders_but_keeps_protective_ones(self) -> None:
        """P14: halting left the strategy's resting entry orders working at the venue."""
        instance_id = self.running()
        self.entry_order(instance_id, "O-ENTRY")
        self.entry_order(instance_id, "O-STOP", reduce_only=True)
        self.command("instance.halt", "halt-" + "x" * 16, instance_id=instance_id)
        self.settle(4)
        self.assertFalse(self.venue.orders["O-ENTRY"]["open"])
        self.assertTrue(self.venue.orders["O-STOP"]["open"])
        operation = self.engine.journal.query_one("SELECT kind, state FROM operations WHERE kind = 'risk_cancel'")
        self.assertEqual(operation, {"kind": "risk_cancel", "state": "done"})
        self.assertEqual(self.instance(instance_id)["actual"], "running")

    def test_l2_only_blocks_new_opening_orders(self) -> None:
        """Q6 (b): a stale bar does not cancel resting orders."""
        instance_id = self.running()
        self.entry_order(instance_id)
        self.engine.risk_event(None, "market_data_stale", BTC, True)
        self.settle(3)
        self.assertTrue(self.venue.orders["O-ENTRY"]["open"])
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM operations WHERE kind = 'risk_cancel'"), [])

    def test_a_risk_cancel_is_withdrawn_when_its_reason_clears_first(self) -> None:
        instance_id = self.running()
        self.entry_order(instance_id)
        self.engine.risk_event(None, "instrument_not_trading", BTC, True)
        self.engine._drive_risk_cancels()
        self.engine.risk_event(None, "instrument_not_trading", BTC, False)
        self.settle(2)
        self.assertTrue(self.venue.orders["O-ENTRY"]["open"])
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM operations WHERE kind = 'risk_cancel'"),
                         {"state": "cancelled"})


class FillAttributionTests(EngineFixture):
    def test_a_venue_report_under_a_shortened_id_resolves_to_the_intent_by_venue_order_id(self) -> None:
        """Gate.io keeps 28 bytes of our 30-byte id. The intent recorded the venue order id when the
        order was accepted; that is what the venue's reports and fills are matched on."""
        instance_id = self.deploy()
        self.settle()
        full = "O-20261103-115501-001-abcdef-1"
        self.engine.ledger.register_intent({"client_order_id": full, "instance_id": instance_id, "instrument_id": BTC,
                                     "side": "BUY", "order_type": "MARKET", "quantity": "1", "price": None,
                                     "reduce_only": False, "origin": "strategy"})
        self.engine.ledger.intent_event(full, "submitting")
        self.engine.ledger.intent_event(full, "accepted", venue_order_id="123456")

        self.assertEqual(self.engine.ledger.intent_client_order_id(full[:28], "123456"), full)
        self.assertEqual(self.engine.ledger.intent_client_order_id(None, "123456"), full)
        self.assertEqual(self.engine.ledger.intent_client_order_id(full, "999"), full)        # our id wins
        self.assertEqual(self.engine.ledger.intent_client_order_id("MANUAL-9", "999"), "MANUAL-9")  # not ours
        self.assertIsNone(self.engine.ledger.intent_client_order_id(None, None))

    def _gate_intent(self, instance_id: str, quantity: str = "1") -> str:
        full = "O-20261103-115501-001-abcdef-1"
        self.engine.ledger.register_intent({"client_order_id": full, "instance_id": instance_id, "instrument_id": BTC,
                                     "side": "BUY", "order_type": "MARKET", "quantity": quantity, "price": None,
                                     "reduce_only": False, "origin": "strategy"})
        self.engine.ledger.intent_event(full, "submitting")
        self.engine.ledger.intent_event(full, "accepted", venue_order_id="123456")
        return full

    def _venue_fill(self, trade_id: str, quantity: str = "1", **overrides) -> dict:
        row = {"trade_id": trade_id, "venue": "BINANCE", "client_order_id": "O-20261103-115501-001-abcdef-",
               "venue_order_id": "123456", "instrument_id": BTC, "side": "BUY", "quantity": quantity,
               "price": "100", "commission": "0.01 USDT", "order_type": None, "liquidity_side": "TAKER",
               "ts_event": "2026-11-03T11:55:01Z"}
        return {**row, **overrides}

    def test_a_missed_fill_of_our_intent_is_backfilled_from_the_venue_report(self) -> None:
        """The fill was dropped under the shortened id. The venue still reports it, and the intent
        gets its fill, its filled quantity and its final state back."""
        instance_id = self.deploy()
        self.settle()
        full = self._gate_intent(instance_id)

        self.assertEqual(self.engine.ledger.backfill_venue_fills([self._venue_fill("T-1")]), 1)

        self.assertEqual(self.engine.journal.query_all(
            "SELECT trade_id, client_order_id, instance_id, commission, order_type FROM fills"),
            [{"trade_id": "T-1", "client_order_id": full, "instance_id": instance_id,
              "commission": "0.01 USDT", "order_type": "MARKET"}])
        self.assertEqual(self.engine.journal.query_one(
            "SELECT state, filled_quantity FROM intents WHERE client_order_id = ?", (full,)),
            {"state": "filled", "filled_quantity": "1"})
        items = self.engine.handle_request("fills.list", {"limit": 10}, None)["items"]
        self.assertEqual([(item["trade_id"], item["order_type"]) for item in items], [("T-1", "MARKET")])

    def test_a_recorded_fill_without_an_order_type_keeps_the_intents(self) -> None:
        """The live event can omit the type. The intent written when the order was sent still has it."""
        instance_id = self.deploy()
        self.settle()
        full = self._gate_intent(instance_id)
        recorded = self._venue_fill("T-live", client_order_id=full)
        recorded.pop("venue_order_id")
        self.engine.ledger.fill_recorded(recorded)
        self.assertEqual(self.engine.journal.query_one("SELECT order_type FROM fills WHERE trade_id = 'T-live'"),
                         {"order_type": "MARKET"})

    def test_a_stored_fill_without_an_order_type_is_completed_from_its_intent(self) -> None:
        """Rows written before the type was kept stay null in the journal and are filled in on the list."""
        instance_id = self.deploy()
        self.settle()
        market = self._gate_intent(instance_id)
        limit = "O-LIMIT"
        self.engine.ledger.register_intent({"client_order_id": limit, "instance_id": instance_id, "instrument_id": BTC,
                                     "side": "SELL", "order_type": "LIMIT", "quantity": "1", "price": "100",
                                     "reduce_only": False, "origin": "strategy"})
        with self.engine.journal.transaction() as tx:
            for trade_id, client_order_id, side in (("T-m", market, "BUY"), ("T-l", limit, "SELL"), ("T-x", None, "BUY")):
                tx.insert("fills", {"trade_id": trade_id, "venue": "BINANCE", "client_order_id": client_order_id,
                                    "instance_id": instance_id, "instrument_id": BTC, "side": side,
                                    "quantity": "1", "price": "100", "commission": "0.01 USDT",
                                    "order_type": None, "liquidity_side": "TAKER", "ts_event": "2026-11-03T11:55:01Z"})
        shown = {item["trade_id"]: item["order_type"]
                 for item in self.engine.handle_request("fills.list", {"limit": 10}, None)["items"]}
        self.assertEqual(shown, {"T-m": "MARKET", "T-l": "LIMIT", "T-x": None})
        self.assertIsNone(self.engine.journal.query_one("SELECT order_type FROM fills WHERE trade_id = 'T-m'")["order_type"])

    def test_backfilling_the_same_report_again_changes_nothing(self) -> None:
        instance_id = self.deploy()
        self.settle()
        self._gate_intent(instance_id)
        self.engine.ledger.backfill_venue_fills([self._venue_fill("T-1")])
        events = len(self.engine.journal.query_all("SELECT seq FROM events"))

        self.assertEqual(self.engine.ledger.backfill_venue_fills([self._venue_fill("T-1")]), 0)

        self.assertEqual(len(self.engine.journal.query_all("SELECT seq FROM events")), events)

    def test_a_partial_backfill_leaves_the_intent_partially_filled(self) -> None:
        instance_id = self.deploy()
        self.settle()
        full = self._gate_intent(instance_id, quantity="3")
        self.engine.ledger.backfill_venue_fills([self._venue_fill("T-1", "1"), self._venue_fill("T-2", "1")])
        self.assertEqual(self.engine.journal.query_one(
            "SELECT state, filled_quantity FROM intents WHERE client_order_id = ?", (full,)),
            {"state": "partially_filled", "filled_quantity": "2"})
        self.engine.ledger.backfill_venue_fills([self._venue_fill("T-3", "1")])
        self.assertEqual(self.engine.journal.query_one(
            "SELECT state, filled_quantity FROM intents WHERE client_order_id = ?", (full,)),
            {"state": "filled", "filled_quantity": "3"})

    def test_a_venue_fill_that_matches_no_intent_is_not_recorded(self) -> None:
        """A manual or foreign trade is not ours, whatever its id looks like."""
        instance_id = self.deploy()
        self.settle()
        self._gate_intent(instance_id)
        rows = [self._venue_fill("T-1", client_order_id="MANUAL-9", venue_order_id="999"),
                self._venue_fill("T-2", client_order_id=None, venue_order_id=None),
                self._venue_fill("T-3", instrument_id="ETHUSDT-PERP.BINANCE")]  # wrong market for the intent
        self.assertEqual(self.engine.ledger.backfill_venue_fills(rows), 0)
        self.assertEqual(self.engine.journal.query_all("SELECT trade_id FROM fills"), [])

    def test_a_cancelled_order_that_traded_keeps_its_state_and_gets_its_quantity(self) -> None:
        instance_id = self.deploy()
        self.settle()
        full = self._gate_intent(instance_id, quantity="3")
        self.engine.ledger.intent_event(full, "cancelled")
        self.engine.ledger.backfill_venue_fills([self._venue_fill("T-1", "1")])
        self.assertEqual(self.engine.journal.query_one(
            "SELECT state, filled_quantity FROM intents WHERE client_order_id = ?", (full,)),
            {"state": "cancelled", "filled_quantity": "1"})

    def test_a_position_snapshot_is_not_recorded_as_a_fill(self) -> None:
        """Startup alignment reuses the first venue order id. That row is not another trade."""
        instance_id = self.deploy()
        self.settle()
        self.entry_order(instance_id)
        real = {"trade_id": "T-1", "venue": "BINANCE", "client_order_id": "O-ENTRY", "instance_id": instance_id,
                "instrument_id": BTC, "side": "BUY", "quantity": "39.83", "price": "78.48",
                "commission": "1.7192 USDT", "order_type": "MARKET", "liquidity_side": "TAKER",
                "ts_event": "2026-11-07T09:32:02Z"}
        snapshot = {**real, "trade_id": "S-1ab", "quantity": "81.65", "price": "76.437",
                    "commission": "0.00000000 USDT", "order_type": None, "liquidity_side": "NO_LIQUIDITY_SIDE"}
        self.engine.ledger.fill_recorded(real)
        self.engine.ledger.fill_recorded(snapshot)
        self.assertEqual(self.engine.ledger.backfill_venue_fills([snapshot]), 0)
        items = self.engine.handle_request("fills.list", {"limit": 10}, None)["items"]
        self.assertEqual([item["trade_id"] for item in items], ["T-1"])

    def test_a_real_zero_fee_taker_fill_stays_in_the_history(self) -> None:
        self.engine.ledger.fill_recorded({"trade_id": "T-1", "venue": "BINANCE", "client_order_id": None, "instance_id": None,
                                   "instrument_id": BTC, "side": "BUY", "quantity": "1", "price": "100",
                                   "commission": "0 USDT", "order_type": "MARKET", "liquidity_side": "TAKER",
                                   "ts_event": "2026-11-07T09:32:02Z"})
        items = self.engine.handle_request("fills.list", {"limit": 10}, None)["items"]
        self.assertEqual([item["trade_id"] for item in items], ["T-1"])

    def test_a_stored_snapshot_is_dropped_and_the_filled_quantity_comes_back(self) -> None:
        """An older runtime wrote the open position onto the first intent. Restart undoes that."""
        instance_id = self.deploy()
        self.settle()
        self.entry_order(instance_id)
        self.engine.ledger.fill_recorded({"trade_id": "T-1", "venue": "BINANCE", "client_order_id": "O-ENTRY",
                                   "instance_id": instance_id, "instrument_id": BTC, "side": "BUY",
                                   "quantity": "39.83", "price": "78.48", "commission": "1.7192 USDT",
                                   "order_type": "MARKET", "liquidity_side": "TAKER",
                                   "ts_event": "2026-11-07T09:32:02Z"})
        with self.engine.journal.transaction() as tx:
            tx.insert("fills", {"trade_id": "S-pos", "venue": "BINANCE", "client_order_id": "O-ENTRY",
                                "instance_id": instance_id, "instrument_id": BTC, "side": "BUY",
                                "quantity": "81.65", "price": "76.437", "commission": "0 USDT",
                                "order_type": None, "liquidity_side": "NO_LIQUIDITY_SIDE",
                                "ts_event": "2026-11-07T09:32:02Z"})
            tx.execute("UPDATE intents SET filled_quantity = '81.65', reconciled_filled = '39.83' "
                       "WHERE client_order_id = 'O-ENTRY'")
            fill_ledger.drop_inferred_fills(tx)
        self.assertEqual(self.engine.journal.query_one(
            "SELECT filled_quantity, reconciled_filled FROM intents WHERE client_order_id = 'O-ENTRY'"),
            {"filled_quantity": "39.83", "reconciled_filled": "39.83"})
        items = self.engine.handle_request("fills.list", {"limit": 10}, None)["items"]
        self.assertEqual([item["trade_id"] for item in items], ["T-1"])

    def test_a_fill_reported_without_our_strategy_belongs_to_its_intents_instance(self) -> None:
        """A strategy order filled while its node was rebuilding came back as an external order.
        It still belongs to the intent. A fill with no intent is a reconciled venue position
        and is not recorded as a new trade."""
        instance_id = self.deploy()
        self.settle()
        self.entry_order(instance_id)
        self.engine.ledger.fill_recorded({"trade_id": "T-1", "venue": "BINANCE", "client_order_id": "O-ENTRY", "instance_id": None,
                                   "instrument_id": BTC, "side": "BUY", "quantity": "1", "price": "100",
                                   "commission": None, "order_type": "LIMIT", "liquidity_side": "MAKER",
                                   "ts_event": "2026-10-07T08:00:00Z"})
        self.engine.ledger.fill_recorded({"trade_id": "T-2", "venue": "BINANCE", "client_order_id": "MANUAL-9", "instance_id": None,
                                   "instrument_id": BTC, "side": "SELL", "quantity": "1", "price": "100",
                                   "commission": None, "order_type": "MARKET", "liquidity_side": "TAKER",
                                   "ts_event": "2026-10-07T08:00:01Z"})
        rows = {row["trade_id"]: row["instance_id"] for row in self.engine.journal.query_all("SELECT * FROM fills")}
        self.assertEqual(rows, {"T-1": instance_id})

    def test_a_venue_trade_replaces_a_zero_commission_and_a_repeat_does_not(self) -> None:
        """The stream fee was 0. userTrades is the charge, and the same amount is not announced again."""
        self._commission_fill("T-1", "0 USDT")
        report = _Commission("T-1", "0.00093448 USDT")
        self.engine.ledger.apply_venue_fill_commissions("BINANCE", [report])
        self.assertEqual(self.engine.journal.query_one("SELECT commission FROM fills WHERE trade_id = 'T-1'"),
                         {"commission": "0.00093448 USDT"})
        shown = self.engine.handle_request("fills.list", {"limit": 10}, None)["items"]
        self.assertEqual(shown[0]["commission"], "0.00093448 USDT")
        self.engine.ledger.apply_venue_fill_commissions("BINANCE", [report, _Commission("T-1", "0.000934480000 USDT")])
        events = self.engine.journal.query_all("SELECT type FROM events WHERE type = 'fill.commission_corrected'")
        self.assertEqual(events, [{"type": "fill.commission_corrected"}])

    def test_a_bnb_fee_from_the_venue_replaces_a_zero_usdt_commission(self) -> None:
        self._commission_fill("T-1", "0 USDT")
        self.engine.ledger.apply_venue_fill_commissions("BINANCE", [_Commission("T-1", "0.00001234 BNB")])
        self.assertEqual(self.engine.journal.query_one("SELECT commission FROM fills WHERE trade_id = 'T-1'"),
                         {"commission": "0.00001234 BNB"})

    def test_a_genuine_zero_from_the_venue_replaces_an_estimate(self) -> None:
        self._commission_fill("T-1", "0.00093448 USDT")
        self.engine.ledger.apply_venue_fill_commissions("BINANCE", [_Commission("T-1", "0 USDT")])
        self.assertEqual(self.engine.journal.query_one("SELECT commission FROM fills WHERE trade_id = 'T-1'"),
                         {"commission": "0 USDT"})

    def _commission_fill(self, trade_id: str, commission: str) -> None:
        self.engine.ledger.fill_recorded({"trade_id": trade_id, "venue": "BINANCE", "client_order_id": None, "instance_id": None,
                                   "instrument_id": BTC, "side": "BUY", "quantity": "0.02", "price": "116.81",
                                   "commission": commission, "order_type": "MARKET", "liquidity_side": "TAKER",
                                   "ts_event": "2026-09-05T00:00:00Z"})

    def test_only_the_fill_that_closed_a_position_carries_its_realized_pnl(self) -> None:
        """The fills list showed fees but no P&L; the closing fill now shows the position's P&L."""
        def fill(trade_id: str, side: str, instrument_id: str = BTC) -> dict:
            return {"trade_id": trade_id, "venue": "BINANCE", "client_order_id": None, "instance_id": None,
                    "instrument_id": instrument_id, "side": side, "quantity": "1", "price": "100",
                    "commission": "0.04 USDT", "order_type": "MARKET", "liquidity_side": "TAKER",
                    "ts_event": f"2026-10-08T08:00:0{trade_id[-1]}Z"}

        closed = {"position_id": "P-1", "ts_closed": "2026-10-08T08:00:02Z", "instance_id": None,
                  "instrument_id": BTC, "realized_pnl": "-0.0241", "currency": "USDT", "closing_trade_id": "T-2",
                  "trade_ids": ["T-1", "T-2"]}
        self.engine.ledger.fill_recorded(fill("T-1", "BUY"))
        self.engine.ledger.fill_recorded(fill("T-2", "SELL"))
        self.engine.ledger.position_closed(closed)  # Nautilus reports the close after its fill
        self.engine.ledger.position_closed(closed)  # a repeated report is ignored
        self.engine.ledger.fill_recorded(fill("T-3", "BUY", "ETHUSDT-PERP.BINANCE"))  # another market's trade id
        announced = self.engine.journal.query_all("SELECT subject FROM events WHERE type = 'position.closed'")
        self.assertEqual(announced, [{"subject": "P-1"}])
        items = self.engine.handle_request("fills.list", {"limit": 10}, None)["items"]
        self.assertEqual({item["trade_id"]: (item["realized_pnl"], item["realized_currency"]) for item in items},
                         {"T-1": (None, None), "T-2": ("-0.0241", "USDT"), "T-3": (None, None)})

    def _journal_fill(self, trade_id: str, client_order_id: str | None, side: str, price: str, ts_event: str, **overrides) -> None:
        with self.engine.journal.transaction() as tx:
            tx.insert("fills", {"trade_id": trade_id, "venue": "GATEIO", "client_order_id": client_order_id,
                                "instance_id": None, "instrument_id": "BTC_USDT-PERP.GATEIO", "side": side,
                                "quantity": "13.6", "price": price, "commission": "0.1 USDT", "order_type": "MARKET",
                                "liquidity_side": "TAKER", "ts_event": ts_event, **overrides})

    def test_fills_of_one_order_are_listed_as_one_row_with_the_positions_pnl(self) -> None:
        """136 opened in ten fills and closed in ten (EP-516): two rows, the closing order carrying the P&L."""
        for index in range(10):
            self._journal_fill(f"O{index}", "O-OPEN", "SELL", "90000", "2026-11-16T03:00:00Z")
        for index in range(10):
            self._journal_fill(f"C{index}", "O-CLOSE", "BUY", str(89900 + index), "2026-11-16T03:10:00Z")
        self.engine.ledger.position_closed({"position_id": "P-1", "ts_closed": "2026-11-16T03:10:00Z", "instance_id": None,
                                     "instrument_id": "BTC_USDT-PERP.GATEIO", "realized_pnl": "9.3", "currency": "USDT",
                                     "closing_trade_id": "C9", "trade_ids": [*(f"O{i}" for i in range(10)), *(f"C{i}" for i in range(10))]})

        page = self.engine.handle_request("fills.list", {"limit": 10, "group": "order"}, None)

        self.assertFalse(page["has_more"])
        closing, opening = page["items"]
        self.assertEqual({key: closing[key] for key in ("client_order_id", "side", "quantity", "price", "commissions",
                                                         "liquidity_side", "ts_event", "realized_pnl", "realized_currency")},
                         {"client_order_id": "O-CLOSE", "side": "BUY", "quantity": "136.0", "price": "89904.5",
                          "commissions": ["1.0 USDT"], "liquidity_side": "TAKER", "ts_event": "2026-11-16T03:10:00Z",
                          "realized_pnl": "9.3", "realized_currency": "USDT"})
        # Newest first; fills of one time newest journaled first, so the closing fill leads.
        self.assertEqual([fill["trade_id"] for fill in closing["fills"]], [f"C{i}" for i in reversed(range(10))])
        self.assertEqual([fill["realized_pnl"] for fill in closing["fills"]], ["9.3", *[None] * 9])
        self.assertEqual((opening["client_order_id"], opening["quantity"], opening["price"], opening["realized_pnl"],
                          len(opening["fills"])), ("O-OPEN", "136.0", "90000", None, 10))
        self.assertNotIn("row_id", closing["fills"][0])
        self.assertNotIn("order_key", closing["fills"][0])

    def test_order_pages_follow_the_last_fill_and_fills_without_an_order_stay_apart(self) -> None:
        self._journal_fill("A1", "O-A", "BUY", "100", "2026-11-16T03:00:00Z")
        self._journal_fill("X1", None, "BUY", "100", "2026-11-16T03:01:00Z")
        self._journal_fill("X2", "None", "BUY", "100", "2026-11-16T03:01:00Z")
        self._journal_fill("A2", "O-A", "BUY", "101", "2026-11-16T03:02:00Z")  # O-A's last fill is the newest

        pages = [self.engine.handle_request("fills.list", {"limit": 1, "offset": offset, "group": "order"}, None)
                 for offset in range(3)]

        self.assertEqual([[fill["trade_id"] for item in page["items"] for fill in item["fills"]] for page in pages],
                         [["A2", "A1"], ["X2"], ["X1"]])
        self.assertEqual([page["has_more"] for page in pages], [True, True, False])
        self.assertEqual(pages[0]["items"][0]["price"], "100.5")

    def test_an_orders_fee_total_is_per_currency_and_unknown_when_a_fill_has_none(self) -> None:
        self._journal_fill("B1", "O-B", "BUY", "100", "2026-11-16T03:00:00Z", commission="0.0192334 USDT")
        self._journal_fill("B2", "O-B", "BUY", "100", "2026-11-16T03:00:00Z", commission="0.00001234 BNB",
                           liquidity_side="MAKER")
        self._journal_fill("B3", "O-B", "BUY", "100", "2026-11-16T03:00:00Z", commission="0.00961764 USDT")
        self._journal_fill("N1", "O-N", "SELL", "100", "2026-11-16T03:05:00Z", commission=None)
        self._journal_fill("N2", "O-N", "SELL", "100", "2026-11-16T03:05:00Z")

        unknown, mixed = self.engine.handle_request("fills.list", {"limit": 10, "group": "order"}, None)["items"]

        self.assertEqual((mixed["commissions"], mixed["liquidity_side"]), (["0.02885104 USDT", "0.00001234 BNB"], None))
        self.assertIsNone(unknown["commissions"])

    def test_fills_of_one_time_page_in_journal_order(self) -> None:
        """Without a second sort key a page could repeat or skip fills that share a time."""
        for index in range(5):
            self._journal_fill(f"T{index}", "O-T", "BUY", "100", "2026-11-16T03:00:00Z")
        pages = [self.engine.handle_request("fills.list", {"limit": 2, "offset": offset}, None)["items"] for offset in (0, 2, 4)]
        self.assertEqual([fill["trade_id"] for page in pages for fill in page], ["T4", "T3", "T2", "T1", "T0"])

    def test_zero_fee_spot_fills_keep_their_closed_position_pnl(self) -> None:
        """After merging EP-498/EP-507, zero-commission spot fills still explain the close and take part in the P&L recalculation."""
        for venue in ("UPBIT", "BITHUMB"):
            for foreign in (False, True):
                with self.subTest(venue=venue, foreign=foreign):
                    instrument = f"BTC-USDT.{venue}"
                    suffix = f"{venue}-{foreign}"
                    trades = [f"OPEN-{suffix}", f"CLOSE-{suffix}"]
                    for trade_id, side, price in zip(trades, ("BUY", "SELL"), ("100", "102")):
                        self.engine.ledger.fill_recorded({
                            "trade_id": trade_id, "venue": venue, "client_order_id": None, "instance_id": None,
                            "instrument_id": instrument, "side": side, "quantity": "1", "price": price,
                            "commission": "0 USDT", "order_type": "LIMIT", "liquidity_side": "NO_LIQUIDITY_SIDE",
                            "ts_event": "2026-11-16T08:00:00Z"})
                    position = f"P-{suffix}"
                    self.engine.ledger.position_closed({
                        "position_id": position, "ts_closed": "2026-11-16T08:00:01Z", "instance_id": None,
                        "instrument_id": instrument, "realized_pnl": "-99" if foreign else "2.00",
                        "currency": "USDT", "closing_trade_id": trades[-1],
                        "trade_ids": [*trades, "S-alignment"] if foreign else trades,
                        "multiplier": "1", "inverse": False, "precision": 2})
                    # The normal path keeps the original value; with an alignment fill mixed in, recalculating
                    # from the real fills gives the same 2 USDT.
                    booked = self.engine.journal.query_one(
                        "SELECT realized_pnl FROM closed_positions WHERE position_id = ?", (position,))
                    self.assertIsNotNone(booked)
                    self.assertEqual(Decimal(booked["realized_pnl"]), Decimal("2"))

    XRP = "XRP-USD-PERP.DYDX"

    def _xrp_fill(self, trade_id: str, side: str, price: str, commission: str, ts_event: str) -> None:
        self.engine.ledger.fill_recorded({"trade_id": trade_id, "venue": "DYDX", "client_order_id": None, "instance_id": None,
                                   "instrument_id": self.XRP, "side": side, "quantity": "30", "price": price,
                                   "commission": commission, "order_type": "MARKET", "liquidity_side": "TAKER",
                                   "ts_event": ts_event})

    def _xrp_close(self, trade_ids: list[str]) -> list[str]:
        """Nautilus reports -29.91 USD for a position that also held a fill reconciliation made (EP-498)."""
        with self.assertLogs("algorover.trading_engine", level="WARNING") as logs:
            self.engine.ledger.position_closed({
                "position_id": "P-XRP", "ts_closed": "2026-11-14T07:10:04Z", "instance_id": None,
                "instrument_id": self.XRP, "realized_pnl": "-29.91", "currency": "USD", "closing_trade_id": "T-2",
                "trade_ids": trade_ids, "multiplier": "1", "inverse": False, "precision": 2})
        return [getattr(record, "event", None) for record in logs.records]

    def test_a_close_through_a_fill_the_instance_never_made_is_booked_from_its_own_fills(self) -> None:
        """Sold 30 XRP at 0.9905 and bought back at 0.9931: -0.078 USD, and both USDC fees."""
        self._xrp_fill("T-1", "SELL", "0.9905", "0.014858 USDC", "2026-11-14T07:05:06Z")
        self._xrp_fill("T-2", "BUY", "0.9931", "0.014897 USDC", "2026-11-14T07:10:04Z")
        events = self._xrp_close(["T-1", "S-6f1d2c1e", "T-2"])
        self.assertIn("trading.position_closed.recomputed", events)
        items = self.engine.handle_request("fills.list", {"limit": 10}, None)["items"]
        self.assertEqual({item["trade_id"]: item["realized_pnl"] for item in items}, {"T-1": None, "T-2": "-0.11"})
        announced = self.engine.journal.query_one("SELECT payload FROM events WHERE type = 'position.closed'")
        self.assertNotIn("trade_ids", json.dumps(announced))

    def test_a_close_the_instance_fills_cannot_explain_is_not_booked(self) -> None:
        """Only the closing buy is the instance's: no P&L can be given rather than a wrong one."""
        self._xrp_fill("T-2", "BUY", "0.9931", "0.014897 USDC", "2026-11-14T07:10:04Z")
        events = self._xrp_close(["S-6f1d2c1e", "T-2"])
        self.assertIn("trading.position_closed.unexplained", events)
        self.assertEqual(self.engine.journal.query_all("SELECT * FROM closed_positions"), [])
        self.assertIsNone(self.engine.journal.query_one("SELECT 1 FROM events WHERE type = 'position.closed'"))


    def stopped_then_started(self) -> tuple[str, str]:
        """r1 traded and stopped; r2 then started on the same instrument and account."""
        r1 = self.deploy("a")
        self.settle()
        self.stop(r1, "keep", "stop-a")
        self.settle(12)
        r2 = self.deploy("b")
        self.settle()
        return r1, r2

    def finished_order(self, client_order_id, instance_id, instrument_id=BTC, state="filled") -> None:
        self.engine.ledger.register_intent({"client_order_id": client_order_id, "instance_id": instance_id,
                                     "instrument_id": instrument_id, "side": "BUY", "order_type": "MARKET",
                                     "quantity": "1", "price": None, "reduce_only": False,
                                     "origin": "strategy" if instance_id else "platform"})
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state = ? WHERE client_order_id = ?", (state, client_order_id))

    def created_at(self, instance_id: str) -> datetime:
        row = self.engine.journal.query_one("SELECT created_at FROM instances WHERE instance_id = ?", (instance_id,))
        return datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))

    def test_a_position_close_counts_only_when_it_closed_with_a_fill_of_its_instance(self) -> None:
        """r2 showed +6.95 USDT right after it started: startup reconciliation replayed r1's orders
        into r2 and closed the rebuilt position with a synthetic fill."""
        r1, r2 = self.stopped_then_started()
        self.finished_order("O-R1", r1)
        self.engine.ledger.fill_recorded({"trade_id": "T-1", "venue": "BINANCE", "client_order_id": "O-R1", "instance_id": None,
                                   "instrument_id": BTC, "side": "SELL", "quantity": "1", "price": "110",
                                   "commission": None, "order_type": "MARKET", "liquidity_side": "TAKER",
                                   "ts_event": "2026-10-20T03:00:00Z"})
        closed = {"ts_closed": "2026-10-20T03:00:00Z", "instrument_id": BTC, "realized_pnl": "6.95", "currency": "USDT",
                  "trade_ids": ["T-1"]}
        self.engine.ledger.position_closed({**closed, "position_id": "P-SYNTH", "instance_id": r2, "closing_trade_id": "T-SYN"})
        self.engine.ledger.position_closed({**closed, "position_id": "P-R1-FILL", "instance_id": r2, "closing_trade_id": "T-1"})
        self.engine.ledger.position_closed({**closed, "position_id": "P-NONE", "instance_id": r2, "closing_trade_id": None})
        self.engine.ledger.position_closed({**closed, "position_id": "P-R1", "instance_id": r1, "closing_trade_id": "T-1",
                                     "realized_pnl": "37.53"})
        rows = self.engine.journal.query_all("SELECT position_id, instance_id, realized_pnl FROM closed_positions")
        self.assertEqual(rows, [{"position_id": "P-R1", "instance_id": r1, "realized_pnl": "37.53"}])
        announced = self.engine.journal.query_all("SELECT subject FROM events WHERE type = 'position.closed'")
        self.assertEqual(announced, [{"subject": "P-R1"}])

    def test_startup_reconciliation_skips_other_instances_finished_orders_on_claimed_instruments(self) -> None:
        """Nautilus claims venue orders by instrument: r1's history must not be replayed into r2."""
        r1, r2 = self.stopped_then_started()
        for client_order_id, instance_id, instrument_id, state in (
                ("O-R1-DONE", r1, BTC, "filled"), ("O-R1-OPEN", r1, BTC, "accepted"),
                ("O-PLATFORM", None, BTC, "cancelled"), ("O-R1-ETH", r1, "ETHUSDT-PERP.BINANCE", "filled"),
                ("O-R2-DONE", r2, BTC, "filled")):
            self.finished_order(client_order_id, instance_id, instrument_id, state)
        self.assertEqual(self.engine.reconciliation_skipped_orders({BTC: r2}), ["O-PLATFORM", "O-R1-DONE"])
        self.assertEqual(self.engine.reconciliation_skipped_orders({}), [])

    def test_startup_reconciliation_looks_back_to_the_earliest_instance_or_open_order(self) -> None:
        """History from before a new instance is not fetched, so it cannot be claimed."""
        r1, r2 = self.stopped_then_started()
        created = self.created_at(r2)
        look_back = self.engine.reconciliation_lookback_mins
        with patch.object(self.engine, "clock", lambda: created + timedelta(minutes=10)):
            self.assertEqual(look_back([r2], [BTC]), 15)  # 10 minutes old plus the clock margin
            self.assertIsNone(look_back([], []))

            self.finished_order("O-R1-FILLED", r1, BTC, "filled")
            self.assertEqual(look_back([r2], [BTC]), 15)  # finished orders need no replay

            self.finished_order("O-R1-OPEN", r1, BTC, "accepted")
            with self.engine.journal.transaction() as tx:
                tx.execute("UPDATE intents SET created_at = ? WHERE client_order_id = 'O-R1-OPEN'",
                           ((created - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),))
            self.assertEqual(look_back([r2], ["ETHUSDT-PERP.BINANCE"]), 15)  # on another instrument
            self.assertEqual(look_back([r2], [BTC]), 75)  # a kept order the journal still waits for

    def test_startup_reconciliation_uses_all_venue_history_when_the_window_is_too_long(self) -> None:
        """With only a start time Bybit returns start..start+7 days, which misses the newest orders."""
        _, r2 = self.stopped_then_started()
        created = self.created_at(r2)
        with patch.object(self.engine, "clock", lambda: created + timedelta(hours=23, minutes=54)):
            self.assertEqual(self.engine.reconciliation_lookback_mins([r2], [BTC]), 1439)
        with patch.object(self.engine, "clock", lambda: created + timedelta(days=8)):
            self.assertIsNone(self.engine.reconciliation_lookback_mins([r2], [BTC]))


class WriteDisciplineTests(EngineFixture):
    def test_a_fill_recorded_while_reconciliation_queries_the_venue_is_kept(self) -> None:
        """P11 (probe I): a reconcile cycle overwrote a fill with the older venue answer."""
        instance_id = self.deploy()
        self.settle()
        self.entry_order(instance_id)
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state = 'unresolved' WHERE client_order_id = 'O-ENTRY'")
        node = self.nodes[-1]

        def query_order(client_order_id, instrument_id):
            # The node thread records the fill while the controller waits for the venue answer.
            self.engine.ledger.intent_event(client_order_id, "filled", filled="1")
            return {"state": "accepted", "filled": "0"}

        node.query_order = query_order
        self.engine.reconciler.reconcile_cycle()
        intent = self.engine.journal.query_one("SELECT state, filled_quantity FROM intents WHERE client_order_id = 'O-ENTRY'")
        self.assertEqual(intent, {"state": "filled", "filled_quantity": "1"})


class StrategyEntitlementTests(EngineFixture):
    """Redeem-code expiry: deploys and resumes need an entitlement that allows running; a running instance
    whose entitlement lapses is reduce only until a renewed one arrives (trading_engine/rules/entitlements.py)."""

    def deploy_with(self, value, key_suffix="entitlement"):
        prepared = self.command("instance.prepare", f"prepare-{key_suffix}-" + "x" * 16, mode="demo", venue="BINANCE",
                                preset="default", strategy_entitlement=value)["result"]
        return self.command("instance.start", f"start-{key_suffix}-" + "x" * 16,
                            prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]

    def later(self, days):
        moment = datetime.now(timezone.utc) + timedelta(days=days)
        self.engine.clock = lambda: moment

    def test_a_deploy_needs_an_entitlement_that_allows_running(self) -> None:
        cases = [(None, "arguments_invalid"), ("not-an-entitlement", "arguments_invalid"),
                 (entitlement("other"), "arguments_invalid"),
                 (entitlement("trend", entitled=False, expires_in=None), "entitlement_required"),
                 (entitlement("trend", expires_in=timedelta(days=-1)), "entitlement_expired")]
        for index, (value, code) in enumerate(cases):
            with self.subTest(code=code, index=index), self.assertRaises(ProtocolError) as raised:
                self.engine.handle_request("instance.prepare", {"mode": "demo", "venue": "BINANCE", "preset": "default",
                                                                "strategy_entitlement": value}, f"prepare-{index}-" + "x" * 16)
            self.assertEqual(raised.exception.code, code)

    def test_a_lapsed_entitlement_makes_a_running_instance_reduce_only_until_renewed(self) -> None:
        held = entitlement("trend")
        instance_id = self.deploy_with(held)
        self.settle()
        self.assertEqual(self.instance(instance_id)["actual"], "running")
        self.assertEqual(self.engine.instances.risk_for(instance_id).mode(), "normal")

        self.later(31)
        self.settle(1)
        risk = self.engine.instances.risk_for(instance_id)
        self.assertEqual(risk.mode(), "reduce_only")
        self.assertEqual(risk_module.decide_strategy_intent(risk, BTC, reduce_only=False, is_cancel=False), "opening_blocked")
        self.assertIsNone(risk_module.decide_strategy_intent(risk, BTC, reduce_only=True, is_cancel=False))
        self.assertEqual(self.instance(instance_id)["actual"], "running")  # never stopped or flattened
        self.assertIn({"code": "entitlement_expired", "scope": "*"}, self.instance(instance_id)["risk_reasons"])

        # The same entitlement again changes nothing; a renewal clears the restriction.
        result = self.command("instance.entitlement_update", "entitlement-same-" + "x" * 16, entitlements=[held])["result"]
        self.assertEqual(result, {"instance_ids": []})
        renewed = entitlement("trend", expires_in=timedelta(days=60))
        result = self.command("instance.entitlement_update", "entitlement-new-" + "x" * 16, entitlements=[renewed])["result"]
        self.assertEqual(result, {"instance_ids": [instance_id]})
        self.settle(1)
        self.assertEqual(self.engine.instances.risk_for(instance_id).mode(), "normal")

    def test_a_revoked_entitlement_restricts_at_once(self) -> None:
        instance_id = self.deploy_with(entitlement("trend"))
        self.settle()
        self.command("instance.entitlement_update", "entitlement-revoked-" + "x" * 16,
                     entitlements=[entitlement("trend", entitled=False, expires_in=None)])
        self.settle(1)
        self.assertEqual(self.engine.instances.risk_for(instance_id).mode(), "reduce_only")

    def test_resuming_needs_a_current_entitlement(self) -> None:
        instance_id = self.deploy_with(entitlement("trend"))
        self.settle()
        self.stop(instance_id, "keep", "stop")
        self.settle()
        self.assertEqual(self.instance(instance_id)["actual"], "stopped")
        lapsed = entitlement("trend", expires_in=timedelta(days=-1))
        with self.assertRaises(ProtocolError) as raised:
            self.command("instance.set_desired", "resume-lapsed-" + "x" * 16, instance_id=instance_id, desired="running",
                         strategy_entitlement=lapsed)
        self.assertEqual(raised.exception.code, "entitlement_expired")
        self.assertEqual(raised.exception.parameters["strategy_slug"], "trend")
        self.command("instance.set_desired", "resume-renewed-" + "x" * 16, instance_id=instance_id, desired="running",
                     strategy_entitlement=entitlement("trend"))
        self.assertEqual(self.instance(instance_id)["desired"], "running")

    def test_a_retry_with_a_fresh_entitlement_replays_the_command(self) -> None:
        arguments = {"mode": "demo", "venue": "BINANCE", "preset": "default"}
        first = self.engine.handle_request("instance.prepare", {**arguments, "strategy_entitlement": entitlement("trend")},
                                           "prepare-retry-" + "x" * 16)
        again = self.engine.handle_request("instance.prepare", {**arguments, "strategy_entitlement": OPEN_ENTITLEMENT},
                                           "prepare-retry-" + "x" * 16)
        self.assertEqual(first["result"]["prepared_ref"], again["result"]["prepared_ref"])
        recorded = self.engine.journal.query_one("SELECT arguments FROM commands WHERE command_id = ?",
                                                 (first["command"]["command_id"],))
        self.assertNotIn("strategy_entitlement", recorded["arguments"])

    def test_an_entitlement_survives_a_restart(self) -> None:
        instance_id = self.deploy_with(entitlement("trend", expires_in=timedelta(days=1)))
        self.engine.close()
        self.engine = self.make_engine()
        self.later(2)
        self.settle(1)
        self.assertEqual(self.engine.instances.risk_for(instance_id).mode(), "reduce_only")

    def test_an_instance_without_an_entitlement_is_left_alone_until_one_reaches_it(self) -> None:
        instance_id = self.deploy_with(OPEN_ENTITLEMENT)
        with self.engine.journal.transaction() as tx:
            tx.execute("DELETE FROM strategy_entitlements WHERE instance_id = ?", (instance_id,))
        self.engine.close()
        self.engine = self.make_engine()
        self.later(400)
        self.settle(1)
        self.assertEqual(self.engine.instances.risk_for(instance_id).mode(), "normal")
        lapsed = entitlement("trend", expires_in=timedelta(days=-1))
        result = self.command("instance.entitlement_update", "entitlement-first-" + "x" * 16, entitlements=[lapsed])["result"]
        self.assertEqual(result, {"instance_ids": [instance_id]})
        self.settle(1)
        self.assertEqual(self.engine.instances.risk_for(instance_id).mode(), "reduce_only")

    def test_an_unreadable_entitlement_restricts_its_instance(self) -> None:
        instance_id = self.deploy_with(entitlement("trend"))
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE strategy_entitlements SET entitlement = '{}' WHERE instance_id = ?", (instance_id,))
        self.engine.close()
        self.engine = self.make_engine()
        self.settle(1)
        self.assertEqual(self.engine.instances.risk_for(instance_id).mode(), "reduce_only")


if __name__ == "__main__":
    unittest.main()
