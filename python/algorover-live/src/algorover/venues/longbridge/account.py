"""Longbridge account reads: balances and starting capital."""

from __future__ import annotations

from typing import Any
from algorover.venues import account_readers


async def snapshot_rows(client: Any) -> list[dict[str, Any]]:
    """The account rows read through the node's execution client (``account_readers.read_account_snapshot``)."""
    channels = account_readers._items(await client._client.account_balance())
    if len(channels) != 1:
        raise account_readers.AccountSnapshotError("ambiguous_account")
    rows = [account_readers._row(account_readers._get(b, "currency"),
                 account_readers._sum(account_readers._get(b, "available_cash"), account_readers._get(b, "frozen_cash"), account_readers._get(b, "settling_cash")),
                 account_readers._get(b, "available_cash"), kind="cash")
            for b in account_readers._items(account_readers._get(channels[0], "cash_infos"))]
    return rows


async def initial_rows(read: account_readers.InitialRead) -> list[dict[str, Any]]:
    """The account totals read with fresh HTTP clients (``account_readers.read_initial_balances``)."""
    config = read.config
    from longbridge.openapi import HttpClient
    from nautilus_trader.adapters.longbridge.enums import resolve_longbridge_api_credentials
    from nautilus_trader.adapters.longbridge.parsing import account_balances_from_response
    demo = config.resolved_environment().is_demo
    key, secret, token = resolve_longbridge_api_credentials(
        config.app_key, config.app_secret, config.access_token, demo=demo,
    )
    if not key or not secret or not token:
        raise account_readers.AccountSnapshotError("authentication_failed")
    client = HttpClient.from_apikey(key, secret, token, http_url=config.http_url)
    payload = await client.request_async("get", "/v1/asset/account",
                                         headers={"x-papertrading": "true"} if demo else {})
    if not isinstance(payload, dict) or payload.get("code", 0) != 0:
        raise account_readers.AccountSnapshotError("invalid_response")
    accounts = account_readers._items(account_readers._get(payload.get("data", payload), "list"))
    if len(accounts) != 1:
        raise account_readers.AccountSnapshotError("ambiguous_account")
    return [account_readers._row(str(balance.total.currency), str(balance.total.as_decimal()))
            for balance in account_balances_from_response(accounts[0])]
