from __future__ import annotations

from datetime import datetime, timezone
import unittest

from algorover.packages.entitlement import (
    EntitlementInvalid,
    StrategyEntitlement,
    entitlement_verdict,
    parse_entitlement,
)

UTC = timezone.utc


class EntitlementTests(unittest.TestCase):
    def test_parse_and_round_trip(self) -> None:
        value = {"slug": "alpha-trend", "mode": "redeem_code", "entitled": True, "expires_at": "2026-11-25T08:00:00.000Z"}
        entitlement = parse_entitlement(value)
        self.assertEqual(entitlement.expires_at, datetime(2026, 11, 25, 8, tzinfo=UTC))
        self.assertEqual(entitlement.to_dict(), value)
        self.assertEqual(parse_entitlement(StrategyEntitlement.open("free-grid").to_dict()),
                         StrategyEntitlement.open("free-grid"))

    def test_malformed_entitlements_are_rejected(self) -> None:
        good = {"slug": "alpha-trend", "mode": "redeem_code", "entitled": True, "expires_at": None}
        for value in (None, "x", {**good, "slug": "Alpha"}, {**good, "mode": "paid"}, {**good, "entitled": "yes"},
                      {**good, "expires_at": "2026-11-25T08:00:00"}, {**good, "expires_at": "soon"}):
            with self.subTest(value=value), self.assertRaises(EntitlementInvalid):
                parse_entitlement(value)

    def test_verdict_follows_mode_entitlement_and_expiry(self) -> None:
        now = datetime(2026, 11, 1, tzinfo=UTC)
        redeem = StrategyEntitlement("alpha-trend", "redeem_code", True, datetime(2026, 11, 25, 8, tzinfo=UTC))
        self.assertIsNone(entitlement_verdict(redeem, now))
        self.assertEqual(entitlement_verdict(redeem, datetime(2026, 11, 25, 8, tzinfo=UTC)), "entitlement_expired")
        # A held entitlement without an expiry does not expire (validity switched off on the Server).
        self.assertIsNone(entitlement_verdict(StrategyEntitlement("alpha-trend", "redeem_code", True, None), now))
        self.assertEqual(entitlement_verdict(StrategyEntitlement("alpha-trend", "redeem_code", False, None), now),
                         "entitlement_required")
        self.assertEqual(entitlement_verdict(StrategyEntitlement("alpha-trend", "redeem_code", False, redeem.expires_at),
                                             now), "entitlement_expired")
        self.assertIsNone(entitlement_verdict(StrategyEntitlement.open("free-grid"), datetime(2030, 1, 1, tzinfo=UTC)))


if __name__ == "__main__":
    unittest.main()
