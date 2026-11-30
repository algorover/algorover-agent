"""Read-only account observations, independent of Nautilus trading accounting.

The private client handles below belong to the pinned Runtime. Never call a
client's query_account/update_account_state: some also configure trading or
publish accounting events. Unknown fields stay unknown rather than becoming 0.
"""

from __future__ import annotations

from pathlib import Path
import asyncio
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from functools import lru_cache
import json
import logging
from typing import Any, Callable
from algorover.venues.registry import venue_hook, venue_module
from algorover_core.trading.accounts import MODES


LOGGER = logging.getLogger(__name__)


def supported_venues() -> frozenset[str]:
    """The venues with an ``account`` module: their balances can be read."""
    return frozenset(path.parent.name.upper() for path in Path(__file__).parent.glob("*/account.py"))


class AccountSnapshotError(ValueError):
    """A public, credential-free reason why an observation is unavailable.

    ``venue_code`` keeps the exchange's own error code (``-2015``, ``HTTP 451``) so a
    credential check can say exactly what the exchange refused; ``venue_message`` its
    own words for it (bounded, query strings and credential-looking values removed),
    since one code can mean two things (Binance ``-1021``: a request older than the
    receive window, or a timestamp ahead of the exchange clock). For a signed request,
    ``recv_window_ms`` is the window sent and ``request_age_ms`` how old the request's
    timestamp was when the answer arrived (local clock), so a rejection can be told
    apart from a slow network without asking the exchange for its time.
    """

    def __init__(self, reason: str, *, venue_code: str | None = None, venue_message: str | None = None,
                 recv_window_ms: int | None = None, request_age_ms: int | None = None) -> None:
        super().__init__(reason)
        self.venue_code = venue_code
        self.venue_message = venue_message
        self.recv_window_ms = recv_window_ms
        self.request_age_ms = request_age_ms


def _get(value: Any, key: str, default: Any = None) -> Any:
    return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)


def _amount(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise AccountSnapshotError("invalid_response")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as error:
        raise AccountSnapshotError("invalid_response") from error
    if not number.is_finite():
        raise AccountSnapshotError("invalid_response")
    return str(number)


def _sum(*values: Any) -> str | None:
    numbers = [_amount(value) for value in values]
    if any(number is None for number in numbers):
        return None
    return str(sum((Decimal(number) for number in numbers if number is not None), Decimal(0)))


def _items(value: Any) -> list[Any]:
    if not isinstance(value, (list, tuple)):
        raise AccountSnapshotError("invalid_response")
    return list(value)


# For these two kinds, total already includes unrealized P&L, so equity is total.
_EQUITY_KINDS = frozenset({"equity", "usd_estimate"})


def _row(currency: Any, total: Any, free: Any = None, margin: Any = None,
         pnl: Any = None, *, kind: str = "reported", scope: str = "account", equity: Any = None) -> dict[str, Any]:
    if not isinstance(currency, str) or not currency.strip():
        raise AccountSnapshotError("invalid_response")
    return {
        "currency": currency.strip().upper(), "total": _amount(total), "free": _amount(free),
        "margin_used": _amount(margin), "unrealized_pnl": _amount(pnl),
        "equity": _amount(total if equity is None and kind in _EQUITY_KINDS else equity),
        "balance_kind": kind, "account_scope": scope,
    }


def _native(state: Any, *, kind: str = "reported", available: bool = True,
            scope: str = "account") -> list[dict[str, Any]]:
    data = state if isinstance(state, dict) else state.to_dict()
    balances = _items(data.get("balances"))
    margins = _items(data.get("margins", []))
    rows = []
    for balance in balances:
        currency = balance.get("currency")
        # Account-wide margins take priority; never add instrument and account
        # totals together. Absence is unknown, not evidence of zero margin.
        selected = [m for m in margins if m.get("currency") == currency]
        aggregate = [m for m in selected if not m.get("instrument_id")]
        selected = aggregate or selected
        margin = _sum(*(m.get("initial") for m in selected)) if selected else None
        rows.append(_row(currency, balance.get("total"),
                         balance.get("free") if available else None,
                         margin, kind=kind, scope=scope))
    return rows


async def read_account_snapshot(venue: str, client: Any) -> list[dict[str, Any]]:
    """Run on the execution client's event loop; return a detached JSON view.

    Each venue's own read is ``snapshot_rows`` in its ``account`` module."""
    module = venue_module(venue, "account")
    reader = getattr(module, "snapshot_rows", None)
    if reader is None:
        raise AccountSnapshotError("unsupported")
    rows = await reader(client)
    if getattr(module, "SNAPSHOT_ROWS_ARE_FINAL", False):
        # The venue's own reader already returns the finished view.
        return rows

    if not rows:
        raise AccountSnapshotError("empty_response")
    account_id = str(client.account_id) if client.account_id is not None else str(client.id)
    seen: set[tuple[str, str]] = set()
    for row in rows:
        key = (row["account_scope"], row["currency"])
        if key in seen:
            raise AccountSnapshotError("ambiguous_account")
        seen.add(key)
        row["account_id"] = account_id
    return rows


# The self-signed reads (OKX, Bybit, Bitget): three attempts of 6 s plus the pauses stay inside the
# snapshot's account read budget (trading_engine/node/node_host.py SNAPSHOT_TIMEOUT, 20 s). A read through
# the test proxy has taken 3 s to answer (QA 2026-11-03), and the proxy has dropped a pooled tunnel
# between two reads, so an attempt that got no answer is retried on a fresh connection.
OKX_TIMEOUT_SECONDS = 6


OKX_USER_AGENT = "AlgoRover"


OKX_ATTEMPTS = 3


OKX_RETRY_PAUSE_SECONDS = 0.5


# The longest one read can take (every attempt timed out); callers that bound a read wait this long.
READ_DEADLINE_SECONDS = OKX_ATTEMPTS * OKX_TIMEOUT_SECONDS + (OKX_ATTEMPTS - 1) * OKX_RETRY_PAUSE_SECONDS


# Answers worth a second try: rate limit and the exchange's own server errors.
_OKX_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})


async def _signed_get(proxy_url: str | None, url: str, sign: Callable[[], dict[str, str]], *,
                      timeout_secs: int, attempts: int | None = None) -> Any:
    """One signed GET with up to ``attempts`` tries (``OKX_ATTEMPTS``), signed afresh each time.

    An attempt without an answer (network, proxy, TLS, timeout) is logged with its error type and
    retried on a fresh client: the pooled connection may be a tunnel the proxy has already dropped
    without saying so, and reusing it only waits out the timeout again. A rate limit or a server
    error (``_OKX_RETRY_STATUSES``) is retried on the same client. The last attempt's failure is
    raised; the last answer is returned.
    """
    import time
    from urllib.parse import urlsplit

    attempts = OKX_ATTEMPTS if attempts is None else max(1, attempts)
    path = urlsplit(url).path
    for attempt in range(1, attempts + 1):
        http = _read_http_client(proxy_url)
        headers = sign()  # outside the try: a signing problem is not a missing answer
        started = time.monotonic()
        try:
            response = await http.get(url, headers=headers, timeout_secs=timeout_secs)
        except Exception as error:  # noqa: BLE001 - no answer (network, proxy, TLS, timeout)
            LOGGER.warning("account read got no answer", extra={
                "event": "account_read.no_answer",
                "params": {"path": path, "attempt": attempt, "attempts": attempts, "error": type(error).__name__,
                           "elapsed_ms": int((time.monotonic() - started) * 1000), "via_proxy": bool(proxy_url)}})
            _discard_read_http_client(proxy_url)
            if attempt == attempts:
                raise
            await asyncio.sleep(OKX_RETRY_PAUSE_SECONDS)
            continue
        if response.status in _OKX_RETRY_STATUSES and attempt < attempts:
            await asyncio.sleep(OKX_RETRY_PAUSE_SECONDS)
            continue
        return response
    raise AssertionError("unreachable")


@lru_cache(maxsize=4)
def _read_http_client(proxy_url: str | None) -> Any:
    """One HTTP client per proxy for the process's self-signed reads (OKX, Bybit, Bitget), so a
    snapshot reuses the open connection instead of a new DNS, proxy and TLS handshake every
    cycle. It holds no credentials; each request signs itself."""
    from nautilus_trader.core import nautilus_pyo3 as native

    return native.HttpClient(default_headers={"User-Agent": OKX_USER_AGENT},
                             timeout_secs=OKX_TIMEOUT_SECONDS, proxy_url=proxy_url)


def _discard_read_http_client(proxy_url: str | None) -> None:
    """Forget the cached client for ``proxy_url`` after it gave no answer, so the next attempt opens a
    new connection (and a new tunnel through the proxy) instead of reusing one that may be dead.
    ``lru_cache`` cannot drop one entry; the cache holds at most four clients, so all are dropped."""
    del proxy_url
    clear = getattr(_read_http_client, "cache_clear", None)  # absent when a test replaces the factory
    if callable(clear):
        clear()


def _json_body(response: Any) -> Any:
    try:
        return json.loads(bytes(response.body))
    except ValueError as error:
        raise AccountSnapshotError("invalid_response", venue_code=f"HTTP {response.status}") from error


def _field(value: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in value:
            return value[key]
    return None


def _present_sum(*values: Any) -> str | None:
    """Sum the values the venue actually sent. A missing field stays missing; a reported 0 stays 0."""
    numbers = [Decimal(amount) for amount in (_amount(value) for value in values) if amount is not None]
    if not numbers:
        return None
    return str(sum(numbers, Decimal(0)))


def _money_amount(value: Any, currency: str) -> str:
    """Apply the same currency precision as the native Python adapters."""
    from nautilus_trader.model.objects import Currency, Money
    amount = _amount(value)
    if amount is None:
        raise AccountSnapshotError("invalid_response")
    return str(Money(Decimal(amount), Currency.from_str(currency.upper())).as_decimal())


def _initial_row(currency: Any, total: Any) -> dict[str, Any]:
    row = _row(currency, total)
    row["total"] = _money_amount(row["total"], row["currency"])
    return row


@dataclass
class InitialRead:
    """One read of an account's totals with fresh HTTP clients (``read_initial_balances``).

    A venue appends every client it creates to ``clients``; their pending requests are cancelled when
    the read ends."""

    venue: str
    config: Any
    mode: str
    currency: str
    timeout_seconds: int
    include_margin_details: bool = True
    clients: list[Any] = field(default_factory=list)

    @property
    def account_id(self) -> Any:
        from nautilus_trader.core import nautilus_pyo3 as native
        return native.AccountId(f"{self.venue}-starting-capital")

    @property
    def common(self) -> dict[str, Any]:
        """Constructor options most native HTTP clients share."""
        config = self.config
        return {
            "api_key": getattr(config, "api_key", None), "api_secret": getattr(config, "api_secret", None),
            "base_url": getattr(config, "base_url_http", None), "timeout_secs": self.timeout_seconds,
            "max_retries": 0, "proxy_url": getattr(config, "proxy_url", None),
        }


async def native_initial_rows(read: InitialRead, adapter: str, factory_name: str, default_environment: Any, *,
                              options: dict[str, Any] | None = None,
                              request: Callable[[Any], Any] | None = None) -> list[dict[str, Any]]:
    """The account state of a native (pyo3) HTTP client built by the adapter's cached factory."""
    from importlib import import_module

    factory = getattr(import_module(f"nautilus_trader.adapters.{adapter}.factories"), factory_name)
    arguments = {**read.common, "environment": read.config.environment or default_environment, **(options or {})}
    # Bypass only the constructor's cache: disposing this read must never
    # cancel requests belonging to the later execution client's singleton.
    client = factory.__wrapped__(**arguments)
    read.clients.append(client)
    state = await (request(client) if request is not None else client.request_account_state(read.account_id))
    return _native(state)


async def read_initial_balances(
    venue: str, config: Any, mode: str, currency: str, *, timeout_seconds: int,
    include_margin_details: bool = True,
) -> list[dict[str, Any]]:
    """Read native account totals using fresh HTTP clients, never trading clients.

    Each venue's own read is ``initial_rows`` in its ``account`` module."""
    if mode not in MODES or venue not in supported_venues():
        raise AccountSnapshotError("startup_unsupported")
    reader = venue_hook(venue, "account", "initial_rows")
    if reader is None:
        raise AccountSnapshotError("startup_unsupported")
    read = InitialRead(venue, config, mode, currency, timeout_seconds, include_margin_details)
    try:
        return await reader(read)
    finally:
        for client in read.clients:
            cancel = getattr(client, "cancel_all_requests", None)
            if callable(cancel):
                cancel()


def _signed_request_timing(payload: Any) -> dict[str, int]:
    """``recv_window_ms`` and ``request_age_ms`` of a signed Binance request (its ``recvWindow``
    and ``timestamp`` query parameters) when the answer arrives; empty for an unsigned one."""
    import time

    timing: dict[str, int] = {}
    if not isinstance(payload, dict):
        return timing
    try:
        if payload.get("recvWindow") is not None:
            timing["recv_window_ms"] = int(payload["recvWindow"])
        if payload.get("timestamp") is not None:
            timing["request_age_ms"] = max(0, int(time.time() * 1000) - int(payload["timestamp"]))
    except (TypeError, ValueError):
        pass
    return timing
