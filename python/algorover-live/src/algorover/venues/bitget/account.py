"""Bitget account reads: balances, starting capital and the key's settings."""

from __future__ import annotations

from typing import Any
from algorover.platform.logging import public_text
from algorover.venues import account_readers


BITGET_HTTP_URL = "https://api.bitget.com"


BITGET_ACCOUNT_SETTINGS_PATH = "/api/v3/account/settings"


# ``accountMode`` values while an account moves between classic and unified (the others: unified, hybrid).
BITGET_SWITCHING_MODES = frozenset({"upgrading", "switching"})


async def read_bitget_account_settings(config: Any, timeout_seconds: int) -> dict[str, Any]:
    """The unified account's settings (``GET /api/v3/account/settings``: ``accountMode``,
    ``holdMode``, ``accountLevel``; needs the key's UTA read permission). Demo keys go to the
    same host with the ``paptrading`` header, as the adapter's client does. Signed here with
    the adapter's pre-hash rule (``timestamp + METHOD + path``, HMAC-SHA256, Base64), so the
    read does not depend on which Bitget bindings the installed wheel exposes.
    """
    import base64
    import hashlib
    import hmac
    import time

    if not (config.api_key and config.api_secret and config.api_passphrase):
        raise account_readers.AccountSnapshotError("authentication_failed")
    demo = config.resolved_environment().is_demo

    def sign() -> dict[str, str]:
        timestamp = str(int(time.time() * 1000))
        signature = hmac.new(config.api_secret.encode(), f"{timestamp}GET{BITGET_ACCOUNT_SETTINGS_PATH}".encode(),
                             hashlib.sha256)
        headers = {"ACCESS-KEY": config.api_key, "ACCESS-SIGN": base64.b64encode(signature.digest()).decode(),
                   "ACCESS-TIMESTAMP": timestamp, "ACCESS-PASSPHRASE": config.api_passphrase,
                   "Content-Type": "application/json", "locale": "en-US"}
        if demo:
            headers["paptrading"] = "1"
        return headers

    response = await account_readers._signed_get(getattr(config, "proxy_url", None),
                                 (config.base_url_http or BITGET_HTTP_URL).rstrip("/") + BITGET_ACCOUNT_SETTINGS_PATH,
                                 sign, timeout_secs=timeout_seconds)
    payload = account_readers._json_body(response)
    code = str(payload.get("code", "")) if isinstance(payload, dict) else ""
    if response.status != 200 or code != "00000":
        message = payload.get("msg") if isinstance(payload, dict) else None
        raise account_readers.AccountSnapshotError("venue_error", venue_code=code or f"HTTP {response.status}",
                                   venue_message=public_text(message) if isinstance(message, str) else None)
    data = payload.get("data")
    if not isinstance(data, dict):
        raise account_readers.AccountSnapshotError("invalid_response")
    return data


async def snapshot_rows(client: Any) -> list[dict[str, Any]]:
    """The account rows read through the node's execution client (``account_readers.read_account_snapshot``)."""
    payload = await client._http_client.get_account_assets()
    if isinstance(payload, (bytes, str)):
        import json
        payload = json.loads(payload)
    if not isinstance(payload, dict) or str(payload.get("code", "00000")) != "00000":
        raise account_readers.AccountSnapshotError("invalid_response")
    assets = account_readers._items(account_readers._get(payload.get("data"), "assets"))
    rows = [account_readers._row(account_readers._get(b, "coin"), account_readers._sum(account_readers._get(b, "available"), account_readers._get(b, "locked")),
                 account_readers._get(b, "available"), kind="cash", equity=account_readers._get(b, "equity")) for b in assets]
    return rows


async def initial_rows(read: account_readers.InitialRead) -> list[dict[str, Any]]:
    """The account totals read with fresh HTTP clients (``account_readers.read_initial_balances``)."""
    config = read.config
    clients = read.clients
    from nautilus_trader.adapters.bitget.http import create_bitget_http_client
    client = create_bitget_http_client(api_key=config.api_key, api_secret=config.api_secret,
        api_passphrase=config.api_passphrase, base_url=config.base_url_http,
        demo=config.resolved_environment().is_demo)
    clients.append(client)
    payload = await client.get_account_assets()
    if isinstance(payload, (str, bytes)):
        import json
        payload = json.loads(payload)
    if not isinstance(payload, dict) or str(payload.get("code", "00000")) != "00000":
        raise account_readers.AccountSnapshotError("invalid_response")
    return [account_readers._initial_row(account_readers._get(item, "coin"), account_readers._sum(
                account_readers._money_amount(account_readers._get(item, "available"), str(account_readers._get(item, "coin"))),
                account_readers._money_amount(account_readers._get(item, "locked"), str(account_readers._get(item, "coin")))))
            for item in account_readers._items(account_readers._get(payload.get("data"), "assets"))]
