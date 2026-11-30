"""Regression tests for the account identity and real HTTP errors of the starting-capital read."""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from nautilus_trader.core import nautilus_pyo3 as native

from algorover.trading_engine.starting_capital import StartingCapitalError, read_starting_capital
from algorover.venues.account_readers import read_initial_balances
from algorover.venues.node_blueprint import build_blueprint
from algorover.venues.dydx.node_config import dydx_public_identity


# Fixed offline test key, never used to trade or connect to a venue.
KEY = "01" * 32
OTHER_KEY = "02" * 32


class DydxStartingCapitalIdentityTests(IsolatedAsyncioTestCase):
    async def test_blueprint_credentials_select_default_and_delegated_account(self) -> None:
        signer = native.DydxWallet.from_private_key(KEY).address()
        master = native.DydxWallet.from_private_key(OTHER_KEY).address()
        for credentials, expected_address, expected_subaccount in (
            ({"private_key": KEY, "wallet_address": signer}, signer, 0),
            ({"private_key": KEY, "wallet_address": master, "subaccount": 7}, master, 7),
        ):
            with self.subTest(subaccount=expected_subaccount):
                env = {"DYDX_DEMO_PRIVATE_KEY": KEY, "DYDX_DEMO_WALLET_ADDRESS": expected_address,
                       "DYDX_TESTNET_WALLET_ADDRESS": "stale"}
                if expected_subaccount:
                    env.update(DYDX_DEMO_SUBACCOUNT="7")
                identity = dydx_public_identity(credentials, "demo")
                http = SimpleNamespace(
                    fetch_and_cache_instruments=AsyncMock(),
                    request_account_state=AsyncMock(return_value={
                        "balances": [{"currency": "USDC", "total": "100", "free": "40"}],
                        "margins": [],
                    }),
                    cancel_all_requests=Mock(),
                )
                # Trace through the real blueprint config down to the account read, ruling out contamination from old environment variables.
                with patch.dict(os.environ, env, clear=True), patch.object(native, "DydxHttpClient", return_value=http):
                    blueprint = build_blueprint(venue="DYDX", mode="demo", venue_record={"account_type": "MARGIN"},
                                                markets=[], expected_accounts=[identity])
                    amount = await read_starting_capital("DYDX", "demo", blueprint.exec_clients["DYDX"], "USDC")
                self.assertEqual(amount, 100)
                args = http.request_account_state.await_args.kwargs
                self.assertEqual(args["address"], expected_address)
                self.assertEqual(args["subaccount_number"], expected_subaccount)
                http.fetch_and_cache_instruments.assert_not_awaited()
                http.cancel_all_requests.assert_called_once()

    async def test_native_open_position_preserves_equity_and_free_without_markets(self) -> None:
        requests = []
        payload = {"subaccount": {
            "address": "offline-wallet", "subaccountNumber": 4, "equity": "1250.25",
            "freeCollateral": "400", "updatedAtHeight": "42", "assetPositions": {},
            "openPerpetualPositions": {"ETH-USD": {
                "market": "ETH-USD", "status": "OPEN", "side": "LONG", "size": "1",
                "maxSize": "1", "entryPrice": "1000", "realizedPnl": "0",
                "createdAtHeight": "40", "createdAt": "2026-01-01T00:00:00Z",
                "sumOpen": "1", "sumClose": "0", "netFunding": "0", "unrealizedPnl": "250.25",
            }},
        }}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                requests.append(self.path)
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        config = SimpleNamespace(wallet_address="offline-wallet", private_key=None,
                                 environment=native.DydxNetwork.TESTNET, subaccount=4,
                                 base_url_http=f"http://127.0.0.1:{server.server_port}", proxy_url=None)
        try:
            with patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}):
                rows = await read_initial_balances("DYDX", config, "demo", "USDC", timeout_seconds=5,
                                                   include_margin_details=False)
            # When margin details are not loaded, the total equity and free collateral returned by the venue are still kept.
            self.assertEqual(float(rows[0]["total"]), 1250.25)
            self.assertEqual(float(rows[0]["free"]), 400)
            self.assertIsNone(rows[0]["margin_used"])
            self.assertEqual(requests, ["/v4/addresses/offline-wallet/subaccountNumber/4"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    async def test_native_http_failure_is_sanitized_and_fails_closed(self) -> None:
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                requests.append(self.path)
                body = b'{"error":"offline indexer failure"}'
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        config = SimpleNamespace(wallet_address="offline-wallet", private_key=None,
                                 environment=native.DydxNetwork.TESTNET, subaccount=0,
                                 base_url_http=f"http://127.0.0.1:{server.server_port}", proxy_url=None)
        try:
            with patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}):
                with self.assertRaises(StartingCapitalError) as failure:
                    await read_starting_capital("DYDX", "demo", config, "USDC")
            # The current native layer maps both HTTP and parse failures to ValueError; the raw exception must not reach the caller.
            self.assertEqual(str(failure.exception), "invalid_response")
            self.assertEqual(requests, ["/v4/addresses/offline-wallet/subaccountNumber/0"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
