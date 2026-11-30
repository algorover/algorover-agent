"""Deribit backtest stage: fixed responses, a temporary catalog, manifest filtering and trading refusal."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import unittest
from urllib.error import HTTPError

from nautilus_trader.persistence.catalog import ParquetDataCatalog
from algorover.backtesting import download as catalog
from algorover.venues.deribit import history as deribit
from algorover.venues.deribit import rpc as deribit_rpc
from algorover.venues.adapters import resolve_adapter
from algorover.venues.listing import parse_listing
from algorover.venues.bar_synthesis import history_source_bar_type
from algorover.venues.capabilities import capabilities, venue_gaps
from algorover_core.venue_catalog import catalog_venues
from algorover.venues.market_data_availability import NoBarsReturnedError, InstrumentNotListedError
from algorover.venues.deribit import account as deribit_account
from algorover.venues.deribit import credentials as deribit_credentials
from algorover.venues.bar_history import public_http as bar_history_public_http

# Verbatim mainnet public/get_instrument result (2026-11-14).
META = json.loads((Path(__file__).parent / "fixtures/deribit/btc_usdc_perpetual.json").read_text())
ID = "BTC_USDC-PERPETUAL.DERIBIT"
BAR = ID + "-1-HOUR-LAST-EXTERNAL"
START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def chart(ticks):
    return {"status": "ok", "ticks": ticks, **{key: [value]*len(ticks) for key, value in
            {"open": 60000, "high": 61000, "low": 59000, "close": 60500, "volume": .01, "cost": 605}.items()}}


class DeribitHistoryTests(unittest.TestCase):
    def fetch(self, method, params):
        if method == "get_instrument":
            return META
        self.pages.append(params)
        step = int(params["resolution"]) * 60000
        return chart(list(range(params["start_timestamp"], params["end_timestamp"]+1, step)))

    def test_instrument_matches_the_adapter_and_keeps_the_public_rate(self):
        instrument = deribit.instrument_from_metadata(META, 1)
        self.assertEqual(str(instrument.id), ID)
        self.assertEqual(instrument.get_settlement_currency().code, "USDC")
        self.assertEqual(instrument.quote_currency.code, "USDC")
        self.assertFalse(instrument.is_inverse)
        # Same as the vendor adapter: the size increment and minimum quantity come from min_trade_amount, and the multiplier is 1.
        self.assertEqual(str(instrument.size_increment), "0.0001")
        self.assertEqual(str(instrument.min_quantity), "0.0001")
        self.assertEqual(str(instrument.price_increment), "0.1")
        self.assertEqual(instrument.multiplier.as_decimal(), Decimal(1))
        self.assertEqual((instrument.maker_fee, instrument.taker_fee), (Decimal("0.00015"), Decimal("0.00035")))
        for row in ({**META, "underlying_type": "equity"}, {**META, "instrument_type": "reversed"},
                    {**META, "is_active": False}, {**META, "settlement_currency": "BTC"}):
            with self.subTest(row=row):
                self.assertFalse(deribit.eligible_instrument(row))
                with self.assertRaises(ValueError):
                    deribit.instrument_from_metadata(row, 1)
        with self.assertRaises(ValueError):
            deribit.instrument_name("BTC-PERPETUAL.DERIBIT")

    def test_pagination_close_timestamps_and_cache(self):
        self.pages = []
        with TemporaryDirectory() as tmp, patch.object(deribit, "public_request", side_effect=self.fetch) as request:
            path = Path(tmp)
            deribit.pull_bars(catalog_path=path, instrument_id=ID, bar_type=BAR, start=START, end=START+timedelta(hours=2000))
            bars = ParquetDataCatalog(tmp).bars(bar_types=[BAR])
            self.assertEqual(len(bars), 2001)
            self.assertEqual(bars[0].ts_event, int(START.timestamp()*1e9))
            self.assertEqual(bars[-1].ts_event, int((START+timedelta(hours=2000)).timestamp()*1e9))
            self.assertEqual(len(self.pages), 3)
            self.assertTrue(all((p["end_timestamp"]-p["start_timestamp"])//3600000+1 <= 1000 for p in self.pages))
            self.assertEqual({(p["instrument_name"], p["resolution"]) for p in self.pages}, {("BTC_USDC-PERPETUAL", "60")})
            request.reset_mock()
            deribit.pull_bars(catalog_path=path, instrument_id=ID, bar_type=BAR, start=START, end=START+timedelta(hours=2000))
            request.assert_not_called()

    def test_the_unclosed_last_candle_is_dropped(self):
        hour = 3600000
        rows = deribit_rpc.chart_rows(chart([0, hour]), hour, 2 * hour - 1, label="Deribit")
        self.assertEqual([row[0] for row in rows], [0])
        rows = deribit_rpc.chart_rows(chart([0, hour]), hour, 2 * hour, label="Deribit")
        self.assertEqual([row[0] for row in rows], [0, hour])

    def test_four_hours_and_utc_days_come_from_hourly_candles(self):
        # 2 hours is the coarsest native interval aligned to UTC; 3/6/12 hours and 1D align to UTC 08:00 and are not downloaded directly.
        two_hours = ID + "-2-HOUR-LAST-EXTERNAL"
        self.assertEqual(history_source_bar_type("DERIBIT", ID+"-4-HOUR-LAST-EXTERNAL"), two_hours)
        self.assertEqual(history_source_bar_type("DERIBIT", ID+"-1-DAY-LAST-EXTERNAL"), two_hours)
        self.assertEqual(history_source_bar_type("DERIBIT", ID+"-3-HOUR-LAST-EXTERNAL"), BAR)
        self.pages = []
        with TemporaryDirectory() as tmp, patch.object(deribit, "public_request", side_effect=self.fetch):
            catalog.pull_data(catalog_path=Path(tmp), adapter=resolve_adapter("DERIBIT"), instrument_id=ID,
                              data_type="bars", start=START, end=START+timedelta(days=2),
                              bar_type=ID+"-1-DAY-LAST-EXTERNAL", adapter_options={})
            bars = ParquetDataCatalog(tmp).bars(bar_types=[ID+"-1-DAY-LAST-EXTERNAL"])
            self.assertEqual(len(bars), 3)
            self.assertTrue(all(bar.ts_event % 86400000000000 == 0 for bar in bars))
        with self.assertRaisesRegex(ValueError, "synthesize"):
            deribit.pull_bars(catalog_path=Path("unused"), instrument_id=ID, bar_type=ID+"-4-HOUR-LAST-EXTERNAL",
                              start=START, end=START)

    def test_empty_response_unlisted_instrument_and_cancellation(self):
        with TemporaryDirectory() as tmp:
            args = dict(catalog_path=Path(tmp), instrument_id=ID, bar_type=BAR, start=START, end=START)
            with patch.object(deribit, "public_request", side_effect=[META, {"status": "no_data"}]), self.assertRaises(NoBarsReturnedError):
                deribit.pull_bars(**args)
            with patch.object(deribit, "public_request", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                deribit.pull_bars(**args)
        # The name format is valid but the venue has no such instrument: mainnet answers HTTP 400 carrying
        # -32602; HTTP 200 carrying the same error code is treated the same.
        for refusal in (HTTPError("https://public", 400, "Bad Request", {}, None), deribit_rpc.PublicRpcError(-32602)):
            with self.subTest(refusal=refusal), TemporaryDirectory() as tmp, \
                    patch.object(deribit, "public_request", side_effect=refusal), self.assertRaises(InstrumentNotListedError):
                deribit.pull_bars(catalog_path=Path(tmp), instrument_id=ID, bar_type=BAR, start=START, end=START)
        with TemporaryDirectory() as tmp, patch.object(deribit, "public_request",
                                                       side_effect=HTTPError("https://public", 403, "Forbidden", {}, None)), \
                self.assertRaises(HTTPError):
            deribit.pull_bars(catalog_path=Path(tmp), instrument_id=ID, bar_type=BAR, start=START, end=START)
        with TemporaryDirectory() as tmp, patch.object(deribit, "public_request", return_value={**META, "underlying_type": "equity"}), \
                self.assertRaises(InstrumentNotListedError):
            deribit.pull_bars(catalog_path=Path(tmp), instrument_id=ID, bar_type=BAR, start=START, end=START)

    def test_requests_go_to_the_mainnet_public_api_with_bounded_retries(self):
        with patch.object(bar_history_public_http, "_read_public_json", return_value={"jsonrpc": "2.0", "result": META}) as request:
            self.assertEqual(deribit.public_request("get_instrument", {"instrument_name": "BTC_USDC-PERPETUAL"}), META)
        self.assertEqual(request.call_args.args[0],
                         "https://www.deribit.com/api/v2/public/get_instrument?instrument_name=BTC_USDC-PERPETUAL")
        # The shared request layer owns the retry budget; the lower layer sends only one HTTP request per round.
        self.assertEqual(request.call_args.kwargs, {"attempts": 1})
        with patch.object(bar_history_public_http, "_read_public_json", return_value={"jsonrpc": "2.0", "error": {"code": 10028}}) as request, \
                patch.object(deribit_rpc.time, "sleep"), self.assertRaises(deribit_rpc.PublicRpcError):
            deribit.public_request("get_instrument", {})
        self.assertEqual(request.call_count, 3)
        with patch.object(bar_history_public_http, "_read_public_json", return_value={"jsonrpc": "2.0", "error": {"code": -32602}}) as request, \
                self.assertRaises(deribit_rpc.PublicRpcError):
            deribit.public_request("get_instrument", {})
        self.assertEqual(request.call_count, 1)


class DeribitProductTests(unittest.TestCase):
    def test_listing_keeps_crypto_usdc_linear_perpetuals_only(self):
        rows = [
            META,
            {**META, "instrument_name": "AAPL_USDC-PERPETUAL", "base_currency": "AAPL", "underlying_type": "equity"},
            {**META, "instrument_name": "BTC-PERPETUAL", "instrument_type": "reversed", "quote_currency": "USD",
             "settlement_currency": "BTC"},
            {**META, "instrument_name": "ETH_USDC-PERPETUAL", "base_currency": "ETH", "is_active": False},
            {**META, "instrument_name": "1000PEPE_USDC-PERPETUAL", "base_currency": "1000PEPE"},
        ]
        self.assertEqual(parse_listing("DERIBIT", {"jsonrpc": "2.0", "result": rows}),
                         ["1000PEPE_USDC-PERPETUAL.DERIBIT", ID])
        self.assertIn("DERIBIT", catalog_venues("backtest"))

    def test_demo_and_live_are_open_and_the_mode_owns_the_network(self):
        from algorover.venues.environment import adapter_environment, apply_adapter_mode_constraints
        from algorover.venues.deribit import position_mode as deribit_position_mode
        from algorover.trading_engine.prepare import execution_plan

        self.assertIsNotNone(resolve_adapter("DERIBIT").exec_factory_path)
        self.assertEqual(capabilities("DERIBIT").order_lookup, "recent_only")
        self.assertTrue(capabilities("DERIBIT").fill_history)
        record = {"venues": [{"account_type": "MARGIN", "oms_type": "NETTING"}], "strategy": {"parameters": {}},
                  "markets": [{"instrument_id": ID, "bar_type": BAR}]}
        for mode, environment in (("demo", "TESTNET"), ("live", "MAINNET")):
            with self.subTest(mode=mode):
                self.assertEqual(venue_gaps("DERIBIT", mode, record), [])
                self.assertEqual(adapter_environment("DERIBIT", mode), environment)
                options = {}
                apply_adapter_mode_constraints("DERIBIT", mode, options)
                self.assertEqual(options, {"environment": environment, "product_types": ["FUTURE"]})
                # Capabilities are registered by recent coverage; when nothing is found it stays unknown and no proof of absence is fabricated.
                plan = execution_plan("DERIBIT", mode, record,
                    {"resume": "none", "adopt_external_position": False}, "exchange_account_total_at_start_v1")
                self.assertNotIn("order_lookup_unverified", [notice["code"] for notice in plan["notices"]])
        self.assertEqual(deribit_position_mode.FIXED_MODE, "one_way")
        for options in ({"environment": "MAINNET"}, {"base_url_http": "https://www.deribit.com"},
                        {"base_url_ws": "wss://www.deribit.com/ws/api/v2"}, {"api_key": "preset-key"},
                        {"product_types": ["OPTION"]}, {"product_types": []}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                apply_adapter_mode_constraints("DERIBIT", "demo", dict(options))
        demo_host = {"base_url_http": "https://test.deribit.com/api/v2"}
        apply_adapter_mode_constraints("DERIBIT", "demo", demo_host)
        self.assertEqual(demo_host["environment"], "TESTNET")

    def test_deribit_rejects_unsafe_or_noncanonical_endpoints(self):
        from algorover.venues.environment import apply_adapter_mode_constraints
        # Even with the same host, it must not use a plaintext connection, carry identity information or rewrite the auth path.
        for field, address in (
            ("base_url_http", "http://test.deribit.com/api/v2"),
            ("base_url_ws", "ws://test.deribit.com/ws/api/v2"),
            ("base_url_http", "https://user@test.deribit.com/api/v2"),
            ("base_url_http", "https://test.deribit.com:8443/api/v2"),
            ("base_url_http", "https://test.deribit.com/api/v2?redirect=1"),
            ("base_url_http", "https://test.deribit.com/api/v2#fragment"),
            ("base_url_http", "https://test.deribit.com/other"),
        ):
            with self.subTest(address=address), self.assertRaises(ValueError):
                apply_adapter_mode_constraints("DERIBIT", "demo", {field: address})

    def test_official_endpoints_are_normalized_in_both_modes(self):
        from algorover.venues.environment import apply_adapter_mode_constraints
        for mode, host in (("demo", "test.deribit.com"), ("live", "www.deribit.com")):
            for field, endpoint in (("base_url_http", f"https://{host}/api/v2"),
                                    ("base_url_ws", f"wss://{host}/ws/api/v2")):
                options = {field: endpoint + "///"}
                apply_adapter_mode_constraints("DERIBIT", mode, options)
                self.assertEqual(options[field], endpoint)


class DeribitCredentialTests(unittest.IsolatedAsyncioTestCase):
    def config(self, environment="TESTNET"):
        return SimpleNamespace(api_key="client-id", api_secret="client-secret", environment=environment,
                               base_url_http=None, proxy_url=None)

    async def test_private_stream_login_is_read_only_and_always_closed(self):
        from algorover.venues import credential_check
        from nautilus_trader.core import nautilus_pyo3 as native

        # The credential check only logs in on a separate session; no instrument cache, subscriptions or
        # order operations, and the connection is released afterwards.
        for refused in (False, True):
            with self.subTest(refused=refused):
                client = MagicMock()
                client.connect = AsyncMock()
                client.authenticate_session = AsyncMock()
                client.wait_until_active = AsyncMock()
                client.close = AsyncMock()
                client.is_authenticated.return_value = not refused
                with patch.object(native.DeribitWebSocketClient, "with_credentials", return_value=client):
                    if refused:
                        with self.assertRaises(credential_check.CheckFailure):
                            await deribit_credentials.websocket_check(self.config())
                    else:
                        await deribit_credentials.websocket_check(self.config())
                self.assertEqual(client.connect.await_args.kwargs["instruments"], [])
                client.authenticate_session.assert_awaited_once_with("algorover-check")
                client.close.assert_awaited_once()
                client.submit_order.assert_not_called()
                client.subscribe_user_orders.assert_not_called()

    async def test_private_stream_connect_failure_still_closes_the_client(self):
        from algorover.venues import credential_check
        from nautilus_trader.core import nautilus_pyo3 as native

        client = MagicMock()
        client.connect = AsyncMock(side_effect=RuntimeError("offline"))
        client.close = AsyncMock()
        with patch.object(native.DeribitWebSocketClient, "with_credentials", return_value=client), \
                self.assertRaises(RuntimeError):
            await deribit_credentials.websocket_check(self.config())
        client.close.assert_awaited_once()

    async def test_the_key_scope_is_read_with_a_signature_not_the_secret(self):
        from algorover.venues import account_readers

        body = json.dumps({"jsonrpc": "2.0", "result": {"scope": "account:read trade:read_write wallet:none "
                                                                  "session:rest-abc expires:1700000000"}}).encode()
        get = AsyncMock(return_value=SimpleNamespace(status=200, body=body))
        with patch.object(account_readers, "_signed_get", get):
            scopes = await deribit_account.read_deribit_key_scope(self.config(), 10)
        self.assertIn("trade:read_write", scopes)
        url = get.await_args.args[1]
        self.assertTrue(url.startswith("https://test.deribit.com/api/v2/public/auth?grant_type=client_signature"))
        self.assertIn("client_id=client-id", url)
        self.assertNotIn("client-secret", url)
        with patch.object(account_readers, "_signed_get", get):
            await deribit_account.read_deribit_key_scope(self.config("MAINNET"), 10)
        self.assertTrue(get.await_args.args[1].startswith("https://www.deribit.com/"))

    async def test_a_refused_key_is_an_authentication_failure(self):
        from algorover.venues import account_readers
        from algorover.venues.account_readers import AccountSnapshotError

        body = json.dumps({"jsonrpc": "2.0", "error": {"code": 13004, "message": "invalid_credentials"}}).encode()
        get = AsyncMock(return_value=SimpleNamespace(status=400, body=body))
        with patch.object(account_readers, "_signed_get", get), self.assertRaises(AccountSnapshotError) as raised:
            await deribit_account.read_deribit_key_scope(self.config(), 10)
        self.assertEqual((str(raised.exception), raised.exception.venue_code), ("authentication_failed", "13004"))

    async def test_trading_and_reading_scopes_are_required(self):
        from algorover.venues import account_readers, credential_check

        for scopes, missing in ((frozenset({"account:read", "trade:read_write"}), None),
                                (frozenset({"account:read_write", "trade:read_write"}), None),
                                (frozenset({"account:read", "trade:read"}), ["trade"]),
                                (frozenset({"trade:read_write"}), ["reading"])):
            with self.subTest(scopes=sorted(scopes)), \
                    patch.object(deribit_account, "read_deribit_key_scope", AsyncMock(return_value=scopes)):
                if missing is None:
                    self.assertIs(await deribit_credentials.permission_check(self.config()), True)
                    continue
                with self.assertRaises(credential_check.CheckFailure) as raised:
                    await deribit_credentials.permission_check(self.config())
                self.assertEqual((raised.exception.code, raised.exception.missing), ("permission_missing", missing))
        with patch.object(deribit_account, "read_deribit_key_scope", AsyncMock(
                return_value=frozenset({"account:read", "trade:read_write", "wallet:read_write"}))):
            self.assertEqual(await deribit_credentials.permission_check(self.config()), "withdrawal_enabled")
        failure = credential_check.classify("DERIBIT", RuntimeError("Deribit error 13009: unauthorized"))
        self.assertEqual((failure.code, failure.venue_code), ("authentication_failed", "13009"))

if __name__ == "__main__":
    unittest.main()
