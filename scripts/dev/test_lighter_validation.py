"""Safety boundary tests for the validation script; no network, accounts or real orders are used."""

from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest

from lighter_validation import account_snapshot, assert_clean, bounded_quantity, cleanup_quantity, compare_runs, fill_window_evidence, main, parser, recovered_order_matches, safe_failure


class ValidationTests(unittest.TestCase):
    def test_demo_defaults_to_read_only(self) -> None:
        args = parser().parse_args(["demo", "--credentials-file", "unused.env"])
        self.assertFalse(args.execute_demo)
        self.assertEqual(args.max_notional, Decimal("20"))

    def test_snapshot_drops_account_and_zero_positions(self) -> None:
        snapshot = account_snapshot({"account_index": "secret", "l1_address": "secret",
                                     "positions": [{"market_id": 1, "position": "0", "sign": -1}],
                                     "total_order_count": 0, "pending_order_count": 0})
        self.assertEqual(snapshot, {"positions": {}, "orders": 0, "pending": 0})
        assert_clean(snapshot)

    def test_existing_orders_pending_or_position_abort(self) -> None:
        for change in ({"positions": {"1": "-0.001"}}, {"orders": 1}, {"pending": 1}):
            with self.subTest(change=change), self.assertRaisesRegex(RuntimeError, "ACCOUNT_NOT_FLAT"):
                assert_clean({"positions": {}, "orders": 0, "pending": 0} | change)

    def test_snapshot_preserves_short_sign(self) -> None:
        snapshot = account_snapshot({"positions": [{"market_id": 1, "position": "0.01", "sign": -1}],
                                     "total_order_count": 0, "pending_order_count": 0})
        self.assertEqual(snapshot["positions"], {"1": "-0.01"})

    def test_ambiguous_position_sign_fails_closed(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "ACCOUNT_POSITION_INVALID"):
            account_snapshot({"positions": [{"market_id": 1, "position": "0.01", "sign": 0}],
                              "total_order_count": 0, "pending_order_count": 0})

    def test_demo_budget_and_wait_are_hard_bounded(self) -> None:
        for option, value in (("--max-notional", "101"), ("--max-notional", "NaN"),
                              ("--order-timeout", "121"), ("--order-timeout", "NaN")):
            with self.subTest(option=option, value=value), self.assertRaises(SystemExit):
                main(["demo", "--credentials-file", "unused.env", option, value])

    def test_quantity_ceil_and_slippage_are_within_cap(self) -> None:
        quantity = bounded_quantity(price=Decimal("100000"), minimum=Decimal("0.00007"),
                                    min_notional=Decimal("10"), increment=Decimal("0.00001"), budget=Decimal("20"))
        self.assertEqual(quantity, Decimal("0.00011"))
        self.assertLessEqual(quantity * Decimal("100000") * Decimal("1.005"), Decimal("20"))

    def test_quantity_refuses_insufficient_budget_and_nonfinite(self) -> None:
        for budget in (Decimal("10"), Decimal("NaN"), Decimal("Infinity"), Decimal("-1")):
            with self.subTest(budget=budget), self.assertRaises(ValueError):
                bounded_quantity(price=Decimal("100000"), minimum=Decimal("0.00007"),
                                 min_notional=Decimal("10"), increment=Decimal("0.00001"), budget=budget)

    def test_failure_does_not_expose_native_details(self) -> None:
        for text in ("https://venue.invalid/?auth=secret", "ACCOUNT_123456", "token secret"):
            self.assertEqual(safe_failure(RuntimeError(text)), "RuntimeError")
        self.assertEqual(safe_failure(RuntimeError("TESTNET_ONLY")), "TESTNET_ONLY")

    def test_cleanup_closes_only_confirmed_partial_remainder(self) -> None:
        # Opened 0.001 and the close filled 0.0006; the remainder allows exactly one reduce-only order of 0.0004.
        state = {"positions": {"1": "0.0004"}, "orders": 0, "pending": 0}
        self.assertEqual(cleanup_quantity(state, state, market_id="1", confirmed_remaining=Decimal("0.0004"),
                                         cached_remaining=Decimal("0.0004"), all_terminal=True), Decimal("0.0004"))

    def test_cleanup_refuses_unknown_order_foreign_position_and_unstable_snapshot(self) -> None:
        state = {"positions": {"1": "0.0004"}, "orders": 0, "pending": 0}
        cases = [
            (state, state, False, Decimal("0.0004"), Decimal("0.0004")),
            (state, state | {"orders": 1}, True, Decimal("0.0004"), Decimal("0.0004")),
            (state, state | {"positions": {"2": "0.0004"}}, True, Decimal("0.0004"), Decimal("0.0004")),
            (state, state, True, Decimal("0.0003"), Decimal("0.0004")),
            (state, state, True, Decimal("0.0004"), Decimal("0.0003")),
        ]
        for first, second, terminal, confirmed, cached in cases:
            with self.subTest(second=second, terminal=terminal), self.assertRaises(RuntimeError):
                cleanup_quantity(first, second, market_id="1", confirmed_remaining=confirmed,
                                 cached_remaining=cached, all_terminal=terminal)

    def test_cleanup_rejects_short_or_unrelated_stable_positions(self) -> None:
        for positions in ({"1": "-0.0004"}, {"1": "0.0004", "2": "0.1"}):
            state = {"positions": positions, "orders": 0, "pending": 0}
            with self.subTest(positions=positions), self.assertRaises(RuntimeError):
                cleanup_quantity(state, state, market_id="1", confirmed_remaining=Decimal("0.0004"),
                                 cached_remaining=Decimal("0.0004"), all_terminal=True)

    def test_cleanup_flat_requires_zero_local_remaining(self) -> None:
        state = {"positions": {}, "orders": 0, "pending": 0}
        self.assertEqual(cleanup_quantity(state, state, market_id="1", confirmed_remaining=Decimal(0),
                                         cached_remaining=Decimal(0), all_terminal=True), Decimal(0))
        with self.assertRaises(RuntimeError):
            cleanup_quantity(state, state, market_id="1", confirmed_remaining=Decimal("0.1"),
                             cached_remaining=Decimal("0.1"), all_terminal=True)

    def test_recovery_requires_unique_fills_correct_direction_and_quantity(self) -> None:
        expected = {"side": "BUY", "filled_quantity": "0.002"}
        report = {"side": "BUY", "filled_quantity": "0.002", "status": "FILLED"}
        fills = [{"side": "BUY", "quantity": "0.001", "trade_id": str(number)} for number in (1, 2)]
        self.assertTrue(recovered_order_matches(expected, report, fills))
        self.assertFalse(recovered_order_matches(expected, report, [fills[0], fills[0]]))
        self.assertFalse(recovered_order_matches(expected, report | {"status": "ACCEPTED"}, fills))
        self.assertFalse(recovered_order_matches(expected, report, [fills[0]]))
        self.assertFalse(recovered_order_matches(expected, report, [fill | {"side": "SELL"} for fill in fills]))

    def test_recovery_window_includes_both_boundaries(self) -> None:
        evidence = fill_window_evidence([100, 150, 200], start_ns=100, end_ns=200)
        self.assertEqual(evidence["window"], {"start_ns": 100, "end_ns": 200})
        self.assertEqual(evidence["out_of_window_count"], 0)
        self.assertEqual([row["ts_event_ns"] for row in evidence["fill_timestamps"]], [100, 150, 200])
        self.assertTrue(all(row["in_window"] for row in evidence["fill_timestamps"]))

    def test_recovery_window_records_every_outside_fill(self) -> None:
        evidence = fill_window_evidence([99, 100, 200, 201], start_ns=100, end_ns=200)
        self.assertEqual(evidence["out_of_window_count"], 2)
        self.assertEqual([row["in_window"] for row in evidence["fill_timestamps"]], [False, True, True, False])
        self.assertEqual(fill_window_evidence([], start_ns=100, end_ns=200)["out_of_window_count"], 0)
        with self.assertRaises(ValueError):
            fill_window_evidence([], start_ns=201, end_ns=200)

    def test_run_comparison_detects_economic_difference(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            first, second = Path(directory) / "first", Path(directory) / "second"
            for path, identity in ((first, "one"), (second, "two")):
                path.mkdir()
                (path / "run.json").write_text(json.dumps({key: {} for key in
                    ("metrics", "period", "venues", "markets")}))
                for name in ("timeseries.json", "market_timeseries.json"):
                    (path / name).write_text("[]")
                for name in ("fills.csv", "positions.csv"):
                    (path / name).write_text(f"order_id,instrument_id,quantity\n{identity},BTC-PERP.LIGHTER,1\n")
            self.assertTrue(all(compare_runs(first, second).values()))
            (second / "fills.csv").write_text("order_id,instrument_id,quantity\ntwo,BTC-PERP.LIGHTER,2\n")
            self.assertFalse(compare_runs(first, second)["fills.csv"])


if __name__ == "__main__":
    unittest.main()
