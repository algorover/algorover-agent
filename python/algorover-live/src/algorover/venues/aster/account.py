"""Read-only Aster mainnet account operations; reuses the execution adapter's signing and creates no trading client."""

from __future__ import annotations

from typing import Any
from algorover.venues import account_readers
from algorover_core.trading.accounts import LIVE


def client(config, timeout_seconds: int = 10):
    from nautilus_trader.adapters.aster.http import AsterHttpClient

    return AsterHttpClient(config.resolved_base_url_http(), account_address=config.account_address,
        private_key=config.private_key, proxy_url=config.proxy_url, timeout_secs=timeout_seconds)


async def balances(http) -> list[dict]:
    """Return standard account rows, e.g. {currency: USDT, total: 12.3, free: 10, margin_used: 2.3}."""
    from nautilus_trader.adapters.aster.account import account_amounts, read_account

    payload = await read_account(http)
    if payload.get("canTrade") is False:
        from nautilus_trader.adapters.aster.http import AsterError
        raise AsterError("permission_missing")
    amounts = account_amounts(payload)
    # Margin used is the exchange's initial margin; combined equity and available margin are
    # measured differently, so the usage cannot be derived by subtracting them.
    return [{"currency": "USDT", "total": str(amounts.equity), "free": str(amounts.available),
             "margin_used": str(amounts.initial_margin), "unrealized_pnl": str(amounts.unrealized_pnl),
             "equity": str(amounts.equity), "balance_kind": "equity", "account_scope": "account"}]


# ``snapshot_rows`` already returns the finished view (account id and scopes included).
SNAPSHOT_ROWS_ARE_FINAL = True


async def snapshot_rows(client: Any) -> list[dict[str, Any]]:
    """The account rows read through the node's execution client (``account_readers.read_account_snapshot``)."""
    return await balances(client._http)


async def initial_rows(read: account_readers.InitialRead) -> list[dict[str, Any]]:
    """The account totals read with fresh HTTP clients (``account_readers.read_initial_balances``)."""
    config, mode, timeout_seconds = read.config, read.mode, read.timeout_seconds
    if mode != LIVE:
        raise account_readers.AccountSnapshotError("unsupported_environment")
    return await balances(client(config, timeout_seconds))
