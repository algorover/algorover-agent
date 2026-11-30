"""Coinbase International account reads: balances, starting capital and the key's settings."""

from __future__ import annotations

from typing import Any
from algorover.venues import account_readers
import asyncio
from algorover_core.trading.accounts import LIVE


def _coinbase_rows(summary: dict) -> list[dict[str, Any]]:
    from nautilus_trader.adapters.coinbase_intl.reports import account_amounts

    total, available, initial, _ = account_amounts(summary)
    cross = summary.get("cross_collateral_enabled")
    if type(cross) is not bool:
        raise account_readers.AccountSnapshotError("invalid_response")
    # The requested USDC view already includes converted margin; the other currency views must not be added on top.
    return [account_readers._row("USDC", total, available, initial, None if cross else summary.get("session_upl"),
                 scope="cross_margin" if cross else "account", equity=None if cross else summary.get("equity"))]

# ``snapshot_rows`` already returns the finished view (account id and scopes included).
SNAPSHOT_ROWS_ARE_FINAL = True


async def snapshot_rows(client: Any) -> list[dict[str, Any]]:
    """The account rows read through the node's execution client (``account_readers.read_account_snapshot``)."""
    return _coinbase_rows(await client.account_summary())


async def initial_rows(read: account_readers.InitialRead) -> list[dict[str, Any]]:
    """The account totals read with fresh HTTP clients (``account_readers.read_initial_balances``)."""
    config, mode, timeout_seconds = read.config, read.mode, read.timeout_seconds
    if mode != LIVE:
        raise account_readers.AccountSnapshotError("unsupported_environment")
    from nautilus_trader.adapters.coinbase_intl.sdk import CoinbaseRest

    config.validate_live()
    async with CoinbaseRest(config.proxy_url, api_key=config.api_key, api_secret=config.api_secret) as rest:
        summary = await asyncio.wait_for(
            rest.read(rest.client.private_get_account_summary, currency="USDC", extended=True), timeout_seconds,
        )
        return _coinbase_rows(summary)
