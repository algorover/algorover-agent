"""OKX steps of the credential check: error codes, permissions and the private stream login."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from typing import Any, Callable
from algorover.platform.logging import public_text
from algorover.venues import credential_check


# Exchange error codes -> result (the exchanges' API error references).
CODES = {
    "50101": "environment_mismatch",                                  # key of the other environment
    "50110": "ip_not_allowed",
    "50102": "clock_skew", "50112": "clock_skew", "60004": "clock_skew", "60006": "clock_skew",
    "50100": "authentication_failed", "50105": "authentication_failed", "50111": "authentication_failed",
    "50113": "authentication_failed", "50119": "authentication_failed", "60005": "authentication_failed",
    "60009": "authentication_failed", "60024": "authentication_failed", "60032": "authentication_failed",
    "50120": "permission_missing",
    "50011": "venue_rate_limited", "50061": "venue_rate_limited",
    "50001": "venue_unavailable", "50004": "venue_unavailable", "50013": "venue_unavailable",
    "50026": "venue_unavailable",
}

# The currency the account settles in: without it a strategy has no capital there.
SETTLEMENT_CURRENCY = "USDT"

# Where the exchange manages its API keys: the page a refused or under-permitted key is fixed on.
# Demo keys are managed from the same account page.
KEY_PAGES = {"live": "https://www.okx.com/account/my-api"}


async def websocket_check(config: Any) -> None:
    """Log in to the private stream and read OKX's own answer.

    Nautilus' OKX client reports a refused login as a timeout (its login wait ignores the
    ``error`` event), so the login is sent over Nautilus' generic WebSocket client -- the
    same transport and proxy handling as trading -- and the reply is read directly.
    """
    from nautilus_trader.core import nautilus_pyo3 as native

    environment = config.environment or native.OKXEnvironment.LIVE
    url = config.base_url_ws or native.get_okx_ws_url_private(environment)
    replies: list[bytes] = []
    client = await native.WebSocketClient.connect(
        loop_=asyncio.get_running_loop(),
        config=native.WebSocketConfig(url=url, headers=[], heartbeat=None, reconnect_max_attempts=0,
                                      proxy_url=config.proxy_url),
        handler=lambda raw: replies.append(bytes(raw)))
    try:
        await client.send_text(json.dumps(okx_login(config.api_key, config.api_secret, config.api_passphrase)).encode())
        deadline = time.monotonic() + credential_check.WEBSOCKET_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            for raw in replies:
                answer = _okx_login_answer(raw)
                if answer is not None:
                    code, message = answer
                    if code == "0":
                        return
                    raise credential_check.CheckFailure(CODES.get(code, "unknown_error"), code, public_text(message))
            await asyncio.sleep(0.05)
        raise credential_check.CheckFailure("network_unreachable", None, f"no login answer from {public_text(url)}")
    finally:
        await client.disconnect()


def okx_login(api_key: str, api_secret: str, passphrase: str, now: Callable[[], float] = time.time) -> dict[str, Any]:
    """OKX private stream login message (sign ``timestamp + GET + /users/self/verify``)."""
    timestamp = str(int(now()))
    digest = hmac.new(api_secret.encode(), f"{timestamp}GET/users/self/verify".encode(), hashlib.sha256).digest()
    return {"op": "login", "args": [{"apiKey": api_key, "passphrase": passphrase, "timestamp": timestamp,
                                     "sign": base64.b64encode(digest).decode()}]}


def _okx_login_answer(raw: bytes) -> tuple[str, str] | None:
    try:
        message = json.loads(raw)
    except ValueError:
        return None
    if isinstance(message, dict) and message.get("event") in {"login", "error"}:
        return str(message.get("code", "")), str(message.get("msg", ""))
    return None


async def permission_check(config: Any) -> bool | str:
    """Trade permission, and an account mode that trades swaps (``acctLv`` 1 is spot mode)."""
    from algorover.venues.okx.account import read_okx_account_config

    account = await read_okx_account_config(config)
    granted = {item.strip() for item in str(account.get("perm") or "").split(",") if item.strip()}
    if "trade" not in granted:
        raise credential_check.CheckFailure("permission_missing", "perm", f"perm={','.join(sorted(granted)) or 'none'}", ["trade"])
    if str(account.get("acctLv")) == "1":
        raise credential_check.CheckFailure("account_mode_unsupported", "acctLv=1", "spot mode cannot trade perpetual swaps")
    return credential_check.WITHDRAWAL_ENABLED if "withdraw" in granted else True
