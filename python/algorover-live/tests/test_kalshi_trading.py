"""Kalshi perpetuals on the Live trading chain: environments, listing, account reads and credentials."""

from __future__ import annotations

import asyncio
import base64
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from algorover.venues.capabilities import live_bar_type, venue_gaps, venue_trading

from algorover.services.credentials import CredentialsService
from algorover.venues.adapters import instantiate_config, resolve_adapter
from algorover.venues import account_readers, credential_check, listing, position_mode
from algorover.venues.credential_check import CheckFailure
from algorover.venues.environment import adapter_environment, credential_options, credential_requirements
from algorover.venues.kalshi import listing as kalshi_listing
from algorover.venues.kalshi import account as kalshi_account
from algorover.venues.kalshi import credentials as kalshi_credentials

PEM = ("-----BEGIN PRIVATE KEY-----\n"
       + base64.b64encode(bytes.fromhex("302e020100300506032b657004220420") + bytes(range(32))).decode()
       + "\n-----END PRIVATE KEY-----")


class KalshiEnvironmentTests(unittest.TestCase):
    def test_adapter_is_discovered_with_an_execution_client(self) -> None:
        descriptor = resolve_adapter("KALSHI")
        self.assertTrue(descriptor.exec_config_path.endswith("KalshiExecClientConfig"))
        self.assertTrue(descriptor.exec_factory_path.endswith("KalshiLiveExecClientFactory"))

    def test_demo_and_live_use_their_own_hosts_and_credentials(self) -> None:
        descriptor = resolve_adapter("KALSHI")
        for mode, host in (("demo", "demo.kalshi.co"), ("live", "external-api.kalshi.com")):
            config = instantiate_config(descriptor.exec_config_path, {"environment": adapter_environment("KALSHI", mode)})
            self.assertIn(host, config.resolved_base_url_http())
        names = {row["environment_variable"] for row in credential_requirements(descriptor, "demo")}
        self.assertEqual(names, {"KALSHI_DEMO_API_KEY", "KALSHI_DEMO_API_SECRET"})
        with patch.dict(os.environ, {"KALSHI_DEMO_API_KEY": "k", "KALSHI_DEMO_API_SECRET": "s", "KALSHI_LIVE_API_KEY": "other"}):
            self.assertEqual(credential_options(descriptor, "demo", descriptor.exec_config_path), {"api_key": "k", "api_secret": "s"})

    def test_hedging_is_refused_when_the_client_is_built(self) -> None:
        from nautilus_trader.adapters.kalshi.execution import KalshiExecutionClient

        config = instantiate_config(resolve_adapter("KALSHI").exec_config_path, {"oms_type": "HEDGING"})
        with self.assertRaisesRegex(ValueError, "NETTING"):
            KalshiExecutionClient(None, None, None, None, None, None, config)

    def test_trading_capabilities(self) -> None:
        self.assertEqual(position_mode.position_mode_kind("KALSHI"), "fixed")
        self.assertEqual(venue_trading("KALSHI").native_oms, "NETTING")
        self.assertEqual(live_bar_type("KALSHI", "BTC-USD-PERP.KALSHI-1-MINUTE-LAST-EXTERNAL"),
                         "BTC-USD-PERP.KALSHI-1-MINUTE-LAST-INTERNAL")
        record = {"venues": [{"account_type": "MARGIN", "oms_type": "NETTING"}],
                  "markets": [{"instrument_id": "BTC-USD-PERP.KALSHI", "bar_type": "BTC-USD-PERP.KALSHI-1-MINUTE-LAST-INTERNAL"}]}
        self.assertEqual(venue_gaps("KALSHI", "demo", record, required_order_types=("MARKET", "LIMIT")), [])
        refused = venue_gaps("KALSHI", "demo", record, required_order_types=("STOP_MARKET",))
        self.assertEqual([hit.capability for hit in refused], ["order_type"])
        refused = venue_gaps("KALSHI", "demo", record, required_operations=("order_list",))
        self.assertTrue(refused)
        self.assertEqual(venue_gaps("KALSHI", "demo", record, required_operations=("modify",)), [])
        self.assertEqual(venue_gaps("KALSHI", "live", record), [])


class KalshiListingTests(unittest.TestCase):
    def test_only_crypto_perpetuals_are_listed_under_one_name_on_both_exchanges(self) -> None:
        payload = {"markets": [
            {"ticker": "KXBTCPERP1", "asset_class": "Crypto", "status": "active"},
            {"ticker": "KXETHPERP", "asset_class": "Crypto", "status": "closed"},
            {"ticker": "KXKSHIBPERP1", "asset_class": "Crypto", "status": "active"},
            {"ticker": "KXGONEPERP1", "asset_class": "Crypto", "status": "inactive"},
            {"ticker": "KXAAPLPERP1", "asset_class": "Equities", "status": "active"},
        ]}
        self.assertEqual(listing.parse_listing("KALSHI", payload),
                         ["BTC-USD-PERP.KALSHI", "ETH-USD-PERP.KALSHI", "KSHIB-USD-PERP.KALSHI"])

    def test_demo_and_live_lists_come_from_their_own_hosts(self) -> None:
        self.assertIn("demo", kalshi_listing.LISTING_HOSTS["demo"])
        self.assertNotIn("demo", kalshi_listing.LISTING_HOSTS["live"])
        self.assertIn("/margin/markets", kalshi_listing.LISTING_PATH)
        self.assertTrue(listing.needs_listing("KALSHI", "demo"))


class _Client:
    def __init__(self, answer) -> None:
        self.request = AsyncMock(side_effect=[answer])


class KalshiAccountTests(unittest.TestCase):
    def test_balance_row_is_the_subaccount_with_the_computed_available_balance(self) -> None:
        client = _Client({"subaccount_balances": [
            {"subaccount": 1, "account_equity": "1"},
            {"subaccount": 0, "account_equity": "4999.90", "available_balance": "4998.77", "initial_margin": "1.12"}]})
        rows = asyncio.run(kalshi_account._kalshi(client, 0))
        self.assertEqual((rows[0]["currency"], rows[0]["total"], rows[0]["free"], rows[0]["margin_used"]),
                         ("USD", "4999.90", "4998.77", "1.12"))
        self.assertEqual(client.request.await_args.kwargs["params"], {"compute_available_balance": "true"})

    def test_refused_key_is_an_authentication_failure(self) -> None:
        from nautilus_trader.adapters.kalshi.http import KalshiRequestError

        client = _Client(None)
        client.request = AsyncMock(side_effect=KalshiRequestError("refused", status=401))
        with self.assertRaises(account_readers.AccountSnapshotError) as caught:
            asyncio.run(kalshi_account._kalshi(client, 0))
        self.assertEqual(credential_check.classify("KALSHI", caught.exception).code, "authentication_failed")

    def test_refusals_are_told_apart_by_status_and_details(self) -> None:
        # Answers measured on demo 2026-11-11 (EP-347). ``details`` is set by hand: the installed
        # wheel's KalshiError may predate the field, which the reader then simply does not see.
        from nautilus_trader.adapters.kalshi.http import KalshiRequestError

        cases = (
            (401, "authentication_error", "INCORRECT_API_KEY_SIGNATURE", "authentication_failed", "INCORRECT_API_KEY_SIGNATURE"),
            (401, "authentication_error", "NOT_FOUND", "environment_mismatch", "NOT_FOUND"),
            (401, "header_timestamp_expired", None, "timestamp_rejected", "header_timestamp_expired"),
            (401, "authentication_error", None, "authentication_failed", "authentication_error"),
            (403, "forbidden", None, "permission_missing", "HTTP 403"),
        )
        for status, code, details, expected, venue_code in cases:
            error = KalshiRequestError("refused", status=status, code=code)
            error.details = details
            client = _Client(None)
            client.request = AsyncMock(side_effect=error)
            with self.subTest(status=status, code=code, details=details), \
                    self.assertRaises(account_readers.AccountSnapshotError) as caught:
                asyncio.run(kalshi_account._kalshi(client, 0))
            failure = credential_check.classify("KALSHI", caught.exception)
            self.assertEqual((failure.code, failure.venue_code, failure.missing), (expected, venue_code, []))
            self.assertIn(code, failure.venue_message)

    def test_settlement_currency_warns_about_an_empty_account(self) -> None:
        self.assertEqual(kalshi_credentials.SETTLEMENT_CURRENCY, "USD")
        self.assertIsNotNone(credential_check._websocket_check("KALSHI"))


class KalshiAccessTests(unittest.TestCase):
    """EP-347: perpetuals enabled for the account, and the key's scopes."""

    CONFIG = SimpleNamespace(api_key="key-1", api_secret=PEM, proxy_url=None,
                             resolved_base_url_http=lambda: "https://external-api.demo.kalshi.co/trade-api/v2")

    def access(self, enabled, keys):
        answers = {"/margin/enabled": enabled, "/api_keys": keys}

        async def request(_self, method, path, *args, **kwargs):
            answer = answers[path]
            if isinstance(answer, Exception):
                raise answer
            return answer

        with patch("nautilus_trader.adapters.kalshi.http.KalshiHttpClient.request", request):
            return asyncio.run(kalshi_account.read_kalshi_access(self.CONFIG, 5))

    def permissions(self, enabled, keys):
        with patch("algorover.venues.kalshi.account.read_kalshi_access", AsyncMock(return_value=(enabled, keys))):
            return asyncio.run(kalshi_credentials.permission_check(self.CONFIG))

    def test_the_account_flag_and_this_keys_scopes_are_read(self) -> None:
        keys = {"api_keys": [{"api_key_id": "other", "scopes": ["read"]},
                             {"api_key_id": "key-1", "key_type": "ed25519", "scopes": ["read", "write"]}]}
        self.assertEqual(self.access({"enabled": True}, keys), (True, ["read", "write"]))
        self.assertEqual(self.access({"enabled": False}, {"api_keys": []}), (False, None))
        with self.assertRaises(account_readers.AccountSnapshotError):
            self.access({}, keys)

    def test_a_refused_access_read_is_classified_like_the_account_read(self) -> None:
        from nautilus_trader.adapters.kalshi.http import KalshiRequestError

        with self.assertRaises(account_readers.AccountSnapshotError) as caught:
            self.access(KalshiRequestError("refused", status=403, code="forbidden"), {"api_keys": []})
        self.assertEqual(credential_check.classify("KALSHI", caught.exception).code, "permission_missing")

    def test_perpetuals_not_enabled_is_named_before_the_scopes(self) -> None:
        with self.assertRaises(CheckFailure) as caught:
            self.permissions(False, ["read", "write"])
        self.assertEqual((caught.exception.code, caught.exception.venue_code),
                         ("account_mode_unsupported", "margin_enabled=false"))

    def test_disabled_margin_does_not_query_keys(self) -> None:
        # When the account is known not to be enabled, a refusal from the later permissions API must not override this definite reason.
        from nautilus_trader.adapters.kalshi.http import KalshiRequestError

        self.assertEqual(self.access({"enabled": False}, KalshiRequestError("forbidden", status=403)),
                         (False, None))

    def test_trade_child_scope_is_sufficient_but_transfer_is_not(self) -> None:
        # The trade sub-scope is enough to place orders; the user need not grant the app full write permissions such as transfers.
        self.assertIs(self.permissions(True, ["read", "write::trade"]), True)
        with self.assertRaises(CheckFailure) as caught:
            self.permissions(True, ["read", "write::transfer"])
        self.assertEqual(caught.exception.missing, ["trade"])

    def test_unknown_key_permissions_keep_the_unverified_boundary_and_reason(self) -> None:
        # Keep the permission-unknown flag and only add the skip reason; the frontend shows it as a check-scope note.
        with patch.object(credential_check, "_exec_config", return_value=self.CONFIG), \
                patch.object(account_readers, "read_initial_balances", AsyncMock(return_value=[
                    {"currency": "USD", "total": "100", "free": "100", "used": "0"}])), \
                patch.object(kalshi_account, "read_kalshi_access", AsyncMock(return_value=(True, None))), \
                patch.object(kalshi_credentials, "websocket_check", AsyncMock()):
            result = credential_check.check_credentials("KALSHI", "demo")
        self.assertEqual(result["result"], "ok")
        self.assertIn({"code": "permissions_unverified"}, result.get("warnings", []))
        self.assertEqual(next(step for step in result["steps"] if step["step"] == "permissions"),
                         {"step": "permissions", "status": "skipped", "code": "permission_info_unavailable"})

    def test_missing_scopes_name_the_permission(self) -> None:
        for scopes, missing in ((["read"], ["trade"]), (["write"], ["reading"]), ([], ["reading", "trade"])):
            with self.subTest(scopes=scopes), self.assertRaises(CheckFailure) as caught:
                self.permissions(True, scopes)
            self.assertEqual((caught.exception.code, caught.exception.missing), ("permission_missing", missing))
        self.assertIs(self.permissions(True, ["read", "write"]), True)
        self.assertIs(self.permissions(True, None), False)

    def test_a_403_on_the_balance_read_is_explained_by_the_permission_step(self) -> None:
        refused = account_readers.AccountSnapshotError("permission_missing", venue_code="HTTP 403", venue_message="forbidden")

        async def read(*_args, **_kwargs):
            raise refused

        with patch.object(credential_check, "_exec_config", lambda venue, mode: self.CONFIG), \
                patch("algorover.venues.account_readers.read_initial_balances", read), \
                patch("algorover.venues.kalshi.account.read_kalshi_access", AsyncMock(return_value=(False, None))):
            result = credential_check.check_credentials("KALSHI", "live")
        self.assertEqual(result["result"], "account_mode_unsupported")
        self.assertEqual([(s["step"], s["status"]) for s in result["steps"]],
                         [("fields", "passed"), ("rest", "failed"), ("permissions", "failed")])
        self.assertEqual(result["steps"][1]["venue_code"], "HTTP 403")


class KalshiCredentialTests(unittest.TestCase):
    FIELDS = {"api_key": "KALSHI_DEMO_API_KEY", "api_secret": "KALSHI_DEMO_API_SECRET"}

    def test_a_pasted_pem_is_stored_on_one_line_and_still_signs(self) -> None:
        from nautilus_trader.adapters.kalshi.http import KalshiSigner

        values = CredentialsService._values({"values": {"api_secret": PEM + "\r\n"}}, self.FIELDS, require=True)
        self.assertNotIn("\n", values["api_secret"])
        self.assertNotIn("\r", values["api_secret"])
        self.assertTrue(KalshiSigner("k", values["api_secret"]).headers("GET", "/x")["KALSHI-ACCESS-SIGNATURE"])

    def test_other_values_stay_single_line(self) -> None:
        from algorover_core.runtime_operations import OwnerFailure

        for fields, value in ((self.FIELDS, {"api_key": "a\nb"}),
                              ({"api_secret": "BINANCE_DEMO_API_SECRET"}, {"api_secret": "a\nb"})):
            with self.subTest(value=value), self.assertRaises(OwnerFailure):
                CredentialsService._values({"values": value}, fields, require=True)
