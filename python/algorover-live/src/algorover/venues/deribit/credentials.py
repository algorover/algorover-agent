"""Deribit steps of the credential check: error codes, permissions and the private stream login."""

from __future__ import annotations

import asyncio
import re
from typing import Any
from algorover.venues import credential_check


# Deribit JSON-RPC error codes (docs.deribit.com, "Error codes").
CODES = {"13004": "authentication_failed", "13009": "authentication_failed",
                  "13021": "permission_missing", "10028": "venue_rate_limited"}

# The currency the account settles in: without it a strategy has no capital there.
SETTLEMENT_CURRENCY = "USDC"

# The venue code in the native adapter's error text (Rust ``Display``), which carries no JSON.
CODE_IN_ADAPTER_TEXT = re.compile(r"\bDeribit error (-?\d+):")


async def websocket_check(config: Any) -> None:
    """Read-only verification of the signed private stream login the execution side uses; the
    standalone session subscribes to no orders and changes no account settings."""
    from nautilus_trader.core import nautilus_pyo3 as native

    client = native.DeribitWebSocketClient.with_credentials(
        environment=config.environment or native.DeribitEnvironment.MAINNET,
        api_key=config.api_key, api_secret=config.api_secret,
        account_id=native.AccountId("DERIBIT-credential-check"), proxy_url=config.proxy_url,
    )
    try:
        await client.connect(loop_=asyncio.get_running_loop(), instruments=[], callback=lambda _message: None)
        await client.authenticate_session("algorover-check")
        await client.wait_until_active(timeout_secs=credential_check.WEBSOCKET_TIMEOUT_SECONDS)
        if not client.is_authenticated():
            raise credential_check.CheckFailure("authentication_failed", None, "private stream authentication not active")
    finally:
        await client.close()


async def permission_check(config: Any) -> bool | str:
    """``trade:read_write`` to trade; ``account:read`` (or ``account:read_write``) for balances."""
    from algorover.venues.deribit.account import read_deribit_key_scope

    scopes = await read_deribit_key_scope(config, credential_check.REST_TIMEOUT_SECONDS)
    missing = [] if scopes & {"account:read", "account:read_write"} else ["reading"]
    if "trade:read_write" not in scopes:
        missing.append("trade")
    if missing:
        granted = sorted(scope for scope in scopes if re.fullmatch(r"[a-z_]+:(?:read|read_write|none)", scope))
        raise credential_check.CheckFailure("permission_missing", "scope", f"scope={','.join(granted) or 'none'}", missing)
    return credential_check.WITHDRAWAL_ENABLED if "wallet:read_write" in scopes else True
