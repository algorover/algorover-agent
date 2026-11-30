"""Binance account reads: balances, starting capital and the key's settings."""

from __future__ import annotations

from typing import Any
from algorover.platform.logging import public_text
from algorover.venues import account_readers


def _binance_recv_window(client: Any) -> str:
    """The execution client's signed-request window, otherwise the 30s we ask venues for."""
    from algorover.venues.environment import OPEN_API_RECV_WINDOW_MS

    window = getattr(client, "_recv_window", None)
    if window is None:
        window = getattr(getattr(client, "_config", None), "recv_window_ms", None)
    return str(OPEN_API_RECV_WINDOW_MS if window is None else window)


async def _binance(client: Any) -> list[dict[str, Any]]:
    futures = getattr(client, "_futures_http_account", None)
    window = _binance_recv_window(client)
    if futures is not None:
        info = await futures.query_futures_account_info(recv_window=window)
        return [account_readers._row(account_readers._get(b, "asset"), account_readers._get(b, "walletBalance"), account_readers._get(b, "availableBalance"),
                     account_readers._get(b, "initialMargin"), account_readers._get(b, "unrealizedProfit"), kind="wallet",
                     equity=account_readers._get(b, "marginBalance"))
                for b in account_readers._items(account_readers._get(info, "assets"))]
    info = await client._spot_http_account.query_spot_account_info(recv_window=window)
    return [account_readers._row(account_readers._get(b, "asset"), account_readers._sum(account_readers._get(b, "free"), account_readers._get(b, "locked")),
                 account_readers._get(b, "free"), kind="cash") for b in account_readers._items(account_readers._get(info, "balances"))]


BINANCE_API_RESTRICTIONS_PATH = "/sapi/v1/account/apiRestrictions"


_BINANCE_READ_PATHS = frozenset({
    "/api/v3/account", "/fapi/v2/account", "/dapi/v1/account", BINANCE_API_RESTRICTIONS_PATH,
    "/fapi/v1/positionSide/dual", "/dapi/v1/positionSide/dual",
})


def _binance_read_client(config: Any, timeout_seconds: int, base_url: str | None = None) -> Any:
    """A Binance HTTP client that can only send the signed GET reads above (never an order)."""
    import json
    from urllib.parse import urlencode
    from nautilus_trader.adapters.binance.common.credentials import get_api_key, get_api_secret, is_ed25519_private_key
    from nautilus_trader.adapters.binance.common.enums import BinanceEnvironment, BinanceKeyType
    from nautilus_trader.adapters.binance.common.urls import get_http_base_url
    from nautilus_trader.adapters.binance.http.client import BinanceHttpClient
    from nautilus_trader.common.component import LiveClock
    from nautilus_trader.core.nautilus_pyo3 import HttpMethod

    class ReadClient(BinanceHttpClient):
        async def send_request(self, http_method: Any, url_path: str, payload: Any = None,
                               ratelimiter_keys: Any = None) -> bytes:
            if http_method != HttpMethod.GET or url_path not in _BINANCE_READ_PATHS:
                raise account_readers.AccountSnapshotError("non_account_request")
            # Do not use the parent's DEBUG logging of signed URLs.
            response = await self._client.request(http_method,
                url=self._base_url + url_path + ("?" + urlencode(payload) if payload else ""),
                headers=self._headers, keys=ratelimiter_keys, timeout_secs=timeout_seconds)
            if response.status >= 400:
                try:
                    answer = json.loads(response.body)
                    code, message = answer.get("code"), answer.get("msg")
                except (ValueError, AttributeError):
                    code = message = None
                auth = response.status in {401, 403} or code in {-2014, -2015, -1022}
                # Binance answers some refusals with code 0 (HTTP 451 restricted location).
                raise account_readers.AccountSnapshotError("authentication_failed" if auth else "query_failed",
                                           venue_code=str(code) if code else f"HTTP {response.status}",
                                           venue_message=public_text(message) if isinstance(message, str) else None,
                                           **account_readers._signed_request_timing(payload))
            return response.body

    environment = config.environment or BinanceEnvironment.LIVE
    key = config.api_key or get_api_key(config.account_type, environment)
    secret = config.api_secret or get_api_secret(config.account_type, environment)
    if config.key_type == BinanceKeyType.RSA:
        raise account_readers.AccountSnapshotError("unsupported_key_type")
    return ReadClient(clock=LiveClock(), api_key=key, api_secret=secret,
        ed25519_private_key=secret if config.key_type == BinanceKeyType.ED25519 or is_ed25519_private_key(secret) else None,
        base_url=base_url or config.base_url_http or get_http_base_url(config.account_type, environment, config.us),
        proxy_url=config.proxy_url)


async def _initial_binance(config: Any, timeout_seconds: int) -> list[dict[str, Any]]:
    """Use native signing/decoding, with a bounded GET-only transport."""
    from nautilus_trader.common.component import LiveClock

    client = _binance_read_client(config, timeout_seconds)
    clock = LiveClock()
    if config.account_type.is_futures:
        from nautilus_trader.adapters.binance.futures.http.account import BinanceFuturesAccountHttpAPI
        api = BinanceFuturesAccountHttpAPI(client, clock, config.account_type)
        account = await api.query_futures_account_info(recv_window=str(config.recv_window_ms))
    else:
        from nautilus_trader.adapters.binance.spot.http.account import BinanceSpotAccountHttpAPI
        api = BinanceSpotAccountHttpAPI(client, clock, config.account_type)
        account = await api.query_spot_account_info(recv_window=str(config.recv_window_ms))
    return [account_readers._row(str(balance.total.currency), str(balance.total.as_decimal()))
            for balance in account.parse_to_account_balances()]


async def read_binance_api_restrictions(config: Any, timeout_seconds: int) -> dict[str, Any] | None:
    """The key's permissions (``GET /sapi/v1/account/apiRestrictions``: enableReading, enableFutures,
    ipRestrict, ...), or None where Binance has no such endpoint (demo and testnet keys)."""
    import json
    import time
    from nautilus_trader.adapters.binance.common.enums import BinanceAccountType, BinanceEnvironment
    from nautilus_trader.adapters.binance.common.urls import get_http_base_url
    from nautilus_trader.core.nautilus_pyo3 import HttpMethod

    if (config.environment or BinanceEnvironment.LIVE) != BinanceEnvironment.LIVE or config.base_url_http:
        return None
    client = _binance_read_client(config, timeout_seconds,
                                  base_url=get_http_base_url(BinanceAccountType.SPOT, BinanceEnvironment.LIVE, config.us))
    body = await client.sign_request(HttpMethod.GET, BINANCE_API_RESTRICTIONS_PATH, {
        "timestamp": str(int(time.time() * 1000)), "recvWindow": str(config.recv_window_ms)})
    try:
        value = json.loads(body)
    except ValueError as error:
        raise account_readers.AccountSnapshotError("invalid_response") from error
    if not isinstance(value, dict):
        raise account_readers.AccountSnapshotError("invalid_response")
    return value


async def snapshot_rows(client: Any) -> list[dict[str, Any]]:
    """The account rows read through the node's execution client (``account_readers.read_account_snapshot``)."""
    rows = await _binance(client)
    return rows


async def initial_rows(read: account_readers.InitialRead) -> list[dict[str, Any]]:
    """The account totals read with fresh HTTP clients (``account_readers.read_initial_balances``)."""
    config, timeout_seconds = read.config, read.timeout_seconds
    return await _initial_binance(config, timeout_seconds)
