"""EP-346: the real local proxy path, on-chain response parsing and fail-closed handling; does not connect to the venue."""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from nautilus_trader.core import nautilus_pyo3 as native

from algorover.trading_engine.credential_preflight import refuse_if_failed
from algorover.venues import credential_check
from algorover.venues.dydx import authorization as dydx_authorization
from algorover.venues.account_readers import AccountSnapshotError
from algorover.venues.dydx import credentials as dydx_credentials

# Public secp256k1 test vector: private key 1 maps to the generator G; no dependency on other crypto libraries or a real account.
KEY = "00" * 31 + "01"
PUBLIC_KEY = bytes.fromhex("0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798")
MAIN_KEY = "00" * 31 + "02"


def _payload(public_key: bytes = PUBLIC_KEY) -> dict:
    children = [{"type": "SignatureVerification", "config": base64.b64encode(public_key).decode()},
                {"type": "MessageFilter", "config": "L2R5ZHhwcm90b2NvbC5jbG9iLk1zZ1BsYWNlT3JkZXI="}]
    return {"account_authenticators": [{"id": "7", "type": "AllOf",
                                       "config": base64.b64encode(json.dumps(children).encode()).decode()}]}


def _config(network=None) -> SimpleNamespace:
    return SimpleNamespace(private_key=KEY, wallet_address=native.DydxWallet.from_private_key(MAIN_KEY).address(),
                           subaccount=7, environment=network or native.DydxNetwork.TESTNET,
                           base_url_grpc=None, base_url_http=None, grpc_rate_limit_per_second=4,
                           proxy_url="http://proxy.invalid:3128")


class AuthorizationPayloadTests(unittest.TestCase):
    def test_matches_native_derived_address_and_rejects_other_signer(self):
        signer = native.DydxWallet.from_private_key(KEY).address()
        self.assertIsNone(dydx_authorization._judge(_payload(), signer))
        other = native.DydxWallet.from_private_key(MAIN_KEY).address()
        self.assertEqual(dydx_authorization._judge(_payload(), other), "account_key_mismatch")
        self.assertEqual(dydx_authorization._judge({"account_authenticators": []}, signer), "permission_missing")

    def test_unknown_or_malformed_response_is_not_an_authorization_verdict(self):
        for payload in ({}, None, {"account_authenticators": None},
                        {"account_authenticators": [{}]},
                        {"account_authenticators": [{"config": "not-base64"}]},
                        {"account_authenticators": [{"config": base64.b64encode(b'{}').decode()}]},
                        _payload(b"bad public key")):
            with self.subTest(payload=payload), self.assertRaises(AccountSnapshotError):
                dydx_authorization._judge(payload, native.DydxWallet.from_private_key(KEY).address())

    def test_malformed_sibling_does_not_make_a_matching_authenticator_pass(self):
        payload = _payload()
        children = json.loads(base64.b64decode(payload["account_authenticators"][0]["config"]))
        children.append({"type": "MessageFilter", "config": 123})
        payload["account_authenticators"][0]["config"] = base64.b64encode(json.dumps(children).encode()).decode()
        with self.assertRaises(AccountSnapshotError):
            dydx_authorization._judge(payload, native.DydxWallet.from_private_key(KEY).address())


class AuthorizationProxyTests(unittest.IsolatedAsyncioTestCase):
    async def test_network_selection_and_read_only_request(self):
        for network, prefix in ((native.DydxNetwork.TESTNET, "https://test-dydx-rest.kingnodes.com"),
                                (native.DydxNetwork.MAINNET, "https://dydx-ops-rest.kingnodes.com")):
            config = _config(network)
            get = AsyncMock(return_value=SimpleNamespace(status=200, body=json.dumps(_payload()).encode()))
            with self.subTest(network=network), patch.object(native, "HttpClient", Mock(return_value=SimpleNamespace(get=get))) as factory:
                self.assertTrue(await dydx_credentials.permission_check(config))
                factory.assert_called_once_with(default_headers={"User-Agent": "AlgoRover"}, timeout_secs=10,
                                                proxy_url=config.proxy_url)
                get.assert_awaited_once_with(prefix + "/dydxprotocol/accountplus/authenticators/" + config.wallet_address,
                                            timeout_secs=10)
                self.assertNotIn(KEY, str(get.call_args))

    async def test_proxy_errors_and_authorization_refusals_have_distinct_results(self):
        cases = ((200, {"account_authenticators": []}, "permission_missing"),
                 (200, _payload(), "account_key_mismatch"),
                 (429, {"error": "secret"}, "venue_rate_limited"),
                 (503, {}, "venue_unavailable"), (404, {}, "unknown_error"),
                 (200, {}, "unknown_error"), (200, b"invalid-json", "unknown_error"))
        for status, payload, expected in cases:
            config = _config()
            config.private_key = "03" * 32  # The delegated key does not match the test vector.
            body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            get = AsyncMock(return_value=SimpleNamespace(status=status, body=body))
            with self.subTest(code=expected), patch.object(native, "HttpClient", return_value=SimpleNamespace(get=get)), \
                    patch.object(native, "DydxGrpcClient") as grpc:
                with self.assertRaises(credential_check.CheckFailure) as caught:
                    await dydx_credentials.permission_check(config)
                self.assertEqual(caught.exception.code, expected)
                self.assertNotIn("secret", str(caught.exception))
                grpc.connect_with_fallback.assert_not_called()

    async def test_real_http_client_routes_authorization_through_proxy_and_prepare_accepts(self):
        requests = []

        async def proxy(reader, writer):
            try:
                requests.append(await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5))
                body = json.dumps(_payload()).encode()
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: "
                             + str(len(body)).encode() + b"\r\n\r\n" + body)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(proxy, "127.0.0.1", 0)
        async with server:
            config = _config()
            config.proxy_url = f"http://user:password@127.0.0.1:{server.sockets[0].getsockname()[1]}"
            # .invalid cannot be reached directly; it passes only when the explicit proxy receives the
            # request and returns the fixed on-chain response.
            with patch.dict(dydx_authorization._REST_URLS, testnet="http://chain.invalid:8123"), \
                    patch.object(credential_check, "_exec_config", return_value=config), \
                    patch("algorover.venues.account_readers.read_initial_balances", new=AsyncMock(return_value=[])), \
                    patch.object(native, "DydxGrpcClient") as grpc:
                result = await credential_check._check("DYDX", "demo")
                self.assertEqual(result["result"], "partial")
                refuse_if_failed("DYDX", "demo", result)
                grpc.connect_with_fallback.assert_not_called()
            self.assertEqual(len(requests), 1)
            self.assertIn(b"GET http://chain.invalid:8123/dydxprotocol/accountplus/authenticators/", requests[0])
            self.assertIn(b"proxy-authorization: basic " + base64.b64encode(b"user:password").lower(), requests[0].lower())
            self.assertNotIn(KEY.encode(), requests[0])
            self.assertNotIn("password", str(result))

    async def test_https_target_uses_connect_and_proxy_failure_does_not_dial_grpc(self):
        requests = []

        async def reject(reader, writer):
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(reject, "127.0.0.1", 0)
        async with server:
            config = _config()
            config.proxy_url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            with patch.object(native, "DydxGrpcClient") as grpc:
                with self.assertRaises(credential_check.CheckFailure):
                    await dydx_credentials.permission_check(config)
                grpc.connect_with_fallback.assert_not_called()
            self.assertEqual(len(requests), 1)
            self.assertTrue(requests[0].startswith(b"CONNECT test-dydx-rest.kingnodes.com:443 "))
