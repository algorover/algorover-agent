"""dYdX uses the ordinary deploy confirmation and still shows the frozen account information."""

import unittest

from algorover_runtime_host.application.service import _details_summary
from algorover_runtime_host.bindings.trading import ProductContext, TradingOperationBinding
from algorover_runtime_host.contracts.operation import first_operation_registry


class Client:
    environment = "local"

    def request(self, name, **kwargs):
        if name != "prepared.get":
            raise AssertionError(name)
        return {"prepared": {"prepared_ref": "prep_1", "venue": "DYDX", "mode": "demo", "summary": {
            "dydx_account": {"wallet_address": "dydx1account", "signer_address": "dydx1signer", "subaccount": 7},
        }}}


class DydxConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.context = ProductContext(lambda: "a" * 64, lambda _: {}, lambda _: [])
        self.client = Client()

    def test_trading_schemas_have_no_special_attestations(self):
        operations = {item.id: item for item in first_operation_registry().payload.operations}
        for name in ("trading.instance.start", "trading.instance.resume"):
            fields = operations[name].input_schema["properties"]
            self.assertNotIn("dydx_exclusive_operator_confirmed", fields)
            self.assertNotIn("dydx_demo_single_order_confirmed", fields)

    def test_start_keeps_the_exact_frozen_public_identity(self):
        binding = TradingOperationBinding("trading.instance.start", self.client, self.context)
        details = binding.confirmation_details({"venue": "DYDX", "mode": "demo", "prepared_ref": "prep_1"})
        self.assertEqual(details["kind"], "trading_prepared_intent")
        summary = _details_summary(details)
        for expected in ("prep_1", "dydx1account", "dydx1signer", "subaccount: 7"):
            self.assertIn(expected, summary)
        self.assertNotIn("One market order only", summary)
        self.assertNotIn("only AlgoRover", summary)

    def test_resume_uses_standard_confirmation(self):
        binding = TradingOperationBinding("trading.instance.resume", self.client, self.context)
        self.assertIsNone(binding.confirmation_details({"venue": "DYDX", "mode": "demo", "instance_id": "si_1"}))
