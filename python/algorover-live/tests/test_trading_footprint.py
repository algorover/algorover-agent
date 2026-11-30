from __future__ import annotations

import unittest

from decimal import Decimal

from algorover_core.trading.footprint import EMPTY, footprints, spot_base_currency, spot_holdings

BTC = "BTCUSDT-PERP.BINANCE"
ETH = "ETHUSDT-PERP.BINANCE"


def intent(coid, state, *, instance="si_a", reduce_only=False, instrument=BTC, origin="strategy"):
    return {"client_order_id": coid, "state": state, "instance_id": instance, "reduce_only": reduce_only,
            "instrument_id": instrument, "origin": origin}


def exposure(state, qty, *, instance=None, instrument=BTC):
    return {"instrument_id": instrument, "state": state, "instance_id": instance, "position_qty": qty}


class FootprintTests(unittest.TestCase):
    def test_orders_split_into_opening_and_protective_and_terminal_ones_are_ignored(self) -> None:
        prints = footprints([intent("O-1", "accepted"), intent("O-2", "accepted", reduce_only=True),
                             intent("O-3", "filled"), intent("O-4", "cancelled", reduce_only=True)], [])
        self.assertEqual(prints["si_a"].opening_orders, {"O-1"})
        self.assertEqual(prints["si_a"].protective_orders, {"O-2"})

    def test_an_unresolved_order_may_still_be_open_and_counts(self) -> None:
        prints = footprints([intent("O-1", "unresolved")], [])
        self.assertFalse(prints["si_a"].satisfies("keep"))

    def test_keep_tolerates_protective_orders_and_positions_but_flatten_needs_nothing_left(self) -> None:
        prints = footprints([intent("O-2", "accepted", reduce_only=True)], [exposure("owned", "0.5", instance="si_a")])
        self.assertTrue(prints["si_a"].satisfies("keep"))
        self.assertFalse(prints["si_a"].satisfies("flatten"))
        self.assertEqual(prints["si_a"].positions, {BTC: "0.5"})

    def test_a_platform_close_order_the_venue_holds_is_closing_and_not_kept(self) -> None:
        close = intent("P-1", "accepted", reduce_only=True, origin="platform")
        prints = footprints([close], [exposure("owned", "0.5", instance="si_a")])
        self.assertEqual(prints["si_a"].closing_orders, {"P-1"})
        self.assertEqual(prints["si_a"].protective_orders, {"P-1"})
        self.assertFalse(prints["si_a"].satisfies("keep"))  # it would close the position the stop keeps
        self.assertTrue(prints["si_a"].close_pending)
        # The strategy's own stop loss is protective, not a close order of the platform.
        own = footprints([intent("O-2", "accepted", reduce_only=True)], [exposure("owned", "0.5", instance="si_a")])
        self.assertEqual(own["si_a"].closing_orders, frozenset())
        self.assertFalse(own["si_a"].close_pending)

    def test_close_pending_needs_every_position_covered_and_nothing_else_open(self) -> None:
        close = intent("P-1", "partially_filled", reduce_only=True, origin="platform")
        held = [exposure("owned", "0.5", instance="si_a")]
        self.assertTrue(footprints([close], held)["si_a"].close_pending)
        cases = {
            "a second position without a close order": ([close], held + [exposure("owned", "1", instance="si_a", instrument=ETH)]),
            "an opening order still open": ([close, intent("O-1", "accepted")], held),
            "the strategy's stop loss still open": ([close, intent("O-2", "accepted", reduce_only=True)], held),
            "a close order the venue has not accepted": ([intent("P-1", "submitting", reduce_only=True, origin="platform")], held),
            "no close order at all": ([], held),
        }
        for name, (intents, exposures) in cases.items():
            with self.subTest(name):
                self.assertFalse(footprints(intents, exposures)["si_a"].close_pending)

    def test_syncing_keeps_the_last_owner_after_an_engine_restart(self) -> None:
        prints = footprints([], [exposure("syncing", "-0.2", instance="si_a"), exposure("syncing", "1", instrument=ETH)])
        self.assertEqual(prints["si_a"].positions, {BTC: "-0.2"})
        self.assertEqual(prints[None].positions, {ETH: "1"})

    def test_platform_orders_and_unattributed_positions_belong_to_no_instance(self) -> None:
        prints = footprints([intent("P-1", "accepted", instance=None)], [exposure("unattributed", "0.3")])
        self.assertEqual(set(prints), {None})
        self.assertEqual(prints[None].instruments, {BTC})

    def test_flat_and_other_owners_positions_are_not_this_instances(self) -> None:
        prints = footprints([], [exposure("owned", "0", instance="si_a"), exposure("owned", "1", instance="si_b")])
        self.assertNotIn("si_a", prints)
        self.assertTrue(prints.get("si_a", EMPTY).empty)


USDT_KRW = "USDT-KRW.UPBIT"
BTC_KRW = "BTC-KRW.UPBIT"


FILLED_AT = "2026-11-18T07:01:00Z"
READ_AFTER = "2026-11-18T07:01:30.250Z"
READ_BEFORE = "2026-11-18T07:00:59.900Z"


def fill(side, quantity, *, instance="si_a", instrument=USDT_KRW, at=FILLED_AT):
    return {"instance_id": instance, "instrument_id": instrument, "side": side, "quantity": quantity, "ts_event": at}


class SpotHoldingsTests(unittest.TestCase):
    """EP-557: on a spot venue that reports no positions, an instance holds what its own fills bought."""

    def test_buys_minus_sells_and_a_sold_out_instance_holds_nothing(self) -> None:
        held = spot_holdings([fill("BUY", "4"), fill("SELL", "4"), fill("BUY", "4"),
                              fill("BUY", "4", instance="si_b"), fill("SELL", "4", instance="si_b")],
                             {"USDT": Decimal("8")}, READ_AFTER)
        self.assertEqual(held, {"si_a": {USDT_KRW: "4"}})

    def test_coins_already_in_the_wallet_are_not_claimed(self) -> None:
        """8 USDT in the wallet, 4 of them bought by the instance: it holds 4, the other 4 are nobody's."""
        self.assertEqual(spot_holdings([fill("BUY", "4")], {"USDT": Decimal("8"), "KRW": Decimal("9533")}, READ_AFTER),
                         {"si_a": {USDT_KRW: "4"}})

    def test_coins_gone_from_the_wallet_are_not_claimed_again(self) -> None:
        self.assertEqual(spot_holdings([fill("BUY", "4")], {"USDT": Decimal("1.5")}, READ_AFTER),
                         {"si_a": {USDT_KRW: "1.5"}})
        self.assertEqual(spot_holdings([fill("BUY", "4")], {"KRW": Decimal("9533")}, READ_AFTER), {})

    def test_an_account_read_older_than_the_buy_does_not_cap_it_away(self) -> None:
        """No coin before the buy: the read taken just before it says 0, the buy still counts."""
        self.assertEqual(spot_holdings([fill("BUY", "4")], {"KRW": Decimal("15000")}, READ_BEFORE),
                         {"si_a": {USDT_KRW: "4"}})

    def test_instances_holding_the_same_coin_share_what_is_there(self) -> None:
        held = spot_holdings([fill("BUY", "4"), fill("BUY", "4", instance="si_b", instrument="USDT-BTC.UPBIT")],
                             {"USDT": Decimal("6")}, READ_AFTER)
        self.assertEqual(held, {"si_a": {USDT_KRW: "4"}, "si_b": {"USDT-BTC.UPBIT": "2"}})

    def test_without_an_account_read_the_fills_are_claimed_as_they_are(self) -> None:
        self.assertEqual(spot_holdings([fill("BUY", "0.001", instrument=BTC_KRW)], None), {"si_a": {BTC_KRW: "0.001"}})

    def test_platform_fills_belong_to_no_instance(self) -> None:
        self.assertEqual(spot_holdings([fill("BUY", "4", instance=None)], None), {})

    def test_a_holding_is_the_instances_position_and_flatten_is_not_satisfied(self) -> None:
        prints = footprints([], [exposure("flat", "0", instrument=USDT_KRW)], {"si_a": {USDT_KRW: "4"}})
        self.assertEqual(prints["si_a"].positions, {USDT_KRW: "4"})
        self.assertTrue(prints["si_a"].satisfies("keep"))
        self.assertFalse(prints["si_a"].satisfies("flatten"))

    def test_base_currency_of_a_spot_pair(self) -> None:
        self.assertEqual(spot_base_currency("USDT-KRW.UPBIT"), "USDT")
        self.assertEqual(spot_base_currency("BTC-KRW.BITHUMB"), "BTC")


if __name__ == "__main__":
    unittest.main()
