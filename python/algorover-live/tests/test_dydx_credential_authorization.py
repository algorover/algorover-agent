"""EP-346: the credential check verifies the signing wallet's authorization read-only, without starting an execution client or submitting a transaction."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from nautilus_trader.core import nautilus_pyo3 as native

from algorover.venues import credential_check


# Fixed offline test key, unrelated to any real account or network.
KEY = "01" * 32
OTHER_KEY = "02" * 32


class DydxAuthorizationTests(unittest.IsolatedAsyncioTestCase):
    @contextmanager
    def fixture(self, *, delegated=True, network=None):
        config = SimpleNamespace(
            private_key=OTHER_KEY if delegated else KEY,
            wallet_address=native.DydxWallet.from_private_key(KEY).address(),
            subaccount=7, environment=network or native.DydxNetwork.TESTNET,
            base_url_grpc=None, base_url_http=None, proxy_url=None,
            grpc_rate_limit_per_second=4,
        )
        # The test double offers only read-only resolve methods; calling order placement, cancel or signed broadcast fails outright.
        resolve = AsyncMock()
        grpc = SimpleNamespace(connect_with_fallback=AsyncMock(return_value=object()))
        submitter = Mock(return_value=SimpleNamespace(resolve_authenticators=resolve))
        http = Mock(return_value=object())
        urls = Mock(return_value=["https://node.invalid"])
        with patch.object(credential_check, "_exec_config", return_value=config), \
                patch("algorover.venues.account_readers.read_initial_balances", new=AsyncMock(
                    return_value=[{"currency": "USDC", "total": "100", "free": "100"}])) as balances, \
                patch.object(native, "DydxGrpcClient", grpc), \
                patch.object(native, "DydxOrderSubmitter", submitter), \
                patch.object(native, "DydxHttpClient", http), \
                patch.object(native, "get_dydx_grpc_urls", urls):
            yield SimpleNamespace(config=config, resolve=resolve, grpc=grpc, submitter=submitter,
                                  http=http, urls=urls, balances=balances)

    async def test_delegated_authorization_uses_execution_resolver_for_selected_network(self):
        for network, mode, chain in ((native.DydxNetwork.TESTNET, "demo", "dydx-testnet-4"),
                                     (native.DydxNetwork.MAINNET, "live", "dydx-mainnet-1")):
            with self.subTest(mode=mode), self.fixture(network=network) as f:
                result = await credential_check._check("DYDX", mode)
                self.assertEqual(result["result"], "partial")
                steps = {s["step"]: s["status"] for s in result["steps"]}
                self.assertEqual(steps["account_ownership"], "passed")
                self.assertEqual(steps["websocket"], "skipped")
                f.resolve.assert_awaited_once_with()
                f.urls.assert_called_once_with(network)
                f.grpc.connect_with_fallback.assert_awaited_once_with(["https://node.invalid"])
                args = f.submitter.call_args.kwargs
                self.assertEqual((args["wallet_address"], args["subaccount_number"], args["chain_id"]),
                                 (f.config.wallet_address, 7, chain))
                self.assertEqual(args["private_key"], OTHER_KEY)
                self.assertEqual(f.http.call_args.kwargs["proxy_url"], f.config.proxy_url)
                self.assertNotIn("delegated_signer", str(result))
                self.assertNotIn(OTHER_KEY, str(result))

    async def test_main_wallet_key_needs_no_delegation_or_grpc_query(self):
        with self.fixture(delegated=False) as f:
            result = await credential_check._check("DYDX", "demo")
            self.assertIn({"step": "account_ownership", "status": "passed"},
                          [{k: s[k] for k in ("step", "status")} for s in result["steps"]])
            f.grpc.connect_with_fallback.assert_not_awaited()
            f.http.assert_not_called()
            f.submitter.assert_not_called()

    async def test_verified_results_are_accepted_by_prepare_without_claiming_full_validation(self):
        from algorover.trading_engine.credential_preflight import refuse_if_failed

        for delegated in (False, True):
            with self.subTest(delegated=delegated), self.fixture(delegated=delegated):
                result = await credential_check._check("DYDX", "demo")
                self.assertEqual(result["result"], "partial")
                refuse_if_failed("DYDX", "demo", result)

    async def test_proxy_failures_never_fall_back_to_direct_grpc_or_leak_secrets(self):
        from algorover.venues.account_readers import AccountSnapshotError

        for error, expected in ((TimeoutError("secret-proxy"), "network_unreachable"),
                                (AccountSnapshotError("query_failed", venue_code="HTTP 429"), "venue_rate_limited"),
                                (AccountSnapshotError("query_failed", venue_code="HTTP 503"), "venue_unavailable")):
            with self.subTest(code=expected), self.fixture() as f, patch(
                    "algorover.venues.dydx.authorization.read_authorization", new=AsyncMock(side_effect=error)):
                f.config.proxy_url = "http://user:secret-proxy@proxy.invalid:3128"
                result = await credential_check._check("DYDX", "demo")
                self.assertEqual(result["result"], expected)
                self.assertNotIn("secret-proxy", str(result))
                f.grpc.connect_with_fallback.assert_not_awaited()
                f.submitter.assert_not_called()

    async def test_missing_revoked_or_other_wallet_authorization_fails_without_leaking_error(self):
        cases = (
            ("Configuration error: No authenticators found for secret-wallet", "permission_missing"),
            ("Configuration error: No authenticator matches the API wallet's public key.", "account_key_mismatch"),
            ("gRPC error: status: Unavailable, message: transport error", "network_unreachable"),
            ("gRPC error: status: ResourceExhausted, message: rate limited", "venue_rate_limited"),
            ('gRPC error: status: Internal, message: "Failed to fetch authenticators from chain: '
             'status: ResourceExhausted, message: rate limited"', "venue_rate_limited"),
            ("unexpected native failure", "unknown_error"),
        )
        for message, expected in cases:
            with self.subTest(code=expected), self.fixture() as f:
                f.resolve.side_effect = RuntimeError(message + " " + OTHER_KEY + " https://user:secret@private.invalid")
                result = await credential_check._check("DYDX", "demo")
                self.assertEqual(result["result"], expected)
                self.assertEqual(result["steps"][-1]["step"], "account_ownership")
                self.assertEqual(result["steps"][-1]["status"], "failed")
                self.assertNotIn(OTHER_KEY, str(result))
                self.assertNotIn("secret", str(result))
                self.assertNotIn("private.invalid", str(result))

    async def test_authorization_deadline_cancels_read_and_reports_network_failure(self):
        cancelled = asyncio.Event()

        async def wait_forever():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        with self.fixture() as f, patch.object(credential_check, "_step_deadline", return_value=0.02):
            f.resolve.side_effect = wait_forever
            result = await credential_check._check("DYDX", "demo")
            self.assertEqual(result["result"], "network_unreachable")
            self.assertEqual(result["steps"][-1]["step"], "account_ownership")
            self.assertTrue(cancelled.is_set())

    async def test_failed_public_read_does_not_query_authorization(self):
        with self.fixture() as f:
            f.balances.side_effect = TimeoutError()
            result = await credential_check._check("DYDX", "demo")
            self.assertEqual(result["result"], "network_unreachable")
            f.grpc.connect_with_fallback.assert_not_awaited()

    async def test_connection_failure_is_not_reported_as_missing_authorization(self):
        with self.fixture() as f:
            f.grpc.connect_with_fallback.side_effect = RuntimeError(
                "gRPC error: status: Unavailable, message: All gRPC connection attempts failed")
            result = await credential_check._check("DYDX", "demo")
            self.assertEqual(result["result"], "network_unreachable")
            f.resolve.assert_not_awaited()
