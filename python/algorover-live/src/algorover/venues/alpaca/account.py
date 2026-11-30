"""Alpaca account reads: balances and starting capital."""

from __future__ import annotations

from typing import Any
from algorover.venues import account_readers


async def snapshot_rows(client: Any) -> list[dict[str, Any]]:
    """The account rows read through the node's execution client (``account_readers.read_account_snapshot``)."""
    b = await client._http.request("get", "/v2/account")
    if not isinstance(b, dict) or "cash" not in b:
        raise account_readers.AccountSnapshotError("invalid_response")
    # Cash isn't buying power; neither value is generic available balance.
    rows = [account_readers._row(b.get("currency") or "USD", b.get("cash"), kind="cash")]
    return rows


async def initial_rows(read: account_readers.InitialRead) -> list[dict[str, Any]]:
    """The account totals read with fresh HTTP clients (``account_readers.read_initial_balances``)."""
    config, timeout_seconds = read.config, read.timeout_seconds
    from nautilus_trader.adapters.alpaca.http import AlpacaHttpClient
    from nautilus_trader.adapters.alpaca.enums import resolve_alpaca_api_credentials
    demo = config.resolved_environment().is_demo
    key, secret = resolve_alpaca_api_credentials(config.api_key, config.api_secret, demo=demo)
    client = AlpacaHttpClient(key, secret, demo=demo, base_url=config.base_url_http,
                             data_url=config.base_url_data, timeout=timeout_seconds)
    info = await client.request("get", "/v2/account")
    # Native Alpaca accounting uses equity (the Dashboard shows cash).
    return [account_readers._initial_row("USD", account_readers._get(info, "equity"))]
