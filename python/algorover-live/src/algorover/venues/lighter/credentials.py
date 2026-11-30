"""Lighter steps of the credential check: error codes, permissions and the private stream login."""

from __future__ import annotations

import asyncio
import re
from typing import Any
from algorover.venues import credential_check

# The currency the account settles in: without it a strategy has no capital there.
SETTLEMENT_CURRENCY = "USDC"

# The private subscription proves key authentication, but it still cannot replace checking trading
# permissions and an actual order.
PERMISSIONS_ALWAYS_UNVERIFIED = True
# Missing equity on Lighter is an unknown value; a field absent from the public API must not be
# misreported as an empty account.
SETTLEMENT_TOTAL_MAY_BE_UNKNOWN = True

# A config that does not build failed a local format or range check, before the exchange was contacted;
# this must not be misreported as a remote authentication rejection.
CONFIG_VALUE_ERROR_CODE = "credentials_invalid"

# How the Dashboard names a step of this venue's check where it differs from the step's own name.
STEP_LABELS = {"rest": "public_account"}




async def websocket_check(config: Any) -> None:
    """Standalone read-only private stream authentication; loads no execution client, requests no
    nonce and sends no authorization transaction."""
    from nautilus_trader.core import nautilus_pyo3 as native

    environment = config.environment or native.LighterEnvironment.MAINNET
    stream = None
    ready = asyncio.Event()
    authenticated: set[str] = set()

    def handle(message: Any) -> None:
        # A successful connection, or user_stats alone, does not prove the private key is valid;
        # only the authentication-protected order/trade streams are accepted.
        if isinstance(message, tuple) and len(message) == 2 and message[0] == "account_stream_ready":
            authenticated.add(str(message[1]))
            if {"orders", "trades"}.issubset(authenticated):
                ready.set()

    try:
        client = native.LighterHttpClient(
            environment=environment, base_url=config.base_url_http, timeout_secs=credential_check.REST_TIMEOUT_SECONDS,
            proxy_url=config.proxy_url, private_key=config.private_key, account_index=config.account_index,
            api_key_index=config.api_key_index, integrator_attribution=False,
        )
        stream = native.LighterWebSocketClient(environment=environment, url=config.base_url_ws,
                                                timeout_secs=credential_check.WEBSOCKET_TIMEOUT_SECONDS, proxy_url=config.proxy_url)
        await stream.connect(asyncio.get_running_loop(), handle)
        await stream.set_execution_context(native.AccountId(f"LIGHTER-{config.account_index}"), config.account_index)
        await stream.subscribe_account_streams(config.account_index, client.auth_token())
        await asyncio.wait_for(ready.wait(), credential_check.WEBSOCKET_TIMEOUT_SECONDS)
    except Exception as error:  # noqa: BLE001 - native transport errors are classified at this boundary
        # A native error may contain a signed URL; return a stable classification and keep the raw
        # token or private key out of the result.
        failure = credential_check.classify("LIGHTER", error)
        if re.search(r"auth|signature|private key|invalid.*(?:key|token)", str(error), re.IGNORECASE):
            raise credential_check.CheckFailure("authentication_failed", failure.venue_code,
                               "Lighter private stream authentication failed") from None
        raise credential_check.CheckFailure(failure.code, failure.venue_code,
                           f"Lighter private stream check failed ({type(error).__name__})") from None
    finally:
        # Even when the outer timeout cancels this, the check must release its own connection,
        # without affecting running trading nodes.
        if stream is not None:
            await stream.close()
