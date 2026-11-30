"""The account proxy reaches every client config that can take it, and only those.

The data and execution configs of one adapter may differ: Gate.io and Bitget data clients take
``proxy_url`` (the native WebSocket client ignores the standard proxy variables) while their
execution configs may not. Options built for the data client must not leak into a config that
does not declare them.
"""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from algorover.venues.environment import config_accepts_field
from algorover.venues.node_blueprint import build_blueprint

PROXY = "http://127.0.0.1:7890"


class NodeBlueprintProxyTests(unittest.TestCase):
    def blueprint(self, venue: str, instrument: str):
        environment = {f"{venue}_DEMO_API_KEY": "key", f"{venue}_DEMO_API_SECRET": "secret",
                       f"{venue}_DEMO_API_PASSPHRASE": "phrase", f"{venue}_DEMO_PASSPHRASE": "phrase",
                       "ALGOROVER_PROXY_URL": PROXY}
        with patch.dict(os.environ, environment):
            return build_blueprint(venue=venue, mode="demo", venue_record={"account_type": "MARGIN"},
                                   markets=[{"instrument_id": instrument}])

    def test_each_client_gets_the_proxy_only_when_its_config_declares_it(self) -> None:
        for venue, instrument in (("GATEIO", "BTC_USDT-PERP.GATEIO"), ("BITGET", "BTCUSDT-USDT-FUTURES.BITGET")):
            with self.subTest(venue=venue):
                blueprint = self.blueprint(venue, instrument)
                for clients in (blueprint.data_clients, blueprint.exec_clients):
                    config = clients[venue]
                    declared = config_accepts_field(f"{type(config).__module__}:{type(config).__qualname__}", "proxy_url")
                    self.assertEqual(getattr(config, "proxy_url", None), PROXY if declared else None, type(config).__name__)
                self.assertEqual(blueprint.data_clients[venue].proxy_url, PROXY)


if __name__ == "__main__":
    unittest.main()
