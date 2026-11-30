"""Market-data download failures the user resolves on their own network.

Live downloads public bars from the venue before a backtest. When the
machine cannot reach the venue (no VPN, a wrong proxy, DNS pollution, a firewall) or
the venue refuses the egress location (Binance HTTP 451), the user must change their
network or VPN; a generic "data preparation failed" leaves them guessing.

Classification walks the exception chain by type. Two clients leave no typed
signal: the custom Nautilus OKX, Bitget and Gate.io clients raise a plain
``ValueError`` whose text carries the Rust client's fixed transport phrase, and
Binance's ``BinanceClientError`` keeps the HTTP status but its text is the
venue's JSON body. Those two cases fall back to the phrase.
"""

from __future__ import annotations

import re
import socket
import ssl
from urllib.error import HTTPError, URLError

from algorover_core.runtime_jobs import TaskFailure

from algorover.venues.registry import venue_hook

ACCESS_RESTRICTED = "market_data_access_restricted"
NETWORK_UNREACHABLE = "market_data_network_unreachable"

# nautilus_pyo3 transport errors (module "network"); matched by name so shared code
# does not import Nautilus.
_NAUTILUS_TRANSPORT = frozenset({"HttpError", "HttpTimeoutError", "HttpInvalidProxyError"})
# reqwest's message for any connect/DNS/proxy/TLS/timeout failure, which the custom
# OKX ("Network error: ..."), Bitget and Gate.io ("HTTP request failed: ...") clients
# wrap in a ValueError.
_TRANSPORT_TEXT = re.compile(r"error sending request for url|^Network error: HTTP (?:error occurred|request timed out)")
_MAX_CHAIN = 8


class MarketDataAccessError(ValueError):
    """The venue was unreachable from this machine or refused its location.

    ``cause`` is the error that was classified. ``context`` holds what the download was fetching when it
    failed, added by the caller that knows it (Live backtests, EP-432); the job failure shows it next to the
    venue, and it stays empty for every other caller.
    """

    def __init__(self, code: str, venue: str, detail: str, cause: BaseException | None = None) -> None:
        self.code = code
        self.venue = venue.upper()
        self.cause = cause
        self.context: dict[str, str] = {}
        what = "access was restricted" if code == ACCESS_RESTRICTED else "could not be reached"
        super().__init__(f"{self.venue} market data {what}; check your network and VPN settings: {detail}")

    @property
    def retry_safe(self) -> bool:
        # A restricted location stays restricted until the user changes their network.
        return self.code != ACCESS_RESTRICTED

    def task_failure(self) -> TaskFailure:
        return TaskFailure(self.code, retry_safe=self.retry_safe, parameters={**self.context, "venue": self.venue})


def market_data_access_error(venue: str, error: BaseException) -> MarketDataAccessError | None:
    """The network-side cause of a market-data download failure, or ``None``."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen and len(seen) < _MAX_CHAIN:
        seen.add(id(current))
        if isinstance(current, MarketDataAccessError):
            return current
        code = _code(venue, current)
        if code is not None:
            return MarketDataAccessError(code, venue, f"{type(current).__name__}: {current}"[:500], cause=current)
        current = current.__cause__ or current.__context__
    return None


def _code(venue: str, error: BaseException) -> str | None:
    status = error.code if isinstance(error, HTTPError) else getattr(error, "status", None)
    # A venue may refuse a location in words instead of a 451 (its profile's ``RESTRICTED_LOCATION_TEXT``).
    restricted_text = venue_hook(venue.upper(), "profile", "RESTRICTED_LOCATION_TEXT")
    if status == 451 or (restricted_text is not None and restricted_text.search(str(error))):
        return ACCESS_RESTRICTED
    if isinstance(error, HTTPError):  # the venue answered; not a transport failure
        return None
    if type(error).__name__ in _NAUTILUS_TRANSPORT and type(error).__module__ == "network":
        return NETWORK_UNREACHABLE
    if isinstance(error, (URLError, ConnectionError, TimeoutError, socket.gaierror, ssl.SSLError)):
        return NETWORK_UNREACHABLE
    if isinstance(error, (ValueError, RuntimeError)) and _TRANSPORT_TEXT.search(str(error)):
        return NETWORK_UNREACHABLE
    return None
