"""Bybit account reads: balances, starting capital and the key's settings."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from algorover.platform.logging import public_text
from algorover.venues import account_readers


BYBIT_API_KEY_PATH = "/v5/user/query-api"


BYBIT_WALLET_PATH = "/v5/account/wallet-balance"


BYBIT_WALLET_QUERY = "accountType=UNIFIED"


def _bybit_rows(wallet: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per coin, then one account-level summary row (scope ``unified``, in USD).

    The summary is Bybit's own USD estimate of the same wallets: margin balance,
    ``totalAvailableBalance`` (what a derivative order is checked against),
    ``totalInitialMargin`` and ``totalPerpUPL``. It is a separate row, never added
    to a coin row, and the page labels it so it is not read as another asset."""
    if not isinstance(wallet, dict):
        raise account_readers.AccountSnapshotError("invalid_response")
    coins = wallet.get("coin")
    rows = []
    for coin in account_readers._items([] if coins is None else coins):
        if not isinstance(coin, dict):
            raise account_readers.AccountSnapshotError("invalid_response")
        wallet_balance = account_readers._amount(coin.get("walletBalance"))
        if wallet_balance is None:
            raise account_readers.AccountSnapshotError("invalid_response")
        borrow = account_readers._amount(coin.get("spotBorrow"))
        total = wallet_balance if borrow is None else str(Decimal(wallet_balance) - Decimal(borrow))
        # availableToWithdraw is deprecated for unified accounts (always ""). Available is the
        # wallet minus the spot-order lock, as the adapter computes it. Bybit's `locked` covers
        # spot open orders only, so margin held by derivatives is not subtracted here.
        locked = account_readers._amount(coin.get("locked"))
        free = None
        if locked is not None:
            free_value = Decimal(total) - Decimal(locked)
            free = str(min(max(free_value, Decimal(0)), Decimal(total)) if Decimal(total) >= 0 else free_value)
        margin = account_readers._present_sum(coin.get("totalPositionIM"), coin.get("totalOrderIM"))
        pnl = account_readers._amount(account_readers._field(coin, "unrealisedPnl", "unrealizedPnl"))
        if all(amount is None or Decimal(amount) == 0 for amount in (total, free, margin, pnl)):
            continue
        # Bybit's own coin equity: walletBalance - spotBorrow + unrealisedPnl + option value.
        rows.append(account_readers._row(coin.get("coin"), total, free, margin, pnl, kind="net", scope="coin",
                         equity=coin.get("equity")))
    summary = account_readers._row("USD", account_readers._field(wallet, "totalMarginBalance"), account_readers._field(wallet, "totalAvailableBalance"),
                   account_readers._field(wallet, "totalInitialMargin"), account_readers._field(wallet, "totalPerpUPL", "totalPerpUpl"),
                   kind="usd_estimate", scope="unified", equity=account_readers._field(wallet, "totalEquity"))
    if any(summary[key] is not None for key in ("total", "free", "margin_used", "unrealized_pnl")):
        rows.append(summary)
    return rows


async def _bybit(client: Any) -> list[dict[str, Any]]:
    """Unified-account wallet, one row per coin. The adapter account state has no
    unrealized P&L, and its zero initial margin is a missing record, not a reported 0.
    There is deliberately no fallback to the adapter's account state: it fills different
    columns, so a network failure must be reported as one, not shown as a different table."""
    return _bybit_rows(await _bybit_wallet(client))


async def _bybit_wallet(client: Any) -> dict[str, Any]:
    """``GET /v5/account/wallet-balance``. Signed like the adapter (HMAC of
    ``timestamp + api_key + recv_window + query``); the execution client's base
    URL keeps demo and testnet on the host that issued the key."""
    import hashlib
    import hmac
    import time

    config = client._config
    http_client = client._http_client
    api_key = getattr(config, "api_key", None) or getattr(http_client, "api_key", None)
    api_secret = getattr(config, "api_secret", None)
    if not api_key or not api_secret:
        raise account_readers.AccountSnapshotError("authentication_failed")
    window = str(int(getattr(http_client, "recv_window_ms", None) or getattr(config, "recv_window_ms", None) or 5000))
    base = getattr(http_client, "base_url", None)
    if not base:
        from nautilus_trader.core import nautilus_pyo3 as native

        environment = getattr(config, "environment", None) or native.BybitEnvironment.MAINNET
        base = native.get_bybit_http_base_url(environment)
    def sign() -> dict[str, str]:
        # Signed per attempt: the timestamp must be inside the receive window when it arrives.
        timestamp = str(int(time.time() * 1000))
        signature = hmac.new(str(api_secret).encode(), f"{timestamp}{api_key}{window}{BYBIT_WALLET_QUERY}".encode(),
                             hashlib.sha256)
        return {"X-BAPI-API-KEY": str(api_key), "X-BAPI-TIMESTAMP": timestamp, "X-BAPI-RECV-WINDOW": window,
                "X-BAPI-SIGN": signature.hexdigest()}

    response = await account_readers._signed_get(getattr(config, "proxy_url", None),
                                 f"{str(base).rstrip('/')}{BYBIT_WALLET_PATH}?{BYBIT_WALLET_QUERY}",
                                 sign, timeout_secs=account_readers.OKX_TIMEOUT_SECONDS)
    payload = account_readers._json_body(response)
    code = str(payload.get("retCode", "")) if isinstance(payload, dict) else ""
    if response.status != 200 or code != "0":
        message = payload.get("retMsg") if isinstance(payload, dict) else None
        raise account_readers.AccountSnapshotError("venue_error", venue_code=code or f"HTTP {response.status}",
                                   venue_message=public_text(message) if isinstance(message, str) else None)
    accounts = account_readers._items(account_readers._get(payload.get("result"), "list"))
    if len(accounts) != 1 or not isinstance(accounts[0], dict):
        raise account_readers.AccountSnapshotError("invalid_response")
    return accounts[0]


async def read_bybit_api_key(config: Any, timeout_seconds: int) -> dict[str, Any] | None:
    """The key as Bybit describes it (``GET /v5/user/query-api``: ``readOnly``, ``permissions``,
    ``uta``, ``ips``; any permission may call it), or None where the check does not ask: demo
    and testnet keys (Bybit documents the demo variant without its path) and a custom base URL.

    Signed here rather than through the adapter's client: its ``get_account_details`` binding
    drops the ``permissions`` object, which is the one field this read is for. Same HMAC scheme
    and key as the adapter (``timestamp + api_key + recv_window``), no RSA keys.
    """
    import hashlib
    import hmac
    import time

    from nautilus_trader.core import nautilus_pyo3 as native

    environment = config.environment or native.BybitEnvironment.MAINNET
    if environment != native.BybitEnvironment.MAINNET or config.base_url_http:
        return None
    if not (config.api_key and config.api_secret):
        raise account_readers.AccountSnapshotError("authentication_failed")
    window = str(int(config.recv_window_ms or 5000))

    def sign() -> dict[str, str]:
        timestamp = str(int(time.time() * 1000))
        signature = hmac.new(config.api_secret.encode(), f"{timestamp}{config.api_key}{window}".encode(), hashlib.sha256)
        return {"X-BAPI-API-KEY": config.api_key, "X-BAPI-TIMESTAMP": timestamp, "X-BAPI-RECV-WINDOW": window,
                "X-BAPI-SIGN": signature.hexdigest()}

    response = await account_readers._signed_get(getattr(config, "proxy_url", None),
                                 native.get_bybit_http_base_url(environment) + BYBIT_API_KEY_PATH,
                                 sign, timeout_secs=timeout_seconds)
    payload = account_readers._json_body(response)
    code = str(payload.get("retCode", "")) if isinstance(payload, dict) else ""
    if response.status != 200 or code != "0":
        message = payload.get("retMsg") if isinstance(payload, dict) else None
        raise account_readers.AccountSnapshotError("venue_error", venue_code=code or f"HTTP {response.status}",
                                   venue_message=public_text(message) if isinstance(message, str) else None)
    result = payload.get("result")
    if not isinstance(result, dict):
        raise account_readers.AccountSnapshotError("invalid_response")
    return result


async def snapshot_rows(client: Any) -> list[dict[str, Any]]:
    """The account rows read through the node's execution client (``account_readers.read_account_snapshot``)."""
    rows = await _bybit(client)
    return rows


async def initial_rows(read: account_readers.InitialRead) -> list[dict[str, Any]]:
    """The account totals read with fresh HTTP clients (``account_readers.read_initial_balances``)."""
    from nautilus_trader.core import nautilus_pyo3 as native

    config = read.config
    return await account_readers.native_initial_rows(
        read, "bybit", "get_cached_bybit_http_client", native.BybitEnvironment.MAINNET,
        options={"recv_window_ms": config.recv_window_ms},
        request=lambda client: client.request_account_state(account_type=native.BybitAccountType.UNIFIED,
                                                            account_id=read.account_id))
