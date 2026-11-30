"""dYdX account reads: balances and starting capital."""

from __future__ import annotations

from typing import Any
from algorover.venues import account_readers


# dYdX equity comes from the subaccount; computing a strategy's starting capital does not need the
# per-market margin details.
STARTING_CAPITAL_OPTIONS = {"include_margin_details": False}


async def snapshot_rows(client: Any) -> list[dict[str, Any]]:
    """The account rows read through the node's execution client (``account_readers.read_account_snapshot``)."""
    if not client._wallet_address:
        raise account_readers.AccountSnapshotError("not_ready")
    state = await client._http_client.request_account_state(
        address=client._wallet_address, subaccount_number=client._subaccount,
        account_id=client.pyo3_account_id,
    )
    # Collateral/margin conversion also uses the native oracle cache.
    rows = account_readers._native(state, scope="subaccount")
    return rows


async def initial_rows(read: account_readers.InitialRead) -> list[dict[str, Any]]:
    """The account totals read with fresh HTTP clients (``account_readers.read_initial_balances``)."""
    from nautilus_trader.core import nautilus_pyo3 as native

    config = read.config
    clients = read.clients
    account_id = read.account_id
    include_margin_details = read.include_margin_details
    import os
    network = config.environment or native.DydxNetwork.MAINNET
    testnet = network == native.DydxNetwork.TESTNET
    prefix = "DYDX_TESTNET" if testnet else "DYDX"
    address = config.wallet_address or os.environ.get(f"{prefix}_WALLET_ADDRESS")
    if not address:
        key = config.private_key or os.environ.get(f"{prefix}_PRIVATE_KEY")
        if not key:
            raise account_readers.AccountSnapshotError("authentication_failed")
        address = native.DydxWallet.from_private_key(key).address()
    client = native.DydxHttpClient(base_url=config.base_url_http, network=network, proxy_url=config.proxy_url)
    clients.append(client)
    # The account display still loads markets to compute margin; starting capital only needs
    # the standalone total account equity.
    if include_margin_details:
        await client.fetch_and_cache_instruments()
    return account_readers._native(await client.request_account_state(
        address=address, subaccount_number=config.subaccount, account_id=account_id,
    ))
