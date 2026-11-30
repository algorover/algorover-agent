"""Kraken account reads: balances, starting capital and the key's settings."""

from __future__ import annotations

from typing import Any
from algorover.venues import account_readers


async def _kraken(client: Any) -> list[dict[str, Any]]:
    from nautilus_trader.adapters.kraken.execution import account_type_to_pyo3
    rows = []
    if client._http_client_spot is not None:
        state, metrics = await client._http_client_spot.request_account_state_with_metrics(
            client.pyo3_account_id, account_type_to_pyo3(client._config.spot_account_type),
            client._config.margin_balance_asset,
        )
        spot = account_readers._native(state, scope="spot", available=False)
        for row in spot:
            # Margin metrics refer to a single reporting denomination, not each
            # wallet. The cash-only Balance endpoint doesn't prove free funds.
            if row["currency"] == metrics.get("asset"):
                row.update(total=account_readers._amount(metrics.get("equity")), free=account_readers._amount(metrics.get("free_margin")),
                           unrealized_pnl=account_readers._amount(metrics.get("unrealized_pnl")), balance_kind="equity",
                           equity=account_readers._amount(metrics.get("equity")))
        rows.extend(spot)
    if client._http_client_futures is not None:
        rows.extend(account_readers._native(await client._http_client_futures.request_account_state(client.pyo3_account_id),
                            scope="futures"))
    return rows


async def snapshot_rows(client: Any) -> list[dict[str, Any]]:
    """The account rows read through the node's execution client (``account_readers.read_account_snapshot``)."""
    rows = await _kraken(client)
    return rows


async def initial_rows(read: account_readers.InitialRead) -> list[dict[str, Any]]:
    """The account totals read with fresh HTTP clients (``account_readers.read_initial_balances``)."""
    from nautilus_trader.core import nautilus_pyo3 as native

    config = read.config
    clients = read.clients
    account_id = read.account_id
    common = read.common
    from nautilus_trader.adapters.kraken.execution import account_type_to_pyo3
    from nautilus_trader.adapters.kraken.factories import (
        get_cached_kraken_spot_http_client, get_cached_kraken_futures_http_client,
    )
    products = config.product_types or (native.KrakenProductType.SPOT,)
    if config.environment == native.KrakenEnvironment.DEMO and native.KrakenProductType.SPOT in products:
        raise account_readers.AccountSnapshotError("unsupported_environment")
    rows = []
    if native.KrakenProductType.SPOT in products:
        options = {**common, "base_url": config.base_url_http_spot}
        client = get_cached_kraken_spot_http_client.__wrapped__(**options)
        clients.append(client)
        state, _metrics = await client.request_account_state_with_metrics(
            account_id, account_type_to_pyo3(config.spot_account_type), config.margin_balance_asset,
        )
        # Preserve native totals; display-only margin metrics aren't a
        # replacement for the account balance used by the old probe.
        rows.extend(account_readers._native(state, scope="spot"))
    if native.KrakenProductType.FUTURES in products:
        options = {**common, "base_url": config.base_url_http_futures,
                   "demo": config.environment == native.KrakenEnvironment.DEMO}
        client = get_cached_kraken_futures_http_client.__wrapped__(**options)
        clients.append(client)
        rows.extend(account_readers._native(await client.request_account_state(account_id), scope="futures"))
    return rows
