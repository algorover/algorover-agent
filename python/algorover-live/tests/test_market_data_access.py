"""Market-data download failures the user fixes on their network get their own codes.

The exception shapes below are the ones each venue's download client raised when
the machine had no route (dead proxy, DNS failure, black-holed address) or Binance
refused the egress location (2026-10-10, Nautilus 1.228 custom wheel).
"""

from __future__ import annotations

import socket
import unittest
from email.message import Message
from urllib.error import HTTPError, URLError

from algorover.venues.market_data_access import (
    ACCESS_RESTRICTED,
    NETWORK_UNREACHABLE,
    MarketDataAccessError,
    market_data_access_error,
)


def _nautilus(name: str) -> type[Exception]:
    """A stand-in for nautilus_pyo3's transport errors, which live in module ``network``."""
    return type(name, (Exception,), {"__module__": "network"})


class BinanceClientError(Exception):
    def __init__(self, status: int, message: object) -> None:
        super().__init__(message)
        self.status = status


def _http_error(status: int) -> HTTPError:
    return HTTPError("https://data.alpaca.markets/v2/stocks/bars", status, "status", Message(), None)


URL = "https://www.okx.com/api/v5/public/instruments?instType=SWAP"
BINANCE_451 = BinanceClientError(451, {"code": 0, "msg": "Service unavailable from a restricted location according to "
                                                         "'b. Eligibility' in https://www.binance.com/en/terms."})


class MarketDataAccessTests(unittest.TestCase):
    def code(self, venue: str, error: BaseException) -> str | None:
        access = market_data_access_error(venue, error)
        return None if access is None else access.code

    def test_unreachable_venues_by_client(self) -> None:
        cases = {
            "BINANCE": (_nautilus("HttpError")(f"error sending request for url ({URL})"),
                        _nautilus("HttpTimeoutError")(f"error sending request for url ({URL})"),
                        _nautilus("HttpInvalidProxyError")("invalid proxy")),
            "OKX": (ValueError(f"Network error: HTTP error occurred: error sending request for url ({URL})"),
                    ValueError(f"Network error: HTTP request timed out: error sending request for url ({URL})")),
            "BITGET": (ValueError(f"error sending request for url ({URL})"),),
            "GATEIO": (ValueError(f"HTTP request failed: error sending request for url ({URL})"),),
            "ALPACA": (URLError(ConnectionRefusedError(111, "Connection refused")),
                       URLError(socket.gaierror(-2, "Name or service not known")),
                       URLError(TimeoutError("timed out")), TimeoutError("timed out")),
        }
        for venue, failures in cases.items():
            for failure in failures:
                with self.subTest(venue=venue, failure=repr(failure)[:80]):
                    self.assertEqual(self.code(venue, failure), NETWORK_UNREACHABLE)

    def test_restricted_location(self) -> None:
        self.assertEqual(self.code("BINANCE", BINANCE_451), ACCESS_RESTRICTED)
        self.assertEqual(self.code("ALPACA", _http_error(451)), ACCESS_RESTRICTED)
        # Binance's text is the fallback for a wrapper that dropped the status.
        self.assertEqual(self.code("BINANCE", RuntimeError("Service unavailable from a restricted location")), ACCESS_RESTRICTED)
        self.assertIsNone(self.code("OKX", RuntimeError("restricted location")))

    def test_the_cause_chain_is_followed(self) -> None:
        try:
            try:
                raise _nautilus("HttpError")(f"error sending request for url ({URL})")
            except Exception as transport:
                raise RuntimeError("Native Binance adapter did not return BTCUSDT-PERP.BINANCE") from transport
        except RuntimeError as wrapped:
            self.assertEqual(self.code("BINANCE", wrapped), NETWORK_UNREACHABLE)
        already = MarketDataAccessError(ACCESS_RESTRICTED, "binance", "HTTP 451")
        self.assertIs(market_data_access_error("BINANCE", already), already)

    def test_other_failures_are_not_network_problems(self) -> None:
        for venue, failure in (
            ("ALPACA", _http_error(403)),
            ("BINANCE", BinanceClientError(400, {"code": -1121, "msg": "Invalid symbol."})),
            ("OKX", ValueError("Native OKX client did not return BTC-USDT-SWAP.OKX")),
            ("BINANCE", ValueError("Unsupported Binance bar interval: 7-HOUR-LAST")),
            ("OKX", type("HttpError", (Exception,), {})("same name, not Nautilus")),
            ("BINANCE", FileNotFoundError("catalog")),
        ):
            with self.subTest(failure=repr(failure)[:80]):
                self.assertIsNone(self.code(venue, failure))

    def test_task_failure_names_the_venue(self) -> None:
        unreachable = market_data_access_error("okx", ValueError(f"error sending request for url ({URL})"))
        assert unreachable is not None
        failure = unreachable.task_failure()
        self.assertEqual((failure.code, failure.retry_safe, failure.parameters), (NETWORK_UNREACHABLE, True, {"venue": "OKX"}))
        self.assertIn("check your network and VPN settings", str(unreachable))
        restricted = market_data_access_error("BINANCE", BINANCE_451)
        assert restricted is not None
        self.assertEqual((restricted.task_failure().code, restricted.task_failure().retry_safe), (ACCESS_RESTRICTED, False))


if __name__ == "__main__":
    unittest.main()
