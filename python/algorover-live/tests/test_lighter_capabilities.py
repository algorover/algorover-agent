"""The Lighter catalog capabilities stay consistent with this round's testnet evidence for order lookup and fill recovery."""
import unittest

from algorover.venues.capabilities import capabilities, venue_gaps, venue_trading
from algorover.venues.bar_synthesis import history_source_bar_type, stream_source_bar_type


class LighterCapabilitiesTests(unittest.TestCase):
    def test_netting_and_verified_recovery_with_visibility_delay(self):
        self.assertEqual(venue_trading("LIGHTER").native_oms, "NETTING")
        self.assertEqual(capabilities("LIGHTER").order_lookup, "reliable")
        self.assertTrue(capabilities("LIGHTER").fill_history)
        self.assertEqual(capabilities("LIGHTER").visibility_delay_seconds, 30)
        self.assertFalse(capabilities("LIGHTER").account_identity)

    def test_operations_and_order_types_are_rejected_before_execution(self):
        record = {"venues": [{"account_type": "MARGIN", "oms_type": "NETTING"}], "markets": []}
        hits = venue_gaps("LIGHTER", "demo", record,
                          required_order_types=("MARKET", "TRAILING_STOP_MARKET"),
                          required_operations=("modify", "order_list"))
        self.assertEqual({hit.capability for hit in hits}, {"order_type", "modify", "order_list"})
        record["venues"][0]["oms_type"] = "HEDGING"
        self.assertTrue(any(hit.capability == "oms_type" for hit in venue_gaps("LIGHTER", "live", record)))

    def test_time_in_forces_denied_by_the_adapter_are_rejected_before_execution(self):
        record = {"venues": [{"account_type": "MARGIN", "oms_type": "NETTING"}],
                  "markets": [{"instrument_id": "BTC-PERP.LIGHTER",
                               "bar_type": "BTC-PERP.LIGHTER-1-HOUR-LAST-EXTERNAL"}]}
        for order_type in ("LIMIT", "STOP_LIMIT"):
            for time_in_force in ("FOK", "AT_THE_OPEN", "AT_THE_CLOSE"):
                with self.subTest(order_type=order_type, time_in_force=time_in_force):
                    hits = venue_gaps("LIGHTER", "demo", record, required_order_types=(order_type,),
                                      required_time_in_forces=(time_in_force,))
                    self.assertEqual(
                        [(hit.capability, hit.parameters["time_in_force"]) for hit in hits],
                        [("time_in_force", time_in_force)],
                    )
            for time_in_force in ("GTC", "IOC"):
                with self.subTest(order_type=order_type, time_in_force=time_in_force):
                    self.assertEqual(venue_gaps("LIGHTER", "demo", record, required_order_types=(order_type,),
                                                required_time_in_forces=(time_in_force,)), [])

    def test_missing_period_uses_same_source_for_history_and_stream(self):
        target = "BTC-PERP.LIGHTER-2-HOUR-LAST-EXTERNAL"
        expected = "BTC-PERP.LIGHTER-1-HOUR-LAST-EXTERNAL"
        self.assertEqual(history_source_bar_type("LIGHTER", target), expected)
        self.assertEqual(stream_source_bar_type("LIGHTER", target), expected)
