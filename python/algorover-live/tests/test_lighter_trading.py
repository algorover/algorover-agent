"""Verify the Lighter demo/live environments, credentials, account identity, manifest and account reads."""

from __future__ import annotations

import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from algorover.venues.capabilities import venue_trading

from algorover.venues.adapters import instantiate_config, resolve_adapter
from algorover.venues import account_readers, credential_check, listing
from algorover.venues.environment import adapter_environment, credential_options, credential_requirements
from algorover.venues.node_blueprint import venue_account_id
from algorover.venues.lighter import account as lighter_account
from algorover.venues.lighter import credentials as lighter_credentials


class _Response:
    def __init__(self, status: int, payload: object) -> None:
        self.status = status
        self.body = json.dumps(payload).encode()


class _HttpClient:
    """Replaces the native HTTP client and records request URLs; the tests do not access the venue."""

    requested: list[str] = []
    answer: _Response = _Response(200, {})

    def __init__(self, **_options: object) -> None:
        pass

    async def get(self, url: str, **_options: object) -> _Response:
        type(self).requested.append(url)
        return type(self).answer


ACCOUNT = {"code": 200, "accounts": [{"account_index": 281, "total_asset_value": "1250.5",
                                      "available_balance": "1000.25", "cross_initial_margin_requirement": "40",
                                      "positions": [{"symbol": "BTC", "unrealized_pnl": "-15.816346"},
                                                    {"symbol": "ETH", "unrealized_pnl": "3.5"},
                                                    {"symbol": "SOL", "unrealized_pnl": "0.000000"}]}]}


class LighterTradingTests(unittest.TestCase):
    def test_modes_map_to_testnet_and_mainnet(self) -> None:
        self.assertEqual(adapter_environment("LIGHTER", "demo"), "TESTNET")
        self.assertEqual(adapter_environment("LIGHTER", "live"), "MAINNET")
        descriptor = resolve_adapter("LIGHTER")
        for mode, name in (("demo", "TESTNET"), ("live", "MAINNET")):
            config = instantiate_config(descriptor.exec_config_path, {"environment": adapter_environment("LIGHTER", mode)})
            self.assertEqual(str(config.environment), f"LighterEnvironment.{name}")

    def test_credentials_are_the_private_key_and_both_indices(self) -> None:
        descriptor = resolve_adapter("LIGHTER")
        names = {item["environment_variable"] for item in credential_requirements(descriptor, "demo")}
        self.assertEqual(names, {"LIGHTER_DEMO_PRIVATE_KEY", "LIGHTER_DEMO_ACCOUNT_INDEX", "LIGHTER_DEMO_API_KEY_INDEX"})
        with patch.dict(os.environ, {"LIGHTER_DEMO_PRIVATE_KEY": "ab" * 40, "LIGHTER_DEMO_ACCOUNT_INDEX": " 281 ",
                                     "LIGHTER_DEMO_API_KEY_INDEX": "4"}):
            options = credential_options(descriptor, "demo", descriptor.exec_config_path)
        # The native client must receive integer indices; the text in the config file is not passed through as is.
        self.assertEqual(options, {"private_key": "ab" * 40, "account_index": 281, "api_key_index": 4})

    def test_an_index_that_is_not_a_number_is_named(self) -> None:
        descriptor = resolve_adapter("LIGHTER")
        with patch.dict(os.environ, {"LIGHTER_LIVE_PRIVATE_KEY": "ab" * 40, "LIGHTER_LIVE_ACCOUNT_INDEX": "main",
                                     "LIGHTER_LIVE_API_KEY_INDEX": "4"}), \
                self.assertRaisesRegex(ValueError, "account index must be a whole number"):
            credential_options(descriptor, "live", descriptor.exec_config_path)

    def test_decimal_and_explicit_hex_indices_share_canonical_identity(self) -> None:
        descriptor = resolve_adapter("LIGHTER")
        for mode in ("demo", "live"):
            prefix = f"LIGHTER_{mode.upper()}_"
            expected = None
            for account, key in (("2853", "4"), ("002853", "0004"),
                                 ("0x0000000000000b25", "0x0000000000000004"),
                                 (" 0X0B25 ", " 0X04 ")):
                with self.subTest(mode=mode, account=account), patch.dict(os.environ, {
                    prefix + "PRIVATE_KEY": "ab" * 40, prefix + "ACCOUNT_INDEX": account,
                    prefix + "API_KEY_INDEX": key,
                }, clear=True):
                    options = credential_options(descriptor, mode, descriptor.exec_config_path)
                    config = credential_check._exec_config("LIGHTER", mode)
                self.assertEqual((options["account_index"], options["api_key_index"]), (2853, 4))
                self.assertEqual((config.account_index, config.api_key_index), (2853, 4))
                identity = venue_account_id(options, "LIGHTER", mode)
                expected = expected or identity
                self.assertEqual(identity, expected)

    def test_invalid_indices_fail_fields_before_any_exchange_call(self) -> None:
        # All inputs live only in the temporary process environment; any account read or private stream call fails the regression.
        cases = [(field, value) for field in ("ACCOUNT_INDEX", "API_KEY_INDEX")
                 for value in ("0x", "0xgg", "-1", "-0", "-0x1", "+4", "1.5", "1e2", "1_0", " ")]
        cases.extend((("ACCOUNT_INDEX", hex(2**48 - 1)), ("API_KEY_INDEX", "0x3"),
                      ("API_KEY_INDEX", "0xff")))
        for mode in ("demo", "live"):
            prefix = f"LIGHTER_{mode.upper()}_"
            for field, value in cases:
                with self.subTest(mode=mode, field=field, value=value), patch.dict(os.environ, {
                    prefix + "PRIVATE_KEY": "ab" * 40, prefix + "ACCOUNT_INDEX": "2853",
                    prefix + "API_KEY_INDEX": "4", prefix + field: value,
                }, clear=True), patch.object(account_readers, "read_initial_balances", new_callable=AsyncMock) as read, \
                        patch.object(lighter_credentials, "websocket_check", AsyncMock()) as streams:
                    result = credential_check.check_credentials("LIGHTER", mode)
                    read.assert_not_awaited()
                    streams.assert_not_awaited()
                self.assertEqual(result["result"], "credentials_invalid")
                self.assertEqual([(step["step"], step["status"], step["code"]) for step in result["steps"]],
                                 [("fields", "failed", "credentials_invalid")])
                self.assertIsNone(result["steps"][0]["venue_code"])
                self.assertEqual(result["balances"], [])
                self.assertNotIn("ab" * 40, json.dumps(result))

    def test_empty_index_remains_a_missing_credential(self) -> None:
        with patch.dict(os.environ, {"LIGHTER_DEMO_PRIVATE_KEY": "ab" * 40,
                                     "LIGHTER_DEMO_ACCOUNT_INDEX": "", "LIGHTER_DEMO_API_KEY_INDEX": "4"}, clear=True), \
                patch.object(account_readers, "read_initial_balances", new_callable=AsyncMock) as read:
            result = credential_check.check_credentials("LIGHTER", "demo")
        self.assertEqual(result["result"], "credentials_missing")
        read.assert_not_awaited()

    def test_the_account_index_is_the_account_identity(self) -> None:
        # Changing the key does not change the account; a change in either the environment or the account index changes the account identity.
        first = venue_account_id({"private_key": "k1", "account_index": 281, "api_key_index": 4}, "LIGHTER", "demo")
        self.assertEqual(first, venue_account_id({"private_key": "k2", "account_index": 281, "api_key_index": 4},
                                                 "LIGHTER", "demo"))
        self.assertNotEqual(first, venue_account_id({"private_key": "k1", "account_index": 282}, "LIGHTER", "demo"))
        self.assertNotEqual(first, venue_account_id({"private_key": "k1", "account_index": 281}, "LIGHTER", "live"))

    def test_reserved_key_slots_and_invalid_account_indices_are_refused(self) -> None:
        descriptor = resolve_adapter("LIGHTER")
        for field, value in (("API_KEY_INDEX", "3"), ("API_KEY_INDEX", "255"),
                             ("ACCOUNT_INDEX", str(2**48 - 1))):
            with self.subTest(field=field, value=value), patch.dict(os.environ, {
                "LIGHTER_DEMO_PRIVATE_KEY": "ab" * 40, "LIGHTER_DEMO_ACCOUNT_INDEX": "281",
                "LIGHTER_DEMO_API_KEY_INDEX": "4", f"LIGHTER_DEMO_{field}": value,
            }), self.assertRaisesRegex(ValueError, "must be between"):
                credential_options(descriptor, "demo", descriptor.exec_config_path)

    def test_position_mode_is_fixed_one_way(self) -> None:
        from algorover.venues.position_mode import read_account_position_mode

        reading = read_account_position_mode("LIGHTER", "demo", {"account_type": "MARGIN"})
        self.assertEqual((reading.mode, reading.source), ("one_way", "fixed"))

    def test_listing_keeps_active_perpetuals_only(self) -> None:
        payload = {"code": 200, "order_book_details": [
            {"symbol": "BTC", "market_type": "perp", "status": "active"},
            {"symbol": "NVDA", "market_type": "perp", "status": "active"},
            {"symbol": "OLD", "market_type": "perp", "status": "inactive"},
        ], "spot_order_book_details": [{"symbol": "ETH/USDC", "market_type": "spot", "status": "active"}]}
        self.assertEqual(listing.parse_listing("LIGHTER", payload), ["BTC-PERP.LIGHTER", "NVDA-PERP.LIGHTER"])
        with self.assertRaises(listing.ListingError):
            listing.parse_listing("LIGHTER", {"code": 20001, "message": "invalid"})

    def test_live_bars_are_the_steps_backtests_also_have(self) -> None:
        trading = venue_trading("LIGHTER")
        self.assertEqual(trading.live_bars, frozenset({"1-MINUTE", "5-MINUTE", "15-MINUTE", "30-MINUTE",
                                                       "1-HOUR", "4-HOUR", "12-HOUR", "1-DAY"}))
        self.assertEqual((trading.leverage_control, trading.external_bars_as), ("venue_account", "external"))


class LighterBlueprintTests(unittest.TestCase):
    def _blueprint(self, mode: str, **record):
        from algorover.venues.node_blueprint import build_blueprint

        prefix = f"LIGHTER_{mode.upper()}_"
        with patch.dict(os.environ, {prefix + "PRIVATE_KEY": "ab" * 40, prefix + "ACCOUNT_INDEX": "2853",
                                     prefix + "API_KEY_INDEX": "4"}):
            return build_blueprint(venue="LIGHTER", mode=mode, venue_record={"account_type": "MARGIN", **record},
                                   markets=[{"instrument_id": "BTC-PERP.LIGHTER"}])

    def test_no_mode_carries_the_integrator_or_submits_its_approval(self) -> None:
        for mode, environment in (("demo", "TESTNET"), ("live", "MAINNET")):
            config = self._blueprint(mode).exec_clients["LIGHTER"]
            self.assertFalse(config.integrator_attribution, mode)
            self.assertFalse(config.submit_integrator_approval, mode)
            self.assertEqual(str(config.environment), f"LighterEnvironment.{environment}")
        config = self._blueprint("demo").exec_clients["LIGHTER"]
        self.assertEqual((config.account_index, config.api_key_index), (2853, 4))

    def test_preset_cannot_override_account_credentials_or_attribution(self) -> None:
        options = {"account_index": 999, "api_key_index": 7, "private_key": "cd" * 40,
                   "integrator_attribution": True, "submit_integrator_approval": True}
        blueprint = self._blueprint("demo", adapter_options=options)
        config = blueprint.exec_clients["LIGHTER"]
        self.assertEqual((config.account_index, config.api_key_index, config.private_key), (2853, 4, "ab" * 40))
        self.assertFalse(config.integrator_attribution)
        self.assertFalse(config.submit_integrator_approval)

    def test_preset_cannot_switch_demo_to_mainnet(self) -> None:
        with self.assertRaisesRegex(ValueError, "requires environment=TESTNET"):
            self._blueprint("demo", adapter_options={"environment": "MAINNET"})

    def test_hedging_is_refused_before_node_creation(self) -> None:
        from algorover_core.trading.protocol import ProtocolError

        with self.assertRaisesRegex(ProtocolError, "NETTING"):
            self._blueprint("demo", oms_type="HEDGING")

    def test_official_endpoint_cannot_switch_the_account_environment(self) -> None:
        for mode, other in (("demo", "mainnet"), ("live", "testnet")):
            for field, scheme in (("base_url_http", "https"), ("base_url_ws", "wss")):
                with self.subTest(mode=mode, field=field), self.assertRaisesRegex(ValueError, "conflicts with"):
                    self._blueprint(mode, adapter_options={field: f"{scheme}://{other}.zklighter.elliot.ai/stream"})

    def test_explicit_local_gateway_remains_available_for_tests(self) -> None:
        config = self._blueprint("demo", adapter_options={"base_url_http": "http://127.0.0.1:8022"}).exec_clients["LIGHTER"]
        self.assertEqual(config.base_url_http, "http://127.0.0.1:8022")


class LighterAccountReadTests(unittest.TestCase):
    def setUp(self) -> None:
        _HttpClient.requested = []
        _HttpClient.answer = _Response(200, ACCOUNT)
        patcher = patch("nautilus_trader.core.nautilus_pyo3.HttpClient", _HttpClient)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_starting_capital_is_the_usdc_equity_of_the_testnet_account(self) -> None:
        from nautilus_trader.core.nautilus_pyo3 import LighterEnvironment

        config = SimpleNamespace(environment=LighterEnvironment.TESTNET, base_url_http=None,
                                 account_index=281, proxy_url=None)
        rows = asyncio.run(account_readers.read_initial_balances("LIGHTER", config, "demo", "USDT", timeout_seconds=5))
        self.assertEqual([(row["currency"], row["total"]) for row in rows], [("USDC", "1250.5")])
        self.assertEqual(_HttpClient.requested,
                         ["https://testnet.zklighter.elliot.ai/api/v1/account?by=index&value=281"])

    def test_snapshot_reads_the_account_the_execution_client_trades(self) -> None:
        client = SimpleNamespace(_client=SimpleNamespace(base_url="https://mainnet.zklighter.elliot.ai",
                                                         account_index=281),
                                 _config=SimpleNamespace(proxy_url=None), account_id="LIGHTER-281", id="LIGHTER")
        rows = asyncio.run(account_readers.read_account_snapshot("LIGHTER", client))
        self.assertEqual((rows[0]["total"], rows[0]["free"], rows[0]["margin_used"]), ("1250.5", "1000.25", "40"))
        self.assertEqual(rows[0]["account_id"], "LIGHTER-281")
        # The account row has no total unrealized P&L field, so the unrealized P&L of each position is summed.
        self.assertEqual(rows[0]["unrealized_pnl"], "-12.316346")

    def test_startup_read_rejects_the_opposite_environment_endpoint(self) -> None:
        config = SimpleNamespace(environment="TESTNET", base_url_http="https://mainnet.zklighter.elliot.ai",
                                 account_index=281, proxy_url=None)
        with self.assertRaisesRegex(account_readers.AccountSnapshotError, "unsupported_environment"):
            asyncio.run(account_readers.read_initial_balances("LIGHTER", config, "demo", "USDC", timeout_seconds=5))
        self.assertEqual(_HttpClient.requested, [])

    def test_unrealized_pnl_is_zero_when_flat_and_unknown_without_a_position_list(self) -> None:
        config = SimpleNamespace(environment=None, base_url_http=None, account_index=281, proxy_url=None)
        client = SimpleNamespace(_client=SimpleNamespace(base_url="https://mainnet.zklighter.elliot.ai",
                                                         account_index=281),
                                 _config=config, account_id="LIGHTER-281", id="LIGHTER")
        account = {key: value for key, value in ACCOUNT["accounts"][0].items() if key != "positions"}
        for positions, expected in (([], "0"), (None, None)):
            row = dict(account, **({} if positions is None else {"positions": positions}))
            _HttpClient.answer = _Response(200, {"code": 200, "accounts": [row]})
            rows = asyncio.run(account_readers.read_account_snapshot("LIGHTER", client))
            self.assertEqual(rows[0]["unrealized_pnl"], expected)

    def test_an_unknown_account_is_not_a_zero_balance(self) -> None:
        _HttpClient.answer = _Response(200, {"code": 200, "accounts": []})
        config = SimpleNamespace(environment=None, base_url_http=None, account_index=999, proxy_url=None)
        with self.assertRaisesRegex(account_readers.AccountSnapshotError, "account_not_found"):
            asyncio.run(account_readers.read_initial_balances("LIGHTER", config, "live", "USDT", timeout_seconds=5))

    def test_wrong_account_and_unsuccessful_response_are_refused(self) -> None:
        for payload, reason in (({"code": 200, "accounts": [{"index": 999}]}, "ambiguous_account"),
                                ({"code": 21100, "accounts": ACCOUNT["accounts"]}, "invalid_response")):
            with self.subTest(reason=reason):
                _HttpClient.answer = _Response(200, payload)
                with self.assertRaisesRegex(account_readers.AccountSnapshotError, reason):
                    asyncio.run(lighter_account._lighter("https://testnet.example", 281, None))

    def test_missing_amounts_stay_unknown(self) -> None:
        _HttpClient.answer = _Response(200, {"code": 200, "accounts": [{"index": 281}]})
        rows = asyncio.run(lighter_account._lighter("https://testnet.example", 281, None))
        self.assertIsNone(rows[0]["total"])
        self.assertIsNone(rows[0]["free"])
        self.assertIsNone(rows[0]["unrealized_pnl"])


class LighterCredentialCheckTests(unittest.TestCase):
    """Verify that only a private subscription counts as successful authentication; all tests use an offline transport."""

    def _login(self, messages: tuple[str, ...], error: Exception | None = None):
        from algorover.venues import credential_check
        from nautilus_trader.core import nautilus_pyo3 as native

        calls: list[tuple[str, object]] = []

        class Http:
            def __init__(self, **options):
                calls.append(("http", options))

            def auth_token(self):
                calls.append(("token", None))
                return "private-auth-token"

        class Stream:
            def __init__(self, **options):
                calls.append(("ws", options))

            async def connect(self, loop, handler):
                self.handler = handler

            async def set_execution_context(self, account, index):
                calls.append(("context", index))

            async def subscribe_account_streams(self, index, token):
                calls.append(("subscribe", index))
                if error is not None:
                    raise error
                for name in messages:
                    self.handler(("account_stream_ready", name))

            async def close(self):
                calls.append(("closed", None))

        config = SimpleNamespace(environment=native.LighterEnvironment.TESTNET, base_url_http=None,
                                 base_url_ws=None, proxy_url="http://proxy.invalid:8080", private_key="ab" * 40,
                                 account_index=281, api_key_index=4)
        with patch.object(native, "LighterHttpClient", Http, create=True), \
                patch.object(native, "LighterWebSocketClient", Stream, create=True), \
                patch.object(credential_check, "WEBSOCKET_TIMEOUT_SECONDS", 0.01):
            try:
                asyncio.run(lighter_credentials.websocket_check(config))
            finally:
                self.assertEqual(calls[-1][0], "closed")
                self.assertEqual({name for name, _ in calls} - {"http", "ws", "context", "token", "subscribe", "closed"}, set())
        return calls

    def test_only_authenticated_private_streams_succeed(self) -> None:
        calls = self._login(("orders", "trades"))
        self.assertEqual(dict(calls)["context"], 281)
        self.assertFalse(dict(calls)["http"]["integrator_attribution"])
        self.assertEqual(dict(calls)["http"]["proxy_url"], dict(calls)["ws"]["proxy_url"])

    def test_public_or_partial_stream_readiness_does_not_prove_authentication(self) -> None:
        from algorover.venues.credential_check import CheckFailure

        for messages in (("user_stats",), ("orders",), ()):
            with self.subTest(messages=messages), self.assertRaises(CheckFailure) as caught:
                self._login(messages)
            self.assertEqual(caught.exception.code, "network_unreachable")

    def test_authentication_refusal_keeps_no_token_in_result(self) -> None:
        from algorover.venues.credential_check import CheckFailure

        with self.assertRaises(CheckFailure) as caught:
            self._login((), RuntimeError("invalid auth private-auth-token"))
        self.assertEqual(caught.exception.code, "authentication_failed")
        self.assertNotIn("private-auth-token", caught.exception.detail)

    def test_account_read_alone_cannot_return_a_successful_check(self) -> None:
        from algorover.venues import credential_check

        refusal = credential_check.CheckFailure("authentication_failed")
        with patch.object(credential_check, "_exec_config", return_value=SimpleNamespace()), \
                patch.object(account_readers, "read_initial_balances", new=AsyncMock(return_value=[
                    {"currency": "USDC", "total": "100", "free": "100"},
                ])), patch.object(lighter_credentials, "websocket_check", AsyncMock(side_effect=refusal)):
            result = credential_check.check_credentials("LIGHTER", "demo")
        self.assertEqual(result["result"], "authentication_failed")
        self.assertEqual(result["steps"][-1]["step"], "websocket")
        self.assertIn({"code": "permissions_unverified"}, result["warnings"])

    def test_empty_balance_warning_is_not_replaced_by_permission_warning(self) -> None:
        from algorover.venues import credential_check

        with patch.object(credential_check, "_exec_config", return_value=SimpleNamespace()), \
                patch.object(account_readers, "read_initial_balances", new=AsyncMock(return_value=[
                    {"currency": "USDC", "total": "0", "free": "0"},
                ])), patch.object(lighter_credentials, "websocket_check", AsyncMock()):
            result = credential_check.check_credentials("LIGHTER", "demo")
        self.assertEqual(result["result"], "ok")
        self.assertEqual({row["code"] for row in result["warnings"]}, {"permissions_unverified", "balance_empty"})

    def test_unknown_balance_is_not_reported_as_empty(self) -> None:
        from algorover.venues import credential_check

        with patch.object(credential_check, "_exec_config", return_value=SimpleNamespace()), \
                patch.object(account_readers, "read_initial_balances", new=AsyncMock(return_value=[
                    {"currency": "USDC", "total": None, "free": None},
                ])), patch.object(lighter_credentials, "websocket_check", AsyncMock()):
            result = credential_check.check_credentials("LIGHTER", "demo")
        self.assertEqual(result["warnings"], [{"code": "permissions_unverified"}])


class LighterPublicPreflightTests(unittest.TestCase):
    def test_public_provider_never_resolves_credentials(self) -> None:
        from algorover.venues.live_instruments import open_public_live_instrument_provider
        from nautilus_trader.adapters.lighter.providers import LighterInstrumentProvider
        from nautilus_trader.core import nautilus_pyo3 as native

        with patch.object(native, "LighterHttpClient", create=True) as client, \
                patch.object(LighterInstrumentProvider, "__init__", return_value=None) as provider:
            open_public_live_instrument_provider("LIGHTER", instrument_id="BTC-PERP.LIGHTER")
        self.assertFalse(client.call_args.kwargs["resolve_credentials"])
        self.assertFalse(client.call_args.kwargs["integrator_attribution"])
        self.assertNotIn("private_key", client.call_args.kwargs)
        self.assertEqual(provider.call_args.kwargs["product_types"], ("PERP",))


if __name__ == "__main__":
    unittest.main()
