from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest
from datetime import datetime, timedelta, timezone

from algorover.trading_engine.rules.reconcile import (
    USD_EQUIVALENT_CURRENCIES,
    Snapshot,
    VenueOrder,
    claim,
    closed_position_pnl,
    earlier_open_time,
    fee_in,
    inferred_reconciliation_fill,
    pnl_text,
    position_opened_at,
    resolve_absence,
    unconfirmed_opening_ids,
)
from algorover.trading_engine.rules.risk import RiskReasons, decide_strategy_intent

BTC = "BTCUSDT-PERP.BINANCE"
ETH = "ETHUSDT-PERP.BINANCE"


def order(client_order_id, instrument=BTC, **changes):
    value = dict(client_order_id=client_order_id, venue_order_id="V-" + str(client_order_id), instrument_id=instrument,
                 side="BUY", quantity="1", filled="0", reduce_only=False, status="ACCEPTED")
    value.update(changes)
    return VenueOrder(**value)


def snapshot(orders=(), positions=None, fills=(), healthy=True, instruments=(BTC,)):
    return Snapshot(tuple(orders), dict(positions or {}), frozenset(fills), healthy, tuple(instruments))


INTENTS = {"O-1": {"instance_id": "si_1", "client_order_id": "O-1"},
           "O-2": {"instance_id": "si_2", "client_order_id": "O-2"},
           "P-1": {"instance_id": None, "client_order_id": "P-1"}}


def intent(client_order_id, instance_id="si_1", side="BUY", filled="0.5", state="filled", reconciled="0", instrument=BTC):
    return {"client_order_id": client_order_id, "instance_id": instance_id, "instrument_id": instrument, "side": side,
            "filled_quantity": filled, "reconciled_filled": reconciled, "state": state}


def flat(**changes):
    return {BTC: {"state": "flat", "instance_id": None, "position_qty": "0", "open_orders": 0, "unconfirmed_cycles": 0,
                  "detail": {}, **changes}}


def owned(quantity="0.5", **changes):
    return {BTC: {"state": "owned", "instance_id": "si_1", "position_qty": quantity, "open_orders": 0,
                  "unconfirmed_cycles": 0, "detail": {}, **changes}}


def after(update):
    """The exposure row ``update`` writes, as the next cycle reads it."""
    return {BTC: {"state": update.state, "instance_id": update.instance_id, "position_qty": update.position_qty,
                  "open_orders": update.open_orders, "unconfirmed_cycles": update.unconfirmed_cycles,
                  "detail": update.detail}}


NOW = datetime(2026, 11, 1, 13, 16, 6, tzinfo=timezone.utc)


def stamp(seconds: int) -> str:
    return (NOW + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def round_trip():
    """Buy 0.13, then sell 0.06 and 0.07. Net is flat; a stale venue read still shows 0.13."""
    buy = intent("O-OPEN", filled="0.13")
    buy["updated_at"] = stamp(0)
    first = intent("O-A", side="SELL", filled="0.06")
    first["updated_at"] = stamp(5)
    second = intent("O-B", side="SELL", filled="0.07")
    second["updated_at"] = stamp(5)
    return {"O-OPEN": buy, "O-A": first, "O-B": second}


def accounted(intents, update):
    """The intents after ``update`` recorded which fills its position counts."""
    return {coid: {**row, "reconciled_filled": update.reconciled.get(coid, row.get("reconciled_filled", "0"))}
            for coid, row in intents.items()}


class ClaimTests(unittest.TestCase):
    def one(self, value, previous=None, intents=None, now=None, confirm_seconds=None, running=None, *, preserve_unhealthy=False):
        arguments = {}
        if now is not None:
            arguments["now"] = now
        if confirm_seconds is not None:
            arguments["confirm_seconds"] = confirm_seconds
        if running is not None:
            arguments["running_instances"] = running
        if preserve_unhealthy:
            arguments["preserve_unhealthy"] = preserve_unhealthy
        updates = {u.instrument_id: u for u in claim(value, intents_by_client_order_id=INTENTS if intents is None else intents,
                                                     previous=previous or {}, **arguments)}
        return updates[BTC]

    def cycles(self, snapshots, previous, intents, now=None, confirm_seconds=None):
        """Run consecutive cycles, carrying the written exposure and accounting forward."""
        updates = []
        for value in snapshots:
            update = self.one(value, previous, intents, now=now, confirm_seconds=confirm_seconds)
            previous, intents = after(update), accounted(intents, update)
            updates.append(update)
        return updates

    def test_orders_from_journal_intents_are_owned(self) -> None:
        update = self.one(snapshot([order("O-1")]))
        self.assertEqual((update.state, update.instance_id, update.open_orders), ("owned", "si_1", 1))

    def test_foreign_order_makes_the_instrument_unattributed_with_detail(self) -> None:
        update = self.one(snapshot([order("O-1"), order("MANUAL-9")]))
        self.assertEqual(update.state, "unattributed")
        self.assertEqual(update.detail["foreign_orders"][0]["client_order_id"], "MANUAL-9")

    def test_position_without_owner_is_unattributed(self) -> None:
        self.assertEqual(self.one(snapshot(positions={BTC: "0.5"})).state, "unattributed")

    def test_two_instances_on_one_instrument_is_a_conflict(self) -> None:
        self.assertEqual(self.one(snapshot([order("O-1"), order("O-2")])).state, "unattributed")

    def test_an_unowned_platform_order_on_a_flat_market_does_not_stop_the_cycle(self) -> None:
        """EP-620: a flatten_instrument close resting with no position raised StopIteration."""
        intents = {"P-1": {"instance_id": None, "client_order_id": "P-1", "instrument_id": BTC, "side": "SELL",
                           "filled_quantity": "0", "state": "accepted"}}
        for previous in ({}, flat(), {BTC: {**flat()[BTC], "state": "unattributed", "position_qty": "0.25",
                                            "detail": {"position": "0.25"}}}):
            with self.subTest(previous=previous):
                update = self.one(snapshot([order("P-1", side="SELL", reduce_only=True)]), previous, intents)
                self.assertEqual((update.state, update.instance_id, update.open_orders), ("flat", None, 1))
                self.assertEqual(update.detail["platform_orders"], ["P-1"])

    def test_platform_order_keeps_existing_owner(self) -> None:
        update = self.one(snapshot([order("P-1", reduce_only=True)], positions={BTC: "1"}), owned("1"))
        self.assertEqual((update.state, update.instance_id), ("owned", "si_1"))

    def test_owner_survives_restart_while_syncing(self) -> None:
        update = self.one(snapshot(positions={BTC: "0.5"}), owned(state="syncing"))
        self.assertEqual((update.state, update.instance_id, update.check, update.discrepancy), ("owned", "si_1", None, None))

    def test_flat_stays_flat(self) -> None:
        update = self.one(snapshot(), flat())
        self.assertEqual((update.state, update.check), ("flat", None))

    def test_filled_market_order_is_owned_by_its_instance_and_counted(self) -> None:
        """A market entry leaves no open order: the instance's own fills explain the position."""
        intents = {"O-3": intent("O-3")}
        update = self.one(snapshot(positions={BTC: "0.5"}), flat(), intents)
        self.assertEqual((update.state, update.instance_id, update.reconciled), ("owned", "si_1", {"O-3": "0.5"}))
        short = self.one(snapshot(positions={BTC: "-0.5"}), flat(), {"O-3": intent("O-3", side="SELL")})
        self.assertEqual((short.state, short.instance_id), ("owned", "si_1"))

    def test_partial_fill_with_the_rest_open_is_owned(self) -> None:
        intents = {"O-4": intent("O-4", filled="0.2", state="partially_filled")}
        update = self.one(snapshot([order("O-4", filled="0.2")], positions={BTC: "0.2"}), flat(), intents)
        self.assertEqual((update.state, update.instance_id), ("owned", "si_1"))

    def test_position_our_fills_do_not_explain_is_not_ours(self) -> None:
        """Opened before the start, by hand, or larger than what the instance filled."""
        self.assertEqual(self.one(snapshot(positions={BTC: "0.5"}), flat(), {}).state, "unattributed")
        bigger = self.one(snapshot(positions={BTC: "0.8"}), flat(), {"O-3": intent("O-3")})
        self.assertEqual((bigger.state, bigger.detail["position"], bigger.reconciled), ("unattributed", "0.8", {}))
        # An open order of the instance does not make someone else's position its own.
        resting = {"O-4": intent("O-4", filled="0", state="accepted")}
        self.assertEqual(self.one(snapshot([order("O-4")], positions={BTC: "0.5"}), flat(), resting).state, "unattributed")

    def test_fills_already_counted_do_not_count_again(self) -> None:
        intents = {"O-1": intent("O-1", reconciled="0.5"),  # opened and closed before
                   "O-2": intent("O-2", side="SELL", reconciled="0.5"),
                   "O-5": intent("O-5", filled="0.3")}
        self.assertEqual(self.one(snapshot(positions={BTC: "0.3"}), flat(), intents).instance_id, "si_1")
        self.assertEqual(self.one(snapshot(positions={BTC: "0.8"}), flat(), intents).state, "unattributed")

    def test_a_fill_not_yet_journaled_is_waited_for_a_bounded_time(self) -> None:
        intents = {"O-6": intent("O-6", filled="0", state="accepted")}
        first = self.one(snapshot(positions={BTC: "0.5"}), flat(), intents)
        self.assertEqual((first.state, first.position_qty, first.detail["attribution_wait"]), ("flat", "0", 1))
        journaled = {"O-6": intent("O-6")}
        self.assertEqual(self.one(snapshot(positions={BTC: "0.5"}), flat(detail=first.detail), journaled).instance_id, "si_1")
        exhausted = flat(detail={"attribution_wait": 2})
        waiting = self.one(snapshot(positions={BTC: "0.5"}), exhausted, intents)
        self.assertEqual(waiting.state, "unattributed")
        self.assertEqual(waiting.detail["ownership"], "unproven")

    def test_attribution_survives_a_restart_before_the_first_reconciliation(self) -> None:
        syncing = flat(state="syncing")
        self.assertEqual(self.one(snapshot(positions={BTC: "0.5"}), syncing, {"O-3": intent("O-3")}).instance_id, "si_1")

    def test_our_own_fills_change_an_owned_position_without_a_discrepancy(self) -> None:
        """Adding, reducing and reversing by market order is not a change outside the platform."""
        for quantity, side, filled in (("0.8", "BUY", "0.3"), ("0.2", "SELL", "0.3"), ("-0.5", "SELL", "1")):
            with self.subTest(quantity=quantity):
                update = self.one(snapshot(positions={BTC: quantity}), owned(), {"O-7": intent("O-7", side=side, filled=filled)})
                self.assertEqual((update.state, update.position_qty, update.check, update.discrepancy),
                                 ("owned", quantity, None, None))
                self.assertEqual(update.reconciled, {"O-7": filled})

    def test_our_close_is_confirmed_by_a_second_healthy_empty_report(self) -> None:
        """The stop-and-flatten case: the first empty report is a pending check, not a discrepancy."""
        intents = {"P-9": intent("P-9", side="SELL", filled="0.5")}  # the platform's close for si_1
        first, second = self.cycles([snapshot(), snapshot()], owned(), intents)
        self.assertEqual((first.state, first.position_qty, first.unconfirmed_cycles, first.discrepancy),
                         ("owned", "0.5", 1, None))
        self.assertEqual((first.check["result"], first.check["explained"], first.check["instance_id"]),
                         ("pending", True, "si_1"))
        self.assertEqual(first.reconciled, {})
        self.assertEqual((second.state, second.position_qty, second.unconfirmed_cycles, second.discrepancy),
                         ("flat", "0", 0, None))
        self.assertEqual((second.check["result"], second.check["recorded_qty"]), ("confirmed", "0.5"))
        self.assertEqual(second.reconciled, {"P-9": "0.5"})

    def test_a_platform_flatten_explains_the_flat(self) -> None:
        """exposure.flatten orders carry no instance; they still explain the close."""
        intents = {"P-1": intent("P-1", instance_id=None, side="SELL", filled="0.3")}
        unattributed = {BTC: {**flat()[BTC], "state": "unattributed", "position_qty": "0.3"}}
        first, second = self.cycles([snapshot(), snapshot()], unattributed, intents)
        self.assertEqual(first.check["explained"], True)
        self.assertEqual((second.state, second.check["result"], second.discrepancy), ("flat", "confirmed", None))

    def test_closing_an_adopted_position_is_explained(self) -> None:
        """Adopted positions have no opening fill of ours; only the close is counted."""
        intents = {"O-1": intent("O-1", reconciled="0.5"), "P-9": intent("P-9", side="SELL", filled="0.8")}
        _, second = self.cycles([snapshot(), snapshot()], owned("0.8", detail={"adopted": True}), intents)
        self.assertEqual((second.state, second.check["result"], second.discrepancy), ("flat", "confirmed", None))

    def test_a_position_closed_outside_the_platform_is_a_discrepancy_once_confirmed(self) -> None:
        """Liquidation, ADL or a manual close: no fill of ours explains the flat."""
        first, second = self.cycles([snapshot(), snapshot()], owned(), {"O-3": intent("O-3", reconciled="0.5")})
        self.assertEqual((first.check["result"], first.check["explained"], first.discrepancy), ("pending", False, None))
        self.assertEqual((second.state, second.check), ("flat", None))
        self.assertEqual(second.discrepancy, {"instrument_id": BTC, "instance_id": "si_1", "kind": "position_closed_outside_platform",
                                              "venue_qty": "0", "recorded_qty": "0.5", "expected_qty": "0.5"})

    def test_an_unhealthy_cycle_neither_counts_nor_resets(self) -> None:
        """Q5: adapters return empty lists on errors."""
        intents = {"P-9": intent("P-9", side="SELL")}
        first, unhealthy, second = self.cycles([snapshot(), snapshot(healthy=False), snapshot()], owned(), intents)
        self.assertEqual((unhealthy.state, unhealthy.unconfirmed_cycles, unhealthy.check), ("owned", 1, None))
        self.assertEqual((second.state, second.check["result"]), ("flat", "confirmed"))

    def test_an_unhealthy_empty_report_alone_changes_nothing(self) -> None:
        update = self.one(snapshot(healthy=False), owned(), {})
        self.assertEqual((update.state, update.position_qty, update.unconfirmed_cycles, update.check), ("owned", "0.5", 0, None))

    def test_unhealthy_matching_view_does_not_clear_pending_confirmation_or_account_fills(self) -> None:
        # Even if an incomplete report happens to show the original position, it cannot count as a recovery or confirm fills not yet booked.
        previous = owned(unconfirmed_cycles=1, detail={"adopted": True})
        intents = {"P-9": intent("P-9", side="SELL")}
        update = self.one(snapshot(positions={BTC: "0.5"}, healthy=False), previous, intents, preserve_unhealthy=True)
        self.assertEqual(after(update), previous)
        self.assertIsNone(update.check)
        self.assertIsNone(update.discrepancy)
        self.assertEqual(update.reconciled, {})
        # Only the next healthy report that matches expectations can complete the pending close.
        confirmed = self.one(snapshot(), after(update), intents)
        self.assertEqual((confirmed.state, confirmed.check["result"]), ("flat", "confirmed"))
        self.assertEqual(confirmed.reconciled, {"P-9": "0.5"})

    def test_unhealthy_cycle_cannot_settle_old_threshold_after_inflight_disappears(self) -> None:
        previous = owned(unconfirmed_cycles=2)
        update = self.one(snapshot(healthy=False), previous, {}, preserve_unhealthy=True)
        self.assertEqual(after(update), previous)
        self.assertIsNone(update.discrepancy)
        self.assertEqual(update.reconciled, {})
        recovered = self.one(snapshot(), after(update), {})
        self.assertEqual((recovered.state, recovered.discrepancy["kind"]),
                         ("flat", "position_closed_outside_platform"))

    def test_unhealthy_new_orders_and_positions_do_not_create_exposure(self) -> None:
        # A partial report for an unknown instrument must not create ownership or foreign position records.
        self.assertEqual(claim(snapshot([order("MANUAL")], positions={BTC: "0.5"}, healthy=False),
                               intents_by_client_order_id={}, previous={}, preserve_unhealthy=True), [])

    def test_a_position_that_reappears_after_an_empty_report_is_confirmed_as_recorded(self) -> None:
        first, second = self.cycles([snapshot(), snapshot(positions={BTC: "0.5"})], owned(), {})
        self.assertEqual(first.check["result"], "pending")
        self.assertEqual((second.state, second.position_qty, second.unconfirmed_cycles, second.discrepancy),
                         ("owned", "0.5", 0, None))
        self.assertEqual((second.check["result"], second.check["venue_qty"]), ("confirmed", "0.5"))

    def test_a_position_still_there_after_our_close_is_a_discrepancy(self) -> None:
        """Our close filled but the venue keeps showing the position: never reported as flat."""
        intents = {"P-9": intent("P-9", side="SELL")}
        first, second = self.cycles([snapshot(), snapshot(positions={BTC: "0.5"})], owned(), intents)
        self.assertEqual(first.check["explained"], True)
        self.assertEqual((second.state, second.position_qty, second.check), ("owned", "0.5", None))
        self.assertEqual((second.discrepancy["kind"], second.discrepancy["expected_qty"]),
                         ("position_changed_outside_platform", "0.0"))

    def test_an_outside_change_is_held_once_then_reported(self) -> None:
        """A manual reduce: kept as recorded for one cycle (a fill may be late), then accepted."""
        first, second = self.cycles([snapshot(positions={BTC: "0.3"})] * 2, owned(), {})
        self.assertEqual((first.position_qty, first.unconfirmed_cycles, first.check["result"], first.check["explained"]),
                         ("0.5", 1, "pending", False))
        self.assertEqual((second.position_qty, second.unconfirmed_cycles, second.check), ("0.3", 0, None))
        self.assertEqual(second.discrepancy["kind"], "position_changed_outside_platform")

    def test_an_outside_change_is_found_while_our_order_rests(self) -> None:
        """Before, any open order hid a manual change or a liquidation."""
        intents = {"O-4": intent("O-4", filled="0", state="accepted", reconciled="0")}
        _, second = self.cycles([snapshot([order("O-4")], positions={BTC: "0.3"})] * 2, owned(), intents)
        self.assertEqual(second.discrepancy["kind"], "position_changed_outside_platform")

    def test_a_late_fill_is_waited_for_before_judging(self) -> None:
        """The close fill is not journaled yet: no discrepancy while the order may still report it."""
        late = {"P-9": intent("P-9", side="SELL", filled="0", state="accepted")}
        first, second, third = self.cycles([snapshot()] * 3, owned(), late)
        self.assertEqual((second.state, second.unconfirmed_cycles, second.discrepancy, second.check), ("owned", 2, None, None))
        journaled = {"P-9": intent("P-9", side="SELL")}
        fourth = self.one(snapshot(), after(third), journaled)
        self.assertEqual((fourth.state, fourth.check["result"], fourth.discrepancy), ("flat", "confirmed", None))
        # A fill that never comes is judged after the bounded wait.
        stuck = self.cycles([snapshot()] * 4, owned(), late)
        self.assertEqual((stuck[3].state, stuck[3].discrepancy["kind"]), ("flat", "position_closed_outside_platform"))

    def test_a_pending_check_survives_a_restart(self) -> None:
        intents = {"P-9": intent("P-9", side="SELL")}
        first = self.one(snapshot(), owned(), intents)
        restarted = {BTC: {**after(first)[BTC], "state": "syncing"}}
        second = self.one(snapshot(), restarted, intents)
        self.assertEqual((second.state, second.check["result"]), ("flat", "confirmed"))

    def test_our_fill_the_venue_never_shows_is_a_discrepancy(self) -> None:
        """The venue position may lag the fill, so it waits a cycle; it never shows it at all."""
        first, second = self.cycles([snapshot(), snapshot()], flat(), {"O-3": intent("O-3")})
        self.assertEqual((first.state, first.check["result"]), ("flat", "pending"))
        self.assertEqual((second.state, second.discrepancy["kind"], second.discrepancy["instance_id"]),
                         ("flat", "position_closed_outside_platform", "si_1"))

    def _stale(self):
        return snapshot(positions={BTC: "0.13"})

    def test_filled_round_trip_stays_unproven_while_the_venue_position_is_stale(self) -> None:
        """Both closes are filled and the net is flat, but REST still returns the old 0.13."""
        update = self.one(self._stale(), flat(), round_trip(), now=NOW + timedelta(seconds=6))
        self.assertEqual(update.state, "unattributed")
        self.assertEqual(update.detail["ownership"], "unproven")
        self.assertEqual(update.detail["reason"], "rest_position_pending")
        self.assertEqual(update.detail["position"], "0.13")
        self.assertEqual(update.detail["accounted_qty"], "0")
        self.assertEqual(update.detail["position_anomaly_cycles"], 0)
        self.assertEqual(update.detail["last_own_fill_at"], stamp(5))
        self.assertTrue(update.detail["anomaly_started_at"].startswith("2026-11-01T13:16:12"))
        self.assertEqual([row["client_order_id"] for row in update.detail["recent_fills"]], ["O-OPEN", "O-A", "O-B"])
        self.assertEqual(update.reconciled, {})
        self.assertIsNone(update.discrepancy)

    def test_stale_reads_repeat_inside_the_window_without_becoming_external(self) -> None:
        intents = round_trip()
        previous = flat()
        for seconds in (6, 12, 40):
            update = self.one(self._stale(), previous, intents, now=NOW + timedelta(seconds=seconds))
            self.assertEqual(update.detail["ownership"], "unproven")
            self.assertEqual(update.detail["reason"], "rest_position_pending")
            self.assertNotIn("position_unexplained", update.detail.values())
            previous, intents = after(update), accounted(intents, update)
            self.assertEqual(intents["O-OPEN"]["reconciled_filled"], "0")

    def test_venue_flat_after_the_round_trip_restores_flat_and_a_reopen_is_owned(self) -> None:
        intents = round_trip()
        pending = self.one(self._stale(), flat(), intents, now=NOW + timedelta(seconds=6))
        restored = self.one(snapshot(), after(pending), intents, now=NOW + timedelta(seconds=48))
        self.assertEqual((restored.state, restored.position_qty, restored.discrepancy), ("flat", "0", None))
        self.assertEqual(set(restored.reconciled), {"O-OPEN", "O-A", "O-B"})
        reopen = intent("O-NEW", filled="0.13")
        reopen["updated_at"] = stamp(54)
        followed = accounted(intents, restored)
        followed["O-NEW"] = reopen
        owned_again = self.one(self._stale(), after(restored), followed, now=NOW + timedelta(seconds=54))
        self.assertEqual((owned_again.state, owned_again.instance_id, owned_again.position_qty), ("owned", "si_1", "0.13"))
        self.assertNotIn("ownership", owned_again.detail)

    def test_stale_position_is_external_only_after_the_window_and_healthy_cycles(self) -> None:
        intents = round_trip()
        pending = self.one(self._stale(), flat(), intents, now=NOW + timedelta(seconds=6))
        later = NOW + timedelta(seconds=96)  # 91 seconds after the last fill
        still = self.one(self._stale(), after(pending), intents, now=later)
        self.assertEqual((still.detail["ownership"], still.detail["position_anomaly_cycles"]), ("unproven", 1))
        settled = self.one(self._stale(), after(still), intents, now=later + timedelta(seconds=1))
        self.assertEqual(settled.state, "unattributed")
        self.assertNotIn("ownership", settled.detail)
        self.assertEqual(settled.detail["reason"], "position_unexplained")
        self.assertEqual(settled.detail["position_anomaly_cycles"], 2)
        self.assertEqual(settled.detail["anomaly_started_at"], pending.detail["anomaly_started_at"])
        self.assertEqual(settled.detail["recent_fills"][-1]["client_order_id"], "O-B")

    def test_an_unhealthy_cycle_does_not_count_toward_the_outside_position(self) -> None:
        intents = round_trip()
        pending = self.one(self._stale(), flat(), intents, now=NOW + timedelta(seconds=6))
        later = NOW + timedelta(seconds=96)
        counted = self.one(self._stale(), after(pending), intents, now=later)
        skipped = self.one(snapshot(positions={BTC: "0.13"}, healthy=False), after(counted), intents, now=later)
        self.assertEqual((skipped.detail["ownership"], skipped.detail["position_anomaly_cycles"]), ("unproven", 1))
        settled = self.one(self._stale(), after(skipped), intents, now=later)
        self.assertEqual(settled.detail["reason"], "position_unexplained")

    def test_a_partial_close_is_not_an_outside_position(self) -> None:
        intents = round_trip()
        intents["O-B"] = intent("O-B", side="SELL", filled="0", state="accepted")
        intents["O-B"]["updated_at"] = stamp(5)
        waiting = self.one(self._stale(), flat(), intents, now=NOW + timedelta(seconds=6))
        self.assertEqual((waiting.state, waiting.detail.get("reason")), ("flat", None))
        exhausted = flat(detail={"attribution_wait": 2})
        unproven = self.one(self._stale(), exhausted, intents, now=NOW + timedelta(seconds=6))
        self.assertEqual((unproven.detail["ownership"], unproven.detail["reason"]), ("unproven", "rest_position_pending"))
        self.assertEqual(unproven.detail["accounted_qty"], "0")
        intents["O-B"] = intent("O-B", side="SELL", filled="0.07")
        intents["O-B"]["updated_at"] = stamp(8)
        finished = self.one(self._stale(), after(unproven), intents, now=NOW + timedelta(seconds=8))
        self.assertEqual(finished.detail["reason"], "rest_position_pending")
        self.assertEqual(finished.detail["ownership"], "unproven")
        self.assertEqual(finished.detail["accounted_qty"], "0")

    def test_two_claims_of_the_same_snapshot_both_stay_unproven(self) -> None:
        """Concurrent syncs must not observe each other's write and settle early."""
        intents = round_trip()
        previous = flat()
        moment = NOW + timedelta(seconds=6)
        first = self.one(self._stale(), previous, intents, now=moment)
        second = self.one(self._stale(), previous, intents, now=moment)
        self.assertEqual(first.detail["reason"], "rest_position_pending")
        self.assertEqual(second.detail["reason"], "rest_position_pending")
        self.assertEqual(first.detail["position_anomaly_cycles"], 0)
        self.assertEqual(second.detail["position_anomaly_cycles"], 0)

    def test_a_restart_during_the_window_keeps_the_pending_position(self) -> None:
        intents = round_trip()
        pending = self.one(self._stale(), flat(), intents, now=NOW + timedelta(seconds=6))
        restarted = {BTC: {**after(pending)[BTC], "state": "syncing", "instance_id": None}}
        again = self.one(self._stale(), restarted, intents, now=NOW + timedelta(seconds=12))
        self.assertEqual((again.detail["ownership"], again.detail["reason"], again.detail["accounted_qty"]),
                         ("unproven", "rest_position_pending", "0"))

    def test_an_opening_fill_ahead_of_rest_stays_with_its_instance_until_rest_catches_up(self) -> None:
        """EP-618: SOL BUY 16.04 journaled at 18:32:01; REST read 0 at :06, then 16.04 a minute later."""
        buy = intent("O-SOL", filled="16.04")
        buy["updated_at"] = stamp(0)
        intents = {"O-SOL": buy}
        lagging = self.one(snapshot(), flat(), intents, now=NOW + timedelta(seconds=5))
        self.assertEqual((lagging.state, lagging.instance_id, lagging.position_qty), ("owned", "si_1", "0"))
        self.assertEqual((lagging.detail["reason"], lagging.detail["venue_qty"], lagging.detail["expected_qty"]),
                         ("rest_position_pending", "0", "16.04"))
        self.assertNotIn("ownership", lagging.detail)
        self.assertEqual(lagging.reconciled, {})
        self.assertIsNone(lagging.discrepancy)
        caught_up = self.one(snapshot(positions={BTC: "16.04"}), after(lagging), intents, now=NOW + timedelta(seconds=66))
        self.assertEqual((caught_up.state, caught_up.instance_id, caught_up.position_qty), ("owned", "si_1", "16.04"))
        self.assertEqual(caught_up.detail, {})
        self.assertEqual(caught_up.reconciled, {"O-SOL": "16.04"})
        self.assertIsNone(caught_up.discrepancy)

    def test_rest_catching_up_inside_the_window_is_owned_even_from_an_old_flat_hold(self) -> None:
        """A hold written as flat (before EP-618) is resolved as soon as REST moves onto our fill."""
        buy = intent("O-SOL", filled="16.04")
        buy["updated_at"] = stamp(0)
        old_hold = flat(detail={"reason": "rest_position_pending", "venue_qty": "0"})
        update = self.one(snapshot(positions={BTC: "16.04"}), old_hold, {"O-SOL": buy}, now=NOW + timedelta(seconds=10))
        self.assertEqual((update.state, update.instance_id, update.position_qty), ("owned", "si_1", "16.04"))

    def test_an_opening_fill_with_a_foreign_order_is_not_attributed_while_rest_lags(self) -> None:
        buy = intent("O-SOL", filled="16.04")
        buy["updated_at"] = stamp(0)
        update = self.one(snapshot([order("MANUAL-1")]), flat(), {"O-SOL": buy}, now=NOW + timedelta(seconds=5))
        self.assertNotEqual((update.state, update.instance_id), ("owned", "si_1"))

    def test_an_owned_close_is_not_an_outside_change_while_the_fill_is_recent(self) -> None:
        close = intent("P-9", side="SELL", filled="0.5")
        close["updated_at"] = stamp(0)
        update = self.one(snapshot(positions={BTC: "0.5"}), owned(), {"P-9": close}, now=NOW + timedelta(seconds=6))
        self.assertEqual((update.state, update.instance_id, update.discrepancy, update.detail["reason"]),
                         ("owned", "si_1", None, "rest_position_pending"))
        self.assertEqual((update.check["reason"], update.check["explained"]), ("rest_position_pending", False))

    def test_a_position_under_a_single_running_instance_is_its_own(self) -> None:
        """Opened by hand while the strategy runs: the instance keeps it and the change is recorded."""
        update = self.one(snapshot(positions={BTC: "0.4"}), flat(), {}, running={BTC: {"si_1"}})
        self.assertEqual((update.state, update.instance_id, update.position_qty), ("owned", "si_1", "0.4"))
        self.assertEqual((update.discrepancy["kind"], update.discrepancy["instance_id"], update.discrepancy["expected_qty"]),
                         ("position_changed_outside_platform", "si_1", "0"))

    def test_our_fill_with_a_running_instance_is_not_a_discrepancy(self) -> None:
        update = self.one(snapshot(positions={BTC: "0.5"}), flat(), {"O-3": intent("O-3")}, running={BTC: {"si_1"}})
        self.assertEqual((update.state, update.instance_id, update.discrepancy), ("owned", "si_1", None))

    def test_the_open_and_close_inside_one_cycle_with_a_stale_read_is_not_external(self) -> None:
        """The reported case. Inside the window it waits; after it, the running instance keeps the position."""
        intents = round_trip()
        running = {BTC: {"si_1"}}
        inside = self.one(self._stale(), flat(), intents, now=NOW + timedelta(seconds=6), running=running)
        self.assertEqual((inside.state, inside.detail["ownership"]), ("unattributed", "unproven"))
        after_window = self.one(self._stale(), after(inside), intents, now=NOW + timedelta(seconds=96), running=running)
        self.assertEqual((after_window.state, after_window.instance_id), ("owned", "si_1"))
        self.assertEqual(after_window.discrepancy["kind"], "position_changed_outside_platform")

    def test_two_running_instances_or_none_do_not_claim_it(self) -> None:
        both = self.one(snapshot(positions={BTC: "0.4"}), flat(), {}, running={BTC: {"si_1", "si_2"}})
        self.assertEqual(both.state, "unattributed")
        none = self.one(snapshot(positions={BTC: "0.4"}), flat(), {}, running={})
        self.assertEqual(none.state, "unattributed")
        other = self.one(snapshot(positions={BTC: "0.4"}), flat(), {}, running={ETH: {"si_1"}})
        self.assertEqual(other.state, "unattributed")

    def test_a_foreign_order_still_blocks_a_running_instance(self) -> None:
        update = self.one(snapshot([order("MANUAL-9")], positions={BTC: "0.4"}), flat(), {}, running={BTC: {"si_1"}})
        self.assertEqual(update.state, "unattributed")

    def test_an_unhealthy_cycle_leaves_an_unexplained_position_unproven(self) -> None:
        update = self.one(snapshot(positions={BTC: "0.4"}, healthy=False), flat(), {})
        self.assertEqual((update.state, update.detail["ownership"], update.detail["reason"]),
                         ("unattributed", "unproven", "snapshot_unhealthy"))
        healthy = self.one(snapshot(positions={BTC: "0.4"}), after(update), {})
        self.assertEqual(healthy.state, "unattributed")
        self.assertNotIn("ownership", healthy.detail)

    def test_an_unhealthy_cycle_does_not_undo_a_settled_outside_position(self) -> None:
        settled = self.one(snapshot(positions={BTC: "0.4"}), flat(), {})
        update = self.one(snapshot(positions={BTC: "0.4"}, healthy=False), after(settled), {})
        self.assertNotIn("ownership", update.detail)

    def test_an_old_fill_does_not_keep_a_new_position_unproven(self) -> None:
        intents = round_trip()
        for row in intents.values():
            row["updated_at"] = stamp(-600)
        update = self.one(self._stale(), flat(), intents, now=NOW)
        self.assertEqual(update.state, "unattributed")
        self.assertNotIn("ownership", update.detail)


class UnconfirmedOpeningTests(unittest.TestCase):
    def test_an_accepted_order_missing_from_the_venue_blocks_another_open(self) -> None:
        intents = [intent("O-6", filled="0", state="accepted")]
        self.assertEqual(unconfirmed_opening_ids(intents, open_ids=frozenset(), fill_ids=frozenset()), ["O-6"])

    def test_an_order_still_open_or_already_filled_does_not_block(self) -> None:
        resting = [intent("O-6", filled="0", state="accepted")]
        self.assertEqual(unconfirmed_opening_ids(resting, open_ids=frozenset({"O-6"}), fill_ids=frozenset()), [])
        filled = [intent("O-6", state="filled")]
        self.assertEqual(unconfirmed_opening_ids(filled, open_ids=frozenset(), fill_ids=frozenset()), [])
        seen = [intent("O-6", filled="0", state="accepted")]
        self.assertEqual(unconfirmed_opening_ids(seen, open_ids=frozenset(), fill_ids=frozenset({"O-6"})), [])

    def test_an_order_acknowledged_after_the_venue_view_was_taken_does_not_block(self) -> None:
        view = {"open_ids": frozenset(), "fill_ids": frozenset(), "observed_at": "2026-01-01T00:00:10.000Z"}
        later = {**intent("O-6", filled="0", state="accepted"), "updated_at": "2026-01-01T00:00:10.001Z"}
        self.assertEqual(unconfirmed_opening_ids([later], **view), [])
        # Acknowledged before the read began (or at the same instant): the view should have listed it.
        for acknowledged in ("2026-01-01T00:00:09.999Z", "2026-01-01T00:00:10.000Z"):
            earlier = {**later, "updated_at": acknowledged}
            self.assertEqual(unconfirmed_opening_ids([earlier], **view), ["O-6"])
        # A view that does not say when it was taken judges every order.
        self.assertEqual(unconfirmed_opening_ids([later], open_ids=frozenset(), fill_ids=frozenset()), ["O-6"])
        # No acknowledgement yet: it blocks whenever it was journalled.
        for state in ("new", "submitting", "unresolved"):
            self.assertEqual(unconfirmed_opening_ids([{**later, "state": state}], **view), ["O-6"])

    def test_a_position_with_no_in_flight_order_stays_external(self) -> None:
        update = claim(snapshot(positions={BTC: "0.5"}), intents_by_client_order_id={}, previous=flat())[0]
        self.assertEqual(update.state, "unattributed")
        self.assertNotIn("ownership", update.detail)


class AbsenceTests(unittest.TestCase):
    INTENT = {"client_order_id": "O-7", "absent_cycles": 0}
    START = datetime(2026, 1, 1, tzinfo=timezone.utc)
    EMPTY = {"absent_cycles": 0, "absence_first_at": None, "absence_last_at": None}

    def observe(self, intent, seconds, value=None, *, found=False, delay=10):
        return resolve_absence(intent, value or snapshot(), found=found, now=self.START + timedelta(seconds=seconds),
                               visibility_delay_seconds=delay)

    def test_interval_and_strict_visibility_span(self) -> None:
        verdict, first = self.observe(self.INTENT, 0, delay=120)
        self.assertEqual((verdict, first["absent_cycles"]), ("unresolved", 1))
        verdict, too_soon = self.observe({**self.INTENT, **first}, 59, delay=120)
        self.assertEqual((verdict, too_soon), ("unresolved", first))
        verdict, second = self.observe({**self.INTENT, **first}, 60, delay=120)
        self.assertEqual((verdict, second["absent_cycles"]), ("unresolved", 2))
        verdict, third = self.observe({**self.INTENT, **second}, 120, delay=120)
        self.assertEqual((verdict, third["absent_cycles"]), ("unresolved", 3))
        verdict, fourth = self.observe({**self.INTENT, **third}, 180, delay=120)
        self.assertEqual((verdict, fourth["absent_cycles"]), ("not_found", 4))

    def test_bad_snapshot_or_found_order_clears_existing_evidence(self) -> None:
        _, evidence = self.observe(self.INTENT, 0)
        for value in (snapshot(healthy=False), snapshot([order("O-7")]), snapshot(fills=("O-7",))):
            with self.subTest(value=value):
                self.assertEqual(self.observe({**self.INTENT, **evidence}, 60, value), ("unresolved", self.EMPTY))
        self.assertEqual(self.observe({**self.INTENT, **evidence}, 60, found=True), ("found", self.EMPTY))

    def test_clock_rollback_and_invalid_historical_evidence_fail_closed(self) -> None:
        _, evidence = self.observe(self.INTENT, 60)
        self.assertEqual(self.observe({**self.INTENT, **evidence}, 59), ("unresolved", self.EMPTY))
        for broken in ({"absent_cycles": 8}, {"absent_cycles": 8, "absence_first_at": "bad", "absence_last_at": "bad"}):
            verdict, fresh = self.observe({**self.INTENT, **broken}, 300)
            self.assertEqual((verdict, fresh["absent_cycles"]), ("unresolved", 1))


class ReconciliationFillTests(unittest.TestCase):
    def test_a_snapshot_is_not_a_venue_fill_and_does_not_move_the_open_time(self) -> None:
        real = {"trade_id": "T-1", "side": "BUY", "quantity": "40", "liquidity_side": "TAKER",
                "commission": "1 USDT", "ts_event": "2026-11-09T23:00:00Z"}
        added = {**real, "trade_id": "T-2", "quantity": "38", "ts_event": "2026-11-10T01:00:00Z"}
        snapshot = {"trade_id": "S-pos", "side": "BUY", "quantity": "78", "liquidity_side": "NO_LIQUIDITY_SIDE",
                    "commission": "0 USDT", "ts_event": "2026-11-10T08:56:02Z"}
        self.assertTrue(inferred_reconciliation_fill(snapshot))
        self.assertFalse(inferred_reconciliation_fill(real))
        self.assertFalse(inferred_reconciliation_fill({**real, "commission": "0 USDT"}))
        fills = [real, added, snapshot]
        self.assertEqual(position_opened_at(fills, Decimal("78")), "2026-11-09T23:00:00Z")
        self.assertIsNone(position_opened_at(fills, Decimal("38")))
        self.assertEqual(earlier_open_time("2026-11-10T08:56:02Z", "2026-11-09T23:00:00Z"), "2026-11-09T23:00:00Z")


class RiskTests(unittest.TestCase):
    def test_levels_scope_and_clearing(self) -> None:
        reasons = RiskReasons()
        self.assertEqual(reasons.mode(BTC), "normal")
        reasons.add("market_data_stale", BTC)
        self.assertEqual((reasons.mode(BTC), reasons.mode(ETH)), ("reduce_only", "normal"))
        reasons.add("manual_halt")
        self.assertEqual(reasons.mode(ETH), "halted")
        reasons.clear("manual_halt")
        reasons.clear("market_data_stale", BTC)
        self.assertEqual(reasons.to_list(), [])
        with self.assertRaises(ValueError):
            reasons.add("made_up")

    def test_strategy_intent_rules(self) -> None:
        reasons = RiskReasons([{"code": "order_unresolved", "scope": BTC}])
        self.assertEqual(decide_strategy_intent(reasons, BTC, reduce_only=False, is_cancel=False), "opening_blocked")
        self.assertIsNone(decide_strategy_intent(reasons, BTC, reduce_only=True, is_cancel=False))
        self.assertIsNone(decide_strategy_intent(reasons, BTC, reduce_only=False, is_cancel=True))
        self.assertIsNone(decide_strategy_intent(reasons, ETH, reduce_only=False, is_cancel=False))
        reasons.add("manual_halt")
        self.assertEqual(decide_strategy_intent(reasons, ETH, reduce_only=True, is_cancel=True), "strategy_halted")
        self.assertFalse(reasons.blocks_platform_intent())
        reasons.add("execution_disconnected")
        self.assertTrue(reasons.blocks_platform_intent())

    def test_persisted_reasons_round_trip(self) -> None:
        reasons = RiskReasons([{"code": "resync_pending", "scope": "*"}])
        self.assertEqual(RiskReasons(reasons.to_list()).to_list(), [{"code": "resync_pending", "scope": "*"}])


def journal_fill(index, side, quantity, price, commission):
    return {"trade_id": f"T-{index}", "side": side, "quantity": quantity, "price": price, "commission": commission,
            "liquidity_side": "TAKER", "ts_event": f"2026-11-14T07:05:{index:02d}Z"}


class ClosedPositionPnlTests(unittest.TestCase):
    """A closed position's P&L from the instance's own fills, when Nautilus's position held other ones (EP-498)."""

    def test_the_ep498_sample_books_the_price_move_and_both_usdc_fees(self) -> None:
        """Sold 30 XRP at 0.9905 and bought back at 0.9931; the page showed -29.91 USD."""
        fills = [journal_fill(2, "BUY", "30", "0.9931", "0.014897 USDC"),  # backfilled later, sorted by time
                 journal_fill(1, "SELL", "30", "0.9905", "0.014858 USDC")]
        pnl = closed_position_pnl(fills, "T-2", currency="USD", multiplier=Decimal(1), inverse=False)
        self.assertEqual(pnl, Decimal("-0.107755"))
        self.assertEqual(pnl_text(pnl, 2), "-0.11")

    def test_it_matches_nautilus_for_adds_partial_closes_and_inverse_contracts(self) -> None:
        from nautilus_trader.model.enums import OrderSide
        from nautilus_trader.model.identifiers import PositionId, TradeId
        from nautilus_trader.model.objects import Money, Price, Quantity
        from nautilus_trader.model.position import Position
        from nautilus_trader.test_kit.providers import TestInstrumentProvider
        from nautilus_trader.test_kit.stubs.events import TestEventStubs
        from nautilus_trader.test_kit.stubs.execution import TestExecStubs

        cases = [
            (TestInstrumentProvider.ethusdt_perp_binance(), "USDT", [
                ("BUY", "2.000", "100.00", "0.10"), ("BUY", "2.000", "110.00", "0.10"),
                ("SELL", "1.000", "120.00", "0.10"), ("SELL", "3.000", "90.00", "0.10")]),
            (TestInstrumentProvider.xbtusd_bitmex(), "BTC", [
                ("SELL", "100", "50000.0", "0.00000100"), ("SELL", "100", "52000.0", "0.00000100"),
                ("BUY", "200", "48000.0", "0.00000200")]),
        ]
        for instrument, fee_currency, steps in cases:
            position, fills = None, []
            for index, (side, quantity, price, fee) in enumerate(steps):
                order = TestExecStubs.market_order(instrument=instrument, order_side=OrderSide[side],
                                                   quantity=Quantity.from_str(quantity))
                fill = TestEventStubs.order_filled(order, instrument, trade_id=TradeId(f"T-{index}"),
                                                   position_id=PositionId("P-1"), last_px=Price.from_str(price),
                                                   commission=Money.from_str(f"{fee} {fee_currency}"))
                if position is None:
                    position = Position(instrument, fill)
                else:
                    position.apply(fill)
                fills.append(journal_fill(index, side, quantity, price, f"{fee} {fee_currency}"))
            currency = position.realized_pnl.currency
            pnl = closed_position_pnl(fills, f"T-{len(steps) - 1}", currency=currency.code,
                                      multiplier=Decimal(str(position.multiplier)), inverse=position.is_inverse)
            with self.subTest(instrument=str(instrument.id)):
                self.assertTrue(position.is_closed)
                self.assertEqual(pnl_text(pnl, currency.precision), str(position.realized_pnl.as_decimal()))

    def test_only_the_run_since_the_instance_was_last_flat_counts(self) -> None:
        fills = [journal_fill(1, "BUY", "2", "100", "0.1 USDT"), journal_fill(2, "SELL", "2", "90", "0.1 USDT"),
                 journal_fill(3, "SELL", "1", "100", "0.1 USDT"), journal_fill(4, "BUY", "1", "95", "0.1 USDT")]
        pnl = closed_position_pnl(fills, "T-4", currency="USDT", multiplier=Decimal(1), inverse=False)
        self.assertEqual(pnl, Decimal("4.8"))

    def test_a_reversal_closes_one_position_and_opens_the_next_with_the_fee_split_by_quantity(self) -> None:
        """Nautilus splits a reversal fill; both parts keep the trade id."""
        fills = [journal_fill(1, "BUY", "1", "100", "0.2 USDT"), journal_fill(2, "SELL", "3", "110", "0.6 USDT"),
                 journal_fill(3, "BUY", "2", "100", "0.2 USDT")]
        terms = {"currency": "USDT", "multiplier": Decimal(1), "inverse": False}
        self.assertEqual(closed_position_pnl(fills, "T-2", **terms), Decimal("9.6"))
        self.assertEqual(closed_position_pnl(fills, "T-3", **terms), Decimal("19.4"))

    def test_there_is_no_pnl_when_the_instance_fills_do_not_explain_the_close(self) -> None:
        terms = {"currency": "USD", "multiplier": Decimal(1), "inverse": False}
        opened_elsewhere = [journal_fill(2, "BUY", "30", "0.9931", "0.014897 USDC")]
        self.assertIsNone(closed_position_pnl(opened_elsewhere, "T-2", **terms))
        partly = [journal_fill(1, "SELL", "30", "0.9905", None), journal_fill(2, "BUY", "20", "0.9931", None)]
        self.assertIsNone(closed_position_pnl(partly, "T-2", **terms))
        self.assertIsNone(closed_position_pnl(partly, "T-9", **terms))

    def test_fees_count_in_the_pnl_currency_or_one_to_one_between_usd_equivalents(self) -> None:
        from nautilus_trader.model.instruments.base import USD_EQUIVALENT_CURRENCY_CODES

        self.assertEqual(USD_EQUIVALENT_CURRENCIES, USD_EQUIVALENT_CURRENCY_CODES)
        self.assertEqual(fee_in("0.014858 USDC", "USD"), Decimal("0.014858"))
        self.assertEqual(fee_in("0.000001 BTC", "BTC"), Decimal("0.000001"))
        self.assertEqual(fee_in("0.00001234 BNB", "USDT"), 0)
        self.assertEqual(fee_in(None, "USD"), 0)



if __name__ == "__main__":
    unittest.main()
