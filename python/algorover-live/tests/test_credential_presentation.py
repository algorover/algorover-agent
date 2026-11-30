"""A check result carries what a page needs to show it: the venue's own step names and its API key page."""

from __future__ import annotations

import unittest

from algorover.venues.credential_check import _presented


def _result(code: str, *steps: str) -> dict:
    return {"result": code, "steps": [{"step": name, "status": "passed"} for name in steps]}


class CredentialPresentationTests(unittest.TestCase):
    def test_a_venue_names_its_own_steps(self) -> None:
        labels = lambda venue, *steps: [step.get("label") for step in _presented(venue, "live", _result("ok", *steps))["steps"]]
        self.assertEqual(labels("ASTER", "rest", "permissions"), [None, "aster_permissions"])
        self.assertEqual(labels("LIGHTER", "rest"), ["public_account"])
        self.assertEqual(labels("DYDX", "rest", "account_ownership"), ["publicRest", None])
        self.assertEqual(labels("BINANCE", "rest", "permissions"), [None, None])

    def test_the_key_page_is_named_only_for_a_result_fixed_there(self) -> None:
        page = lambda venue, mode, code: _presented(venue, mode, _result(code)).get("key_page")
        self.assertEqual(page("GATEIO", "live", "permission_missing"), "https://www.gate.com/myaccount/api_key_manage")
        self.assertEqual(page("GATEIO", "demo", "authentication_failed"), "https://testnet.gate.com/myaccount/profile/api-key/manage")
        # Demo keys of this exchange are managed on the same page as live keys.
        self.assertEqual(page("BINANCE", "demo", "ip_not_allowed"), "https://www.binance.com/en/my/settings/api-management")
        self.assertIsNone(page("BINANCE", "live", "ok"))
        self.assertIsNone(page("BINANCE", "live", "network_unreachable"))
        self.assertIsNone(page("HYPERLIQUID", "live", "authentication_failed"))


if __name__ == "__main__":
    unittest.main()
