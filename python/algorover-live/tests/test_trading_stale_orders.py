"""EP-409: after a keep-position stop, a protective order the venue has cancelled must not stay accepted forever.

Periodic reconciliation queries, order by order, each accepted / partially_filled order that a healthy snapshot no
longer lists as open: when found, it is closed out with the venue's real state and the node can then be released;
when not found it keeps its state (no cancel is inferred); orders still in the open list are not queried; an
unhealthy snapshot and dYdX demo do not widen the query.
EP-498: dYdX live has no dedicated reconciliation, so it is queried per order as well.
EP-601: when the adapter declares order absence authoritative (Gate.io), an accepted order the venue cannot find,
with no position on its instrument and all fills counted, is closed out as cancelled(not_found_at_venue) under the
multi-cycle absence rule; a Gate stop whose retries were exhausted then completes on a flat account snapshot.
"""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from test_trading_engine import BTC, EngineFixture


class StaleOrderTests(EngineFixture):
    def setUp(self) -> None:
        super().setUp()
        self.instance_id = self.deploy()
        self.settle()
        self.entry_order(self.instance_id, "O-STOP", reduce_only=True)
        self.stop(self.instance_id, "keep", "keep")
        self.settle(6)
        row = self.instance(self.instance_id)
        self.assertEqual((row["actual"], row["actual_reason"]), ("stopped", "kept"))
        self.assertTrue(self.engine.needs_node())

    def state(self) -> str:
        return self.engine.journal.query_one("SELECT state FROM intents WHERE client_order_id = 'O-STOP'")["state"]

    def test_an_order_the_venue_cancelled_is_closed_and_the_node_is_released(self) -> None:
        self.venue.orders["O-STOP"]["open"] = False  # the venue dropped it, e.g. with the position gone
        self.engine.reconciler.reconcile_cycle()
        self.assertEqual(self.state(), "cancelled")
        self.assertFalse(self.engine.needs_node())

    def test_an_order_the_venue_cannot_find_is_not_inferred_cancelled(self) -> None:
        self.venue.orders["O-STOP"]["open"] = False
        with patch.object(self.engine.node, "query_order", return_value=None) as query:
            for _ in range(3):
                self.engine.reconciler.reconcile_cycle()
        self.assertEqual(query.call_count, 3)  # once per cycle, no extra polling
        self.assertEqual(self.state(), "accepted")
        self.assertTrue(self.engine.needs_node())

    def test_an_order_still_listed_at_the_venue_is_not_queried(self) -> None:
        with patch.object(self.engine.node, "query_order") as query:
            self.engine.reconciler.reconcile_cycle()
        query.assert_not_called()
        self.assertEqual(self.state(), "accepted")

    def test_an_unhealthy_cycle_does_not_query_accepted_orders(self) -> None:
        self.venue.orders["O-STOP"]["open"] = False
        self.venue.healthy = False
        with patch.object(self.engine.node, "query_order") as query:
            self.engine.reconciler.reconcile_cycle()
        query.assert_not_called()
        self.assertEqual(self.state(), "accepted")

    def test_dydx_demo_keeps_its_own_reconciliation(self) -> None:
        self.venue.orders["O-STOP"]["open"] = False
        snapshot = self.venue.snapshot()
        selected = self.engine.operations.reconciliation_intents(snapshot)
        self.assertEqual([row["client_order_id"] for row in selected], ["O-STOP"])
        self.engine.config = dataclasses.replace(self.engine.config, venue="DYDX", mode="demo")
        self.assertEqual(self.engine.operations.reconciliation_intents(snapshot), [])
        self.engine.config = dataclasses.replace(self.engine.config, venue="DYDX", mode="live")
        selected = self.engine.operations.reconciliation_intents(snapshot)
        self.assertEqual([row["client_order_id"] for row in selected], ["O-STOP"])

    def test_dydx_live_order_filled_below_its_quantity_is_closed(self) -> None:
        """EP-498: the venue changed 33 to 30 and filled it while the local order stays partially filled; periodic reconciliation closes it out once it finds the venue's terminal state."""
        self.engine.config = dataclasses.replace(self.engine.config, venue="DYDX", mode="live")
        self.venue.orders["O-STOP"]["open"] = False
        report = {"state": "filled", "filled": "0.9", "pending_operation": None, "venue_order_id": "v-1"}
        with patch.object(self.engine.node, "query_order", return_value=report) as query:
            self.engine.reconciler.reconcile_cycle()
        query.assert_called_once()
        row = self.engine.journal.query_one(
            "SELECT state, filled_quantity FROM intents WHERE client_order_id = 'O-STOP'")
        self.assertEqual((row["state"], row["filled_quantity"]), ("filled", "0.9"))


class GateStopConfirmationTests(EngineFixture):
    def test_gate_stop_waits_for_flat_journal_after_venue_goes_flat(self) -> None:
        instance_id = self.deploy()
        self.settle()
        self.engine.config = dataclasses.replace(self.engine.config, venue="GATEIO")
        self.own(instance_id)
        self.venue.positions.clear()
        operation = {"kind": "stop_flatten", "instance_id": instance_id}

        # Simulate the venue going to zero first while the journal still waits for the next snapshot after
        # the conditional order's child order fills.
        with patch.object(self.engine.reconciler, "apply_snapshot"):
            self.assertEqual(self.engine.operations._confirmed(operation), "check_again")
        # Real reconciliation needs an independent healthy snapshot to confirm again; once confirmed the
        # same stop job can be closed out.
        for _ in range(4):
            if self.engine.operations._confirmed(operation) == "done":
                break
        else:
            self.fail("Gate 停止作业在空仓确认后仍未结束")


class VenueConfirmedAbsenceTests(EngineFixture):
    """EP-601: a Gate order cancelled with zero fills can no longer be found by order id after a while, so a protective order whose cancel report was lost used to stay accepted forever."""

    def setUp(self) -> None:
        super().setUp()
        self.instance_id = self.deploy()
        self.settle()
        self.entry_order(self.instance_id, "O-STOP", reduce_only=True)
        self.stop(self.instance_id, "keep", "keep")
        self.settle(6)
        self.venue.orders["O-STOP"]["open"] = False  # gone at the venue, its cancel never reported
        self.start = datetime(2026, 11, 20, tzinfo=timezone.utc)
        self.query = self.patch(self.engine.node, "query_order", return_value=None)
        self.authoritative = self.patch(self.engine.node, "order_absence_authoritative", return_value=True)

    def patch(self, target, name, **options):
        patcher = patch.object(target, name, **options)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def cycle(self, seconds: int) -> None:
        self.engine.clock = lambda: self.start + timedelta(seconds=seconds)
        self.engine.reconciler.reconcile_cycle()

    def row(self) -> tuple[str, int]:
        row = self.engine.journal.query_one("SELECT state, absent_cycles FROM intents WHERE client_order_id = 'O-STOP'")
        return row["state"], row["absent_cycles"]

    def test_an_order_the_venue_does_not_have_is_cancelled_after_three_healthy_cycles(self) -> None:
        since = self.engine.journal.last_event_seq()
        for seconds, expected in ((0, ("accepted", 1)), (30, ("accepted", 1)), (60, ("accepted", 2)),
                                  (120, ("cancelled", 0))):
            self.cycle(seconds)
            self.assertEqual(self.row(), expected)
        self.assertFalse(self.engine.needs_node())
        changes = [event["payload"] for event in self.engine.journal.events_since(since)
                   if event["type"] == "intent.changed"]
        self.assertEqual([(change["state"], change["absent_cycles"], change.get("absence_check", False))
                          for change in changes],
                         [("accepted", 1, True), ("accepted", 2, True), ("cancelled", 0, False)])
        self.assertEqual(changes[-1]["reason"], "not_found_at_venue")

    def test_absence_without_the_adapter_declaration_is_not_evidence(self) -> None:
        self.authoritative.return_value = False  # an older adapter reports a failed lookup as None too
        for seconds in (0, 60, 120, 180):
            self.cycle(seconds)
        self.assertEqual(self.row(), ("accepted", 0))
        self.assertTrue(self.engine.needs_node())

    def test_a_position_on_the_market_keeps_the_order(self) -> None:
        self.venue.positions[BTC] = Decimal("0.5")  # the order may still protect it
        for seconds in (0, 60, 120, 180):
            self.cycle(seconds)
        self.assertEqual(self.row(), ("accepted", 0))

    def test_fills_not_counted_into_the_position_keep_the_order(self) -> None:
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET filled_quantity = '0.4' WHERE client_order_id = 'O-STOP'")
        for seconds in (0, 60, 120, 180):
            self.cycle(seconds)
        self.assertEqual(self.row(), ("accepted", 0))

    def test_an_unhealthy_cycle_interrupts_the_count(self) -> None:
        self.cycle(0)
        self.venue.healthy = False
        self.cycle(60)
        self.assertEqual(self.row(), ("accepted", 0))
        self.venue.healthy = True
        for seconds, expected in ((120, 1), (180, 2)):
            self.cycle(seconds)
            self.assertEqual(self.row(), ("accepted", expected))
        self.cycle(240)
        self.assertEqual(self.row(), ("cancelled", 0))

    def test_the_order_listed_again_interrupts_the_count(self) -> None:
        self.cycle(0)
        self.venue.orders["O-STOP"]["open"] = True
        self.cycle(60)
        self.assertEqual(self.row(), ("accepted", 0))

    def test_a_found_order_interrupts_the_count(self) -> None:
        self.cycle(0)
        self.query.return_value = {"state": "accepted", "filled": "0"}
        self.cycle(60)
        self.assertEqual(self.row(), ("accepted", 0))

    def test_a_failed_query_interrupts_the_count_without_stopping_the_cycle(self) -> None:
        self.entry_order(self.instance_id, "O-OTHER", reduce_only=True)
        self.venue.orders["O-OTHER"]["open"] = False
        self.cycle(0)

        def query(client_order_id, instrument_id):
            if client_order_id == "O-STOP":
                raise RuntimeError("HTTP request failed: error sending request")
            return {"state": "cancelled", "filled": "0"}

        self.query.side_effect = query
        with self.assertLogs("algorover.trading_engine", "WARNING"):
            self.cycle(60)
        self.assertEqual(self.row(), ("accepted", 0))
        other = self.engine.journal.query_one("SELECT state FROM intents WHERE client_order_id = 'O-OTHER'")
        self.assertEqual(other["state"], "cancelled")  # the next order is still checked

    def test_a_failed_query_of_an_unresolved_order_still_ends_the_cycle(self) -> None:
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state = 'unresolved' WHERE client_order_id = 'O-STOP'")
        self.query.side_effect = RuntimeError("HTTP request failed: error sending request")
        with self.assertRaises(RuntimeError):
            self.cycle(0)

    def test_a_late_venue_report_corrects_the_cancellation(self) -> None:
        for seconds in (0, 60, 120):
            self.cycle(seconds)
        since = self.engine.journal.last_event_seq()
        self.engine.ledger.intent_event("O-STOP", "filled", filled="1")
        self.assertEqual(self.row()[0], "filled")
        corrected = [event["payload"] for event in self.engine.journal.events_since(since)
                     if event["type"] == "reconcile.discrepancy"]
        self.assertEqual([(item["kind"], item["from"], item["to"]) for item in corrected],
                         [("intent_corrected", "cancelled", "filled")])


class GateExhaustedStopTests(EngineFixture):
    def test_a_flatten_stop_exhausted_on_its_stale_order_finishes_once_the_order_is_closed(self) -> None:
        """EP-601: the stop operation's confirmation retries run out first; after the reconciliation cycle closes out the order, the stop completes on a flat account snapshot without sending another cancel or flatten."""
        instance_id = self.deploy()
        self.settle()
        self.entry_order(instance_id, "O-STOP", reduce_only=True)
        self.venue.orders["O-STOP"]["open"] = False
        self.engine.config = dataclasses.replace(self.engine.config, venue="GATEIO")
        with patch.object(self.nodes[-1], "query_order", return_value=None):
            self.stop(instance_id, "flatten", "flatten")
            self.settle(40)
        operation = self.engine.journal.query_one("SELECT state, step FROM operations WHERE instance_id = ?",
                                                  (instance_id,))
        self.assertEqual(operation, {"state": "exhausted", "step": "confirm"})
        node = self.engine.node
        start = datetime(2026, 11, 20, tzinfo=timezone.utc)
        sent = (list(node.stopped_instances), list(self.venue.close_submissions))
        with patch.object(node, "query_order", return_value=None), \
                patch.object(node, "order_absence_authoritative", return_value=True):
            for seconds in (0, 60, 120):
                self.engine.clock = lambda seconds=seconds: start + timedelta(seconds=seconds)
                self.engine.reconciler.reconcile_cycle()
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM operations WHERE instance_id = ?",
                                                       (instance_id,))["state"], "done")
        row = self.instance(instance_id)
        self.assertEqual((row["actual"], row["actual_reason"]), ("stopped", "flattened"))
        self.assertEqual((list(node.stopped_instances), list(self.venue.close_submissions)), sent)
