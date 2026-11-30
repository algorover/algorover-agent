"""Trading capital uses one validated exchange total per start."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from algorover.trading_engine import starting_capital
from algorover.trading_engine.node import build as node_build


class StartingCapitalTests(IsolatedAsyncioTestCase):
    async def test_selects_one_currency_and_preserves_precision(self) -> None:
        rows = [{"currency": "USDT", "total": "5000"}, {"currency": "BTC", "total": "0.25"}]
        config = object()
        with patch.object(starting_capital, "read_initial_balances", AsyncMock(return_value=rows)) as read:
            amount = await starting_capital.read_starting_capital("BYBIT", "demo", config, "BTC")
        self.assertEqual(amount, 0.25)
        read.assert_awaited_once_with("BYBIT", config, "demo", "BTC",
                                      timeout_seconds=starting_capital.HTTP_TIMEOUT_SECONDS)

    async def test_missing_ambiguous_or_invalid_balance_fails_closed(self) -> None:
        cases = ([], [{"currency": "BTC", "total": "1"}],
                 [{"currency": "USDT", "total": "1"}, {"currency": "USDT", "total": "2"}],
                 *([{"currency": "USDT", "total": value}] for value in (None, "NaN", "Infinity", "0", "-1")))
        for rows in cases:
            with self.subTest(rows=rows), patch.object(starting_capital, "read_initial_balances",
                                                       AsyncMock(return_value=rows)):
                with self.assertRaises(starting_capital.StartingCapitalError):
                    await starting_capital.read_starting_capital("BINANCE", "live", object(), "USDT")

    async def test_an_account_without_the_currency_is_empty_not_unreadable(self) -> None:
        # Funds left in the spot or funding account: the futures account holds none of it.
        for rows, reason in (([], "balance_empty"), ([{"currency": "BTC", "total": "1"}], "balance_empty"),
                             ([{"currency": "USDT", "total": "0"}], "balance_empty"),
                             ([{"currency": "USDT", "total": "-1"}], "balance_empty"),
                             ([{"currency": "USDT", "total": "NaN"}], "invalid_response"),
                             ([{"currency": "USDT", "total": "1"}, {"currency": "USDT", "total": "2"}], "missing_or_ambiguous_currency")):
            with self.subTest(rows=rows), patch.object(starting_capital, "read_initial_balances", AsyncMock(return_value=rows)):
                with self.assertRaises(starting_capital.StartingCapitalError) as failed:
                    await starting_capital.read_starting_capital("BINANCE", "live", object(), "USDT")
                self.assertEqual(str(failed.exception), reason)

    async def test_timeout_cancels_private_read(self) -> None:
        cancelled = []

        async def blocked(*_args, **_kwargs):
            try:
                await asyncio.sleep(60)
            finally:
                cancelled.append(True)

        with patch.object(starting_capital, "read_initial_balances", blocked), \
             patch.object(starting_capital, "READ_TIMEOUT_SECONDS", 0.01):
            with self.assertRaisesRegex(starting_capital.StartingCapitalError, "timeout"):
                await starting_capital.read_starting_capital("BINANCE", "demo", object(), "USDT")
        self.assertEqual(cancelled, [True])

    async def test_dydx_starting_capital_reads_equity_without_loading_markets(self) -> None:
        from nautilus_trader.core import nautilus_pyo3 as native

        # With a position, total equity and free collateral differ; the strategy must keep using the venue's total equity.
        http = SimpleNamespace(
            fetch_and_cache_instruments=AsyncMock(),
            request_account_state=AsyncMock(return_value={
                "balances": [{"currency": "USDC", "total": "1250.25", "free": "400"}],
                "margins": [],
            }),
            cancel_all_requests=Mock(),
        )
        config = SimpleNamespace(wallet_address="offline-wallet", private_key=None,
                                 environment=native.DydxNetwork.TESTNET, subaccount=4,
                                 base_url_http="https://offline.invalid", proxy_url=None)
        with patch.object(native, "DydxHttpClient", return_value=http):
            amount = await starting_capital.read_starting_capital("DYDX", "demo", config, "USDC")
        self.assertEqual(amount, 1250.25)
        http.fetch_and_cache_instruments.assert_not_awaited()
        http.request_account_state.assert_awaited_once()
        self.assertEqual(http.request_account_state.await_args.kwargs["subaccount_number"], 4)
        http.cancel_all_requests.assert_called_once()

    async def test_dydx_starting_capital_timeout_fails_closed(self) -> None:
        from nautilus_trader.core import nautilus_pyo3 as native

        async def blocked(**_kwargs):
            await asyncio.sleep(60)

        http = SimpleNamespace(fetch_and_cache_instruments=AsyncMock(),
                               request_account_state=AsyncMock(side_effect=blocked),
                               cancel_all_requests=Mock())
        config = SimpleNamespace(wallet_address="offline-wallet", private_key=None,
                                 environment=native.DydxNetwork.TESTNET, subaccount=0,
                                 base_url_http="https://offline.invalid", proxy_url=None)
        with patch.object(native, "DydxHttpClient", return_value=http), \
             patch.object(starting_capital, "READ_TIMEOUT_SECONDS", 0.01):
            with self.assertRaisesRegex(starting_capital.StartingCapitalError, "timeout"):
                await starting_capital.read_starting_capital("DYDX", "demo", config, "USDC")
        http.fetch_and_cache_instruments.assert_not_awaited()
        http.cancel_all_requests.assert_called_once()

    async def test_dydx_native_balance_with_open_position_needs_no_market_request(self) -> None:
        import json
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread
        from nautilus_trader.core import nautilus_pyo3 as native

        requests = []
        # Simulate an account with a position: equity includes unrealized P&L, and freeCollateral is lower because margin is in use.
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
                self.send_response(200 if self.path == "/v4/addresses/offline-wallet/subaccountNumber/4" else 404)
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
            with patch.dict("os.environ", {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}):
                amount = await starting_capital.read_starting_capital("DYDX", "demo", config, "USDC")
            self.assertEqual(amount, 1250.25)
            self.assertEqual(requests, ["/v4/addresses/offline-wallet/subaccountNumber/4"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


class StrategyConstructionTests(TestCase):
    def setUp(self) -> None:
        from algorover.trading_engine.node.node_host import NodeSession

        self.loop = asyncio.new_event_loop()
        self.addCleanup(self.loop.close)
        self.session = NodeSession.__new__(NodeSession)
        self.session._loop = self.loop
        self.session._starting_capital = {}
        self.session._bar_intervals = {}
        self.session.blueprint = SimpleNamespace(venue="BINANCE", exec_clients={"BINANCE": object()},
                                                 client_order_id_prefix=None)
        self.session.node = SimpleNamespace(kernel=SimpleNamespace(trader=SimpleNamespace(add_strategy=Mock())))
        self.session.engine = SimpleNamespace(prepare_strategy_modules=Mock(),
            instances=SimpleNamespace(instance_failed=Mock()))
        self.instance = {
            "instance_id": "instance-1", "actual": "starting", "short_code": "abc123",
            "spec": {"mode": "demo", "instruments": [], "resume": "auto", "package_digest": "digest",
                     "record": {"strategy": {"strategy_path": "sample:Strategy", "config_path": "sample:Config",
                                             "parameters": {"initial_capital": 1000, "order_fraction": 0.2}},
                                "venues": [{"base_currency": "USDT"}], "markets": []}},
        }

    def test_exchange_balance_reaches_strategy_without_changing_spec(self) -> None:
        from algorover.trading_engine.node import node_host
        from algorover.trading_engine import starting_capital

        with patch.object(starting_capital, "read_starting_capital", AsyncMock(return_value=2500)), \
             patch.object(node_build.StrategyFactory, "create", return_value=SimpleNamespace(id="Strategy-abc123")) as create, \
             patch("algorover_backtest_core.exposure_gate.exposure_guard_from_parameters") as guard:
            declared = self.session.build._declare(self.instance)
        self.assertIsNotNone(declared)
        self.assertEqual(create.call_args.args[0].config["initial_capital"], 2500)
        self.assertEqual(guard.call_args.args[0]["initial_capital"], 1000)
        self.assertEqual(self.instance["spec"]["record"]["strategy"]["parameters"]["initial_capital"], 1000)
        self.assertEqual(self.session._starting_capital["instance-1"], 2500)

    def test_guarded_resume_preserves_budget_but_uses_current_segment_equity(self) -> None:
        from algorover.trading_engine.node import node_host
        from algorover.trading_engine.app import netting_resume

        self.instance["package_digest"] = "digest"
        self.instance["spec"].update(strategy_slug="netting-dca-test", resume="stateful", venue="BINANCE")
        self.session.engine.instances.resume_context = Mock(return_value={"resumed": True})
        self.session.engine.load_strategy_state = Mock(return_value=("stateful", b"checkpoint"))
        with patch.object(starting_capital, "read_starting_capital", AsyncMock(return_value=2500)), \
             patch.object(netting_resume, "decode", return_value={"initial_capital": "1234.5"}), \
             patch.object(node_build.StrategyFactory, "create", return_value=SimpleNamespace(id="Strategy-abc123")) as create, \
             patch("algorover_backtest_core.exposure_gate.exposure_guard_from_parameters"):
            declared = self.session.build._declare(self.instance)
        self.assertIsNotNone(declared)
        self.assertEqual(create.call_args.args[0].config["initial_capital"], 1234.5)
        self.assertEqual(self.session._starting_capital["instance-1"], 2500)

    def test_failed_read_does_not_construct_strategy_or_expose_sdk_error(self) -> None:
        from algorover.trading_engine.node import node_host
        from algorover.trading_engine import starting_capital

        with patch.object(starting_capital, "read_starting_capital",
                          AsyncMock(side_effect=RuntimeError("secret signed URL"))), \
             patch.object(node_build.StrategyFactory, "create") as create:
            self.assertIsNone(self.session.build._declare(self.instance))
        create.assert_not_called()
        self.session.engine.instances.instance_failed.assert_called_once_with(
            "instance-1", "starting_capital_read_failed",
            {"venue": "BINANCE", "currency": "USDT", "reason": "query_failed"},
        )

    def test_a_refused_read_passes_the_exchange_evidence_to_the_failure(self) -> None:
        from algorover.trading_engine.node import node_host
        from algorover.trading_engine import starting_capital
        from algorover.venues.account_readers import AccountSnapshotError

        outside = "Timestamp for this request is outside of the recvWindow."
        refused = starting_capital.StartingCapitalError.from_read(AccountSnapshotError(
            "query_failed", venue_code="-1021", venue_message=outside, recv_window_ms=5000, request_age_ms=6340))
        with patch.object(starting_capital, "read_starting_capital", AsyncMock(side_effect=refused)), \
             patch.object(node_build.StrategyFactory, "create") as create:
            self.assertIsNone(self.session.build._declare(self.instance))
        create.assert_not_called()
        self.session.engine.instances.instance_failed.assert_called_once_with(
            "instance-1", "starting_capital_read_failed",
            {"venue": "BINANCE", "currency": "USDT", "reason": "query_failed", "venue_code": "-1021",
             "venue_message": outside, "recv_window_ms": 5000, "request_age_ms": 6340},
        )

    def test_an_empty_futures_account_fails_the_instance_as_insufficient(self) -> None:
        from algorover.trading_engine.node import node_host
        from algorover.trading_engine import starting_capital

        with patch.object(starting_capital, "read_starting_capital",
                          AsyncMock(side_effect=starting_capital.StartingCapitalError("balance_empty"))), \
             patch.object(node_build.StrategyFactory, "create") as create:
            self.assertIsNone(self.session.build._declare(self.instance))
        create.assert_not_called()
        self.session.engine.instances.instance_failed.assert_called_once_with(
            "instance-1", "starting_capital_insufficient",
            {"venue": "BINANCE", "currency": "USDT", "reason": "balance_empty"},
        )

    def test_an_empty_spot_wallet_names_the_cash_account(self) -> None:
        """EP-505: a CASH run read its spot wallet, so the failure says so instead of a futures account."""
        from algorover.trading_engine.node import node_host
        from algorover.trading_engine import starting_capital

        self.session.blueprint = SimpleNamespace(venue="UPBIT", exec_clients={"UPBIT": object()},
                                                 client_order_id_prefix=None)
        self.instance["spec"]["record"]["venues"] = [{"base_currency": "USDT", "account_type": "CASH"}]
        with patch.object(starting_capital, "read_starting_capital",
                          AsyncMock(side_effect=starting_capital.StartingCapitalError("balance_empty"))), \
             patch.object(node_build.StrategyFactory, "create") as create:
            self.assertIsNone(self.session.build._declare(self.instance))
        create.assert_not_called()
        self.session.engine.instances.instance_failed.assert_called_once_with(
            "instance-1", "starting_capital_insufficient",
            {"venue": "UPBIT", "currency": "USDT", "reason": "balance_empty", "account_type": "CASH"},
        )

    def test_strategy_without_capital_does_not_query_exchange(self) -> None:
        from algorover.trading_engine.node import node_host
        from algorover.trading_engine import starting_capital

        del self.instance["spec"]["record"]["strategy"]["parameters"]["initial_capital"]
        with patch.object(starting_capital, "read_starting_capital", AsyncMock()) as read, \
             patch.object(node_build.StrategyFactory, "create", return_value=SimpleNamespace(id="Strategy-abc123")):
            self.assertIsNotNone(self.session.build._declare(self.instance))
        read.assert_not_awaited()
