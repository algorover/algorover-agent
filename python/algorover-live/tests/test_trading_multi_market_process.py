"""End-to-end: one strategy on several markets of one venue, on the real engine process.

The same harness as ``test_trading_engine_process`` (real journal, controller, protocol
endpoint, Nautilus node and intent gateway; simulated venue), with ``BasketStrategy`` on
BTCUSDT-PERP and ETHUSDT-PERP. It covers what a single-market run cannot show: every leg is
owned by the instance, a crash recovers every leg without a second entry, stop-and-flatten
closes every leg, a failed leg leaves the others alone, and a manual position on a market the
strategy only reads is refused at start.
"""

from __future__ import annotations

from decimal import Decimal
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from support.sim_venue import INSTRUMENT_ID, SECOND_INSTRUMENT_ID
from test_trading_engine_process import EngineHarness

BASKET = {"strategy_path": "support.sim_strategies:BasketStrategy", "config_path": "support.sim_strategies:BasketConfig",
          "instruments": [INSTRUMENT_ID, SECOND_INSTRUMENT_ID]}
BOTH = (INSTRUMENT_ID, SECOND_INSTRUMENT_ID)


class MultiMarketProcessTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        run = root / "run"
        run.mkdir()
        patcher = patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(run), "ALGOROVER_HOME": str(root)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.harness = EngineHarness(root)
        self.addCleanup(self._stop)

    def _stop(self) -> None:
        process = self.harness.process
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(10)

    def _owned(self, instrument_id: str, quantity: str) -> bool:
        exposure = self.harness.exposure(instrument_id) or {}
        return exposure.get("state") == "owned" and Decimal(exposure["position_qty"]) == Decimal(quantity)

    def _running_basket(self, **arguments) -> str:
        h = self.harness
        h.start()
        instance_id = h.deploy(**{**BASKET, **arguments})
        h.wait_actual(instance_id, "running")
        h.wait(lambda: all(self._owned(value, "0.010") for value in BOTH), 20, "both legs owned")
        return instance_id

    def test_both_legs_are_owned_recovered_after_a_crash_and_flattened(self) -> None:
        h = self.harness
        instance_id = self._running_basket()
        self.assertEqual(h.instance(instance_id)["instruments"], sorted(BOTH))
        self.assertEqual(sorted(o["instrument_id"] for o in h.venue_orders()), sorted(BOTH))
        h.wait(lambda: len(h.request("market.view")["positions"]) == 2, 20, "both positions in the money view")
        positions = h.request("market.view")["positions"]
        self.assertEqual({(p["instrument_id"], p["instance_id"], p["side"]) for p in positions},
                         {(value, instance_id, "LONG") for value in BOTH})
        self.assertEqual({fill["instrument_id"] for fill in h.request("fills.list")["items"]}, set(BOTH))

        # SIGKILL: the restart claims both legs again and enters neither a second time.
        h.kill()
        h.start()
        h.wait(lambda: len(h.observed("on_start")) >= 2, 45, "second on_start")
        h.wait_actual(instance_id, "running")
        second = h.observed("on_start")[1]
        self.assertTrue(second["context"]["resumed"])
        self.assertEqual({value: len(second["positions"][value]) for value in BOTH}, {value: 1 for value in BOTH})
        self.assertEqual(len(h.venue_orders()), 2)

        # Stop and flatten: one reduce-only close per leg, both exposures flat.
        h.request("instance.set_desired", instance_id=instance_id, desired="stopped", stop_policy="flatten")
        h.wait_actual(instance_id, "stopped", "flattened", timeout=60)
        closing = [o for o in h.venue_orders() if o["reduce_only"]]
        self.assertEqual(sorted(o["instrument_id"] for o in closing), sorted(BOTH))
        for value in BOTH:
            self.assertEqual(h.venue_position(value), Decimal("0"), value)
        h.wait(lambda: all((h.exposure(value) or {}).get("state") == "flat" for value in BOTH), 20, "flat exposures")
        realized = h.request("market.view")["realized_pnl"]
        self.assertTrue(realized)
        self.assertEqual({item["instance_id"] for item in realized}, {instance_id})
        self.assertEqual(h.drain(), 0)

    def test_stop_and_keep_leaves_both_positions(self) -> None:
        h = self.harness
        instance_id = self._running_basket()
        h.request("instance.set_desired", instance_id=instance_id, desired="stopped", stop_policy="keep")
        h.wait_actual(instance_id, "stopped", "kept")
        for value in BOTH:
            self.assertEqual(h.venue_position(value), Decimal("0.010"), value)
        h.request("instance.set_desired", instance_id=instance_id, desired="running")
        h.wait_actual(instance_id, "running")
        self.assertEqual(len(h.venue_orders()), 2)  # resumed on its own positions, no new entry

    def test_a_rejected_leg_leaves_the_other_leg_and_the_instance_running(self) -> None:
        h = self.harness
        with h.venue.edit() as state:
            state["on_submit_for"] = {SECOND_INSTRUMENT_ID: "reject"}
        h.start()
        instance_id = h.deploy(**BASKET)
        h.wait_actual(instance_id, "running")
        h.wait(lambda: self._owned(INSTRUMENT_ID, "0.010"), 20, "the accepted leg")
        h.wait(lambda: any(i["state"] == "rejected" for i in h.request("orders.list")["items"]), 20, "the rejected leg")
        self.assertEqual(h.venue_position(SECOND_INSTRUMENT_ID), Decimal("0"))
        self.assertEqual(h.actual(instance_id)[0], "running")
        # The strategy can still trade either market afterwards.
        with h.venue.edit() as state:
            state["on_submit_for"] = {}
        h.order(SECOND_INSTRUMENT_ID, "BUY", "0.020")
        h.wait(lambda: self._owned(SECOND_INSTRUMENT_ID, "0.020"), 20, "the second leg after the venue accepts it")

    def test_a_manual_position_on_any_market_of_the_strategy_blocks_the_start(self) -> None:
        h = self.harness
        h.venue.set_position("0.5", SECOND_INSTRUMENT_ID)
        h.start()
        instance_id = h.deploy(**BASKET)
        h.wait_actual(instance_id, "failed", "exposure_unattributed")
        self.assertEqual(h.exposure(SECOND_INSTRUMENT_ID)["state"], "unattributed")
        self.assertEqual(h.venue_position(INSTRUMENT_ID), Decimal("0"))  # nothing was entered
        self.assertEqual(h.venue_position(SECOND_INSTRUMENT_ID), Decimal("0.5"))  # and nothing was closed

    def test_manual_halt_stops_openings_on_every_market(self) -> None:
        h = self.harness
        instance_id = self._running_basket()
        h.request("instance.halt", instance_id=instance_id)
        h.wait(lambda: h.instance(instance_id)["risk"]["mode"] == "halted", 20, "halted")
        h.order(SECOND_INSTRUMENT_ID, "BUY", "0.010")
        h.wait(lambda: h.observed("denied"), 20, "the denied opening")
        self.assertEqual(h.observed("denied")[0]["reason"], "manual_halt")
        self.assertEqual(h.venue_position(SECOND_INSTRUMENT_ID), Decimal("0.010"))

    def test_a_signal_market_takes_no_orders_and_is_left_alone_by_stop_and_flatten(self) -> None:
        """The strategy trades BTC and only reads ETH (declared): its order on ETH is denied, and a
        position opened by hand on ETH while it runs is neither closed nor cancelled by its stop."""
        h = self.harness
        h.start()
        instance_id = h.deploy(**BASKET, parameters={"instrument_ids": [INSTRUMENT_ID], "signal_instrument_id": SECOND_INSTRUMENT_ID},
                               multi_market={"signal_instruments": [SECOND_INSTRUMENT_ID], "opening_requires": "all_markets"})
        h.wait_actual(instance_id, "running")
        h.wait(lambda: self._owned(INSTRUMENT_ID, "0.010"), 20, "the traded leg")
        self.assertEqual(h.instance(instance_id)["signal_instruments"], [SECOND_INSTRUMENT_ID])
        h.order(SECOND_INSTRUMENT_ID, "BUY", "0.010")
        h.wait(lambda: h.observed("denied"), 20, "the denied order on the signal market")
        self.assertEqual((h.observed("denied")[0]["instrument_id"], h.observed("denied")[0]["reason"]),
                         (SECOND_INSTRUMENT_ID, "signal_instrument_order"))
        self.assertEqual(h.venue_position(SECOND_INSTRUMENT_ID), Decimal("0"))

        h.venue.set_position("0.5", SECOND_INSTRUMENT_ID)   # the user's own trade on the signal market
        manual_order = h.venue.place_external("SELL", "0.5", "3500.0", SECOND_INSTRUMENT_ID)
        h.wait(lambda: (h.exposure(SECOND_INSTRUMENT_ID) or {}).get("state") == "unattributed", 30, "the outside position seen")
        h.request("instance.set_desired", instance_id=instance_id, desired="stopped", stop_policy="flatten")
        h.wait(lambda: h.venue_position(INSTRUMENT_ID) == Decimal("0"), 60, "the traded leg closed")
        h.wait(lambda: h.actual(instance_id)[0] == "stopped", 60, "the instance stopped")
        self.assertEqual(h.venue_position(SECOND_INSTRUMENT_ID), Decimal("0.5"))
        self.assertEqual(h.venue.read()["orders"][manual_order]["status"], "ACCEPTED")
        self.assertEqual([o["instrument_id"] for o in h.venue_orders() if o["reduce_only"]], [INSTRUMENT_ID])


if __name__ == "__main__":
    unittest.main()
