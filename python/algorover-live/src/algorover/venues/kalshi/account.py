"""Kalshi account reads: balances, starting capital and the key's settings."""

from __future__ import annotations

from typing import Any
from algorover.platform.logging import public_text
from algorover.venues import account_readers


def _kalshi_refusal(error: Any) -> account_readers.AccountSnapshotError | None:
    """A 401/403 from Kalshi as a credential-check reason, or None for any other failure.

    Every authentication problem is a 401 told apart by ``details`` (``INCORRECT_API_KEY_SIGNATURE``,
    ``NOT_FOUND``) or ``code`` (``header_timestamp_expired``); the venue code keeps the most specific
    one. A 403 is an authenticated request the account may not make ("insufficient permissions"):
    perpetuals not enabled for the account, or a key without the scope.
    """
    if error.status not in (401, 403):
        return None
    code, details = getattr(error, "code", None), getattr(error, "details", None)
    message = " ".join(str(part) for part in (code, details) if part) or None
    if error.status == 403:
        return account_readers.AccountSnapshotError("permission_missing", venue_code="HTTP 403",
                                    venue_message=public_text(message) if message else None)
    return account_readers.AccountSnapshotError("authentication_failed", venue_code=details or code or "HTTP 401",
                                venue_message=public_text(message) if message else None)


async def _kalshi(client: Any, subaccount: int) -> list[dict[str, Any]]:
    """One USD row of the subaccount; ``available_balance`` reads 0 unless the venue is asked to compute it."""
    from nautilus_trader.adapters.kalshi.http import KalshiError

    try:
        payload = await client.request("GET", "/margin/balance", params={"compute_available_balance": "true"}, private=True)
    except KalshiError as error:
        refused = _kalshi_refusal(error)
        if refused is not None:
            raise refused from error
        raise
    for row in account_readers._items(account_readers._get(payload, "subaccount_balances")):
        if int(account_readers._get(row, "subaccount", 0) or 0) == subaccount:
            return [account_readers._row("USD", account_readers._get(row, "account_equity"), account_readers._get(row, "available_balance"),
                         account_readers._get(row, "initial_margin"), scope="subaccount")]
    raise account_readers.AccountSnapshotError("invalid_response")


async def read_kalshi_access(config: Any, timeout_seconds: int) -> tuple[bool, list[str] | None]:
    """Return (whether perpetuals are enabled, the current key's permissions), e.g.
    (True, ["read", "write::trade"]).

    Not enabled returns (False, None) immediately; a key absent from the permission list keeps the
    unknown value None. Both endpoints are read-only, signed with the current key, and change no
    account or trading permissions.
    """
    from nautilus_trader.adapters.kalshi.http import KalshiError, KalshiHttpClient

    client = KalshiHttpClient(config.resolved_base_url_http(), api_key=config.api_key, api_secret=config.api_secret,
                              proxy_url=config.proxy_url, timeout_secs=timeout_seconds)
    try:
        enabled = await client.request("GET", "/margin/enabled", private=True)
        if not isinstance(enabled, dict) or not isinstance(enabled.get("enabled"), bool):
            raise account_readers.AccountSnapshotError("invalid_response")
        # Return immediately once it is known to be not enabled, so a failure of the key list
        # endpoint cannot hide the account state.
        if not enabled["enabled"]:
            return False, None
        keys = await client.request("GET", "/api_keys", private=True)
    except KalshiError as error:
        refused = _kalshi_refusal(error)
        if refused is not None:
            raise refused from error
        raise
    for key in account_readers._items(account_readers._get(keys, "api_keys")):
        scopes = account_readers._get(key, "scopes")
        if account_readers._get(key, "api_key_id") == config.api_key and isinstance(scopes, list):
            return enabled["enabled"], [str(scope) for scope in scopes]
    return enabled["enabled"], None


async def snapshot_rows(client: Any) -> list[dict[str, Any]]:
    """The account rows read through the node's execution client (``account_readers.read_account_snapshot``)."""
    rows = await _kalshi(client._http_client, client._subaccount)
    return rows


async def initial_rows(read: account_readers.InitialRead) -> list[dict[str, Any]]:
    """The account totals read with fresh HTTP clients (``account_readers.read_initial_balances``)."""
    config, timeout_seconds = read.config, read.timeout_seconds
    from nautilus_trader.adapters.kalshi.http import KalshiHttpClient
    client = KalshiHttpClient(config.resolved_base_url_http(), api_key=config.api_key, api_secret=config.api_secret,
                              proxy_url=config.proxy_url, timeout_secs=timeout_seconds)
    return await _kalshi(client, config.subaccount)
