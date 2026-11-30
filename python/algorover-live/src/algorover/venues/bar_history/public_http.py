"""Public (credential-free) HTTP reads of the history downloaders: bounded retries, proxy, redacted errors."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from typing import Any
from urllib.error import HTTPError, URLError
from algorover.venues.environment import resolve_proxy_url
import logging

# One logger for every history download, whichever venue serves it.
LOGGER = logging.getLogger("algorover.backtesting.download")


def _https_proxy_url() -> str | None:
    """Forward a standard process-local HTTPS proxy to native HTTP clients."""
    return os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or None


# A Binance download is one request per 1000 klines (a year of minute bars is over 500 of them) and
# the native client sends each without a timeout or a retry, so one request the proxy dropped used
# to fail the whole backtest (QA 2026-11-03, market_data_network_unreachable through the test proxy).
# Every request is bounded, and one that got no answer or a Binance server error is tried again.
CATALOG_HTTP_TIMEOUT_SECONDS = 30


CATALOG_HTTP_ATTEMPTS = 4


CATALOG_HTTP_RETRY_PAUSES_SECONDS = (1.0, 2.0, 4.0)


# A rate-limited public request waits what the venue asks (Retry-After), but never longer than this.
CATALOG_HTTP_RETRY_AFTER_CAP_SECONDS = 10.0


_NATIVE_TRANSPORT_ERRORS = frozenset({"HttpError", "HttpTimeoutError"})


def _transport_failure(error: BaseException) -> bool:
    """No answer (the native client's transport errors) or an answer worth a second try (Binance 5xx)."""
    if type(error).__name__ in _NATIVE_TRANSPORT_ERRORS and type(error).__module__ == "network":
        return True
    return type(error).__name__ == "BinanceServerError"


class _BoundedTransport:
    """The native client's ``HttpClient`` with a timeout on every request it did not bound itself."""

    def __init__(self, inner: Any, timeout_secs: int) -> None:
        self._inner, self._timeout_secs = inner, timeout_secs

    async def request(self, *args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("timeout_secs", self._timeout_secs)
        return await self._inner.request(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _scrub_proxy(text: str, proxy_url: str | None) -> str:
    """Remove an account proxy URL and its password from text that a user or log might see."""
    if not proxy_url or not text:
        return text
    from urllib.parse import urlsplit

    cleaned = text.replace(proxy_url, "proxy")
    password = urlsplit(proxy_url).password
    if password:
        cleaned = cleaned.replace(password, "")
    return cleaned


def _redact_transport_error(error: BaseException, proxy_url: str | None) -> BaseException:
    """Same failure, without the proxy URL. The exception type stays so access classification still matches."""
    if not proxy_url:
        return error
    if isinstance(error, HTTPError):
        url = _scrub_proxy(str(getattr(error, "url", "") or ""), proxy_url)
        message = _scrub_proxy(str(error.msg or ""), proxy_url)
        if url == str(getattr(error, "url", "") or "") and message == str(error.msg or ""):
            return error
        return HTTPError(url, error.code, message, error.headers, None)
    if isinstance(error, URLError):
        reason = error.reason
        if isinstance(reason, BaseException):
            reason = _redact_transport_error(reason, proxy_url)
        else:
            reason = _scrub_proxy(str(reason), proxy_url)
        if reason == error.reason:
            return error
        return URLError(reason)
    text = _scrub_proxy(str(error), proxy_url)
    if text == str(error):
        return error
    try:
        return type(error)(text)
    except Exception:
        return URLError(text)


def _public_opener(proxy_url: str | None) -> Any:
    """A urllib opener for ``proxy_url``. urllib reaches any proxy over plain TCP, so an HTTPS proxy goes
    through the adapters' TLS tunnel; the exceptions and redirects stay urllib's."""
    from urllib.parse import urlsplit
    from urllib.request import ProxyHandler, build_opener

    if proxy_url and urlsplit(proxy_url).scheme == "https":
        from nautilus_trader.adapters._urllib_proxy import tls_proxy_opener

        return tls_proxy_opener(proxy_url)
    return build_opener(*([ProxyHandler({"http": proxy_url, "https": proxy_url})] if proxy_url else []))


def _public_retryable(error: BaseException) -> bool:
    """No answer (connect, TLS, proxy tunnel, timeout, a body cut short), a rate limit or a server error.
    A certificate the machine does not trust stays untrusted, so it is not tried again."""
    from http.client import IncompleteRead
    from ssl import SSLCertVerificationError

    if isinstance(error, HTTPError):
        return error.code == 429 or 500 <= error.code <= 599
    reason = error.reason if isinstance(error, URLError) else error
    if isinstance(reason, SSLCertVerificationError):
        return False
    return isinstance(error, (URLError, TimeoutError, OSError, IncompleteRead))


def _public_retry_pause(error: BaseException, attempt: int) -> float:
    pauses = CATALOG_HTTP_RETRY_PAUSES_SECONDS
    pause = pauses[min(attempt, len(pauses)) - 1] if pauses else 0.0
    if isinstance(error, HTTPError) and error.code == 429:
        try:
            asked = float((error.headers or {}).get("Retry-After") or 0)
        except (TypeError, ValueError):
            asked = 0.0
        pause = max(pause, min(asked, CATALOG_HTTP_RETRY_AFTER_CAP_SECONDS))
    return pause


def _open_public(request: Any, read: Callable[[Any], Any], *, timeout: float, proxy_url: str | None,
                 attempts: int | None = None) -> Any:
    """Send ``request`` through ``proxy_url`` and ``read`` the answer, trying again what a second try can fix.

    The error raised after the last attempt keeps its type (access classification matches on it), carries no
    proxy URL, and names the venue endpoint it reached for (``market_data_endpoint``) for the job failure.
    """
    from http.client import IncompleteRead
    from urllib.parse import urlsplit

    opener = _public_opener(proxy_url)
    total = max(1, CATALOG_HTTP_ATTEMPTS if attempts is None else attempts)
    target = urlsplit(request.full_url)
    endpoint = f"{target.hostname or ''}{target.path}"
    for attempt in range(1, total + 1):
        started = time.monotonic()
        try:
            with opener.open(request, timeout=timeout) as response:  # noqa: S310 - public venue HTTPS only
                return read(response)
        except (HTTPError, URLError, TimeoutError, OSError, IncompleteRead) as error:
            if attempt == total or not _public_retryable(error):
                failure = _redact_transport_error(error, proxy_url)
                failure.market_data_endpoint = endpoint  # type: ignore[attr-defined]
                raise failure from None
            pause = _public_retry_pause(error, attempt)
            LOGGER.warning("public market-data request failed; retrying", extra={
                "event": "catalog.public.retry",
                "params": {"endpoint": endpoint, "attempt": attempt, "attempts": total,
                           "error": type(error).__name__, "status": getattr(error, "code", None),
                           "elapsed_ms": int((time.monotonic() - started) * 1000), "pause_seconds": pause}})
            if pause:
                time.sleep(pause)
    raise AssertionError("unreachable")


def _read_public_bytes(url: str) -> bytes:
    """GET a public venue file through the same account proxy as ``_read_public_json``."""
    from urllib.request import Request

    request = Request(url, headers={"User-Agent": "algorover-catalog", "Accept": "*/*"})
    return _open_public(request, lambda response: response.read(), timeout=60, proxy_url=resolve_proxy_url())


def _read_public_json(url: str, body: bytes | None = None, headers: dict[str, str] | None = None,
                      *, proxy_url: str | None = None, attempts: int | None = None) -> Any:
    """GET or POST a public venue document through the same account proxy as the native clients.

    urllib otherwise follows only the process ``HTTPS_PROXY``. A backtest task does not call
    ``load_venue_environment``, so ``ALGOROVER_PROXY_URL`` has to be applied here. The proxy
    URL is not written into logs or into the exception a caller will classify. Every request is
    public and read-only, so ``attempts`` (default ``CATALOG_HTTP_ATTEMPTS``) is safe for a POST
    too; a caller that already retries passes 1.
    """
    import json
    from urllib.request import Request

    request_headers = {"User-Agent": "algorover-catalog", "Accept": "application/json"}
    if headers:
        request_headers.update(headers)
    request = Request(url, data=body, headers=request_headers)
    return _open_public(request, json.load, timeout=30, proxy_url=proxy_url or resolve_proxy_url(),
                        attempts=attempts)


def _read_public_json_once(url: str) -> Any:
    """One public GET, for ``lighter_history.paced``: it paces the process and retries on its own."""
    return _read_public_json(url, attempts=1)
