"""EP-355: waiting for a flatten has a terminal state, an unknown account stays protected, and the slot is released once flat is confirmed."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from algorover_core.trading.accounts import AccountIdentity
from algorover.trading_engine.app import engine as engine_module
from algorover.trading_engine.rules.reconcile import Snapshot, VenueOrder
from algorover.tradingd.supervisor import EngineManager, EngineSlot

from test_trading_engine import BTC, EngineFixture
from algorover.trading_engine.app import ledger as ledger_module


class FlattenWaitTests(EngineFixture):
    def setUp(self) -> None:
        super().setUp()
        self.now = datetime.now(timezone.utc)
        self.engine.clock = lambda: self.now
        backoff = patch.object(engine_module, "NODE_RESTART_BACKOFF", (0.0,))
        backoff.start()
        self.addCleanup(backoff.stop)

    def start_waiting(self):
        self.venue.positions[BTC] = Decimal("0.0041")
        self.engine.reconciler.apply_snapshot(self.venue.snapshot())
        self.node_options["startup_failure"] = "connection_failed"
        result = self.command("exposure.flatten", "flatten-wait-000001", instrument_id=BTC)
        self.settle(2)
        return result["command"]["command_id"]

    def command_state(self, command_id):
        return self.engine.handle_request("command.get", {"command_id": command_id}, None)["command"]

    def expire(self):
        self.now += timedelta(seconds=121)
        self.settle(2)

    def flat_snapshot(self, *, healthy=True, instruments=(BTC,), account_clear=True):
        return Snapshot((), {}, frozenset(), healthy, instruments, account_clear=account_clear)

    def test_wait_times_out_once_without_releasing_unknown_account(self):
        command_id = self.start_waiting()
        self.now += timedelta(seconds=119)
        self.settle(2)
        self.assertEqual(self.command_state(command_id)["state"], "executing")
        self.now += timedelta(seconds=1)
        self.settle(2)
        command = self.command_state(command_id)
        self.assertEqual((command["state"], command["reason"]), ("failed", "flatten_wait_timeout"))
        self.assertTrue(self.engine.needs_node())
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM operations")["state"], "exhausted")
        self.settle(5)
        self.assertEqual(self.command_state(command_id), command)
        repeated = self.command("exposure.flatten", "flatten-wait-000001", instrument_id=BTC)
        self.assertEqual(repeated["command"], command)
        self.assertEqual(len(self.engine.journal.query_all("SELECT * FROM operations")), 1)
        self.assertFalse(any(node.stopped_instances for node in self.nodes))

    def test_healthy_flat_confirmation_ends_the_accounts_work_and_its_node(self):
        command_id = self.start_waiting()
        self.expire()
        manager = EngineManager(self.root, "local", "sha256:test")
        identity = AccountIdentity("local", "a" * 64, "BINANCE", "demo")
        slot = EngineSlot(identity, state="running", engine=self.engine.engine_view())
        manager._slots[identity.key] = slot
        self.assertTrue(manager.work_open())   # sleep prevention, the confirmation before an upgrade

        # After recovery only the account is read; the first empty report cannot erase the known residual
        # position, only the second one confirms it.
        self.engine.reconciler.apply_snapshot(self.flat_snapshot())
        self.assertTrue(self.engine.needs_node())
        self.engine.reconciler.apply_snapshot(self.flat_snapshot())
        self.settle(2)
        slot.engine = self.engine.engine_view()
        self.assertFalse(manager.work_open())
        self.assertFalse(self.engine.needs_node())
        self.assertIsNone(self.engine.node)
        self.assertEqual(self.engine.phase, "standby")
        self.assertEqual(self.command_state(command_id)["state"], "failed")
        self.assertFalse(any(node.stopped_instances for node in self.nodes))

    def test_unhealthy_or_incomplete_snapshot_does_not_release_account(self):
        self.start_waiting()
        self.expire()
        for snapshot in (self.flat_snapshot(healthy=False), self.flat_snapshot(instruments=()),
                         self.flat_snapshot(account_clear=None), self.flat_snapshot(account_clear=False)):
            for _ in range(3):
                self.engine.reconciler.apply_snapshot(snapshot)
                self.assertTrue(self.engine.needs_node())

    def test_remaining_position_foreign_order_or_unresolved_intent_keeps_account(self):
        self.start_waiting()
        self.expire()
        order = VenueOrder("foreign", "venue-order", BTC, "SELL", "1", "0", True, "ACCEPTED")
        for snapshot in (Snapshot((), {BTC: "0.0041"}, frozenset(), True, (BTC,)),
                         Snapshot((order,), {}, frozenset(), True, (BTC,))):
            for _ in range(3):
                self.engine.reconciler.apply_snapshot(snapshot)
            self.assertTrue(self.engine.needs_node())
        self.engine.ledger.register_intent({"client_order_id": "P-UNKNOWN", "instrument_id": BTC,
                                    "side": "SELL", "order_type": "MARKET", "quantity": "0.0041",
                                    "reduce_only": True, "origin": "platform"})
        for _ in range(3):
            self.engine.reconciler.apply_snapshot(self.flat_snapshot())
        self.assertTrue(self.engine.needs_node())
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM operations")["state"], "exhausted")

    def test_connection_recovery_before_deadline_completes_normally(self):
        command_id = self.start_waiting()
        self.now += timedelta(seconds=119)
        self.node_options["startup_failure"] = None
        self.settle(14)
        self.assertEqual(self.command_state(command_id)["state"], "applied")
        self.assertEqual(self.venue.positions[BTC], Decimal(0))

    def test_recovery_after_deadline_does_not_execute_old_close(self):
        command_id = self.start_waiting()
        self.now += timedelta(seconds=121)
        self.node_options["startup_failure"] = None
        self.settle(14)
        self.assertEqual(self.command_state(command_id)["reason"], "flatten_wait_timeout")
        self.assertEqual(self.venue.positions[BTC], Decimal("0.0041"))
        self.assertFalse(any(node.stopped_instances for node in self.nodes))

    def test_restart_preserves_timeout_and_explicit_retry_gets_new_operation(self):
        command_id = self.start_waiting()
        self.expire()
        self.engine.close()
        self.engine = self.make_engine()
        self.engine.clock = lambda: self.now
        self.assertTrue(self.engine.needs_node())
        self.settle(2)
        self.assertEqual(self.command_state(command_id)["reason"], "flatten_wait_timeout")
        self.node_options["startup_failure"] = None
        retry = self.command("exposure.flatten", "flatten-retry-00001", instrument_id=BTC)
        self.settle(14)
        self.assertEqual(self.command_state(retry["command"]["command_id"])["state"], "applied")
        self.assertEqual(self.command_state(command_id)["reason"], "flatten_wait_timeout")

    def test_restart_during_wait_does_not_restart_the_deadline(self):
        command_id = self.start_waiting()
        self.now += timedelta(seconds=119)
        self.engine.close()
        self.engine = self.make_engine()
        self.engine.clock = lambda: self.now
        self.now += timedelta(seconds=1)
        self.settle(2)
        self.assertEqual(self.command_state(command_id)["reason"], "flatten_wait_timeout")

    def test_wait_reason_changes_do_not_extend_the_deadline(self):
        command_id = self.start_waiting()
        self.now += timedelta(seconds=119)
        with patch.object(self.engine, "platform_blocked", return_value="resync_pending"):
            self.engine.operations.run(node_ready=True)
        self.now += timedelta(seconds=1)
        self.settle(2)
        self.assertEqual(self.command_state(command_id)["reason"], "flatten_wait_timeout")

    def test_timeout_and_command_failure_roll_back_together(self):
        command_id = self.start_waiting()
        self.now += timedelta(seconds=120)
        with patch.object(self.engine.operations, "_finish_command", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.engine.tick()
        self.assertEqual(self.command_state(command_id)["state"], "executing")
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM operations")["state"], "waiting")
        self.settle(2)
        self.assertEqual(self.command_state(command_id)["reason"], "flatten_wait_timeout")

    def test_reconnected_node_idles_after_empty_account_confirmation(self):
        command_id = self.start_waiting()
        self.expire()
        self.node_options["startup_failure"] = None
        self.settle(2)
        self.assertIsNotNone(self.engine.node)
        self.venue.positions[BTC] = Decimal(0)
        # Periodic reconciliation drives the recovery; no restart, resubmitted flatten or extra query API is needed.
        with patch.object(engine_module, "RECONCILE_INTERVAL_SECONDS", 0):
            self.settle(4)
        self.assertFalse(self.engine.needs_node())
        self.assertEqual(self.engine.engine_view()["reason"]["code"], "idle")
        with patch.object(engine_module, "IDLE_NODE_SECONDS", 0.0):
            self.settle(2)
        self.assertEqual((self.engine.phase, self.engine.node), ("standby", None))
        self.assertEqual(self.command_state(command_id)["state"], "failed")
        self.assertFalse(any(node.stopped_instances for node in self.nodes))

    def test_retry_exhaustion_keeps_the_unconfirmed_account_reserved(self):
        self.start_waiting()
        self.expire()
        self.node_options.update(startup_failure=None, flatten_ok=False)
        retry = self.command("exposure.flatten", "flatten-retry-fails", instrument_id=BTC)
        self.settle(18)
        self.assertEqual(self.command_state(retry["command"]["command_id"])["reason"], "flatten_retry_exhausted")
        self.assertTrue(self.engine.needs_node())
        self.assertEqual(self.venue.positions[BTC], Decimal("0.0041"))
        self.venue.positions[BTC] = Decimal(0)
        with patch.object(engine_module, "RECONCILE_INTERVAL_SECONDS", 0):
            self.settle(4)
        self.assertFalse(self.engine.needs_node())
        self.assertEqual(self.command_state(retry["command"]["command_id"])["state"], "failed")

    def test_recent_fill_not_yet_visible_in_positions_prevents_release(self):
        self.start_waiting()
        self.expire()
        other = "ETHUSDT-PERP.BINANCE"
        self.engine.reconciler.apply_snapshot(Snapshot((), {BTC: "0.0041"}, frozenset(), True, (BTC, other)))
        # ETH was flat before; while the fill is confirmed but REST does not reflect it yet, the ownership check keeps flat for now.
        with patch.object(ledger_module, "now_iso", return_value=self.now.isoformat()):
            self.engine.ledger.register_intent({"client_order_id": "P-RECENT", "instrument_id": other,
                                        "side": "BUY", "order_type": "MARKET", "quantity": "1",
                                        "reduce_only": False, "origin": "platform"})
            self.engine.ledger.intent_event("P-RECENT", "submitting")
            self.engine.ledger.intent_event("P-RECENT", "filled", filled="1")
        for _ in range(2):
            self.engine.reconciler.apply_snapshot(self.flat_snapshot(instruments=(BTC, other)))
        self.assertTrue(self.engine.needs_node())
        self.engine.reconciler.apply_snapshot(Snapshot((), {other: "1"}, frozenset(), True, (BTC, other), account_clear=False))
        self.now += timedelta(minutes=10)
        for _ in range(2):
            self.engine.reconciler.apply_snapshot(self.flat_snapshot(instruments=(BTC, other)))
        self.assertFalse(self.engine.needs_node())

    def test_known_order_terminal_report_unblocks_without_engine_restart(self):
        command_id = self.start_waiting()
        self.engine.ledger.register_intent({"client_order_id": "P-ACCEPTED", "instrument_id": BTC,
                                    "command_id": command_id, "side": "SELL", "order_type": "LIMIT",
                                    "quantity": "0.0041", "reduce_only": True, "origin": "platform"})
        self.engine.ledger.intent_event("P-ACCEPTED", "submitting")
        self.engine.ledger.intent_event("P-ACCEPTED", "accepted")
        self.venue.orders["P-ACCEPTED"] = {"instrument": BTC, "side": "SELL", "qty": "0.0041",
                                            "reduce_only": True, "open": False}
        self.expire()
        self.venue.positions[BTC] = Decimal(0)
        self.node_options["startup_failure"] = None
        with patch.object(engine_module, "RECONCILE_INTERVAL_SECONDS", 0):
            self.settle(10)
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM intents")["state"], "cancelled")
        self.assertFalse(self.engine.needs_node())
        self.assertFalse(any(node.stopped_instances for node in self.nodes))

    def test_order_absence_is_not_cancellation_and_open_orders_are_not_queried_again(self):
        command_id = self.start_waiting()
        self.engine.ledger.register_intent({"client_order_id": "P-MISSING", "instrument_id": BTC,
                                    "command_id": command_id, "instance_id": self.deploy(),
                                    "side": "SELL", "order_type": "LIMIT",
                                    "quantity": "0.0041", "reduce_only": True, "origin": "platform"})
        self.engine.ledger.intent_event("P-MISSING", "submitting")
        self.engine.ledger.intent_event("P-MISSING", "accepted")
        self.expire()
        self.node_options["startup_failure"] = None
        self.venue.positions[BTC] = Decimal(0)
        self.settle(2)
        with patch.object(self.engine.node, "query_order", return_value=None) as query:
            for _ in range(3):
                self.engine.reconciler.reconcile_cycle()
            self.assertEqual(query.call_count, 3)  # At most one query per existing cycle; no new polling is started.
            self.assertEqual(self.engine.journal.query_one("SELECT state FROM intents")["state"], "accepted")
            self.assertTrue(self.engine.needs_node())
            query.reset_mock()
            self.venue.orders["P-MISSING"] = {"instrument": BTC, "side": "SELL", "qty": "0.0041",
                                              "reduce_only": True, "open": True}
            self.engine.reconciler.reconcile_cycle()
            query.assert_not_called()
            self.assertTrue(self.engine.needs_node())

    def test_retry_exhaustion_and_command_failure_roll_back_together(self):
        command_id = self.start_waiting()
        op = self.engine.journal.query_one("SELECT * FROM operations")
        with patch.object(self.engine.operations, "_finish_command", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.engine.operations._exhaust_flatten(op, "flatten_retry_exhausted", "step failed", 3)
        self.assertEqual(self.command_state(command_id)["state"], "executing")
        self.assertEqual(self.engine.journal.query_one("SELECT * FROM operations"), op)
