"""Lighter account reads: balances, starting capital and the key's settings."""

from __future__ import annotations

from typing import Any
from algorover.venues import account_readers
from algorover_core.trading.accounts import DEMO


async def _lighter(base_url: str, account_index: int, proxy_url: str | None, *,
                   timeout_seconds: int = 10) -> list[dict[str, Any]]:
    """The public account snapshot only proves the account exists, not that the private key or
    trading permissions are valid.

    Returns USDC equity, available, margin used and unrealized position P&L; missing fields stay None.
    """
    import json

    from nautilus_trader.core import nautilus_pyo3 as native

    client = native.HttpClient(default_headers={"User-Agent": "Algorover"}, timeout_secs=timeout_seconds,
                               proxy_url=proxy_url)
    response = await client.get(f"{base_url.rstrip('/')}/api/v1/account?by=index&value={int(account_index)}",
                                timeout_secs=timeout_seconds)
    if response.status != 200:
        raise account_readers.AccountSnapshotError("invalid_response", venue_code=f"HTTP {response.status}")
    try:
        payload = json.loads(bytes(response.body))
    except ValueError as error:
        raise account_readers.AccountSnapshotError("invalid_response") from error
    if not isinstance(payload, dict) or payload.get("code") != 200:
        code = payload.get("code") if isinstance(payload, dict) else None
        raise account_readers.AccountSnapshotError("invalid_response", venue_code=str(code) if code is not None else None)
    accounts = account_readers._items(payload.get("accounts"))
    if not accounts:
        raise account_readers.AccountSnapshotError("account_not_found")
    matching = [row for row in accounts
                if str(account_readers._get(row, "index", account_readers._get(row, "account_index"))) == str(account_index)]
    if len(matching) != 1:
        raise account_readers.AccountSnapshotError("ambiguous_account")
    account = matching[0]
    positions = account_readers._get(account, "positions")
    pnl = None if positions is None else account_readers._sum(*(account_readers._get(row, "unrealized_pnl") for row in account_readers._items(positions)))
    return [account_readers._row("USDC", account_readers._get(account, "total_asset_value"), account_readers._get(account, "available_balance"),
                 account_readers._get(account, "cross_initial_margin_requirement"), pnl, kind="equity")]


async def snapshot_rows(client: Any) -> list[dict[str, Any]]:
    """The account rows read through the node's execution client (``account_readers.read_account_snapshot``)."""
    rows = await _lighter(client._client.base_url, client._client.account_index,
                          getattr(client._config, "proxy_url", None))
    return rows


async def initial_rows(read: account_readers.InitialRead) -> list[dict[str, Any]]:
    """The account totals read with fresh HTTP clients (``account_readers.read_initial_balances``)."""
    config, mode, timeout_seconds = read.config, read.mode, read.timeout_seconds
    from algorover.venues.environment import apply_adapter_mode_constraints

    # The environment comes from the checked node configuration; a public account must
    # never be read across mainnet/testnet.
    try:
        apply_adapter_mode_constraints("LIGHTER", mode, {
            "environment": config.environment or "MAINNET", "base_url_http": config.base_url_http,
        })
    except ValueError as error:
        raise account_readers.AccountSnapshotError("unsupported_environment") from error
    host = "https://testnet.zklighter.elliot.ai" if mode == DEMO else "https://mainnet.zklighter.elliot.ai"
    return await _lighter(config.base_url_http or host, config.account_index, config.proxy_url,
                          timeout_seconds=timeout_seconds)
