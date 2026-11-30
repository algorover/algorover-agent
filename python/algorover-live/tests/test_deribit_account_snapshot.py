from __future__ import annotations

import hashlib
import hmac
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

from algorover.venues import account_readers as readers
from algorover.venues.deribit import account as deribit_account


def summary(currency="USDC", **changes):
    # One cross-currency account returns its margin repeatedly under different currencies; only total_*_usd can serve as the total.
    return {"currency": currency, "equity": "100", "margin_balance": "1000",
            "available_funds": "847", "initial_margin": "153", "session_upl": "0",
            "available_withdrawal_funds": "99", "cross_collateral_enabled": True,
            "total_margin_balance_usd": "1000", "total_initial_margin_usd": "153", **changes}


class DeribitAccountSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def test_cross_margin_is_one_usd_summary_and_independent_coin_equity(self):
        rows = deribit_account._deribit_rows({"summaries": [summary(), summary("BTC", equity="2",
            margin_balance="0.02", available_funds="0.01694", initial_margin="0.00306", session_upl="-0.1")]})
        self.assertEqual(len(rows), 3)
        self.assertEqual([(r["total"], r["free"], r["margin_used"], r["unrealized_pnl"]) for r in rows],
                         [("100", None, None, "0"), ("2", None, None, "-0.1"), ("1000", "847", "153", None)])
        self.assertEqual((rows[-1]["currency"], rows[-1]["account_scope"]), ("USD", "cross_margin"))

    async def test_segregated_keeps_actual_trading_available_and_reported_zero_margin(self):
        row = deribit_account._deribit_rows({"summaries": [summary(cross_collateral_enabled=False,
            margin_balance="105", available_funds="105", initial_margin="0")]})[0]
        self.assertEqual((row["total"], row["free"], row["margin_used"]), ("105", "105", "0"))

    async def test_cross_missing_totals_stay_unknown_and_negative_available_is_floored(self):
        row = summary(total_margin_balance_usd=None, total_initial_margin_usd=None)
        result = deribit_account._deribit_rows({"summaries": [row]})[-1]
        self.assertEqual((result["total"], result["free"], result["margin_used"]), (None, None, None))
        row.update(total_margin_balance_usd="100", total_initial_margin_usd="153")
        self.assertEqual(deribit_account._deribit_rows({"summaries": [row]})[-1]["free"], "0")

    async def test_invalid_or_conflicting_summaries_are_rejected(self):
        for payload in ({"summaries": []}, {"summaries": [None]},
                        {"summaries": [summary(equity=None)]},
                        {"summaries": [summary(cross_collateral_enabled=None)]},
                        {"summaries": [summary(), summary("BTC", total_initial_margin_usd="154")]},
                        {"summaries": [summary(total_initial_margin_usd="NaN")]}):
            with self.subTest(payload=payload), self.assertRaises(readers.AccountSnapshotError):
                deribit_account._deribit_rows(payload)

    async def test_signed_snapshot_uses_config_environment_proxy_and_no_native_conversion(self):
        for environment, base in (("TESTNET", "https://test.deribit.com"),
                                  ("MAINNET", "https://www.deribit.com"),
                                  ("TESTNET", "https://offline.invalid")):
            with self.subTest(environment=environment, base=base):
                config = NS(api_key="offline-key", api_secret="offline-secret", environment=environment,
                            base_url_http=base if "offline" in base else None, proxy_url="http://proxy.invalid")
                response = NS(status=200, body=json.dumps({"result": {"summaries": [summary()]}}).encode())
                http = NS(get=AsyncMock(return_value=response))
                native = NS(request_account_state=AsyncMock())
                client = NS(_config=config, _http_client=native, account_id="DERIBIT-master", id="test")
                with patch.object(readers, "_read_http_client", return_value=http) as factory:
                    rows = await readers.read_account_snapshot("DERIBIT", client)
                self.assertEqual(rows[-1]["account_id"], "DERIBIT-master")
                native.request_account_state.assert_not_called()
                factory.assert_called_once_with("http://proxy.invalid")
                args, kwargs = http.get.call_args
                self.assertTrue(args[0].startswith(base + "/api/v2/private/get_account_summaries"))
                auth = kwargs["headers"]["Authorization"]
                fields = dict(item.split("=", 1) for item in auth.removeprefix("deri-hmac-sha256 ").split(","))
                uri = urlsplit(args[0]).path
                message = f'{fields["ts"]}\n{fields["nonce"]}\nGET\n{uri}\n\n'
                expected = hmac.new(b"offline-secret", message.encode(), hashlib.sha256).hexdigest()
                self.assertEqual(fields["sig"], expected)
                self.assertEqual(kwargs["timeout_secs"], 6)

    async def test_exchange_refusal_preserves_code_without_native_fallback(self):
        config = NS(api_key="offline-key", api_secret="offline-secret", environment="TESTNET",
                    base_url_http=None, proxy_url=None)
        for code, reason in ((13009, "authentication_failed"), (10028, "venue_error")):
            response = NS(status=200, body=json.dumps({"error": {"code": code, "message": "refused"}}).encode())
            with patch.object(readers, "_signed_get", AsyncMock(return_value=response)), \
                    self.assertRaises(readers.AccountSnapshotError) as caught:
                await deribit_account._deribit(config)
            self.assertEqual((str(caught.exception), caught.exception.venue_code), (reason, str(code)))

    async def test_retry_is_bounded_and_resigned_and_duplicate_coins_are_rejected(self):
        config = NS(api_key="offline-key", api_secret="offline-secret", environment="TESTNET",
                    base_url_http=None, proxy_url=None)
        body = json.dumps({"result": {"summaries": [summary()]}}).encode()
        http = NS(get=AsyncMock(side_effect=[NS(status=503, body=b""), NS(status=200, body=body)]))
        with patch.object(readers, "_read_http_client", return_value=http), \
                patch.object(readers.asyncio, "sleep", AsyncMock()):
            self.assertEqual((await deribit_account._deribit(config))[-1]["free"], "847")
        headers = [call.kwargs["headers"]["Authorization"] for call in http.get.call_args_list]
        self.assertEqual(len(headers), 2)
        self.assertNotEqual(headers[0], headers[1])
        # The same currency and scope must not be published twice; on failure the engine keeps the last trusted snapshot.
        response = NS(status=200, body=json.dumps({"result": {"summaries": [summary(), summary()]}}).encode())
        client = NS(_config=config, account_id="DERIBIT-master", id="test")
        with patch.object(readers, "_signed_get", AsyncMock(return_value=response)), \
                self.assertRaisesRegex(readers.AccountSnapshotError, "ambiguous_account"):
            await readers.read_account_snapshot("DERIBIT", client)
