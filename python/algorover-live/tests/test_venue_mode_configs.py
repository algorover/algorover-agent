"""Every installed adapter builds its native configs in both modes, through the path the check and the engine use.

Dummy credentials only: nothing here connects to an exchange. A build passing says the configuration
is well formed, not that a key is accepted.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import os
import tempfile
import unittest
from unittest.mock import patch

from algorover.venues.adapters import discover_execution_adapters, resolve_adapter
from algorover.venues import credential_check
from algorover.venues.environment import adapter_environment, credential_requirements
from algorover.venues.node_blueprint import build_blueprint
from algorover.venues.registry import venue_hook


# The live side must never resolve to a venue's demo or test network, and the demo side never to its
# production network.
NATIVE_ENVIRONMENTS = {
    "ARCHITECT_AX": ("SANDBOX", "PRODUCTION"),
    "BYBIT": ("DEMO", "MAINNET"),
    "DERIBIT": ("TESTNET", "MAINNET"),
    "DYDX": ("TESTNET", "MAINNET"),
    "HYPERLIQUID": ("TESTNET", "MAINNET"),
    "LONGBRIDGE": ("DEMO", "LIVE"),
}


# Fields the configuration validates locally: a dummy must still have their shape. The dYdX wallet
# address is the main wallet's, here the one the dummy private key derives.
DUMMY_VALUES = {
    "ASTER": {"account_address": "0x" + "01" * 20, "private_key": "0x" + "01" * 32},
    "DYDX": {"private_key": "01" * 32, "wallet_address": "dydx10xcqpzrky6eff2g52qdye53xkk9jxkvrge5cq5", "subaccount": "0"},
    "LIGHTER": {"account_index": "1", "api_key_index": "4"},
}


@contextmanager
def credentials_for(venue: str, mode: str) -> Iterator[None]:
    """Dummy values for every credential field of ``venue``, in an isolated state root without a proxy."""
    shaped = DUMMY_VALUES.get(venue.upper(), {})
    values = {item["environment_variable"]: shaped.get(item["field"], "dummy-value")
              for item in credential_requirements(resolve_adapter(venue), mode)}
    with tempfile.TemporaryDirectory() as directory, \
            patch.dict(os.environ, {"ALGOROVER_HOME": directory,
                                    **{name: value for name, value in values.items() if value is not None}}):
        os.environ.pop("ALGOROVER_PROXY_URL", None)
        os.environ.pop("ALGOROVER_PROXY_MODE", None)
        yield


def native(config_value: object, name: str) -> object:
    """The member ``name`` of the enum ``config_value`` belongs to; the name itself where the adapter
    keeps its environment as plain text (Coinbase International)."""
    return name if isinstance(config_value, str) else getattr(type(config_value), name)


def offers(venue: str, mode: str) -> bool:
    """Whether ``venue`` has ``mode`` at all: a live-only venue (Aster, Coinbase International) says so
    in its profile, and the two Korean spot venues have no demo network."""
    if venue in {"BITHUMB", "UPBIT"} and mode == "demo":
        return False
    return mode in (venue_hook(venue, "profile", "CREDENTIAL_MODES") or ("demo", "live"))


class AdapterEnvironmentTests(unittest.TestCase):
    def test_modes_map_to_each_adapters_own_environment_names(self) -> None:
        for venue, (demo, live) in NATIVE_ENVIRONMENTS.items():
            with self.subTest(venue=venue):
                self.assertEqual(adapter_environment(venue, "demo"), demo)
                self.assertEqual(adapter_environment(venue, "live"), live)


class EveryAdapterConfigTests(unittest.TestCase):
    def test_every_adapter_builds_its_execution_config_in_both_modes(self) -> None:
        adapters = discover_execution_adapters()
        self.assertTrue(adapters)
        for adapter in adapters:
            for mode in ("demo", "live"):
                if not offers(adapter.name, mode):
                    continue
                with self.subTest(venue=adapter.name, mode=mode), credentials_for(adapter.name, mode):
                    config = credential_check._exec_config(adapter.name, mode)
                    self.assertEqual(config.environment,
                                     native(config.environment, adapter_environment(adapter.name, mode)))

    def test_data_and_execution_clients_use_the_same_environment(self) -> None:
        for adapter in discover_execution_adapters():
            for mode in ("demo", "live"):
                if adapter.name == "DYDX":
                    continue  # dYdX needs a frozen account identity; both modes are covered by test_dydx_credentials.
                if not offers(adapter.name, mode):
                    continue
                with self.subTest(venue=adapter.name, mode=mode), credentials_for(adapter.name, mode):
                    blueprint = build_blueprint(venue=adapter.name, mode=mode,
                                                venue_record={"account_type": "MARGIN"}, markets=[])
                    self.assertEqual(blueprint.data_clients[blueprint.venue].environment,
                                     blueprint.exec_clients[blueprint.venue].environment)
                    if venue_hook(adapter.name, "node_config", "account_id") is None:
                        self.assertTrue(blueprint.venue_account_id.startswith("key:"))
                    else:  # the venue names the account by its own rule (Aster: the main account address)
                        self.assertTrue(blueprint.venue_account_id)

    def test_bybit_live_blueprint_keeps_its_account_settings(self) -> None:
        record = {"account_type": "MARGIN", "oms_type": "NETTING", "default_leverage": 3}
        with credentials_for("BYBIT", "live"):
            blueprint = build_blueprint(venue="BYBIT", mode="live", venue_record=record,
                                        markets=[{"instrument_id": "BTCUSDT-LINEAR.BYBIT"}])
        config = blueprint.exec_clients["BYBIT"]
        self.assertEqual(config.environment, native(config.environment, "MAINNET"))
        self.assertEqual(config.futures_leverages, {"BTCUSDT-LINEAR": 3})
        self.assertIn("BTCUSDT-LINEAR", config.position_mode)
        self.assertEqual(blueprint.instruments, ("BTCUSDT-LINEAR.BYBIT",))


if __name__ == "__main__":
    unittest.main()
