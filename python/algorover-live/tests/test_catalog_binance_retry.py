"""Binance catalog downloads: every request bounded and retried (QA 2026-11-03: one dropped kline page
through the test proxy failed the backtest with market_data_network_unreachable)."""

from __future__ import annotations

from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from algorover.backtesting import download as catalog_module
from algorover.venues.binance.history import RetryingBinanceClient
from algorover.venues.bar_history.public_http import _BoundedTransport
from algorover.venues.binance import history as binance_history


class _Transport:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def request(self, *args, **kwargs):
        self.calls.append(kwargs)
        return NS(status=200, body=b"[]")


class _Inner:
    """What the wrapper sees of ``BinanceHttpClient``: a transport and ``send_request``."""

    def __init__(self, answers: list) -> None:
        self._client = _Transport()
        self.answers = list(answers)
        self.base_url = "https://fapi.binance.com"
        self.sent: list[str] = []

    async def send_request(self, http_method, url_path, payload=None, ratelimiter_keys=None):
        self.sent.append(url_path)
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _native_error(name: str):
    from nautilus_trader.core import nautilus_pyo3 as native

    return getattr(native, name)("error sending request for url (proxy)")


class RetryingBinanceClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_request_without_an_answer_is_tried_again_after_a_pause(self) -> None:
        inner = _Inner([_native_error("HttpError"), _native_error("HttpTimeoutError"), b"[1]"])
        client = RetryingBinanceClient(inner, pauses=(0.5, 2.0))
        with patch.object(binance_history.asyncio, "sleep", new=AsyncMock()) as sleep, \
                self.assertLogs("algorover.backtesting.download", level="WARNING") as logs:
            self.assertEqual(await client.send_request("GET", "/fapi/v1/klines?symbol=BTCUSDT&limit=1000"), b"[1]")
        self.assertEqual(inner.sent, ["/fapi/v1/klines?symbol=BTCUSDT&limit=1000"] * 3)
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [0.5, 2.0])
        self.assertEqual([(r.params["path"], r.params["attempt"], r.params["error"]) for r in logs.records],
                         [("/fapi/v1/klines", 1, "HttpError"), ("/fapi/v1/klines", 2, "HttpTimeoutError")])

    async def test_the_last_failure_is_raised_after_every_attempt(self) -> None:
        inner = _Inner([_native_error("HttpTimeoutError")] * 2)
        client = RetryingBinanceClient(inner, attempts=2, pauses=())
        with self.assertRaises(Exception) as raised:
            await client.send_request("GET", "/fapi/v1/klines")
        self.assertEqual(type(raised.exception).__name__, "HttpTimeoutError")
        self.assertEqual(len(inner.sent), 2)

    async def test_a_refusal_is_not_retried(self) -> None:
        from nautilus_trader.adapters.binance.http.error import BinanceClientError, BinanceServerError

        inner = _Inner([BinanceClientError(400, {"code": -1121, "msg": "Invalid symbol."}, {})])
        with self.assertRaises(BinanceClientError):
            await RetryingBinanceClient(inner, pauses=()).send_request("GET", "/fapi/v1/klines")
        self.assertEqual(len(inner.sent), 1)
        inner = _Inner([BinanceServerError(502, "bad gateway", {}), b"[]"])
        self.assertEqual(await RetryingBinanceClient(inner, pauses=()).send_request("GET", "/fapi/v1/klines"), b"[]")
        self.assertEqual(len(inner.sent), 2)

    async def test_every_transport_request_gets_the_timeout_once(self) -> None:
        inner = _Inner([])
        transport = inner._client
        RetryingBinanceClient(inner, timeout_secs=30)
        RetryingBinanceClient(inner, timeout_secs=30)  # the cached client is wrapped once
        self.assertIsInstance(inner._client, _BoundedTransport)
        self.assertIs(inner._client._inner, transport)
        await inner._client.request("GET", url="https://fapi.binance.com/x", headers={})
        await inner._client.request("GET", url="https://fapi.binance.com/x", headers={}, timeout_secs=5)
        self.assertEqual([call["timeout_secs"] for call in transport.calls], [30, 5])

    def test_other_attributes_are_the_clients(self) -> None:
        inner = _Inner([])
        self.assertEqual(RetryingBinanceClient(inner, pauses=()).base_url, "https://fapi.binance.com")


if __name__ == "__main__":
    unittest.main()


class HiddenVenueFilterTests(unittest.TestCase):
    def test_browser_payloads_drop_dashboard_hidden_exchanges_from_deployable_venues(self) -> None:
        from algorover.services.catalog import without_hidden_venues

        page = {"total": 2, "strategies": [
            {"slug": "a", "deployable_venues": ["BINANCE", "OKX", "KRAKEN"]},
            {"slug": "b", "deployable_venues": ["KRAKEN"]},
            {"slug": "c"}, "not-a-dict"]}
        filtered = without_hidden_venues(page)
        self.assertEqual([item.get("deployable_venues") if isinstance(item, dict) else item for item in filtered["strategies"]],
                         [["BINANCE", "OKX"], [], None, "not-a-dict"])
        self.assertEqual(page["strategies"][0]["deployable_venues"], ["BINANCE", "OKX", "KRAKEN"])  # input untouched
        detail = without_hidden_venues({"strategy": {"slug": "a", "deployable_venues": ["KRAKEN", "GATEIO"]}})
        self.assertEqual(detail["strategy"]["deployable_venues"], ["GATEIO"])
        self.assertEqual(without_hidden_venues({"strategy": None}), {"strategy": None})

    def test_the_conversation_inspect_answer_does_not_name_architect_ax(self) -> None:
        from algorover.services.catalog import CatalogService

        evidence = {"assessed_exchanges": ["ARCHITECT_AX", "BINANCE", "KRAKEN"],
                    "strategy_logic_compatible_exchanges": ["BINANCE", "KRAKEN"],
                    "not_compatible_exchanges": {"ARCHITECT_AX": "traditional assets only"}}
        served = {"strategy": {"slug": "a", "version": "1.0.0", "content_locale": "en",
                               "deployable_venues": ["BINANCE", "KRAKEN"], "exchange_compatibility_evidence": evidence}}
        service = CatalogService(None, inspect_owner=lambda arguments: served)
        strategy = service.inspect({"slug": "a", "version": "1.0.0"})["strategy"]
        self.assertEqual(strategy, {"slug": "a", "version": "1.0.0", "deployable_venues": ["BINANCE", "KRAKEN"],
                                    "exchange_compatibility_evidence": {
                                        "assessed_exchanges": ["BINANCE", "KRAKEN"],
                                        "strategy_logic_compatible_exchanges": ["BINANCE", "KRAKEN"],
                                        "not_compatible_exchanges": {}}})
        self.assertIn("ARCHITECT_AX", evidence["assessed_exchanges"])  # the server's answer is not modified
