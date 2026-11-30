"""Kalshi steps of the credential check: error codes, permissions and the private stream login."""

from __future__ import annotations

import asyncio
import re
from typing import Any
from algorover.venues import credential_check


# Kalshi 401 ``details``/``code`` (measured on demo 2026-11-11) and its 403.
CODES = {
    "INCORRECT_API_KEY_SIGNATURE": "authentication_failed",  # the private key is not this key id's pair
    "NOT_FOUND": "environment_mismatch",                     # no such key on this host (demo key on live)
    "header_timestamp_expired": "timestamp_rejected",
    "token_authentication_failure": "authentication_failed",
    "authentication_error": "authentication_failed",  # an older adapter without ``details``
    "HTTP 403": "permission_missing",  # authenticated but refused: perpetuals not enabled, or a scope missing
}

# The currency the account settles in: without it a strategy has no capital there.
SETTLEMENT_CURRENCY = "USD"

# A key that returns no permissions leaves them unknown; the result says so.
UNCHECKED_PERMISSIONS_ARE_UNVERIFIED = True

# Where the exchange manages its API keys: the page a refused or under-permitted key is fixed on.
# Demo keys live on a separate site.
KEY_PAGES = {"live": "https://kalshi.com/account/profile", "demo": "https://demo.kalshi.co/account/profile"}


async def websocket_check(config: Any) -> None:
    """Sign the handshake and subscribe to the private channels; the venue answers 401 to a bad signature."""
    from nautilus_trader.adapters.kalshi.http import KalshiSigner
    from nautilus_trader.adapters.kalshi.websocket import KalshiWebSocketClient

    subscribed = asyncio.Event()

    def handle(_message: dict[str, Any]) -> None:
        return None

    client = KalshiWebSocketClient(asyncio.get_running_loop(), config.resolved_base_url_ws(),
                                   KalshiSigner(config.api_key, config.api_secret), handle,
                                   proxy_url=config.proxy_url, on_subscribed=subscribed.set)
    try:
        await client.subscribe("user_orders")
        await client.connect()
        await asyncio.wait_for(subscribed.wait(), credential_check.WEBSOCKET_TIMEOUT_SECONDS)
    except Exception as error:  # noqa: BLE001 - native transport errors are classified at this boundary
        failure = credential_check.classify("KALSHI", error)
        if re.search(r"401|403|unauthori[sz]ed|forbidden", str(error), re.IGNORECASE):
            raise credential_check.CheckFailure("authentication_failed", failure.venue_code,
                               "Kalshi private stream authentication failed") from None
        raise credential_check.CheckFailure(failure.code, failure.venue_code,
                           f"Kalshi private stream check failed ({type(error).__name__})") from None
    finally:
        await client.disconnect()


async def permission_check(config: Any) -> bool:
    """Check that perpetuals are enabled and the read and write/write::trade permissions; return
    False when the current key cannot be found."""
    from algorover.venues.kalshi.account import read_kalshi_access

    enabled, scopes = await read_kalshi_access(config, credential_check.REST_TIMEOUT_SECONDS)
    if not enabled:
        raise credential_check.CheckFailure("account_mode_unsupported", "margin_enabled=false",
                           "perpetuals (margin trading) are not enabled for this account")
    if scopes is None:
        return False
    # write::trade is a separate trading permission; the user is not required to also grant the
    # full write permission (transfers and the like).
    missing = [] if "read" in scopes else ["reading"]
    if not {"write", "write::trade"}.intersection(scopes):
        missing.append("trade")
    if missing:
        raise credential_check.CheckFailure("permission_missing", "scopes", f"scopes={','.join(sorted(scopes)) or 'none'}", missing)
    return True
