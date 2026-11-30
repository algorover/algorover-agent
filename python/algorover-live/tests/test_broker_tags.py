"""Venue broker IDs on orders (``venues.broker_tags``)."""

from __future__ import annotations

import os
import re
import unittest
from unittest.mock import patch

from nautilus_trader.adapters.binance.common.enums import BinanceAccountType
from nautilus_trader.adapters.binance.config import BinanceExecClientConfig

from algorover.venues.broker_tags import (
    CLIENT_ORDER_ID_LIMIT, client_order_id_prefix, exec_client_broker_id, longest_client_order_id,
)


class BrokerPrefixTests(unittest.TestCase):
    def test_futures_accounts_use_the_futures_broker_id(self) -> None:
        for account_type in (BinanceAccountType.USDT_FUTURES, BinanceAccountType.COIN_FUTURES):
            config = BinanceExecClientConfig(account_type=account_type)
            self.assertEqual(client_order_id_prefix("BINANCE", config), "x-3he7VXNy")

    def test_spot_endpoints_use_the_spot_broker_id(self) -> None:
        # AlgoRover's MARGIN records leave the adapter at its SPOT default (node_blueprint).
        for account_type in (BinanceAccountType.SPOT, BinanceAccountType.MARGIN):
            config = BinanceExecClientConfig(account_type=account_type)
            self.assertEqual(client_order_id_prefix("BINANCE", config), "x-GXFZ7RNA")

    def test_other_venues_have_no_prefix(self) -> None:
        for venue in ("OKX", "BYBIT", "KRAKEN"):
            self.assertIsNone(client_order_id_prefix(venue, object()))

    def test_prefixed_ids_stay_under_the_binance_limit(self) -> None:
        """Instance short codes are 6 characters, the platform tag is "EP"."""
        for prefix in ("x-3he7VXNy", "x-GXFZ7RNA"):
            for tag in ("abc123", "EP"):
                self.assertLessEqual(longest_client_order_id(prefix, tag), CLIENT_ORDER_ID_LIMIT)

    def test_the_blueprint_carries_the_prefix_of_its_account_type(self) -> None:
        from algorover.venues.node_blueprint import build_blueprint

        cases = (("USDT_FUTURES", "BTCUSDT-PERP.BINANCE", "x-3he7VXNy"), ("MARGIN", "BTCUSDT.BINANCE", "x-GXFZ7RNA"))
        environment = {"BINANCE_DEMO_API_KEY": "key", "BINANCE_DEMO_API_SECRET": "secret"}
        with patch.dict(os.environ, environment):
            for account_type, instrument_id, prefix in cases:
                record = {"account_type": account_type, "default_leverage": 1}
                blueprint = build_blueprint(venue="BINANCE", mode="demo", venue_record=record,
                                            markets=[{"instrument_id": instrument_id}])
                self.assertEqual(blueprint.client_order_id_prefix, prefix)



class ExecClientBrokerIdTests(unittest.TestCase):
    """Bybit, Bitget, Gate.io and OKX read the broker ID from their exec client config."""

    CASES = (("BYBIT", "BTCUSDT-LINEAR.BYBIT", "Vp001243"),
             ("BITGET", "BTCUSDT-USDT-FUTURES.BITGET", "2u943"),
             ("GATEIO", "BTC_USDT-PERP.GATEIO", "algorover"),
             ("OKX", "BTC-USDT-SWAP.OKX", "45a330ca5680BCDE"))

    def test_request_venues_have_their_broker_ids(self) -> None:
        for venue, _instrument, broker_id in self.CASES:
            self.assertEqual(exec_client_broker_id(venue), broker_id)
        for venue in ("BINANCE", "KRAKEN"):
            self.assertIsNone(exec_client_broker_id(venue))

    def test_the_gateio_channel_id_has_the_documented_form(self) -> None:
        # Gate.io API Broker guide: shorter than 20 characters, lowercase letters and digits.
        self.assertRegex(exec_client_broker_id("GATEIO"), re.compile(r"^[a-z0-9]{1,19}$"))

    def test_the_okx_broker_code_fits_the_order_tag(self) -> None:
        # OKX order `tag`: letters and digits, at most 16 characters.
        self.assertRegex(exec_client_broker_id("OKX"), re.compile(r"^[A-Za-z0-9]{1,16}$"))

    def test_the_blueprint_puts_the_broker_id_on_the_exec_client(self) -> None:
        from algorover.venues.node_blueprint import build_blueprint

        for venue, instrument_id, broker_id in self.CASES:
            environment = {f"{venue}_DEMO_API_KEY": "key", f"{venue}_DEMO_API_SECRET": "secret",
                           f"{venue}_DEMO_API_PASSPHRASE": "phrase", f"{venue}_DEMO_PASSPHRASE": "phrase"}
            record = {"account_type": "MARGIN", "default_leverage": 1}
            with self.subTest(venue=venue), patch.dict(os.environ, environment):
                blueprint = build_blueprint(venue=venue, mode="demo", venue_record=record,
                                            markets=[{"instrument_id": instrument_id}])
                self.assertEqual(blueprint.exec_clients[venue].broker_id, broker_id)
                self.assertIsNone(blueprint.client_order_id_prefix)


if __name__ == "__main__":
    unittest.main()
