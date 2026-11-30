"""Strategy source requirements against measured venue submit boundaries."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from algorover.venues.capabilities import combined_order_requirements, venue_gaps
from algorover.strategies.execution_requirements import execution_requirements, package_execution_requirements


BRACKET = """
order_list = self.order_factory.bracket(
    instrument_id=self.config.instrument_id,
    order_side=side,
    quantity=quantity,
    tp_price=target,
    sl_trigger_price=stop,
)
self.submit_order_list(order_list)
"""

STOP_AND_MODIFY = """
stop_order = self.order_factory.stop_market(
    instrument_id=self.config.instrument_id,
    order_side=side,
    quantity=quantity,
    trigger_price=stop,
    reduce_only=True,
)
self.submit_order(stop_order)
self.modify_order(stop_order, trigger_price=stop)
"""

MARKET_ONLY = """
order = self.order_factory.market(instrument_id=self.config.instrument_id, order_side=side, quantity=quantity)
self.submit_order(order)
"""

COMPARE_ONLY = """
if order.order_type == OrderType.STOP_MARKET:
    return
if order.time_in_force == TimeInForce.GTD:
    return
"""

GTD_WITH_CONTROLS = """
entry = self.order_factory.limit(
    instrument_id=self.config.instrument_id,
    order_side=side,
    quantity=quantity,
    price=limit_price,
    time_in_force=TimeInForce.GTD,
    post_only=True,
)
resting = self.order_factory.limit(
    instrument_id=self.config.instrument_id,
    order_side=side,
    quantity=quantity,
    price=limit_price,
    time_in_force=TimeInForce.GTC,
)
immediate = self.order_factory.market(
    instrument_id=self.config.instrument_id,
    order_side=side,
    quantity=quantity,
    time_in_force=TimeInForce.IOC,
)
"""


def _record(requirements: dict) -> dict:
    return {
        "venues": [{"account_type": "MARGIN", "oms_type": "NETTING"}],
        "markets": [{"instrument_id": "X.BITGET", "bar_type": "X.BITGET-1-HOUR-LAST-EXTERNAL"}],
        "execution_requirements": requirements,
    }


def _cash_record(venue: str, requirements: dict) -> dict:
    return {
        "venues": [{"account_type": "CASH", "oms_type": "NETTING"}],
        "markets": [{"instrument_id": f"BTC-KRW.{venue}", "bar_type": f"BTC-KRW.{venue}-1-MINUTE-LAST-INTERNAL"}],
        "execution_requirements": requirements,
    }


class ExecutionRequirementTests(unittest.TestCase):
    def test_kalshi_combination_is_bound_to_one_limit_order(self) -> None:
        # When GTC and reduce-only belong to different orders, to dynamic arguments or to a market order,
        # they must not be joined into the restricted combination.
        denied = 'self.order_factory.limit(reduce_only=True, post_only=True)'
        for suffix in ('', ', time_in_force=TimeInForce.GTC'):
            source = denied[:-1] + suffix + ')'
            found = execution_requirements(source)
            self.assertEqual(found["order_combinations"], ["LIMIT:GTC:REDUCE_ONLY", "REDUCE_ONLY"])
            for mode in ("demo", "live"):
                hits = venue_gaps("KALSHI", mode, _record(found))
                self.assertEqual([h.capability for h in hits], ["order_combination"])
            self.assertEqual(venue_gaps("OKX", "demo", _record(found)), [])
        for source in (
            'self.order_factory.limit(); self.order_factory.market(reduce_only=True)',
            'self.order_factory.limit(reduce_only=False)',
            'self.order_factory.limit(reduce_only=flag)',
            'self.order_factory.limit(reduce_only=True, time_in_force=tif)',
            'self.order_factory.limit(reduce_only=True, **kwargs)',
            'self.order_factory.limit(reduce_only=True, time_in_force=TimeInForce.IOC)',
            'self.order_factory.limit(reduce_only=True, time_in_force=TimeInForce.FOK)',
        ):
            self.assertNotIn("LIMIT:GTC:REDUCE_ONLY", execution_requirements(source).get("order_combinations", []))
            self.assertEqual(venue_gaps("KALSHI", "demo", _record(execution_requirements(source))), [])

    def test_positional_limit_arguments_match_keyword_admission(self) -> None:
        # The fifth argument is the time in force and the eighth is reduce_only; the mixed form and the
        # all-positional form should be equivalent.
        for tif in ("IOC", "FOK", "GTC"):
            for source in (
                f'self.order_factory.limit(i, side, qty, price, TimeInForce.{tif}, reduce_only=True)',
                f'self.order_factory.limit(i, side, qty, price, TimeInForce.{tif}, None, False, True)',
            ):
                with self.subTest(source=source):
                    found = execution_requirements(source)
                    self.assertEqual(found["time_in_forces"], [tif])
                    hits = venue_gaps("KALSHI", "demo", _record(found))
                    self.assertEqual([hit.capability for hit in hits],
                                     ["order_combination"] if tif == "GTC" else [])
                    if tif == "GTC":
                        self.assertEqual(found["order_combinations"], ["LIMIT:GTC:REDUCE_ONLY", "REDUCE_ONLY"])

    def test_unknown_or_non_reducing_positional_limit_is_not_assumed_gtc(self) -> None:
        for source in (
            'self.order_factory.limit(i, side, qty, price, tif, reduce_only=True)',
            'self.order_factory.limit(i, side, qty, price, *args, reduce_only=True)',
            'self.order_factory.limit(*args, reduce_only=True)',
            'self.order_factory.limit(i, side, qty, price, TimeInForce.GTC, None, True, False)',
            'self.order_factory.limit(i, side, qty, price, TimeInForce.GTC, None, True, flag)',
            'self.order_factory.limit(i, side, qty, price, TimeInForce.GTC, reduce_only=True, **kwargs)',
        ):
            with self.subTest(source=source):
                self.assertNotIn("LIMIT:GTC:REDUCE_ONLY",
                                 execution_requirements(source).get("order_combinations", []))

    def test_spot_wallet_venues_refuse_market_buy_but_upbit_accepts_reduce_only_sell(self) -> None:
        """UPBIT maps a reduce-only spot sell to an ordinary sell; market buys remain refused."""
        refused = {
            'self.order_factory.market(instrument_id=i, order_side=OrderSide.BUY, quantity=q)': ["MARKET:BUY"],
            'self.order_factory.market(i, OrderSide.BUY, q)': ["MARKET:BUY"],
            'self.order_factory.limit(i, OrderSide.SELL, q, p, post_only=True, reduce_only=True)': [
                "LIMIT:GTC:REDUCE_ONLY", "REDUCE_ONLY"],
            'self.order_factory.limit(i, OrderSide.SELL, q, p, TimeInForce.IOC, None, False, True)': ["REDUCE_ONLY"],
            'self.order_factory.market(i, OrderSide.SELL, q, TimeInForce.GTC, True)': ["REDUCE_ONLY"],
        }
        for source, combinations in refused.items():
            with self.subTest(source=source):
                found = execution_requirements(source)
                self.assertEqual(found["order_combinations"], combinations)
                for venue in ("UPBIT", "BITHUMB"):
                    hits = venue_gaps(venue, "live", _cash_record(venue, found))
                    if "MARKET:BUY" in combinations:
                        self.assertTrue(hits)
                        self.assertEqual({hit.capability for hit in hits}, {"order_combination"})
                    elif venue == "UPBIT":
                        self.assertEqual(hits, [])
                    else:
                        self.assertTrue(hits)
                        self.assertEqual({hit.capability for hit in hits}, {"order_combination"})
                self.assertEqual(venue_gaps("OKX", "live", _record(found)), [])
        hit = venue_gaps("UPBIT", "live", _cash_record("UPBIT", execution_requirements(
            'self.order_factory.market(i, OrderSide.BUY, q)')))[0]
        self.assertEqual(hit.parameters, {"venue": "UPBIT", "capability": "order_combination",
                                          "order_type": "MARKET", "order_side": "BUY"})
        self.assertIn("market buy", hit.message)

    def test_spot_wallet_venues_keep_limit_orders_and_market_sells(self) -> None:
        for source in (
            'self.order_factory.limit(i, OrderSide.BUY, q, p)',
            'self.order_factory.limit(i, OrderSide.SELL, q, p, post_only=True)',
            'self.order_factory.market(i, OrderSide.SELL, q)',
            'self.order_factory.market(instrument_id=i, order_side=side, quantity=q)',
            'self.order_factory.market(i, OrderSide.SELL, q, reduce_only=flag)',
            'self.order_factory.market(*args, order_side=OrderSide.BUY)',
            'self.order_factory.market(order_side=OrderSide.BUY, **kwargs)',
            'if order.side == OrderSide.BUY and order.is_reduce_only: pass',
        ):
            with self.subTest(source=source):
                found = execution_requirements(source)
                self.assertNotIn("order_combinations", found)
                self.assertEqual(venue_gaps("UPBIT", "live", _cash_record("UPBIT", found)), [])

    def test_package_combination_survives_aggregation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "strategy.py").write_text('self.order_factory.limit(reduce_only=True)')
            found = package_execution_requirements(root)
            self.assertEqual(found["order_combinations"], ["LIMIT:GTC:REDUCE_ONLY", "REDUCE_ONLY"])

    def test_bracket_defaults_to_market_limit_and_stop_market(self) -> None:
        found = execution_requirements(BRACKET)
        self.assertEqual(found["order_types"], ["LIMIT", "MARKET", "STOP_MARKET"])
        self.assertEqual(found["operations"], ["order_list"])
        self.assertEqual(found["time_in_forces"], [])

    def test_an_explicit_stop_limit_replaces_the_bracket_default(self) -> None:
        source = BRACKET.replace(
            "sl_trigger_price=stop,",
            "sl_order_type=OrderType.STOP_LIMIT,\n    sl_trigger_price=stop,",
        )
        self.assertEqual(
            execution_requirements(source)["order_types"],
            ["LIMIT", "MARKET", "STOP_LIMIT"],
        )

    def test_a_stop_market_call_and_modify_are_requirements_and_a_comparison_is_not(self) -> None:
        found = execution_requirements(STOP_AND_MODIFY)
        self.assertEqual(found["order_types"], ["STOP_MARKET"])
        self.assertEqual(found["operations"], ["modify"])
        self.assertEqual(found["time_in_forces"], [])
        self.assertEqual(execution_requirements(COMPARE_ONLY), {
            "order_types": [], "operations": [], "time_in_forces": [],
        })
        self.assertEqual(execution_requirements(MARKET_ONLY)["order_types"], ["MARKET"])

    def test_package_scan_skips_tests(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "strategy.py").write_text(MARKET_ONLY, encoding="utf-8")
            tests = root / "tests"
            tests.mkdir()
            (tests / "test_strategy.py").write_text(STOP_AND_MODIFY, encoding="utf-8")
            self.assertEqual(
                package_execution_requirements(root),
                {"order_types": ["MARKET"], "operations": [], "time_in_forces": []},
            )

    def test_the_representative_strategies_run_on_bitget(self) -> None:
        root = Path(__file__).resolve().parents[4] / "strategies" / "strategies"
        if not root.is_dir():
            self.skipTest("strategy packages are not checked out beside strategy-agent")
        names = (
            "dynamic_support_resistance_sma_crossover",
            "adaptive_fvg_ma_resistance",
            "adx_efi_50_moving_average_channel_pullback",
            "multi_step_atr_dynamic_profit_taking",
        )
        for name in names:
            source = package_execution_requirements(root / name)
            self.assertIsNotNone(source, name)
            order_types, operations, time_in_forces = combined_order_requirements((), source)
            hits = venue_gaps("BITGET", "demo", _record(source), required_order_types=order_types,
                              required_operations=operations, required_time_in_forces=time_in_forces)
            self.assertEqual(hits, [], name)
            binance = {
                "venues": [{"account_type": "USDT_FUTURES", "oms_type": "NETTING"}],
                "markets": [{"instrument_id": "BTCUSDT-PERP.BINANCE",
                             "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"}],
            }
            self.assertEqual(
                venue_gaps("BINANCE", "demo", binance, required_order_types=order_types,
                           required_operations=operations, required_time_in_forces=time_in_forces),
                [],
                name,
            )

    def test_gtd_on_an_order_factory_call_is_recorded_and_a_comparison_is_not(self) -> None:
        found = execution_requirements(GTD_WITH_CONTROLS)
        self.assertEqual(found["order_types"], ["LIMIT", "MARKET"])
        self.assertEqual(found["time_in_forces"], ["GTC", "GTD", "IOC"])
        self.assertEqual(execution_requirements(COMPARE_ONLY)["time_in_forces"], [])

    def test_hyperliquid_rejects_gtd_before_submit_and_accepts_gtc_and_ioc(self) -> None:
        """The installed client denies GTD inside _submit_order. GTC and IOC pass that gate."""
        _order_types, _operations, time_in_forces = combined_order_requirements(
            (), execution_requirements(GTD_WITH_CONTROLS))
        hyperliquid = {
            "venues": [{"account_type": "MARGIN", "oms_type": "NETTING"}],
            "markets": [{"instrument_id": "BTC-USD-PERP.HYPERLIQUID",
                         "bar_type": "BTC-USD-PERP.HYPERLIQUID-1-HOUR-LAST-EXTERNAL"}],
        }
        hits = venue_gaps(
            "HYPERLIQUID", "demo", hyperliquid, required_time_in_forces=time_in_forces,
        )
        self.assertEqual(
            [(hit.capability, hit.parameters["time_in_force"]) for hit in hits],
            [("time_in_force", "GTD")],
        )
        self.assertIn("rejects GTD before sending the order", hits[0].message)
        self.assertEqual(venue_gaps(
            "HYPERLIQUID", "live", hyperliquid, required_time_in_forces=("GTC", "IOC"),
        ), [])
        binance = {
            "venues": [{"account_type": "USDT_FUTURES", "oms_type": "NETTING"}],
            "markets": [{"instrument_id": "BTCUSDT-PERP.BINANCE",
                         "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"}],
        }
        self.assertEqual(venue_gaps(
            "BINANCE", "demo", binance, required_time_in_forces=time_in_forces,
        ), [])

    def test_btc_retest_contrarian_short_depends_on_gtd(self) -> None:
        root = Path(__file__).resolve().parents[4] / "strategies" / "strategies"
        package = root / "btc_retest_contrarian_short"
        if not package.is_dir():
            self.skipTest("strategy package is not checked out beside strategy-agent")
        source = package_execution_requirements(package)
        self.assertIsNotNone(source)
        self.assertIn("GTD", source["time_in_forces"])
        self.assertIn("GTC", source["time_in_forces"])
        _order_types, _operations, time_in_forces = combined_order_requirements((), source)
        hyperliquid = {
            "venues": [{"account_type": "MARGIN", "oms_type": "NETTING"}],
            "markets": [{"instrument_id": "BTC-USD-PERP.HYPERLIQUID",
                         "bar_type": "BTC-USD-PERP.HYPERLIQUID-1-HOUR-LAST-EXTERNAL"}],
        }
        hits = [
            hit for hit in venue_gaps(
                "HYPERLIQUID", "demo", hyperliquid, required_time_in_forces=time_in_forces,
            )
            if hit.capability == "time_in_force"
        ]
        self.assertEqual([hit.parameters["time_in_force"] for hit in hits], ["GTD"])


if __name__ == "__main__":
    unittest.main()
