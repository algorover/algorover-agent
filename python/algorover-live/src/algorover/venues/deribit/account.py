"""Deribit account reads: balances, starting capital and the key's settings."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from algorover.platform.logging import public_text
from algorover.venues import account_readers


DERIBIT_AUTH_PATH = "/api/v2/public/auth"


# invalid_credentials, unauthorized: the key itself is refused.
_DERIBIT_KEY_REFUSED = frozenset({"13004", "13009"})


def _deribit_rows(result: Any) -> list[dict[str, Any]]:
    """Keep the per-currency assets; a cross-collateral account outputs just one USD margin total.

    For example a currency row {currency: BTC, total: 2, free: None, margin_used: None} and a
    total row {currency: USD, account_scope: cross_margin, total: 1000, free: 847, margin_used: 153}.
    Cross-collateral available_funds/initial_margin are the same portfolio in different
    denominations and cannot be allocated to the per-currency asset rows.
    """
    summaries = account_readers._items(account_readers._get(result, "summaries"))
    if not summaries:
        raise account_readers.AccountSnapshotError("empty_response")
    for item in summaries:
        if not isinstance(item, dict) or not isinstance(item.get("cross_collateral_enabled"), bool):
            raise account_readers.AccountSnapshotError("invalid_response")
    cross = any(item["cross_collateral_enabled"] for item in summaries)
    rows = []
    for item in summaries:
        coin_total = account_readers._amount(item.get("equity" if cross else "margin_balance"))
        if coin_total is None:
            raise account_readers.AccountSnapshotError("invalid_response")
        rows.append(account_readers._row(item.get("currency"), coin_total,
                         None if cross else item.get("available_funds"),
                         None if cross else item.get("initial_margin"), item.get("session_upl"),
                         kind="equity" if cross else "reported", scope="coin" if cross else "account",
                         equity=item.get("equity")))
    if cross:
        def reported_total(key: str) -> Decimal | None:
            values = {account_readers._amount(item.get(key)) for item in summaries} - {None}
            amounts = {Decimal(value) for value in values if value is not None}
            if len(amounts) > 1:
                raise account_readers.AccountSnapshotError("ambiguous_account")
            return next(iter(amounts), None)

        total = reported_total("total_margin_balance_usd")
        margin = reported_total("total_initial_margin_usd")
        free = None if total is None or margin is None else max(total - margin, Decimal(0))
        rows.append(account_readers._row("USD", total, free, margin, kind="usd_estimate", scope="cross_margin"))
    return rows


async def _deribit(config: Any) -> list[dict[str, Any]]:
    """Read only the raw summaries, keeping the USD totals and funds available for trading that
    Nautilus AccountState does not expose."""
    import hashlib
    import hmac
    import secrets
    import time

    if not (config.api_key and config.api_secret):
        raise account_readers.AccountSnapshotError("authentication_failed")
    environment = str(getattr(config.environment, "name", config.environment) or "MAINNET").upper()
    base = config.base_url_http or ("https://test.deribit.com" if environment.endswith("TESTNET")
                                    else "https://www.deribit.com")
    path = "/api/v2/private/get_account_summaries"

    def sign() -> dict[str, str]:
        # The same HTTP HMAC format as the adapter; every retry generates a new timestamp and nonce.
        timestamp, nonce = str(int(time.time() * 1000)), secrets.token_hex(8)
        message = f"{timestamp}\n{nonce}\nGET\n{path}\n\n"
        signature = hmac.new(config.api_secret.encode(), message.encode(), hashlib.sha256).hexdigest()
        return {"Authorization": f"deri-hmac-sha256 id={config.api_key},ts={timestamp},nonce={nonce},sig={signature}"}

    response = await account_readers._signed_get(getattr(config, "proxy_url", None), f"{base.rstrip('/')}{path}",
                                 sign, timeout_secs=6, attempts=2)
    payload = account_readers._json_body(response)
    error = account_readers._get(payload, "error")
    if isinstance(error, dict) or response.status != 200:
        code = str(account_readers._get(error, "code", f"HTTP {response.status}"))
        message = account_readers._get(error, "message")
        raise account_readers.AccountSnapshotError("authentication_failed" if code in _DERIBIT_KEY_REFUSED else "venue_error",
                                   venue_code=code,
                                   venue_message=public_text(message) if isinstance(message, str) else None)
    return _deribit_rows(account_readers._get(payload, "result"))


async def read_deribit_key_scope(config: Any, timeout_seconds: int) -> frozenset[str]:
    """The scopes Deribit grants this key (``account:read``, ``trade:read_write`` ...) on ``public/auth``.

    The ``client_signature`` grant signs a timestamp and nonce with the secret (HMAC-SHA256 of
    ``timestamp\nnonce\ndata``), so the secret never leaves the process. The returned token is not used.
    """
    import hashlib
    import hmac
    import secrets
    import time
    from urllib.parse import urlencode

    if not (config.api_key and config.api_secret):
        raise account_readers.AccountSnapshotError("authentication_failed")
    environment = str(getattr(config.environment, "name", config.environment) or "MAINNET").upper()
    base = config.base_url_http or ("https://test.deribit.com" if environment.endswith("TESTNET")
                                    else "https://www.deribit.com")
    timestamp = str(int(time.time() * 1000))
    nonce = secrets.token_hex(8)
    signature = hmac.new(config.api_secret.encode(), f"{timestamp}\n{nonce}\n".encode(), hashlib.sha256)
    query = urlencode({"grant_type": "client_signature", "client_id": config.api_key, "timestamp": timestamp,
                       "nonce": nonce, "data": "", "signature": signature.hexdigest()})
    response = await account_readers._signed_get(getattr(config, "proxy_url", None), f"{base.rstrip('/')}{DERIBIT_AUTH_PATH}?{query}",
                                 dict, timeout_secs=timeout_seconds, attempts=1)
    payload = account_readers._json_body(response)
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        code = str(error.get("code", ""))
        message = error.get("message")
        raise account_readers.AccountSnapshotError("authentication_failed" if code in _DERIBIT_KEY_REFUSED else "venue_error",
                                   venue_code=code or f"HTTP {response.status}",
                                   venue_message=public_text(message) if isinstance(message, str) else None)
    result = payload.get("result") if isinstance(payload, dict) else None
    scope = result.get("scope") if isinstance(result, dict) else None
    if response.status != 200 or not isinstance(scope, str):
        raise account_readers.AccountSnapshotError("invalid_response", venue_code=f"HTTP {response.status}")
    return frozenset(scope.split())


async def snapshot_rows(client: Any) -> list[dict[str, Any]]:
    """The account rows read through the node's execution client (``account_readers.read_account_snapshot``)."""
    rows = await _deribit(client._config)
    return rows


async def initial_rows(read: account_readers.InitialRead) -> list[dict[str, Any]]:
    """The account totals read with fresh HTTP clients (``account_readers.read_initial_balances``)."""
    from nautilus_trader.core import nautilus_pyo3 as native

    return await account_readers.native_initial_rows(read, "deribit", "get_cached_deribit_http_client", native.DeribitEnvironment.MAINNET)
