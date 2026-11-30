"""Gate.io account reads: balances and starting capital."""

from __future__ import annotations

from typing import Any
from algorover.venues import account_readers


async def snapshot_rows(client: Any) -> list[dict[str, Any]]:
    """The account rows read through the node's execution client (``account_readers.read_account_snapshot``)."""
    rows = []
    for settle in client._traded_settle_currencies():
        b = await client._http_client.get_futures_account(settle)
        rows.append(account_readers._row(account_readers._get(b, "currency") or settle.upper(), account_readers._get(b, "total"),
                         account_readers._get(b, "available"),
                         account_readers._sum(*(account_readers._get(b, field) for field in (
                             "position_margin", "order_margin", "cross_initial_margin", "cross_order_margin",
                         ))), account_readers._get(b, "unrealised_pnl"),
                         kind="wallet", scope=str(settle),
                         equity=account_readers._sum(account_readers._get(b, "total"), account_readers._get(b, "unrealised_pnl"))))
    return rows


async def initial_rows(read: account_readers.InitialRead) -> list[dict[str, Any]]:
    """The account totals read with fresh HTTP clients (``account_readers.read_initial_balances``)."""
    config, currency = read.config, read.currency
    clients = read.clients
    from nautilus_trader.adapters.gateio.http import create_gateio_http_client
    settlements = {item.settle for item in config.product_types if item.settle is not None}
    if currency.lower() not in settlements:
        raise account_readers.AccountSnapshotError("unsupported_currency")
    client = create_gateio_http_client(api_key=config.api_key, api_secret=config.api_secret,
        base_url=config.base_url_http, demo=config.resolved_environment().is_demo)
    clients.append(client)
    info = await client.get_futures_account(currency.lower())
    # Native Gate.io total includes unrealised P&L, unlike its display row.
    return [account_readers._initial_row(account_readers._get(info, "currency") or currency,
                 account_readers._sum(account_readers._get(info, "total"), account_readers._get(info, "unrealised_pnl")))]
