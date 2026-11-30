from __future__ import annotations

import unittest

from algorover.venues.environment import (
    apply_strategy_venue_constraints, client_order_id_limit, hyphens_allowed_in_client_order_ids,
    longest_client_order_id,
)


class OkxStrategyConstraintsTests(unittest.TestCase):
    def test_okx_disables_hyphens_in_client_order_ids(self) -> None:
        record = {
            "strategy": {"parameters": {"use_hyphens_in_client_order_ids": True}},
            "venues": [{"adapter": "OKX"}],
        }

        apply_strategy_venue_constraints(record)

        self.assertFalse(record["strategy"]["parameters"]["use_hyphens_in_client_order_ids"])

    def test_other_venues_preserve_client_order_id_format(self) -> None:
        record = {
            "strategy": {"parameters": {"use_hyphens_in_client_order_ids": True}},
            "venues": [{"adapter": "BINANCE"}],
        }

        apply_strategy_venue_constraints(record)

        self.assertTrue(record["strategy"]["parameters"]["use_hyphens_in_client_order_ids"])

    def test_custom_config_without_client_order_id_field_is_unchanged(self) -> None:
        record = {
            "strategy": {"parameters": {"period": 14}},
            "venues": [{"adapter": "OKX"}],
        }

        apply_strategy_venue_constraints(record)

        self.assertEqual(record["strategy"]["parameters"], {"period": 14})


class GateioClientOrderIdTests(unittest.TestCase):
    """Gate.io carries the client order id in `text`: `t-` plus at most 28 bytes. The hyphenated
    Nautilus id (`O-20261103-115501-001-abcdef-1`, 30 bytes) loses its count there, so the venue
    echoes an id no intent has and the order's fills are ignored (QA 2026-11-03)."""

    def test_gateio_ids_are_compact(self) -> None:
        self.assertFalse(hyphens_allowed_in_client_order_ids("GATEIO"))
        self.assertFalse(hyphens_allowed_in_client_order_ids("gateio "))
        self.assertTrue(hyphens_allowed_in_client_order_ids("BINANCE"))

    def test_bitget_ids_are_compact(self) -> None:
        self.assertFalse(hyphens_allowed_in_client_order_ids("BITGET"))
        self.assertFalse(hyphens_allowed_in_client_order_ids("bitget "))

    def test_gateio_record_disables_hyphens(self) -> None:
        record = {"strategy": {"parameters": {"use_hyphens_in_client_order_ids": True}},
                  "venues": [{"adapter": "GATEIO"}]}
        apply_strategy_venue_constraints(record)
        self.assertFalse(record["strategy"]["parameters"]["use_hyphens_in_client_order_ids"])

    def test_compact_ids_fit_the_gate_text_for_instances_and_platform_orders(self) -> None:
        """Instance short codes are 6 characters, the platform tag is "EP"; counts up to 9999."""
        for tag in ("abc123", "EP"):
            self.assertLessEqual(longest_client_order_id("GATEIO", tag), client_order_id_limit("GATEIO"))
        self.assertEqual(longest_client_order_id("GATEIO", "abc123"), 28)
        # The hyphenated form never fit: 30 bytes with a one-digit count.
        self.assertGreater(longest_client_order_id("BINANCE", "abc123"), client_order_id_limit("GATEIO"))

    def test_compact_ids_fit_bitget_client_oid_limit(self) -> None:
        """Bitget accepts at most 32 characters; compact IDs remain at 28 for six-char tags."""
        for tag in ("abc123", "EP"):
            self.assertLessEqual(longest_client_order_id("BITGET", tag), client_order_id_limit("BITGET"))
        self.assertEqual(longest_client_order_id("BITGET", "abc123"), 28)


class BitgetClientOrderIdTests(unittest.TestCase):
    def test_bitget_record_overrides_readable_order_ids(self) -> None:
        record = {"strategy": {"parameters": {"use_hyphens_in_client_order_ids": True}},
                  "venues": [{"adapter": "BITGET"}]}
        apply_strategy_venue_constraints(record)
        self.assertFalse(record["strategy"]["parameters"]["use_hyphens_in_client_order_ids"])

    def test_generated_ids_remain_valid_across_counter_growth_and_retries(self) -> None:
        from nautilus_trader.common.component import TestClock
        from nautilus_trader.common.generators import ClientOrderIdGenerator
        from nautilus_trader.model.identifiers import StrategyId, TraderId

        for tag in ("abc123", "EP"):
            for count in (998, 999, 9998, 9999):
                with self.subTest(tag=tag, count=count):
                    generator = ClientOrderIdGenerator(
                        TraderId("TRADER-001"), StrategyId(f"Probe-{tag}"), TestClock(),
                        initial_count=count,
                        use_hyphens=hyphens_allowed_in_client_order_ids("BITGET"),
                    )
                    ids = [str(generator.generate()) for _ in range(6)]
                    self.assertEqual(len(set(ids)), 6)
                    for value in ids:
                        self.assertRegex(value, r"^[\.A-Z:/a-z0-9_-]{1,32}$")
                        self.assertNotIn("-", value)


if __name__ == "__main__":
    unittest.main()
