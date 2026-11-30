"""Upbit account reads: balances, starting capital and the key's settings."""

from __future__ import annotations

from typing import Any
from algorover.venues import account_readers
from algorover_core.trading.accounts import LIVE


async def _upbit(client: Any) -> list[dict[str, Any]]:
    """``balance`` is available and ``locked`` is reserved. Total is their sum after rounding."""
    import asyncio

    from nautilus_trader.adapters.upbit.http import UpbitError
    from nautilus_trader.adapters.upbit.parsing import balance_amounts
    from nautilus_trader.adapters.upbit.parsing import cash_rows

    try:
        accounts = await asyncio.to_thread(client.accounts_blocking)
    except UpbitError as error:
        if error.http_status == 429:
            raise account_readers.AccountSnapshotError("venue_rate_limited", venue_code=error.status or "HTTP 429") from error
        if error.http_status in {401, 403} or error.status in {
            "invalid_access_key", "jwt_verification", "invalid_query_payload", "nonce_used",
        }:
            raise account_readers.AccountSnapshotError("authentication_failed", venue_code=error.status or f"HTTP {error.http_status}") from error
        if error.status == "out_of_scope":
            raise account_readers.AccountSnapshotError("permission_missing", venue_code=error.status) from error
        raise account_readers.AccountSnapshotError("invalid_response", venue_code=error.status) from error
    rows = []
    for code, free, locked in cash_rows(accounts):
        total, locked_q, free_q = balance_amounts(free, locked, code)
        rows.append(account_readers._row(code, total, free_q, locked_q, kind="cash"))
    return rows or [account_readers._row("KRW", 0, 0, 0, kind="cash")]


async def snapshot_rows(client: Any) -> list[dict[str, Any]]:
    """The account rows read through the node's execution client (``account_readers.read_account_snapshot``)."""
    rows = await _upbit(client._http)
    return rows


async def initial_rows(read: account_readers.InitialRead) -> list[dict[str, Any]]:
    """The account totals read with fresh HTTP clients (``account_readers.read_initial_balances``)."""
    config, mode, timeout_seconds = read.config, read.mode, read.timeout_seconds
    if mode != LIVE:
        raise account_readers.AccountSnapshotError("unsupported_environment")
    from nautilus_trader.adapters.upbit.http import UpbitHttpClient

    client = UpbitHttpClient(
        base_url=getattr(config, "base_url_http", None) or "https://api.upbit.com",
        api_key=config.api_key, api_secret=config.api_secret,
        proxy_url=getattr(config, "proxy_url", None), timeout_secs=timeout_seconds,
    )
    return await _upbit(client)
