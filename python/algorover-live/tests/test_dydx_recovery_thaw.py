"""Read-only decision for the thaw after a dYdX recovery; does not connect to the venue."""

from __future__ import annotations

from copy import deepcopy
import unittest

from algorover.trading_engine.venue_specific.dydx.recovery_thaw import evaluate_thaw
from test_dydx_recovery_preview import sample


def flat_rounds():
    """Build a flat account on top of sample: a local buy closed out by one external sell."""
    local, rounds = sample()
    external = {**rounds[0]["fills"][0], "trade_id": "external", "venue_order_id": "manual", "side": "SELL",
                "ts_event_ns": rounds[0]["fills"][0]["ts_event_ns"] + 1}
    for round_ in rounds:
        round_["positions"] = []
        round_["fills"] = [round_["fills"][0], deepcopy(external)]
        round_["fill_ids"] = ["external", "trade"]
        round_["funding"]["payments"] = [{"payment": "-0.012"}, {"payment": "0.002"}]
    return local["fingerprint"], rounds


class ThawEvaluationTests(unittest.TestCase):
    def test_flat_account_with_terminal_orders_passes_and_records_external_fill(self):
        fingerprint, rounds = flat_rounds()
        reason, diagnostics = evaluate_thaw({"trade"}, rounds, fingerprint)
        self.assertIsNone(reason)
        self.assertEqual(diagnostics["local_net_qty"], {"BTC-USD-PERP.DYDX": "0.00008"})
        self.assertEqual(diagnostics["remote_net_qty"], {"BTC-USD-PERP.DYDX": "0.00000"})
        self.assertEqual(diagnostics["external_fill_count"], 1)
        self.assertEqual(diagnostics["external_fills"][0]["trade_id"], "external")
        # Funding is recorded for diagnostics only.
        self.assertEqual(diagnostics["funding"], {"status": "recorded", "payment_count": 2, "payment_total": "-0.010"})

    def test_unknown_funding_does_not_block(self):
        fingerprint, rounds = flat_rounds()
        for round_ in rounds:
            round_["funding"] = None
        reason, diagnostics = evaluate_thaw({"trade"}, rounds, fingerprint)
        self.assertIsNone(reason)
        self.assertEqual(diagnostics["funding"], {"status": "unknown"})

    def test_blocking_conditions(self):
        cases = {
            "account_not_flat": lambda rounds: rounds[1].update(positions=[{"market": "BTC-USD"}]),
            "positions_unknown": lambda rounds: rounds[2].update(positions=None),
            "open_orders": lambda rounds: rounds[0]["orders"][0].update(status="OPEN"),
            "fills_changed": lambda rounds: rounds[2].update(fill_ids=["external", "new", "trade"]),
            "indexer_unverified": lambda rounds: rounds[2].update(indexer_height=rounds[1]["indexer_height"]),
        }
        for expected, mutate in cases.items():
            with self.subTest(expected=expected):
                fingerprint, rounds = flat_rounds()
                mutate(rounds)
                self.assertEqual(evaluate_thaw({"trade"}, rounds, fingerprint)[0], expected)

    def test_best_effort_cancel_must_be_past_good_til_block(self):
        fingerprint, rounds = flat_rounds()
        for round_ in rounds:
            round_["orders"][0].update(status="BEST_EFFORT_CANCELED", good_til_block=round_["indexer_height"])
        self.assertEqual(evaluate_thaw({"trade"}, rounds, fingerprint)[0], "open_orders")
        for round_ in rounds:
            round_["orders"][0]["good_til_block"] = 140
        self.assertIsNone(evaluate_thaw({"trade"}, rounds, fingerprint)[0])

    def test_other_account_is_rejected(self):
        _, rounds = flat_rounds()
        self.assertEqual(evaluate_thaw({"trade"}, rounds, "0" * 64)[0], "account_identity_mismatch")


if __name__ == "__main__":
    unittest.main()
