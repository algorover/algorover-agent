"""Coinbase International steps of the credential check: error codes, permissions and the private stream login."""

from __future__ import annotations

import asyncio
from typing import Any
from algorover.venues import credential_check
from algorover.venues.deribit import credentials as deribit_credentials
import re


# The check classifies Coinbase International answers with the same code table as Deribit.
CODES = deribit_credentials.CODES

# The currency the account settles in: without it a strategy has no capital there.
SETTLEMENT_CURRENCY = "USDC"

# The venue code in the native adapter's error text (Rust ``Display``), which carries no JSON.
CODE_IN_ADAPTER_TEXT = re.compile(r"public/auth rejected(?: \(HTTP \d{3}\))?: \[(-?\d+)\]")

# A key that returns no permissions leaves them unknown; the result says so.
UNCHECKED_PERMISSIONS_ARE_UNVERIFIED = True

# The permission step signs in on the private stream, so it also stands for the private subscription step
# and the check has no separate websocket step.
PERMISSION_STEP_IS_PRIVATE_SUBSCRIPTION = True


def unverified_permission_step(failure: credential_check.CheckFailure) -> dict[str, str] | None:
    """A sign-in the exchange refused says nothing about permissions: the step is skipped, not failed."""
    if failure.code == "authentication_failed" and CODE_IN_ADAPTER_TEXT.search(failure.detail or "") is not None:
        return {"step": "permissions", "status": "skipped", "code": "authentication_required"}
    return None


async def permission_check(config: Any) -> bool:
    import ssl
    from nautilus_trader.adapters.coinbase_intl.sdk import certificate_bundle, decoded_secret, key_trade_permission, private_channels, require_sdk
    from nautilus_trader.adapters.coinbase_intl.transport import RoutedWebSocket

    config.validate_live()
    require_sdk()
    secret = decoded_secret(config.api_secret)
    client = RoutedWebSocket(asyncio.get_running_loop(), api_key=config.api_key, api_secret=secret,
                             proxy_url=config.proxy_url, tls=ssl.create_default_context(cafile=certificate_bundle()))
    try:
        await asyncio.to_thread(client.open)
        channels = private_channels()
        reply = await asyncio.to_thread(client.subscribe, list(channels))
        if set(reply["private"]["result"]) != set(channels):
            raise credential_check.CheckFailure("permission_missing", None, "Coinbase private subscriptions were not confirmed")
        can_trade = await key_trade_permission(client)
        if can_trade is None:
            return False
        if not can_trade:
            raise credential_check.CheckFailure("permission_missing", None, "Coinbase did not grant trading permission", ["trade"])
        return True
    finally:
        await asyncio.to_thread(client.close)


def error_code(error: BaseException) -> str | None:
    """The SDK's integer error code, when the failure carries one."""
    code = getattr(error, "code", None)
    return str(code) if type(code) is int else None
