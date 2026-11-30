"""OKX account reads: balances, starting capital and the key's settings."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any
from algorover.venues import account_readers


OKX_BALANCE_PATH = "/api/v5/account/balance"


# The key's permissions (``perm``: read_only, trade, withdraw) and the account mode (``acctLv``:
# 1 spot, 2 futures, 3 multi-currency margin, 4 portfolio margin) -- the credential check's
# permission step (credential_check.py).
OKX_CONFIG_PATH = "/api/v5/account/config"


async def _okx(client: Any) -> list[dict[str, Any]]:
    """Per-currency cash, available, frozen (margin in use and order holds), unrealized P&L and equity."""
    return await _okx_balance(client._config)


async def _okx_balance(config: Any) -> list[dict[str, Any]]:
    accounts = await _okx_signed_get(config, OKX_BALANCE_PATH)
    if len(accounts) != 1:
        raise account_readers.AccountSnapshotError("invalid_response")
    return [account_readers._row(account_readers._get(b, "ccy"), account_readers._get(b, "cashBal"), account_readers._get(b, "availBal"), account_readers._get(b, "frozenBal"), account_readers._get(b, "upl"),
                 kind="cash", equity=account_readers._get(b, "eq")) for b in account_readers._items(account_readers._get(accounts[0], "details"))]


async def read_okx_account_config(config: Any) -> dict[str, Any]:
    """The key's permissions and the account mode (``GET /api/v5/account/config``); nothing changes."""
    accounts = await _okx_signed_get(config, OKX_CONFIG_PATH)
    if len(accounts) != 1 or not isinstance(accounts[0], dict):
        raise account_readers.AccountSnapshotError("invalid_response")
    return accounts[0]


OKX_POSITIONS_PATH = "/api/v5/account/positions"


# Contracts whose position size is ``pos`` in the order's own unit and whose margin mode is chosen
# per order. A spot holding is a balance, and spot margin sizes ``pos`` in ``posCcy``: neither is here.
_OKX_CONTRACT_TYPES = frozenset({"SWAP", "FUTURES", "OPTION"})


_OKX_MARGIN_MODES = frozenset({"cross", "isolated"})


async def read_okx_position_legs(config: Any, symbols: list[str]) -> dict[str, list[dict[str, str]]]:
    """Each open contract position of ``symbols`` with its margin mode (``GET /api/v5/account/positions``).

    ``{symbol: [{"quantity": signed size, "margin_mode": "cross" | "isolated"}, ...]}``. A contract
    with no position has an empty list. A spot symbol (``BASE-QUOTE``) is left out: its holding
    has no margin mode. The size is OKX's ``pos``, the unit the adapter's orders and position
    reports use; long/short mode reports both legs positive, so a short leg is negated here.
    """
    legs: dict[str, list[dict[str, str]]] = {symbol: [] for symbol in symbols if symbol.count("-") >= 2}
    for item in await _okx_signed_get(config, OKX_POSITIONS_PATH):
        symbol = account_readers._get(item, "instId")
        if symbol not in legs or account_readers._get(item, "instType") not in _OKX_CONTRACT_TYPES:
            continue
        mode = account_readers._get(item, "mgnMode")
        try:
            quantity = Decimal(str(account_readers._get(item, "pos") or "0"))
        except InvalidOperation:
            raise account_readers.AccountSnapshotError("invalid_response") from None
        if not quantity.is_finite():
            raise account_readers.AccountSnapshotError("invalid_response")
        if quantity == 0:
            continue
        if mode not in _OKX_MARGIN_MODES:
            raise account_readers.AccountSnapshotError("invalid_response")
        if account_readers._get(item, "posSide") == "short":
            quantity = -abs(quantity)
        legs[symbol].append({"quantity": str(quantity), "margin_mode": mode})
    return legs


async def _okx_signed_get(config: Any, path: str) -> list[Any]:
    """One signed GET with the execution client's key, environment and proxy; its ``data`` items."""
    import base64
    from datetime import datetime, timezone
    import hashlib
    import hmac
    import json

    from nautilus_trader.core import nautilus_pyo3 as native

    if not (config.api_key and config.api_secret and config.api_passphrase):
        raise account_readers.AccountSnapshotError("authentication_failed")
    base = (config.base_url_http or native.get_okx_http_base_url()).rstrip("/")

    def sign() -> dict[str, str]:
        # Signed per attempt: OKX refuses a timestamp older than 30 s.
        timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        signature = hmac.new(config.api_secret.encode(), f"{timestamp}GET{path}".encode(), hashlib.sha256)
        headers = {"OK-ACCESS-KEY": config.api_key, "OK-ACCESS-SIGN": base64.b64encode(signature.digest()).decode(),
                   "OK-ACCESS-TIMESTAMP": timestamp, "OK-ACCESS-PASSPHRASE": config.api_passphrase,
                   "Content-Type": "application/json"}
        if config.environment == native.OKXEnvironment.DEMO:
            headers["x-simulated-trading"] = "1"
        return headers

    response = await account_readers._signed_get(config.proxy_url, base + path, sign, timeout_secs=account_readers.OKX_TIMEOUT_SECONDS)
    payload = account_readers._json_body(response)
    code = str(payload.get("code", "")) if isinstance(payload, dict) else ""
    if response.status != 200 or code != "0":
        raise account_readers.AccountSnapshotError("venue_error", venue_code=code or f"HTTP {response.status}")
    return account_readers._items(payload.get("data"))


async def snapshot_rows(client: Any) -> list[dict[str, Any]]:
    """The account rows read through the node's execution client (``account_readers.read_account_snapshot``)."""
    rows = await _okx(client)
    return rows


async def initial_rows(read: account_readers.InitialRead) -> list[dict[str, Any]]:
    """The account totals read with fresh HTTP clients (``account_readers.read_initial_balances``)."""
    from nautilus_trader.core import nautilus_pyo3 as native

    config = read.config
    return await account_readers.native_initial_rows(read, "okx", "get_cached_okx_http_client", native.OKXEnvironment.LIVE,
                                     options={"api_passphrase": config.api_passphrase})


async def position_legs(client: Any, symbols: list[str]) -> dict[str, list[dict[str, str]]]:
    """The per-position margin mode read (``NodeBlueprint.position_legs_reader``): OKX keeps positions per margin mode."""
    return await read_okx_position_legs(client._config, symbols)
