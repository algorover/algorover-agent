import json
import unittest
from unittest.mock import patch

from algorover.marketplace_client import catalog, transport
from algorover.services.catalog import CatalogService
from algorover.services.identity import IdentityService


class VolatilityTests(unittest.TestCase):
    def test_asset_snapshot_is_public_and_omits_history(self):
        data = dict(asset="ETH", ts=1234, thresholds=[30, 50, 70], forecast={}, now={},
                    headline="Normal", advice="Watch", p_hi=0.2)
        body = dict(data={**data, "history": [1]}, quality={"status": "fresh"})
        with patch.object(transport, "_guest_request", return_value=json.dumps(body).encode()) as get:
            self.assertEqual(CatalogService(IdentityService()).volatility({"asset": "ETH"}), data)
            get.assert_called_once_with("/api/v1/volatility/assets/ETH", {"days": "3"},
                                        structured_errors=True, timeout=4)
            with self.assertRaises(ValueError):
                catalog.volatility("BTC")
            with self.assertRaises(ValueError):
                catalog.volatility("../BTC")
