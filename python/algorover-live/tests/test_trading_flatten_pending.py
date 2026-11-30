"""EP-410: stop and flatten several instruments while the market is closed.

Closing orders the venue has accepted queue for the next trading session while the market is closed: once
every position has an accepted closing order the stop is complete, and the instance is stopped(close_pending)
and gives up its account slot; orders are not cancelled and resent and retries are not exhausted. After they
fill at the open it becomes stopped(flattened). A failure on one instrument redoes only that instrument; an
order is resent only when the queued order has disappeared while the position remains; before a resume the
flatten must be cancelled first (the cancel confirmed by the venue).
"""

from __future__ import annotations

from decimal import Decimal

from algorover_core.trading.protocol import ProtocolError

from algorover.trading_engine.app import operations as operations_module

from test_trading_engine import EngineFixture

IWM, IYR, SPY = "IWMUSDT-PERP.BINANCE", "IYRUSDT-PERP.BINANCE", "SPYUSDT-PERP.BINANCE"
HELD = {IWM: "117", IYR: "-324", SPY: "43"}


class FlattenPendingTests(EngineFixture):
    def setUp(self) -> None:
        super().setUp()
        self.preparer.instruments = [IWM, IYR, SPY]
        self.venue.market_open = False  # the session is closed: market orders are accepted and held

    def running_instance(self) -> str:
        instance_id = self.deploy()
        self.settle()
        with self.engine.journal.transaction() as tx:
            for market, quantity in HELD.items():
                self.venue.positions[market] = Decimal(quantity)
                tx.execute("INSERT OR REPLACE INTO exposures (instrument_id, state, instance_id, position_qty, "
                           "open_orders, unconfirmed_cycles, detail, updated_at) VALUES (?, 'owned', ?, ?, 0, 0, '{}', 't')",
                           (market, instance_id, quantity))
        return instance_id

    def operation(self) -> dict:
        return self.engine.journal.query_one("SELECT * FROM operations")

    def resting(self) -> list[str]:
        return sorted(order["instrument"] for order in self.venue.orders.values() if order["open"])

    def submissions(self) -> dict[str, int]:
        return {market: self.venue.close_submissions.count(market) for market in HELD}

    def open_session(self) -> None:
        self.venue.market_open = True
        for client_order_id, order in list(self.venue.orders.items()):
            if order["open"] and order.get("close"):
                order["open"] = False
                self.engine.ledger.intent_event(client_order_id, "filled", filled=order["qty"])
                self.venue.positions[order["instrument"]] = Decimal(0)

    def state(self, instance_id: str) -> tuple[str, str | None]:
        row = self.instance(instance_id)
        return row["actual"], row["actual_reason"]

    def close_pending_instance(self) -> str:
        instance_id = self.running_instance()
        self.stop(instance_id, "flatten", "stop-flat")
        self.settle(40)  # far more ticks than three attempts need
        self.assertEqual(self.state(instance_id), ("stopped", "close_pending"))
        return instance_id

    def test_every_market_gets_one_close_order_and_the_stop_completes(self) -> None:
        instance_id = self.close_pending_instance()
        self.assertEqual(self.submissions(), {IWM: 1, IYR: 1, SPY: 1})  # none resent
        self.assertEqual(self.resting(), sorted(HELD))  # none cancelled
        operation = self.operation()
        self.assertEqual((operation["state"], operation["attempts"]), ("done", 0))
        self.assertEqual(self.engine.operations.open_operations(), [])
        self.assertTrue(self.engine.needs_node())  # the node keeps watching the orders the venue holds
        self.settle(60)
        self.assertEqual(self.submissions(), {IWM: 1, IYR: 1, SPY: 1})  # nothing is sent while the venue holds them

    def test_the_stopped_instance_names_the_markets_still_resting(self) -> None:
        instance_id = self.close_pending_instance()
        self.assertEqual(self.instance(instance_id)["actual_parameters"], {"detail": ", ".join(sorted(HELD))})
        # One market fills before the others (a venue that opens market by market): the list follows.
        client_order_id = next(coid for coid, order in self.venue.orders.items() if order["instrument"] == IWM)
        self.venue.orders[client_order_id]["open"] = False
        self.engine.ledger.intent_event(client_order_id, "filled", filled="117")
        self.venue.positions[IWM] = Decimal(0)
        self.settle()
        self.assertEqual(self.state(instance_id), ("stopped", "close_pending"))
        self.assertEqual(self.instance(instance_id)["actual_parameters"], {"detail": ", ".join(sorted([IYR, SPY]))})
        self.assertEqual(self.submissions(), {IWM: 1, IYR: 1, SPY: 1})

    def test_the_instance_is_flattened_when_the_session_opens(self) -> None:
        instance_id = self.close_pending_instance()
        self.open_session()
        self.settle(20)
        self.assertEqual(self.state(instance_id), ("stopped", "flattened"))
        self.assertEqual(self.instance(instance_id)["actual_parameters"], {})
        self.assertEqual(self.submissions(), {IWM: 1, IYR: 1, SPY: 1})
        self.assertFalse(self.engine.needs_node())
        self.assertIn("delete", self.actions(instance_id))

    def test_the_account_slot_is_free_while_the_venue_holds_the_close_orders(self) -> None:
        instance_id = self.running_instance()
        self.stop(instance_id, "flatten", "stop-flat")
        self.settle(40)
        other = self.deploy("b")  # refused with instance_limit_reached while the stop held the slot
        self.assertNotEqual(other, instance_id)
        self.settle()
        self.assertEqual(self.state(instance_id), ("stopped", "close_pending"))
        self.assertEqual(self.resting(), sorted(HELD))
        # The slot change tells stopped instances whether their resume is admitted now. This one is left
        # out: its resume stays blocked by its close orders, whoever holds the slot.
        events = self.engine.handle_request("events.list", {"since_seq": 0, "limit": 500}, None)["events"]
        listed = [event["payload"]["instance_ids"] for event in events if event["type"] == "instance.admission_changed"]
        self.assertTrue(all(instance_id not in ids for ids in listed), listed)
        view = self.engine.handle_request("instance.get", {"instance_id": instance_id}, None)["instance"]
        resume = next(item for item in view["actual"]["actions"] if item["action"] == "resume")
        self.assertEqual(resume["blocked"]["code"], "close_pending")

    def test_asking_to_flatten_again_sends_nothing(self) -> None:
        instance_id = self.close_pending_instance()
        self.stop(instance_id, "flatten", "stop-flat-again")
        self.settle(20)
        self.assertEqual(self.state(instance_id), ("stopped", "close_pending"))
        self.assertEqual(self.submissions(), {IWM: 1, IYR: 1, SPY: 1})

    def test_resume_is_refused_until_the_close_orders_are_cancelled(self) -> None:
        instance_id = self.close_pending_instance()
        view = self.engine.handle_request("instance.get", {"instance_id": instance_id}, None)["instance"]
        full = {item["action"]: item for item in view["actual"]["actions"]}
        self.assertEqual(list(full), ["resume", "cancel_close"])
        self.assertEqual(full["resume"]["blocked"], {"code": "close_pending", "parameters": {}})
        self.assertEqual(full["cancel_close"]["arguments"], {"instance_id": instance_id, "stop_policy": "keep"})
        with self.assertRaises(ProtocolError) as refused:
            self.command("instance.set_desired", "resume-" + "x" * 16, instance_id=instance_id, desired="running")
        self.assertEqual(refused.exception.code, "instance_state_conflict")
        self.assertEqual(self.state(instance_id), ("stopped", "close_pending"))
        # Cancelling the close is a stop that keeps the position: the venue confirms the cancels first.
        self.stop(instance_id, "keep", "cancel-close")
        self.settle(20)
        self.assertEqual(self.state(instance_id), ("stopped", "kept"))
        self.assertEqual(self.resting(), [])
        self.open_session()
        self.settle()
        self.assertEqual({market: str(self.venue.positions[market]) for market in HELD}, HELD)  # nothing was closed
        self.command("instance.set_desired", "resume-" + "y" * 16, instance_id=instance_id, desired="running")
        self.settle(10)
        self.assertEqual(self.instance(instance_id)["actual"], "running")

    def test_cancelling_the_close_waits_for_the_venue_to_confirm_the_cancels(self) -> None:
        instance_id = self.close_pending_instance()
        self.node_options["cancel_ok"] = False
        self.nodes[-1].cancel_ok = False
        self.stop(instance_id, "keep", "cancel-close")
        self.settle(40)
        self.assertEqual(self.state(instance_id), ("stopping", "stop_retry_exhausted"))  # never shown as kept
        self.assertEqual(self.resting(), sorted(HELD))

    def test_switching_a_running_flatten_to_keep_cancels_the_close_orders_too(self) -> None:
        instance_id = self.running_instance()
        self.node_options["reject_closes"] = {IYR}
        self.nodes[-1].reject_closes = {IYR}
        self.stop(instance_id, "flatten", "stop-flat")
        self.settle(2)  # the stop is still under way: IYR was refused, IWM and SPY rest at the venue
        self.stop(instance_id, "keep", "switch-keep")
        self.settle(20)
        self.assertEqual(self.state(instance_id), ("stopped", "kept"))
        self.assertEqual(self.resting(), [])

    def test_the_stop_survives_an_engine_restart_without_resending(self) -> None:
        instance_id = self.close_pending_instance()
        self.engine = self.make_engine()  # simulated kill -9: the old engine object is abandoned
        self.settle(20)
        self.assertEqual(self.state(instance_id), ("stopped", "close_pending"))
        self.assertEqual(self.submissions(), {IWM: 1, IYR: 1, SPY: 1})
        self.assertEqual(self.resting(), sorted(HELD))
        self.open_session()
        self.settle(20)
        self.assertEqual(self.state(instance_id), ("stopped", "flattened"))

    def test_a_refused_market_is_retried_alone_and_the_resting_orders_stay(self) -> None:
        instance_id = self.running_instance()
        self.node_options["reject_closes"] = {IYR}
        self.nodes[-1].reject_closes = {IYR}
        self.stop(instance_id, "flatten", "stop-flat")
        self.settle(40)
        self.assertEqual(self.submissions(), {IWM: 1, IYR: 1, SPY: 1})
        self.assertEqual(self.resting(), sorted(HELD))
        self.assertEqual(self.state(instance_id), ("stopped", "close_pending"))
        operation = self.operation()
        self.assertEqual((operation["state"], operation["attempts"]), ("done", 1))

    def test_a_market_the_venue_keeps_refusing_leaves_the_stop_unfinished(self) -> None:
        instance_id = self.running_instance()
        self.nodes[-1].flatten_ok = False
        self.node_options["flatten_ok"] = False
        self.stop(instance_id, "flatten", "stop-flat")
        self.settle(40)
        self.assertEqual(self.state(instance_id), ("flattening", "flatten_retry_exhausted"))  # still holds the slot

    def test_a_resting_order_that_vanishes_is_resent_for_that_market_only(self) -> None:
        instance_id = self.close_pending_instance()
        client_order_id = next(coid for coid, order in self.venue.orders.items() if order["instrument"] == IWM)
        self.venue.orders[client_order_id]["open"] = False  # the venue dropped it, the position is still there
        self.engine.ledger.intent_event(client_order_id, "cancelled")
        self.settle(40)
        self.assertEqual(self.submissions(), {IWM: 2, IYR: 1, SPY: 1})
        self.assertEqual(self.resting(), sorted(HELD))
        self.assertEqual(self.state(instance_id), ("stopped", "close_pending"))

    def test_flatten_instrument_ends_its_command_but_leaves_the_order_resting(self) -> None:
        self.venue.positions[IWM] = Decimal("117")
        self.engine.reconciler.apply_snapshot(self.venue.snapshot())
        result = self.command("exposure.flatten", "flatten-" + "x" * 16, instrument_id=IWM)
        command_id = result["command"]["command_id"]
        self.settle(30)
        command = self.engine.handle_request("command.get", {"command_id": command_id}, None)["command"]
        self.assertEqual((command["state"], command["reason"]), ("failed", "flatten_pending_at_venue"))
        self.assertEqual(self.resting(), [IWM])
        self.assertEqual(self.venue.close_submissions, [IWM])  # the order was neither cancelled nor resent
        operation = self.operation()
        self.assertEqual((operation["state"], operation["wait_reason"]),
                         ("exhausted", operations_module.FLATTEN_RECONCILE_WAIT))
