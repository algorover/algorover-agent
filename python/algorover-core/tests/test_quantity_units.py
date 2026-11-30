"""The quantity unit a page labels with: coins, contracts of a fixed number of coins, or shares."""

from __future__ import annotations

from decimal import Decimal
import unittest

from algorover_core.trading.quantity_units import base_quantity, base_quantity_text, quantity_text, valid_unit

COIN = {"kind": "coin", "unit": "SUI"}
CONTRACT = {"kind": "contract", "unit": "ETH", "multiplier": "0.1"}


class QuantityUnitTests(unittest.TestCase):
    def test_a_contract_quantity_is_given_in_coins_without_binary_rounding(self) -> None:
        self.assertEqual(base_quantity("514.75", CONTRACT), Decimal("51.475"))
        self.assertEqual(base_quantity_text("514.75", CONTRACT), "51.475 ETH")
        self.assertEqual(base_quantity_text("10", CONTRACT), "1 ETH")
        self.assertEqual(base_quantity_text("130835.9", COIN), "130835.9 SUI")

    def test_text_for_a_model_names_what_the_number_counts(self) -> None:
        self.assertEqual(quantity_text("130835.9", COIN), "130835.9 SUI")
        self.assertEqual(quantity_text("514.75", CONTRACT), "51.475 ETH (514.75 contracts)")
        self.assertEqual(quantity_text(100, {"kind": "share"}), "100 shares")
        # Inverse contracts have no fixed size in coins: only the count is known.
        self.assertEqual(quantity_text("25", {"kind": "contract"}), "25 contracts")
        self.assertEqual(quantity_text("0.5", None), "0.5")

    def test_a_quantity_that_is_not_a_number_has_no_coin_amount(self) -> None:
        for value in (None, "", "abc", True, "NaN"):
            self.assertIsNone(base_quantity(value, CONTRACT), value)
        self.assertIsNone(base_quantity("5", {"kind": "share"}))
        self.assertIsNone(base_quantity("5", None))

    def test_only_a_well_formed_unit_is_accepted(self) -> None:
        self.assertEqual(valid_unit({**CONTRACT, "extra": 1}), CONTRACT)
        self.assertEqual(valid_unit(COIN), COIN)
        self.assertEqual(valid_unit({"kind": "share"}), {"kind": "share"})
        # A contract whose size cannot be read still says it is counted in contracts.
        for multiplier in ("x", "0", "-1", "NaN", 0.1):
            self.assertEqual(valid_unit({"kind": "contract", "unit": "ETH", "multiplier": multiplier}),
                             {"kind": "contract", "unit": "ETH"}, multiplier)
        # A size only belongs to a contract: on a coin it would multiply a quantity that is already coins.
        self.assertEqual(valid_unit({"kind": "coin", "unit": "ETH", "multiplier": "0.1"}), {"kind": "coin", "unit": "ETH"})
        for value in (None, "coin", [], {}, {"kind": "lot"}, {"kind": "coin"}, {"kind": "coin", "unit": ""}):
            self.assertIsNone(valid_unit(value), value)


if __name__ == "__main__":
    unittest.main()
