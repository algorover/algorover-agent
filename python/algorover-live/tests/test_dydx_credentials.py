"""Offline tests for dYdX mainnet and testnet configuration, account identity and the trading gate."""

from __future__ import annotations

import os
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from algorover.venues.adapters import resolve_adapter
from algorover.venues.credential_check import CheckFailure, _check, _exec_config
from algorover.venues.dydx import credentials as dydx_credentials
from algorover.venues.environment import (
    adapter_environment,
    apply_adapter_mode_constraints,
    credential_options,
    credential_requirements,
)
from algorover.venues.dydx.profile import dydx_account_credentials
from algorover.venues.node_blueprint import build_blueprint, venue_account_id
from algorover.venues.dydx.node_config import dydx_public_identity
from algorover_core.trading.protocol import ProtocolError


# Fixed key for offline tests only; it never connects to any venue.
KEY = "01" * 32
OTHER_KEY = "02" * 32


def _signer_config(private_key: str = KEY, wallet_address: str | None = None) -> SimpleNamespace:
    from nautilus_trader.core import nautilus_pyo3 as native

    return SimpleNamespace(private_key=private_key,
                           wallet_address=wallet_address or native.DydxWallet.from_private_key(private_key).address())


class DydxCredentialsTests(unittest.TestCase):
    def test_environment_and_override_guard(self) -> None:
        self.assertEqual(adapter_environment("DYDX", "demo"), "TESTNET")
        self.assertEqual(adapter_environment("DYDX", "live"), "MAINNET")
        for mode, expected, other in (("demo", "TESTNET", "MAINNET"), ("live", "MAINNET", "TESTNET")):
            options = {}
            apply_adapter_mode_constraints("DYDX", mode, options)
            self.assertEqual(options["environment"], expected)
            for options in ({"environment": other}, {"base_url_grpc": "https://example.invalid"},
                            {"wallet_address": "other"}, {"private_key": "other"}, {"subaccount": 1}):
                with self.subTest(mode=mode, options=options), self.assertRaises(ValueError):
                    apply_adapter_mode_constraints("DYDX", mode, options)

    def test_main_wallet_required_and_subaccount_validated(self) -> None:
        descriptor = resolve_adapter("DYDX")
        fields = {item["field"]: item for item in credential_requirements(descriptor, "demo")}
        self.assertEqual(set(fields), {"private_key", "wallet_address", "subaccount"})
        self.assertTrue(fields["private_key"]["required"])
        self.assertTrue(fields["wallet_address"]["required"])
        self.assertFalse(fields["subaccount"]["required"])
        for value in ("-1", "128", "bad"):
            with self.subTest(value=value), patch.dict(os.environ, {"DYDX_DEMO_SUBACCOUNT": value}), \
                    self.assertRaises(ValueError):
                credential_options(descriptor, "demo", descriptor.exec_config_path)

    def test_account_identity_follows_master_wallet_and_subaccount(self) -> None:
        from nautilus_trader.core import nautilus_pyo3 as native

        address = native.DydxWallet.from_private_key(KEY).address()
        first = venue_account_id({"private_key": KEY, "wallet_address": address}, "DYDX", "demo")
        self.assertEqual(first, venue_account_id({"private_key": "0x" + KEY, "wallet_address": address}, "DYDX", "demo"))
        self.assertNotEqual(first, venue_account_id({"private_key": KEY, "wallet_address": address, "subaccount": 1},
                                                    "DYDX", "demo"))
        # The private key may belong to an API Key wallet, so the main wallet cannot be derived from it.
        with self.assertRaises(ProtocolError) as context:
            venue_account_id({"private_key": KEY}, "DYDX", "demo")
        self.assertEqual(context.exception.code, "credentials_missing")
        other_address = native.DydxWallet.from_private_key(OTHER_KEY).address()
        # Delegated signing lets a different wallet hold the private key, but the account identity always belongs to the main wallet.
        delegated = {"private_key": OTHER_KEY, "wallet_address": address}
        self.assertEqual(venue_account_id(delegated, "DYDX", "demo"), first)
        self.assertEqual(dydx_account_credentials(delegated)["wallet_address"], address)
        self.assertNotEqual(venue_account_id({"private_key": KEY, "wallet_address": other_address}, "DYDX", "demo"), first)
        for supplied_address in ("invalid", address[:-1] + ("q" if address[-1] != "q" else "p")):
            with self.subTest(address=supplied_address), self.assertRaises(ProtocolError):
                venue_account_id({"private_key": KEY, "wallet_address": supplied_address}, "DYDX", "demo")
        for subaccount in (-1, 128, True, "0"):
            with self.subTest(subaccount=subaccount), self.assertRaises(ValueError):
                dydx_account_credentials({"private_key": KEY, "wallet_address": address, "subaccount": subaccount})
        for subaccount in (0, 127):
            self.assertEqual(dydx_account_credentials({"private_key": KEY, "wallet_address": address,
                                                       "subaccount": subaccount})["subaccount"], subaccount)
        with self.assertRaises(ValueError):
            dydx_account_credentials({"private_key": KEY, "authenticator_ids": [1]})

    def test_check_config_is_testnet_and_ignores_legacy_environment_credentials(self) -> None:
        from nautilus_trader.core import nautilus_pyo3 as native

        address = native.DydxWallet.from_private_key(OTHER_KEY).address()
        with patch.dict(os.environ, {"DYDX_DEMO_PRIVATE_KEY": KEY, "DYDX_DEMO_SUBACCOUNT": "4",
                                     "DYDX_DEMO_WALLET_ADDRESS": address,
                                     "DYDX_TESTNET_WALLET_ADDRESS": "invalid"}, clear=True):
            config = _exec_config("DYDX", "demo")
        self.assertIn("TESTNET", str(config.environment).upper())
        self.assertEqual(config.subaccount, 4)
        self.assertEqual(config.wallet_address, address)
        with patch.dict(os.environ, {"DYDX_DEMO_PRIVATE_KEY": KEY}, clear=True):
            with self.assertRaises(CheckFailure) as context:
                _exec_config("DYDX", "demo")
        self.assertEqual(context.exception.code, "credentials_missing")
        with patch.dict(os.environ, {"DYDX_DEMO_PRIVATE_KEY": "invalid"}, clear=True):
            with self.assertRaises(CheckFailure):
                _exec_config("DYDX", "demo")

    def test_direct_trading_blueprint_rejects_unknown_modes(self) -> None:
        for mode in ("unknown", "", "DEMO", "LIVE"):
            with self.subTest(mode=mode), self.assertRaises(ProtocolError) as context:
                build_blueprint(venue="DYDX", mode=mode, venue_record={"account_type": "MARGIN"}, markets=[])
            self.assertEqual(context.exception.code, "venue_capability_insufficient")

    def test_blueprint_uses_mode_network_and_confirmed_account(self) -> None:
        from nautilus_trader.core import nautilus_pyo3 as native

        address = native.DydxWallet.from_private_key(KEY).address()
        other_address = native.DydxWallet.from_private_key(OTHER_KEY).address()
        for mode, expected in (("demo", "TESTNET"), ("live", "MAINNET")):
            identity = dydx_public_identity({"private_key": KEY, "wallet_address": address, "subaccount": 7}, mode)
            # Both credential sets exist at once; confirm the node takes only the current mode and never
            # uses the other network's account.
            values = {f"DYDX_{mode.upper()}_PRIVATE_KEY": KEY, f"DYDX_{mode.upper()}_WALLET_ADDRESS": address,
                      f"DYDX_{mode.upper()}_SUBACCOUNT": "7"}
            other_mode = "LIVE" if mode == "demo" else "DEMO"
            values.update({f"DYDX_{other_mode}_PRIVATE_KEY": OTHER_KEY,
                           f"DYDX_{other_mode}_WALLET_ADDRESS": other_address})
            with self.subTest(mode=mode), patch.dict(os.environ, values, clear=True):
                blueprint = build_blueprint(venue="DYDX", mode=mode, venue_record={"account_type": "MARGIN"},
                                            markets=[], expected_accounts=[identity])
                for config in (blueprint.data_clients["DYDX"], blueprint.exec_clients["DYDX"]):
                    self.assertEqual(config.environment, getattr(native.DydxNetwork, expected))
                    self.assertEqual(config.wallet_address, identity["wallet_address"])
                self.assertEqual(blueprint.exec_clients["DYDX"].private_key, KEY)
                self.assertEqual(blueprint.exec_clients["DYDX"].subaccount, 7)
                for accounts in (None, [{**identity, "subaccount": 8}], [identity, {**identity, "signer_address": other_address}]):
                    with self.subTest(accounts=accounts), self.assertRaises(ProtocolError) as context:
                        build_blueprint(venue="DYDX", mode=mode, venue_record={"account_type": "MARGIN"},
                                        markets=[], expected_accounts=accounts)
                    self.assertEqual(context.exception.code, "venue_account_mismatch")

    def test_delegated_demo_config_preserves_main_account_and_signing_key(self) -> None:
        from nautilus_trader.core import nautilus_pyo3 as native

        address = native.DydxWallet.from_private_key(KEY).address()
        credentials = {"private_key": OTHER_KEY, "wallet_address": address, "subaccount": 7}
        identity = dydx_public_identity(credentials, "demo")
        with patch.dict(os.environ, {"DYDX_DEMO_PRIVATE_KEY": OTHER_KEY, "DYDX_DEMO_WALLET_ADDRESS": address,
                                    "DYDX_DEMO_SUBACCOUNT": "7"}, clear=True):
            config = _exec_config("DYDX", "demo")
            blueprint = build_blueprint(venue="DYDX", mode="demo", venue_record={"account_type": "MARGIN"},
                                        markets=[], expected_accounts=[identity])
        self.assertEqual(config.wallet_address, address)
        self.assertEqual(config.private_key, OTHER_KEY)
        self.assertEqual(blueprint.exec_clients["DYDX"].wallet_address, address)
        self.assertEqual(blueprint.exec_clients["DYDX"].private_key, OTHER_KEY)
        self.assertEqual(blueprint.exec_clients["DYDX"].subaccount, 7)

    def test_balance_check_does_not_claim_trading_authorization(self) -> None:
        with patch("algorover.venues.credential_check._exec_config", return_value=_signer_config()), \
                patch("algorover.venues.account_readers.read_initial_balances", new=AsyncMock(return_value=[])):
            result = asyncio.run(_check("DYDX", "demo"))
        steps = {item["step"]: item for item in result["steps"]}
        self.assertEqual(result["result"], "partial")
        self.assertEqual(steps["rest"]["status"], "passed")
        self.assertEqual(steps["signer"]["status"], "passed")
        self.assertNotIn("delegated_signer", str(result.get("warnings")))
        self.assertEqual(steps["account_ownership"]["status"], "passed")
        self.assertEqual(steps["websocket"]["status"], "skipped")

    def test_delegated_check_keeps_trading_unverified_after_authorization(self) -> None:
        from nautilus_trader.core import nautilus_pyo3 as native

        main = native.DydxWallet.from_private_key(KEY).address()
        with patch.dict(os.environ, {"DYDX_DEMO_PRIVATE_KEY": OTHER_KEY, "DYDX_DEMO_WALLET_ADDRESS": main}, clear=True), \
                patch("algorover.venues.account_readers.read_initial_balances", new=AsyncMock(return_value=[])) as read, \
                patch.object(dydx_credentials, "permission_check", AsyncMock(return_value=True)):
            result = asyncio.run(_check("DYDX", "demo"))
        self.assertEqual(read.await_args.args[1].wallet_address, main)
        self.assertEqual(result["result"], "partial")
        self.assertEqual({step["step"]: step["status"] for step in result["steps"]}["account_ownership"], "passed")

    def test_signer_step_shows_derived_address_without_network(self) -> None:
        from nautilus_trader.core import nautilus_pyo3 as native

        address = native.DydxWallet.from_private_key(KEY).address()
        with patch.dict(os.environ, {"DYDX_DEMO_PRIVATE_KEY": KEY, "DYDX_DEMO_WALLET_ADDRESS": address}, clear=True), \
                patch("algorover.venues.account_readers.read_initial_balances", new=AsyncMock(return_value=[])):
            result = asyncio.run(_check("DYDX", "demo"))
        steps = [step["step"] for step in result["steps"]]
        self.assertEqual(steps[:3], ["fields", "signer", "rest"])
        self.assertEqual(result["steps"][1]["detail"], address)
        self.assertNotIn(KEY, str(result))

    def test_verified_delegation_removes_pending_authorization_warning(self) -> None:
        from nautilus_trader.core import nautilus_pyo3 as native

        main = native.DydxWallet.from_private_key(KEY).address()
        signer = native.DydxWallet.from_private_key(OTHER_KEY).address()
        with patch.dict(os.environ, {"DYDX_DEMO_PRIVATE_KEY": OTHER_KEY, "DYDX_DEMO_WALLET_ADDRESS": main}, clear=True), \
                patch("algorover.venues.account_readers.read_initial_balances", new=AsyncMock(return_value=[])), \
                patch.object(dydx_credentials, "permission_check", AsyncMock(return_value=True)):
            result = asyncio.run(_check("DYDX", "demo"))
        self.assertEqual(result["steps"][1], {"step": "signer", "status": "passed", "detail": signer})
        self.assertNotIn({"code": "delegated_signer"}, result.get("warnings", []))
        self.assertEqual(result["result"], "partial")

    def test_missing_main_wallet_fails_fields_step_before_any_read(self) -> None:
        with patch.dict(os.environ, {"DYDX_DEMO_PRIVATE_KEY": KEY}, clear=True), \
                patch("algorover.venues.account_readers.read_initial_balances", new=AsyncMock()) as read:
            result = asyncio.run(_check("DYDX", "demo"))
        read.assert_not_awaited()
        self.assertEqual(result["result"], "credentials_missing")
        self.assertEqual(result["steps"][-1]["step"], "fields")

    def test_indexer_without_subaccount_reads_as_empty_account(self) -> None:
        # An API Key wallet address has no subaccount in the Indexer, which returns 404.
        error = ValueError('dYdX API error 404: {"errors":[{"msg":"No subaccount found with address dydx1x '
                           'and subaccountNumber 0"}]}')
        with patch("algorover.venues.credential_check._exec_config", return_value=_signer_config()), \
                patch("algorover.venues.account_readers.read_initial_balances", new=AsyncMock(side_effect=error)):
            result = asyncio.run(_check("DYDX", "demo"))
        self.assertEqual(result["result"], "account_empty")
        self.assertEqual(result["steps"][-1]["step"], "rest")
        self.assertEqual(result["steps"][-1]["venue_code"], "HTTP 404")

    def test_underivable_private_key_fails_signer_step_before_any_read(self) -> None:
        with patch("algorover.venues.credential_check._exec_config", return_value=_signer_config("bad", "dydx1x")), \
                patch("algorover.venues.account_readers.read_initial_balances", new=AsyncMock()) as read:
            result = asyncio.run(_check("DYDX", "demo"))
        read.assert_not_awaited()
        self.assertEqual(result["result"], "credentials_invalid")
        self.assertEqual(result["steps"][-1]["step"], "signer")
        self.assertEqual(result["steps"][-1]["detail"], "Invalid dYdX private key")

    def test_failed_public_read_is_not_partial(self) -> None:
        with patch("algorover.venues.credential_check._exec_config", return_value=_signer_config()), \
                patch("algorover.venues.account_readers.read_initial_balances", new=AsyncMock(side_effect=TimeoutError())):
            result = asyncio.run(_check("DYDX", "demo"))
        self.assertEqual(result["result"], "network_unreachable")


if __name__ == "__main__":
    unittest.main()
