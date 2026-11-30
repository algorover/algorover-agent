from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from algorover.venues.account_readers import (
    AccountSnapshotError, read_account_snapshot, supported_venues,
)


class _FakeOkx:
    """A local OKX REST endpoint that checks the request signature like OKX does."""

    def __init__(self, payload: dict, status: int = 200, first: list | None = None) -> None:
        # ``first``: answers of the first requests, before the normal one: "drop" closes the
        # connection without an answer (Nautilus raises HttpError), a number is that status.
        self.payload, self.status, self.requests, self.first = payload, status, [], list(first or [])

    def __enter__(self):
        import base64, hashlib, hmac, json, threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                expected = base64.b64encode(hmac.new(b"secret", f"{self.headers['OK-ACCESS-TIMESTAMP']}GET{self.path}".encode(),
                                                     hashlib.sha256).digest()).decode()
                fake.requests.append({"path": self.path, "key": self.headers["OK-ACCESS-KEY"],
                                      "passphrase": self.headers["OK-ACCESS-PASSPHRASE"],
                                      "simulated": self.headers.get("x-simulated-trading"),
                                      "agent": self.headers.get("User-Agent"),
                                      "signature_valid": self.headers["OK-ACCESS-SIGN"] == expected})
                answer = fake.first.pop(0) if fake.first else fake.status
                if answer == "drop":
                    self.close_connection = True
                    return
                body = json.dumps(fake.payload if answer == fake.status else {"code": "50001", "msg": "busy"}).encode()
                self.send_response(answer)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def client(**kwargs):
    return NS(id="client-1", account_id="account-1", **kwargs)


def state(currency="USDT"):
    return {"balances": [{"currency": currency, "total": "100", "free": "80"}],
            "margins": [{"currency": currency, "initial": "20", "instrument_id": None}]}


class AccountSnapshotReaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_binance_futures_preserves_available_above_wallet_without_configuring(self):
        http = NS(query_futures_account_info=AsyncMock(return_value=NS(assets=[NS(
            asset="USDT", walletBalance="100", availableBalance="105", initialMargin="20",
            unrealizedProfit="25",
        )])))
        c = client(_futures_http_account=http, _recv_window=30_000, _update_account_state=AsyncMock(),
                   generate_account_state=Mock())
        rows = await read_account_snapshot("BINANCE", c)
        self.assertEqual((rows[0]["total"], rows[0]["free"], rows[0]["margin_used"], rows[0]["unrealized_pnl"]),
                         ("100", "105", "20", "25"))
        http.query_futures_account_info.assert_awaited_once_with(recv_window="30000")
        c._update_account_state.assert_not_called()
        c.generate_account_state.assert_not_called()

    async def test_binance_spot_and_unknown_optional_columns(self):
        c = client(_spot_http_account=NS(query_spot_account_info=AsyncMock(return_value=NS(
            balances=[NS(asset="USDC", free="10.25", locked="2.75")],
        ))))
        row = (await read_account_snapshot("BINANCE", c))[0]
        self.assertEqual(row["total"], "13.00")
        self.assertEqual(row["free"], "10.25")
        self.assertIsNone(row["margin_used"])
        self.assertIsNone(row["unrealized_pnl"])

    async def test_okx_reads_the_raw_balance_like_binance(self):
        """Signed GET /api/v5/account/balance (Nautilus' account state keeps only cashBal / availBal)."""
        from nautilus_trader.core import nautilus_pyo3 as native

        with _FakeOkx({"code": "0", "data": [{"details": [
                {"ccy": "USDT", "cashBal": "5536.98", "availBal": "5400.5", "frozenBal": "136.48", "upl": "-2.31"},
                {"ccy": "BTC", "cashBal": "1.00061886", "availBal": "1.00061886", "frozenBal": "0", "upl": ""}]}]}) as venue:
            config = NS(api_key="key", api_secret="secret", api_passphrase="phrase", proxy_url=None,
                        environment=native.OKXEnvironment.DEMO, base_url_http=venue.url)
            rows = await read_account_snapshot("OKX", client(_config=config))
        self.assertEqual([(r["currency"], r["total"], r["free"], r["margin_used"], r["unrealized_pnl"]) for r in rows],
                         [("USDT", "5536.98", "5400.5", "136.48", "-2.31"), ("BTC", "1.00061886", "1.00061886", "0", None)])
        request = venue.requests[0]
        self.assertEqual((request["path"], request["simulated"], request["key"], request["passphrase"]),
                         ("/api/v5/account/balance", "1", "key", "phrase"))
        self.assertTrue(request["signature_valid"])

    async def test_okx_refusal_keeps_the_venue_code(self):
        from nautilus_trader.core import nautilus_pyo3 as native

        with _FakeOkx({"code": "50111", "msg": "Invalid OK-ACCESS-KEY", "data": []}, status=401) as venue:
            config = NS(api_key="key", api_secret="secret", api_passphrase="phrase", proxy_url=None,
                        environment=native.OKXEnvironment.LIVE, base_url_http=venue.url)
            with self.assertRaises(AccountSnapshotError) as refused:
                await read_account_snapshot("OKX", client(_config=config))
        self.assertEqual(refused.exception.venue_code, "50111")
        self.assertIsNone(venue.requests[0]["simulated"])  # live: no demo header

    async def test_okx_retries_when_no_answer_arrives_on_a_fresh_client_and_reuses_it_otherwise(self):
        from nautilus_trader.core import nautilus_pyo3 as native
        from algorover.venues import account_readers

        account_readers._read_http_client.cache_clear()
        balance = {"code": "0", "data": [{"details": [{"ccy": "USDT", "cashBal": "10", "availBal": "8",
                                                       "frozenBal": "2", "upl": "1"}]}]}
        with patch.object(account_readers, "OKX_RETRY_PAUSE_SECONDS", 0), \
                _FakeOkx(balance, first=["drop", 200, 503]) as venue, \
                self.assertLogs("algorover.venues.account_readers", level="WARNING") as logs:
            config = NS(api_key="key", api_secret="secret", api_passphrase="phrase", proxy_url=None,
                        environment=native.OKXEnvironment.LIVE, base_url_http=venue.url)
            first = await read_account_snapshot("OKX", client(_config=config))   # dropped, then answered
            second = await read_account_snapshot("OKX", client(_config=config))  # 503, then answered
        self.assertEqual([(r["total"], r["free"], r["margin_used"]) for r in first + second], [("10", "8", "2")] * 2)
        self.assertEqual(len(venue.requests), 4)
        self.assertTrue(all(r["signature_valid"] and r["agent"] == "AlgoRover" for r in venue.requests))
        # The dropped attempt is logged and its client dropped (a dead tunnel is not reused), which
        # resets the cache counters; the 503 retry and the second read then reuse the new client.
        info = account_readers._read_http_client.cache_info()
        self.assertEqual((info.misses, info.hits), (1, 2))
        self.assertEqual([(r.params["path"], r.params["attempt"], r.params["error"], r.params["via_proxy"])
                          for r in logs.records], [("/api/v5/account/balance", 1, "HttpError", False)])

    async def test_okx_without_an_answer_is_reported_not_replaced_by_the_adapters_account_state(self):
        """The raw read failed on every attempt: the error is the result; no differently-shaped table is shown."""
        from nautilus_trader.core import nautilus_pyo3 as native
        from algorover.venues import account_readers

        http = NS(request_account_state=AsyncMock())
        with patch.object(account_readers, "OKX_RETRY_PAUSE_SECONDS", 0), \
                _FakeOkx({}, first=["drop"] * account_readers.OKX_ATTEMPTS) as venue:
            config = NS(api_key="key", api_secret="secret", api_passphrase="phrase", proxy_url=None,
                        environment=native.OKXEnvironment.LIVE, base_url_http=venue.url)
            with self.assertRaises(native.HttpError):
                await read_account_snapshot("OKX", client(_config=config, _http_client=http, pyo3_account_id="OKX-001"))
        self.assertEqual(len(venue.requests), account_readers.OKX_ATTEMPTS)  # the same endpoint, every attempt
        http.request_account_state.assert_not_awaited()

    def test_the_reads_retries_fit_the_snapshot_budget(self):
        from algorover.trading_engine.node.session_common import SNAPSHOT_TIMEOUT
        from algorover.venues import account_readers

        self.assertLess(account_readers.READ_DEADLINE_SECONDS, SNAPSHOT_TIMEOUT)

    async def test_okx_refusal_is_not_retried_or_read_elsewhere(self):
        from nautilus_trader.core import nautilus_pyo3 as native

        http = NS(request_account_state=AsyncMock())
        with _FakeOkx({"code": "50111", "msg": "Invalid OK-ACCESS-KEY", "data": []}, status=401) as venue:
            config = NS(api_key="key", api_secret="secret", api_passphrase="phrase", proxy_url=None,
                        environment=native.OKXEnvironment.LIVE, base_url_http=venue.url)
            with self.assertRaises(AccountSnapshotError):
                await read_account_snapshot("OKX", client(_config=config, _http_client=http, pyo3_account_id="OKX-001"))
        self.assertEqual(len(venue.requests), 1)
        http.request_account_state.assert_not_awaited()

    def test_okx_balance_details_expose_no_available_balance_to_python(self):
        """Why get_balance() is not used: its objects have no avail_bal, imr or upl (the free column was empty)."""
        from nautilus_trader.core import nautilus_pyo3 as native

        self.assertTrue(hasattr(native.OKXBalanceDetail, "cash_bal"))
        for name in ("avail_bal", "imr", "upl"):
            self.assertFalse(hasattr(native.OKXBalanceDetail, name), name)

    async def test_equity_is_the_exchanges_own_figure_and_leaves_the_balance_alone(self):
        """The account card shows equity (balance plus unrealized P&L); ``total`` stays the balance that
        starting capital and sizing read."""
        from nautilus_trader.core import nautilus_pyo3 as native

        binance = client(_recv_window=5000, _futures_http_account=NS(query_futures_account_info=AsyncMock(
            return_value=NS(assets=[NS(asset="USDT", walletBalance="100", availableBalance="105", initialMargin="20",
                                       unrealizedProfit="25", marginBalance="125")]))))
        row = (await read_account_snapshot("BINANCE", binance))[0]
        self.assertEqual((row["total"], row["equity"]), ("100", "125"))

        with _FakeOkx({"code": "0", "data": [{"details": [
                {"ccy": "USDT", "cashBal": "930.92", "availBal": "900", "frozenBal": "30.92", "upl": "-2.5", "eq": "928.42"},
                {"ccy": "BTC", "cashBal": "1", "availBal": "1", "frozenBal": "0", "upl": "", "eq": ""}]}]}) as venue:
            config = NS(api_key="key", api_secret="secret", api_passphrase="phrase", proxy_url=None,
                        environment=native.OKXEnvironment.DEMO, base_url_http=venue.url)
            rows = await read_account_snapshot("OKX", client(_config=config))
        self.assertEqual([(r["total"], r["equity"]) for r in rows], [("930.92", "928.42"), ("1", None)])

        bitget = client(_http_client=NS(get_account_assets=AsyncMock(return_value={"code": "00000", "data": {"assets": [
            {"coin": "USDT", "available": "90", "locked": "10", "equity": "103.5"}, {"coin": "BTC", "available": "1", "locked": "0"},
        ]}})))
        rows = await read_account_snapshot("BITGET", bitget)
        self.assertEqual([(r["total"], r["equity"]) for r in rows], [("100", "103.5"), ("1", None)])

        # Gate's ``total`` is the wallet without unrealized P&L: equity is their sum, unknown when either is.
        gate = client(_traded_settle_currencies=lambda: ["usdt", "btc"], _http_client=NS(get_futures_account=AsyncMock(
            side_effect=[{"currency": "USDT", "total": "100", "available": "70", "unrealised_pnl": "-5"},
                         {"currency": "BTC", "total": "1", "available": "0.9"}])))
        rows = await read_account_snapshot("GATEIO", gate)
        self.assertEqual([(r["total"], r["equity"]) for r in rows], [("100", "95"), ("1", None)])

    async def test_equity_of_rows_that_already_are_equity_and_of_cash_rows(self):
        alpaca = client(_http=NS(request=AsyncMock(return_value={"cash": "100", "equity": "200"})))
        row = (await read_account_snapshot("ALPACA", alpaca))[0]
        self.assertEqual((row["balance_kind"], row["total"], row["equity"]), ("cash", "100", None))
        # A native account state says nothing about unrealized P&L.
        http = NS(request_account_state=AsyncMock(return_value=state()))
        row = (await read_account_snapshot("ARCHITECT_AX", client(_http_client=http, pyo3_account_id="account-1")))[0]
        self.assertIsNone(row["equity"])

    async def test_hyperliquid_equity_is_the_exchanges_account_value(self):
        """The adapter's balance is ``totalRawUsd``, which leaves out the value of open positions."""
        http = NS(request_account_state=AsyncMock(return_value=state("USDC")))
        config = NS(proxy_url=None)
        c = client(_client=http, _config=config, _account_address="0xabc")
        with patch("algorover.venues.hyperliquid.account.read_perp_valuation",
                   AsyncMock(return_value=("113.2", "13.2"))) as read:
            row = (await read_account_snapshot("HYPERLIQUID", c))[0]
        read.assert_awaited_once_with(config, "0xabc")
        self.assertEqual((row["total"], row["equity"], row["unrealized_pnl"]), ("100", "113.2", "13.2"))
        # A unified account, or funds that sit in spot: the perpetual state says nothing about this balance.
        with patch("algorover.venues.hyperliquid.account.read_perp_valuation", AsyncMock(return_value=None)):
            row = (await read_account_snapshot("HYPERLIQUID", c))[0]
        self.assertEqual((row["total"], row["equity"]), ("100", None))
        # The valuation is display only: its failure does not fail the account read (the cycle's health proof).
        with patch("algorover.venues.hyperliquid.account.read_perp_valuation", AsyncMock(side_effect=TimeoutError())):
            row = (await read_account_snapshot("HYPERLIQUID", c))[0]
        self.assertEqual((row["total"], row["equity"]), ("100", None))

    async def test_bitget_raw_assets_and_invalid_response(self):
        query = AsyncMock(return_value={"code": "00000", "data": {"assets": [
            {"coin": "BTC", "available": "0.01", "locked": "0.02"},
        ]}})
        c = client(_http_client=NS(get_account_assets=query))
        self.assertEqual((await read_account_snapshot("BITGET", c))[0]["total"], "0.03")
        query.return_value = {"code": "40001", "msg": "SECRET"}
        with self.assertRaisesRegex(AccountSnapshotError, "^invalid_response$"):
            await read_account_snapshot("BITGET", c)

    async def test_gateio_reads_every_selected_settlement_or_fails_whole_observation(self):
        query = AsyncMock(side_effect=[{"currency": "USDT", "total": "100", "available": "70", "unrealised_pnl": "5",
                                       "position_margin": "1", "order_margin": "2", "cross_initial_margin": "3", "cross_order_margin": "4"},
                                      {"currency": "BTC", "total": "1", "available": "0.9"}])
        c = client(_http_client=NS(get_futures_account=query), _traded_settle_currencies=lambda: ["usdt", "btc"])
        rows = await read_account_snapshot("GATEIO", c)
        self.assertEqual([r["currency"] for r in rows], ["USDT", "BTC"])
        self.assertEqual(rows[0]["margin_used"], "10")
        self.assertIsNone(rows[1]["margin_used"])
        query.side_effect = [{"currency": "USDT", "total": "100"}, TimeoutError()]
        with self.assertRaises(TimeoutError):
            await read_account_snapshot("GATEIO", c)

    async def test_alpaca_cash_is_not_reported_as_buying_power(self):
        query = AsyncMock(return_value={"cash": "100", "equity": "200", "buying_power": "400"})
        row = (await read_account_snapshot("ALPACA", client(_http=NS(request=query))))[0]
        query.assert_awaited_once_with("get", "/v2/account")
        self.assertEqual(row["total"], "100")
        self.assertIsNone(row["free"])

    async def test_longbridge_cash_currencies_and_multiple_channels(self):
        query = AsyncMock(return_value=[NS(cash_infos=[NS(currency="HKD", available_cash=Decimal("10"),
                                                       frozen_cash=Decimal("2"), settling_cash=Decimal("3"))])])
        c = client(_client=NS(account_balance=query))
        row = (await read_account_snapshot("LONGBRIDGE", c))[0]
        self.assertEqual((row["currency"], row["total"], row["free"]), ("HKD", "15", "10"))
        query.return_value = [NS(), NS()]
        with self.assertRaisesRegex(AccountSnapshotError, "ambiguous_account"):
            await read_account_snapshot("LONGBRIDGE", c)

    async def test_bybit_keeps_each_coin_and_does_not_add_the_usd_estimate(self):
        import hashlib
        import hmac
        import json
        from algorover.venues.bybit.account import _bybit_rows
        wallet = {
            "totalMarginBalance": "23.6248", "totalAvailableBalance": "12.5533",
            "totalInitialMargin": "11.0715", "totalPerpUPL": "-0.075", "totalEquity": "25.31",
            "coin": [
                {"coin": "USDT", "walletBalance": "23.69984613", "availableToWithdraw": "", "locked": "0",
                 "totalPositionIM": "0", "totalOrderIM": "0", "unrealisedPnl": "0"},
                {"coin": "USDC", "walletBalance": "1.50", "spotBorrow": "0.20", "availableToWithdraw": "", "locked": "0.5",
                 "totalPositionIM": "0.1", "totalOrderIM": "0.2", "unrealisedPnl": "0.25", "equity": "1.55"},
                {"coin": "BTC", "walletBalance": "1", "locked": "0.5"},
                {"coin": "ETH", "walletBalance": "0", "totalPositionIM": "0", "totalOrderIM": "0", "unrealisedPnl": "0"},
            ],
        }
        response = NS(status=200, body=json.dumps({"retCode": 0, "retMsg": "OK", "result": {"list": [wallet]}}).encode())
        http = NS(get=AsyncMock(return_value=response))
        query = AsyncMock()
        c = client(_config=NS(api_key="key", api_secret="secret", recv_window_ms=5000, proxy_url=None),
                   _http_client=NS(base_url="https://api-demo.bybit.com/", api_key="key", recv_window_ms=5000,
                                   request_account_state=query),
                   pyo3_account_id="account-1", _apply_account_configuration=AsyncMock(), _query_account=AsyncMock())
        with patch("algorover.venues.account_readers._read_http_client", return_value=http):
            rows = await read_account_snapshot("BYBIT", c)
        by_currency = {row["currency"]: row for row in rows}
        self.assertEqual([(row["currency"], row["account_scope"]) for row in rows],
                         [("USDT", "coin"), ("USDC", "coin"), ("BTC", "coin"), ("USD", "unified")])
        # Bybit's own coin equity (wallet - borrow + unrealized P&L + option value) and account equity in USD.
        self.assertEqual([row["equity"] for row in rows], [None, "1.55", None, "25.31"])
        self.assertEqual((by_currency["USDT"]["total"], by_currency["USDT"]["free"], by_currency["USDT"]["margin_used"],
                          by_currency["USDT"]["unrealized_pnl"]), ("23.69984613", "23.69984613", "0", "0"))
        self.assertEqual((by_currency["USDC"]["total"], by_currency["USDC"]["free"], by_currency["USDC"]["margin_used"],
                          by_currency["USDC"]["unrealized_pnl"]), ("1.30", "0.80", "0.3", "0.25"))
        # Bought 1 BTC and listed a 0.5 BTC sell: 0.5 is still available.
        self.assertEqual((by_currency["BTC"]["total"], by_currency["BTC"]["free"]), ("1", "0.5"))
        # The account-wide summary is its own row, in USD, and is not folded into any coin row.
        self.assertEqual((by_currency["USD"]["total"], by_currency["USD"]["free"], by_currency["USD"]["margin_used"],
                          by_currency["USD"]["unrealized_pnl"], by_currency["USD"]["balance_kind"]),
                         ("23.6248", "12.5533", "11.0715", "-0.075", "usd_estimate"))
        self.assertNotIn("ETH", by_currency)
        url = http.get.await_args.args[0]
        self.assertEqual(url, "https://api-demo.bybit.com/v5/account/wallet-balance?accountType=UNIFIED")
        headers = http.get.await_args.kwargs["headers"]
        signed = f"{headers['X-BAPI-TIMESTAMP']}key5000accountType=UNIFIED"
        self.assertEqual(headers["X-BAPI-SIGN"], hmac.new(b"secret", signed.encode(), hashlib.sha256).hexdigest())
        query.assert_not_awaited()
        c._apply_account_configuration.assert_not_called()
        c._query_account.assert_not_called()
        # A coin field Bybit omitted stays unknown; a summary field Bybit reports as 0 stays 0.
        sparse = _bybit_rows({"totalMarginBalance": "5", "totalAvailableBalance": "5", "totalInitialMargin": "0",
                              "totalPerpUpl": "1.5", "coin": [{"coin": "USDT", "walletBalance": "5"}]})
        self.assertEqual([row["account_scope"] for row in sparse], ["coin", "unified"])
        self.assertIsNone(sparse[0]["free"])
        self.assertIsNone(sparse[0]["margin_used"])
        self.assertIsNone(sparse[0]["unrealized_pnl"])
        self.assertEqual((sparse[1]["margin_used"], sparse[1]["unrealized_pnl"]), ("0", "1.5"))
        # No account totals in the answer: no summary row.
        self.assertEqual([row["account_scope"] for row in _bybit_rows({"coin": [{"coin": "USDT", "walletBalance": "5"}]})],
                         ["coin"])

    async def test_bybit_wallet_refusal_is_not_replaced_by_the_adapter_state(self):
        import json
        response = NS(status=403, body=json.dumps({"retCode": 10005, "retMsg": "Permission denied"}).encode())
        query = AsyncMock(return_value=state())
        c = client(_config=NS(api_key="key", api_secret="secret", recv_window_ms=5000, proxy_url=None),
                   _http_client=NS(base_url="https://api.bybit.com", recv_window_ms=5000, request_account_state=query),
                   pyo3_account_id="account-1")
        with patch("algorover.venues.account_readers._read_http_client", return_value=NS(get=AsyncMock(return_value=response))):
            with self.assertRaises(AccountSnapshotError) as refused:
                await read_account_snapshot("BYBIT", c)
        self.assertEqual(refused.exception.venue_code, "10005")
        query.assert_not_awaited()

    async def test_bybit_wallet_transport_failure_is_reported_not_replaced_by_the_adapter_state(self):
        query = AsyncMock(return_value=state())
        c = client(_config=NS(api_key="key", api_secret="secret", recv_window_ms=5000, proxy_url=None),
                   _http_client=NS(base_url="https://api.bybit.com", recv_window_ms=5000, request_account_state=query),
                   pyo3_account_id="account-1", _apply_account_configuration=AsyncMock(), _query_account=AsyncMock())
        with patch("algorover.venues.account_readers._read_http_client", return_value=NS(get=AsyncMock(side_effect=TimeoutError()))):
            with self.assertRaises(TimeoutError):
                await read_account_snapshot("BYBIT", c)
        query.assert_not_awaited()
        c._apply_account_configuration.assert_not_called()
        c._query_account.assert_not_called()

    async def test_dydx_preserves_wallet_and_subaccount_identity(self):
        query = AsyncMock(return_value=state())
        c = client(_http_client=NS(request_account_state=query), _wallet_address="test-wallet",
                   _subaccount=4, pyo3_account_id="account-1")
        await read_account_snapshot("DYDX", c)
        query.assert_awaited_once_with(address="test-wallet", subaccount_number=4, account_id="account-1")
        c._wallet_address = None
        with self.assertRaisesRegex(AccountSnapshotError, "not_ready"):
            await read_account_snapshot("DYDX", c)

    async def test_hyperliquid_and_native_account_clients(self):
        for venue in ("HYPERLIQUID", "ARCHITECT_AX"):
            with self.subTest(venue=venue):
                query = AsyncMock(return_value=state())
                http = NS(request_account_state=query)
                rows = await read_account_snapshot(venue, client(_client=http, _http_client=http, pyo3_account_id="account-1"))
                self.assertEqual(rows[0]["total"], "100")
                self.assertEqual(rows[0]["free"], None if venue == "ARCHITECT_AX" else "80")
                query.assert_awaited_once_with(*([] if venue == "HYPERLIQUID" else ["account-1"]))

    async def test_kraken_keeps_spot_and_futures_separate(self):
        from nautilus_trader.model.enums import AccountType
        c = client(pyo3_account_id="account-1", _config=NS(spot_account_type=AccountType.MARGIN, margin_balance_asset="ZUSD"),
                   _http_client_spot=NS(request_account_state_with_metrics=AsyncMock(return_value=(state("USD"),
                       {"asset": "USD", "equity": "110", "free_margin": "90", "unrealized_pnl": "10"}))),
                   _http_client_futures=NS(request_account_state=AsyncMock(return_value=state("USD"))))
        rows = await read_account_snapshot("KRAKEN", c)
        self.assertEqual([(r["account_scope"], r["total"], r["free"]) for r in rows],
                         [("spot", "110", "90"), ("futures", "100", "80")])
        self.assertEqual([r["equity"] for r in rows], ["110", None])

    async def test_missing_malformed_and_duplicate_values_are_not_zero(self):
        query = AsyncMock()
        c = client(pyo3_account_id="AX-001", _http_client=NS(request_account_state=query))
        for balances in ([], [dict(currency="BTC", total="NaN")], [dict(currency="BTC", total="secret")],
                         [dict(currency="BTC", total="1"), dict(currency="BTC", total="2")]):
            query.return_value = {"balances": balances, "margins": []}
            with self.assertRaises(AccountSnapshotError):
                await read_account_snapshot("ARCHITECT_AX", c)
        query.return_value = {"balances": [dict(currency="BTC", total="0")], "margins": []}
        row = (await read_account_snapshot("ARCHITECT_AX", c))[0]
        self.assertEqual(row["total"], "0")
        self.assertIsNone(row["free"])

    async def test_real_pyo3_account_state_is_serialized_without_touching_account_cache(self):
        from nautilus_trader.test_kit.rust.events_pyo3 import TestEventsProviderPyo3
        native = TestEventsProviderPyo3.margin_account_state()
        original = native.to_dict()
        c = client(pyo3_account_id="account-1", _http_client=NS(request_account_state=AsyncMock(return_value=native)))
        rows = await read_account_snapshot("ARCHITECT_AX", c)
        self.assertEqual(rows[0]["currency"], original["balances"][0]["currency"])
        self.assertEqual(Decimal(rows[0]["total"]), Decimal(original["balances"][0]["total"]))
        self.assertEqual(native.to_dict(), original)

    def test_readers_cover_the_current_discovered_execution_adapters(self):
        from algorover.venues.adapters import discover_execution_adapters
        self.assertLessEqual({a.name for a in discover_execution_adapters()}, supported_venues())



class InitialBalanceReaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_binance_spot_and_coin_futures_use_the_original_total_for_each_currency(self):
        import json
        from urllib.parse import urlsplit
        from nautilus_trader.adapters.binance.http import client as binance_http
        from nautilus_trader.adapters.binance.config import BinanceExecClientConfig
        from nautilus_trader.adapters.binance.common.enums import BinanceAccountType, BinanceEnvironment
        from algorover.venues.account_readers import read_initial_balances
        spot = {"makerCommission": 0, "takerCommission": 0, "buyerCommission": 0, "sellerCommission": 0,
                "canTrade": True, "canWithdraw": True, "canDeposit": True, "updateTime": 0,
                "accountType": "SPOT", "permissions": ["SPOT"],
                "balances": [{"asset": "ETH", "free": "0.25", "locked": "0.10"}]}
        asset = {key: "0" for key in ("unrealizedProfit", "marginBalance", "maintMargin", "initialMargin",
            "positionInitialMargin", "openOrderInitialMargin", "crossWalletBalance", "crossUnPnl", "maxWithdrawAmount")}
        asset.update(asset="BTC", walletBalance="0.15", availableBalance="0.10")
        futures = {"feeTier": 0, "canTrade": True, "canDeposit": True, "canWithdraw": True, "updateTime": 0, "assets": [asset]}
        for account_type, payload, currency, expected, path in (
            (BinanceAccountType.SPOT, spot, "ETH", "0.35", "/api/v3/account"),
            (BinanceAccountType.COIN_FUTURES, futures, "BTC", "0.15", "/dapi/v1/account"),
        ):
            with self.subTest(account_type=account_type):
                transport = NS(request=AsyncMock(return_value=NS(status=200, body=json.dumps(payload).encode())))
                config = BinanceExecClientConfig(api_key="offline-key", api_secret="offline-secret",
                    account_type=account_type, environment=BinanceEnvironment.LIVE, base_url_http="https://offline.invalid")
                with patch.object(binance_http, "HttpClient", return_value=transport):
                    rows = await read_initial_balances("BINANCE", config, "live", currency, timeout_seconds=3)
                self.assertEqual(Decimal(rows[0]["total"]), Decimal(expected))
                self.assertEqual(rows[0]["currency"], currency)
                self.assertEqual(urlsplit(transport.request.call_args.kwargs["url"]).path, path)
                self.assertEqual(transport.request.call_args.kwargs["timeout_secs"], 3)

    async def test_binance_refusal_keeps_the_message_window_and_request_age(self):
        """The reader's own transport answer: -1021 with Binance's words, the recvWindow sent and how
        old the signed timestamp was when the answer arrived (QA 2026-11-02 lost all three)."""
        import json
        from urllib.parse import parse_qs, urlsplit
        from nautilus_trader.adapters.binance.http import client as binance_http
        from nautilus_trader.adapters.binance.config import BinanceExecClientConfig
        from nautilus_trader.adapters.binance.common.enums import BinanceAccountType, BinanceEnvironment
        from algorover.venues.account_readers import read_initial_balances
        outside = "Timestamp for this request is outside of the recvWindow."
        body = json.dumps({"code": -1021, "msg": outside + " https://x.invalid/path?signature=abc"}).encode()
        transport = NS(request=AsyncMock(return_value=NS(status=400, body=body)))
        config = BinanceExecClientConfig(api_key="offline-key", api_secret="offline-secret", recv_window_ms=5000,
            account_type=BinanceAccountType.USDT_FUTURES, environment=BinanceEnvironment.LIVE, base_url_http="https://offline.invalid")
        with patch.object(binance_http, "HttpClient", return_value=transport), self.assertRaises(AccountSnapshotError) as refused:
            await read_initial_balances("BINANCE", config, "live", "USDT", timeout_seconds=3)
        error = refused.exception
        self.assertEqual((str(error), error.venue_code, error.recv_window_ms), ("query_failed", "-1021", 5000))
        self.assertEqual(error.venue_message, outside + " https://x.invalid/path?…")  # query string redacted
        self.assertIsInstance(error.request_age_ms, int)
        self.assertLess(error.request_age_ms, 5000)
        query = parse_qs(urlsplit(transport.request.call_args.kwargs["url"]).query)
        self.assertEqual(query["recvWindow"], ["5000"])
        # An answer without a JSON body keeps the status and nothing else.
        transport.request.return_value = NS(status=451, body=b"")
        with patch.object(binance_http, "HttpClient", return_value=transport), self.assertRaises(AccountSnapshotError) as refused:
            await read_initial_balances("BINANCE", config, "live", "USDT", timeout_seconds=3)
        self.assertEqual((refused.exception.venue_code, refused.exception.venue_message), ("HTTP 451", None))

    async def test_native_readers_use_fresh_bounded_clients_and_native_totals(self):
        from importlib import import_module
        from nautilus_trader.core import nautilus_pyo3 as native
        from algorover.venues.account_readers import read_initial_balances
        cases = (
            ("OKX", "okx", "get_cached_okx_http_client", "OKXHttpClient", native.OKXEnvironment.DEMO),
            ("BYBIT", "bybit", "get_cached_bybit_http_client", "BybitHttpClient", native.BybitEnvironment.DEMO),
            ("DERIBIT", "deribit", "get_cached_deribit_http_client", "DeribitHttpClient", native.DeribitEnvironment.TESTNET),
        )
        for venue, module, factory_name, cls, environment in cases:
            with self.subTest(venue=venue):
                factory = getattr(import_module(f"nautilus_trader.adapters.{module}.factories"), factory_name)
                cache_before = factory.cache_info()
                http = NS(request_account_state=AsyncMock(return_value=state("BTC")), cancel_all_requests=Mock())
                config = NS(api_key="offline", api_secret="offline", base_url_http="https://offline.invalid",
                            environment=environment, proxy_url="http://proxy.invalid", api_passphrase="offline", recv_window_ms=5000)
                with patch.object(native, cls, return_value=http) as constructor:
                    rows = await read_initial_balances(venue, config, "demo", "BTC", timeout_seconds=3)
                self.assertEqual(rows[0]["total"], "100")
                self.assertEqual(constructor.call_args.kwargs["timeout_secs"], 3)
                self.assertEqual(constructor.call_args.kwargs["max_retries"], 0)
                self.assertEqual(constructor.call_args.kwargs["proxy_url"], "http://proxy.invalid")
                self.assertEqual(factory.cache_info(), cache_before)
                if venue == "BYBIT":
                    self.assertTrue(constructor.call_args.kwargs["demo"])
                else:
                    self.assertEqual(constructor.call_args.kwargs["environment"], environment)
                http.cancel_all_requests.assert_called_once()

    async def test_hyperliquid_preserves_wallet_identity(self):
        from nautilus_trader.core import nautilus_pyo3 as native
        from algorover.venues.account_readers import read_initial_balances
        http = NS(request_account_state=AsyncMock(return_value=state("USDC")), cancel_all_requests=Mock(),
                  set_account_id=Mock())
        config = NS(private_key="offline", vault_address="vault", account_address="account", environment=native.HyperliquidEnvironment.TESTNET,
                    proxy_url=None, normalize_prices=True)
        with patch.object(native, "HyperliquidHttpClient", return_value=http) as constructor:
            rows = await read_initial_balances("HYPERLIQUID", config, "demo", "USDC", timeout_seconds=3)
        self.assertEqual(rows[0]["currency"], "USDC")
        self.assertEqual(constructor.call_args.kwargs["vault_address"], "vault")
        self.assertEqual(constructor.call_args.kwargs["account_address"], "account")
        # The native client refuses a read without an account id ("Account ID not set", found by the demo smoke test).
        http.set_account_id.assert_called_once_with(str(native.AccountId("HYPERLIQUID-starting-capital")))

    async def test_ax_uses_authenticated_http_only(self):
        from nautilus_trader.core import nautilus_pyo3 as native
        from algorover.venues.account_readers import read_initial_balances
        http = NS(request_account_state=AsyncMock(return_value=state("USD")), cancel_all_requests=Mock())
        ctor = Mock(with_credentials=Mock(return_value=http))
        config = NS(api_key="offline", api_secret="offline", base_url_http=None, environment=native.AxEnvironment.SANDBOX, proxy_url=None)
        with patch.object(native, "AxHttpClient", ctor):
            rows = await read_initial_balances("ARCHITECT_AX", config, "demo", "USD", timeout_seconds=3)
        self.assertEqual(rows[0]["total"], "100")
        ctor.with_credentials.assert_called_once()
        self.assertIn("sandbox", ctor.with_credentials.call_args.kwargs["base_url"])

    async def test_kraken_uses_native_balance_not_display_margin_equity(self):
        from nautilus_trader.core import nautilus_pyo3 as native
        from nautilus_trader.model.enums import AccountType
        from algorover.venues.account_readers import read_initial_balances
        http = NS(request_account_state_with_metrics=AsyncMock(return_value=(state("USD"), {"equity": "999", "asset": "USD"})), cancel_all_requests=Mock())
        config = NS(api_key="offline", api_secret="offline", base_url_http_spot=None, environment=native.KrakenEnvironment.LIVE,
                    proxy_url=None, product_types=None, spot_account_type=AccountType.CASH, margin_balance_asset=None)
        with patch.object(native, "KrakenSpotHttpClient", return_value=http):
            rows = await read_initial_balances("KRAKEN", config, "live", "USD", timeout_seconds=3)
        self.assertEqual(rows[0]["total"], "100")

    async def test_kraken_futures_keeps_demo_and_selected_account_scope(self):
        from nautilus_trader.core import nautilus_pyo3 as native
        from algorover.venues.account_readers import read_initial_balances
        http = NS(request_account_state=AsyncMock(return_value=state("BTC")), cancel_all_requests=Mock())
        config = NS(api_key="offline", api_secret="offline", base_url_http_futures="https://offline.invalid",
                    environment=native.KrakenEnvironment.DEMO, proxy_url=None, product_types=(native.KrakenProductType.FUTURES,))
        with patch.object(native, "KrakenFuturesHttpClient", return_value=http) as constructor:
            rows = await read_initial_balances("KRAKEN", config, "demo", "BTC", timeout_seconds=3)
        self.assertEqual(rows[0]["currency"], "BTC")
        self.assertEqual(rows[0]["account_scope"], "futures")
        self.assertTrue(constructor.call_args.kwargs["demo"])

    async def test_python_http_readers_preserve_native_equity_and_demo_mode(self):
        from nautilus_trader.adapters.alpaca import http as alpaca
        from algorover.venues.account_readers import read_initial_balances
        config = NS(api_key="offline", api_secret="offline", base_url_http=None, base_url_data=None,
                    resolved_environment=lambda: NS(is_demo=True),
                    resolved_base_url_http=lambda: "https://offline.invalid")
        http = NS(request=AsyncMock(return_value={"currency": "USD", "cash": "100", "equity": "125"}))
        with patch.object(alpaca, "AlpacaHttpClient", return_value=http) as constructor:
            rows = await read_initial_balances("ALPACA", config, "demo", "USD", timeout_seconds=3)
        self.assertEqual(rows[0]["total"], "125")
        self.assertEqual(constructor.call_args.kwargs["timeout"], 3)
        self.assertTrue(constructor.call_args.kwargs["demo"])

    async def test_bitget_and_gateio_read_only_and_do_not_reuse_display_total(self):
        from nautilus_trader.adapters.bitget import http as bitget
        from nautilus_trader.adapters.gateio import http as gateio
        from nautilus_trader.adapters.gateio.enums import GateioProductType
        from algorover.venues.account_readers import read_initial_balances
        config = NS(api_key="offline", api_secret="offline", api_passphrase="offline", base_url_http=None,
                    resolved_environment=lambda: NS(is_demo=True), product_types=(GateioProductType.PERP,))
        http = NS(get_account_assets=AsyncMock(return_value={"code":"00000", "data":{"assets":[{"coin":"BTC", "available":"1", "locked":"0.5"}]}}),
                  get_futures_account=AsyncMock(return_value={"currency":"USDT", "total":"100", "unrealised_pnl":"-5"}),
                  cancel_all_requests=Mock())
        with patch.object(bitget, "create_bitget_http_client", return_value=http) as create:
            rows = await read_initial_balances("BITGET", config, "demo", "BTC", timeout_seconds=3)
        self.assertEqual(rows[0]["total"], "1.5")
        self.assertTrue(create.call_args.kwargs["demo"])
        with patch.object(gateio, "create_gateio_http_client", return_value=http):
            rows = await read_initial_balances("GATEIO", config, "demo", "USDT", timeout_seconds=3)
        self.assertEqual(rows[0]["total"], "95")
        http.get_futures_account.assert_awaited_once_with("usdt")

    async def test_dydx_loads_oracles_and_preserves_subaccount_without_execution(self):
        from nautilus_trader.core import nautilus_pyo3 as native
        from algorover.venues.account_readers import read_initial_balances
        steps = []
        async def instruments():
            steps.append("instruments")
        async def account(**kwargs):
            self.assertEqual(steps, ["instruments"])
            self.assertEqual(kwargs["address"], "offline-wallet")
            self.assertEqual(kwargs["subaccount_number"], 4)
            return state("USDC")
        http = NS(fetch_and_cache_instruments=instruments, request_account_state=account, cancel_all_requests=Mock())
        config = NS(wallet_address="offline-wallet", private_key=None, environment=native.DydxNetwork.TESTNET,
                    subaccount=4, base_url_http="https://offline.invalid", proxy_url=None)
        with patch.object(native, "DydxHttpClient", return_value=http) as constructor:
            rows = await read_initial_balances("DYDX", config, "demo", "USDC", timeout_seconds=3)
        self.assertEqual(rows[0]["total"], "100")
        self.assertEqual(constructor.call_args.kwargs["network"], native.DydxNetwork.TESTNET)

    async def test_longbridge_http_preserves_demo_header_and_native_cash_mapping(self):
        try:
            from longbridge import openapi
        except ImportError:
            self.skipTest("Longbridge SDK is optional on this platform")
        from algorover.venues.account_readers import read_initial_balances
        payload = {"list": [{"cash_infos": [{"currency": "HKD", "available_cash": "10", "frozen_cash": "2", "settling_cash": "3"}]}]}
        http = NS(request_async=AsyncMock(return_value=payload))
        cls = Mock(from_apikey=Mock(return_value=http))
        config = NS(app_key="offline-key", app_secret="offline-secret", access_token="offline-token",
                    http_url="https://offline.invalid", resolved_environment=lambda: NS(is_demo=True))
        with patch.object(openapi, "HttpClient", cls):
            rows = await read_initial_balances("LONGBRIDGE", config, "demo", "HKD", timeout_seconds=3)
        self.assertEqual(rows[0]["total"], "15")
        http.request_async.assert_awaited_once_with("get", "/v1/asset/account", headers={"x-papertrading": "true"})

    async def test_unready_adapters_fail_before_constructing_any_client(self):
        from algorover.venues.account_readers import read_initial_balances
        for venue in ("UNKNOWN",):
            with self.subTest(venue=venue), self.assertRaisesRegex(AccountSnapshotError, "startup_unsupported"):
                await read_initial_balances(venue, object(), "demo", "USD", timeout_seconds=3)


if __name__ == "__main__":
    unittest.main()
