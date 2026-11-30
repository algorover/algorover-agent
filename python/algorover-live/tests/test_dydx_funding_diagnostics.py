"""Funding sampling only diagnoses the visible payment records; it cannot infer on-chain settlement or trading permission."""

from copy import deepcopy
import unittest

from algorover.trading_engine.venue_specific.dydx.funding_diagnostics import compare_funding_history
from test_dydx_recovery_preview import sample


def payment():
    return {"subaccount_number": 0, "created_at": "2026-10-31T00:00:00Z", "created_at_height": 100,
            "perpetual_id": 0, "ticker": "BTC-USD", "oracle_price": "100", "size": "1",
            "side": "LONG", "rate": "0.0001", "payment": "-0.01", "funding_index": "0.01"}


class FundingDiagnosticTests(unittest.TestCase):
    def test_stable_history_is_readonly_and_repeatable(self):
        _, rounds = sample()
        for row in rounds:
            row["funding"]["payments"] = [payment()]
            row["funding"]["total_results"] = 1
        before = deepcopy(rounds)
        expected = {"added": 0, "removed": 0, "changed": 0, "possibly_late": 0}
        self.assertEqual(compare_funding_history(rounds), expected)
        self.assertEqual(compare_funding_history(rounds), expected)
        self.assertEqual(rounds, before)

    def test_late_appearance_removal_and_changed_payment(self):
        _, rounds = sample()
        rounds[1]["funding"]["payments"] = [payment()]
        rounds[1]["funding"]["total_results"] = 1
        rounds[2]["funding"] = deepcopy(rounds[1]["funding"])
        self.assertEqual(compare_funding_history(rounds),
                         {"added": 1, "removed": 0, "changed": 0, "possibly_late": 1})
        rounds[2]["funding"]["payments"][0]["payment"] = "-0.02"
        self.assertEqual(compare_funding_history(rounds)["changed"], 1)
        rounds[2]["funding"]["payments"] = []
        rounds[2]["funding"]["total_results"] = 0
        self.assertEqual(compare_funding_history(rounds)["removed"], 1)

    def test_invalid_incomplete_and_duplicate_rows_are_not_evidence(self):
        for failure in ("missing", "duplicate", "identity", "future", "age", "bad_number", "total"):
            _, rounds = sample()
            row = rounds[1]["funding"]
            row["payments"], row["total_results"] = [payment()], 1
            if failure == "missing": del row["payments"][0]["payment"]
            if failure == "duplicate": row["payments"].append(deepcopy(row["payments"][0])); row["total_results"] = 2
            if failure == "identity": row["subaccount_number"] = 1
            if failure == "future": row["payments"][0]["created_at_height"] = 999
            if failure == "age": row["response_age_seconds"] = 6
            if failure == "bad_number": row["payments"][0]["payment"] = "NaN"
            if failure == "total": row["total_results"] = 2
            with self.subTest(failure=failure):
                self.assertIsNone(compare_funding_history(rounds))


if __name__ == "__main__":
    unittest.main()
