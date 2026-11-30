"""The starting-capital read over the venues' real HTTP transport, against a loopback server only.

The selection and failure rules of the read are covered in ``test_trading_starting_capital``.
"""
from __future__ import annotations

import json
from decimal import Decimal
import unittest
from unittest.mock import patch

from algorover.trading_engine import starting_capital


class StartingCapitalHttpTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the native HTTP transport only against an ephemeral loopback server."""

    async def test_longbridge_native_http_preserves_demo_routing_and_cancels_before_loop_close(self) -> None:
        try:
            import longbridge.openapi  # noqa: F401
        except ImportError:
            self.skipTest("Longbridge SDK is optional on this platform")
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Event, Thread
        from nautilus_trader.adapters.longbridge.config import LongbridgeExecClientConfig
        from nautilus_trader.adapters.longbridge.enums import LongbridgeEnvironment
        from nautilus_trader.common.component import is_logging_initialized
        gate = Event()
        calls = []
        body = json.dumps({"code": 0, "message": "success", "data": {"list": [{"cash_infos": [
            {"currency": "HKD", "available_cash": "10", "frozen_cash": "2", "settling_cash": "3"}
        ]}]}}).encode()
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append((self.path, self.headers.get("x-papertrading")))
                if len(calls) == 2:
                    gate.wait(5)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            def log_message(self, *_args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        config = LongbridgeExecClientConfig(app_key="offline-key", app_secret="offline-secret", access_token="offline-token",
            environment=LongbridgeEnvironment.DEMO, http_url=f"http://127.0.0.1:{server.server_port}")
        before_logging = is_logging_initialized()
        try:
            amount = await starting_capital.read_starting_capital("LONGBRIDGE", "demo", config, "HKD")
            self.assertEqual(amount, 15)
            with patch.object(starting_capital, "READ_TIMEOUT_SECONDS", 0.1):
                with self.assertRaisesRegex(starting_capital.StartingCapitalError, "timeout"):
                    await starting_capital.read_starting_capital("LONGBRIDGE", "demo", config, "HKD")
            self.assertEqual(calls, [("/v1/asset/account", "true")] * 2)
            self.assertEqual(before_logging, is_logging_initialized())
        finally:
            gate.set()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    async def test_binance_http_uses_configured_host_once_and_enforces_native_timeout(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Event, Thread
        from time import monotonic
        from urllib.parse import urlsplit
        from nautilus_trader.adapters.binance.config import BinanceExecClientConfig
        from nautilus_trader.adapters.binance.common.enums import BinanceAccountType, BinanceEnvironment
        from algorover.venues.account_readers import read_initial_balances

        gate = Event()
        calls = []
        asset = {name: "0" for name in (
            "unrealizedProfit", "marginBalance", "maintMargin", "initialMargin", "positionInitialMargin",
            "openOrderInitialMargin", "crossWalletBalance", "crossUnPnl", "maxWithdrawAmount")}
        asset.update(asset="USDT", walletBalance="123.45000000", availableBalance="100")
        response = json.dumps({"feeTier": 0, "canTrade": True, "canDeposit": True, "canWithdraw": True,
                               "updateTime": 0, "assets": [asset]}).encode()
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append((urlsplit(self.path).path, self.headers.get("X-MBX-APIKEY")))
                if len(calls) == 2:
                    gate.wait(5)
                self.send_response(200)
                self.end_headers()
                try:
                    self.wfile.write(response)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            def log_message(self, *_args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        config = BinanceExecClientConfig(api_key="offline-key", api_secret="offline-secret",
            account_type=BinanceAccountType.USDT_FUTURES, environment=BinanceEnvironment.DEMO,
            base_url_http=f"http://127.0.0.1:{server.server_port}")
        try:
            rows = await read_initial_balances("BINANCE", config, "demo", "USDT", timeout_seconds=1)
            self.assertEqual(Decimal(rows[0]["total"]), Decimal("123.45"))
            start = monotonic()
            with self.assertRaises(Exception):
                await read_initial_balances("BINANCE", config, "demo", "USDT", timeout_seconds=1)
            self.assertLess(monotonic() - start, 3)
            self.assertEqual(calls, [("/fapi/v2/account", "offline-key")] * 2)
        finally:
            gate.set()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
