"""Public urllib downloads (Kalshi, Bitget, Kraken, Hyperliquid, Gate.io archives): a request without an answer,
a rate limit or a server error is tried again (EP-432: one dropped Kalshi request failed the backtest with
market_data_network_unreachable); any other answer is final, and the last failure names its endpoint."""

from __future__ import annotations

from email.message import Message
from http.client import IncompleteRead
import io
import ssl
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from algorover.venues.market_data_access import NETWORK_UNREACHABLE, market_data_access_error

from algorover.backtesting import download as catalog_module
from algorover.backtesting.backtest import _download_context
from algorover.venues.bar_history.public_http import _read_public_bytes, _read_public_json, _read_public_json_once
from algorover.venues.bar_history import public_http as bar_history_public_http

URL = "https://external-api.kalshi.com/trade-api/v2/margin/markets/KXBTCPERP/candlesticks?start_ts=1&end_ts=2"
ENDPOINT = "external-api.kalshi.com/trade-api/v2/margin/markets/KXBTCPERP/candlesticks"


def _answer(body: bytes = b'{"ok": true}') -> io.BytesIO:
    return io.BytesIO(body)


def _http_error(code: int, retry_after: str | None = None) -> HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError(URL, code, "refused", headers, None)


class _CutShort(io.BytesIO):
    def read(self, *args: object) -> bytes:
        raise IncompleteRead(b"{", 10)


class PublicRetryTests(unittest.TestCase):
    def read(self, answers: list, *, call=None):
        opener = Mock()
        opener.open.side_effect = answers
        with patch.object(bar_history_public_http, "_public_opener", return_value=opener), \
                patch.object(bar_history_public_http, "resolve_proxy_url", return_value=None), \
                patch.object(bar_history_public_http.time, "sleep") as sleep:
            try:
                result = (call or (lambda: _read_public_json(URL)))()
            finally:
                self.opener, self.sleep = opener, sleep
        return result

    def test_a_request_without_an_answer_is_tried_again_after_a_pause(self) -> None:
        with self.assertLogs("algorover.backtesting.download", level="WARNING") as logs:
            self.assertEqual(self.read([URLError("timed out"), TimeoutError("read"), _answer()]), {"ok": True})
        self.assertEqual(self.opener.open.call_count, 3)
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [1.0, 2.0])
        self.assertEqual([(r.params["endpoint"], r.params["attempt"], r.params["error"]) for r in logs.records],
                         [(ENDPOINT, 1, "URLError"), (ENDPOINT, 2, "TimeoutError")])

    def test_a_body_cut_short_and_a_server_error_are_tried_again(self) -> None:
        self.assertEqual(self.read([_CutShort(), _http_error(503), _answer()]), {"ok": True})
        self.assertEqual(self.opener.open.call_count, 3)

    def test_a_rate_limit_waits_what_the_venue_asks_within_the_cap(self) -> None:
        self.read([_http_error(429, "3"), _http_error(429, "60"), _answer()])
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list],
                         [3.0, bar_history_public_http.CATALOG_HTTP_RETRY_AFTER_CAP_SECONDS])

    def test_a_refusal_is_final_and_names_its_endpoint(self) -> None:
        for code in (400, 403, 404, 451):
            with self.subTest(code=code), self.assertRaises(HTTPError) as caught:
                self.read([_http_error(code), _answer()])
            self.assertEqual(self.opener.open.call_count, 1)
            self.assertEqual(caught.exception.market_data_endpoint, ENDPOINT)  # type: ignore[attr-defined]

    def test_an_untrusted_certificate_is_not_tried_again(self) -> None:
        untrusted = URLError(ssl.SSLCertVerificationError(1, "certificate verify failed"))
        with self.assertRaises(URLError):
            self.read([untrusted, _answer()])
        self.assertEqual(self.opener.open.call_count, 1)

    def test_the_last_failure_is_unreachable_with_its_endpoint_and_error_type(self) -> None:
        with self.assertLogs("algorover.backtesting.download", level="WARNING"), \
                self.assertRaises(TimeoutError) as caught:
            self.read([TimeoutError("read")] * bar_history_public_http.CATALOG_HTTP_ATTEMPTS)
        self.assertEqual(self.opener.open.call_count, bar_history_public_http.CATALOG_HTTP_ATTEMPTS)
        access = market_data_access_error("KALSHI", caught.exception)
        assert access is not None
        self.assertEqual(access.code, NETWORK_UNREACHABLE)
        # A backtest adds what it was fetching; the endpoint comes from the error itself.
        market = SimpleNamespace(instrument_id="BTC-USD-PERP.KALSHI", bar_type="BTC-USD-PERP.KALSHI-1-MINUTE-LAST-EXTERNAL")
        access.context.update(_download_context(market, None, access.cause))
        self.assertEqual(access.task_failure().parameters, {
            "venue": "KALSHI", "instrument_id": market.instrument_id, "bar_type": market.bar_type,
            "error_type": "TimeoutError", "endpoint": ENDPOINT,
        })

    def test_a_caller_that_retries_itself_sends_one_request(self) -> None:
        for call in (lambda: _read_public_json(URL, attempts=1), lambda: _read_public_json_once(URL)):
            with self.subTest(), self.assertRaises(URLError):
                self.read([URLError("down"), _answer()], call=call)
            self.assertEqual(self.opener.open.call_count, 1)
            self.sleep.assert_not_called()

    def test_files_are_retried_too(self) -> None:
        payload = self.read([URLError("reset"), _answer(b"archive")],
                            call=lambda: _read_public_bytes("https://download.gateio.ws/archive.csv.gz"))
        self.assertEqual(payload, b"archive")
        self.assertEqual(self.opener.open.call_count, 2)


if __name__ == "__main__":
    unittest.main()
