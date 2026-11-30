"""Bithumb account reads: balances, starting capital and the key's settings."""

from __future__ import annotations

from typing import Any
from algorover.venues import account_readers
from algorover_core.trading.accounts import LIVE


async def _bithumb(client: Any) -> list[dict[str, Any]]:
    """Legacy balance. Quantize each currency, then free is total minus locked."""
    import asyncio

    from nautilus_trader.adapters.bithumb.http import BithumbError
    from nautilus_trader.adapters.bithumb.parsing import balance_amounts
    from nautilus_trader.adapters.bithumb.parsing import cash_rows

    try:
        data = await asyncio.to_thread(client.balances_blocking)
    except BithumbError as error:
        if error.status in {"5100", "5200", "5300"}:
            raise account_readers.AccountSnapshotError("authentication_failed", venue_code=error.status) from error
        raise account_readers.AccountSnapshotError("invalid_response", venue_code=error.status) from error
    rows = []
    for code, total, locked in cash_rows(data):
        total_q, locked_q, free = balance_amounts(total, locked, code)
        rows.append(account_readers._row(code, total_q, free, locked_q, kind="cash"))
    return rows or [account_readers._row("KRW", 0, 0, 0, kind="cash")]


async def snapshot_rows(client: Any) -> list[dict[str, Any]]:
    """The account rows read through the node's execution client (``account_readers.read_account_snapshot``)."""
    rows = await _bithumb(client._http)
    return rows


async def initial_rows(read: account_readers.InitialRead) -> list[dict[str, Any]]:
    """The account totals read with fresh HTTP clients (``account_readers.read_initial_balances``)."""
    config, mode, timeout_seconds = read.config, read.mode, read.timeout_seconds
    if mode != LIVE:
        raise account_readers.AccountSnapshotError("unsupported_environment")
    from nautilus_trader.adapters.bithumb.http import BithumbHttpClient

    client = BithumbHttpClient(
        base_url=getattr(config, "base_url_http", None) or "https://api.bithumb.com",
        api_key=config.api_key, api_secret=config.api_secret,
        proxy_url=getattr(config, "proxy_url", None), timeout_secs=timeout_seconds,
    )
    return await _bithumb(client)
