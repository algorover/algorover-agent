"""The Live product context keeps working under the saved account while the Marketplace cannot be asked."""
from __future__ import annotations

import unittest

from algorover_runtime_host.application.service import BindingFailure, BindingResult
from algorover_runtime_host.bindings.trading import product_context
from algorover_runtime_host.contracts.operation import EffectCertainty


class _Identity:
    def __init__(self, output: dict) -> None:
        self.output = output

    def invoke(self, _arguments: dict) -> BindingResult:
        return BindingResult.completed(self.output, EffectCertainty.KNOWN_NO_EFFECT, retry_safe=True)


class ProductContextAccountTests(unittest.TestCase):
    def _account(self, output: dict) -> str:
        return product_context(_Identity(output), None, None).account_ref()

    def test_signed_in_and_unavailable_renewals_both_name_the_saved_account(self) -> None:
        self.assertEqual(self._account({"authenticated": True, "account_ref": "acct", "state": "authenticated"}), "acct")
        # The Marketplace could not answer the token renewal: Live kept the account bound, local work goes on.
        self.assertEqual(self._account({"authenticated": False, "account_ref": "acct", "state": "unavailable",
                                        "reason": "auth_service_unavailable"}), "acct")

    def test_signed_out_answers_require_an_account(self) -> None:
        for output in ({"authenticated": False, "account_ref": None},
                       {"authenticated": False, "account_ref": None, "state": "unauthenticated"},
                       {"authenticated": False, "account_ref": None, "state": "unavailable"}):
            with self.subTest(output=output), self.assertRaises(BindingFailure) as caught:
                self._account(output)
            self.assertEqual(caught.exception.code, "account_required")


if __name__ == "__main__":
    unittest.main()
