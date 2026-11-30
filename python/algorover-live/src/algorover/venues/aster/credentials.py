"""Aster credential check steps: result codes, the agent and account mode check, the private stream."""

from __future__ import annotations

import asyncio
import re
from algorover.venues.aster import account as aster_account


CODES = {"-5050": "account_empty", "permission_missing": "permission_missing",
         "-1003": "venue_rate_limited", "rate_limited": "venue_rate_limited",
         "-1022": "authentication_failed", "-2015": "authentication_failed", "credentials_missing": "credentials_missing",
         "clock_skew": "clock_skew", "position_mode_unsupported": "account_mode_unsupported",
         "account_mode_unsupported": "account_mode_unsupported", "HTTP 429": "venue_rate_limited",
         "HTTP 418": "venue_rate_limited", "transport_unavailable": "network_unreachable",
         "invalid_account_response": "venue_unavailable"}

# The currency the account settles in: without it a strategy has no capital there.
SETTLEMENT_CURRENCY = "USDT"

# A config that does not build failed a local format or range check, before the exchange was contacted;
# this must not be misreported as a remote authentication rejection.
CONFIG_VALUE_ERROR_CODE = "credentials_invalid"

# How the Dashboard names a step of this venue's check where it differs from the step's own name.
STEP_LABELS = {"permissions": "aster_permissions"}


async def permission_check(config) -> bool:
    from nautilus_trader.adapters.aster.account import read_margin_mode
    from nautilus_trader.adapters.aster.execution import verify_agent
    from nautilus_trader.adapters.aster.http import AsterError

    http = aster_account.client(config)
    await verify_agent(http)
    mode = await http.request("GET", "/fapi/v3/positionSide/dual", private=True)
    if mode.get("dualSidePosition") is not False:
        raise AsterError("position_mode_unsupported")
    await read_margin_mode(http)
    return True


async def websocket_check(config) -> None:
    """Only obtain the subscription lease and connect the private stream; the lease belongs to the
    account, and the check disconnects only its own socket when it ends."""
    from nautilus_trader.core.nautilus_pyo3 import WebSocketClient, WebSocketConfig

    http = aster_account.client(config)
    payload = await http.request("POST", "/fapi/v3/listenKey", private=True)
    key = payload.get("listenKey")
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", key):
        raise ValueError("Invalid Aster listen key")
    connection = await WebSocketClient.connect(loop_=asyncio.get_running_loop(),
        config=WebSocketConfig(url=config.resolved_base_url_ws() + "/ws/" + key, headers=[],
            heartbeat=30, reconnect_max_attempts=0, proxy_url=config.proxy_url), handler=lambda _: None)
    try:
        if not connection.is_active():
            raise ValueError("Aster private stream is not active")
    finally:
        await connection.disconnect()
