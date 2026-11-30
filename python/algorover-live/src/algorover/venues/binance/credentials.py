"""Binance steps of the credential check: error codes, permissions and the private stream login."""

from __future__ import annotations

import asyncio
from typing import Any
from algorover.venues import credential_check


CODES = {
    "-2015": "authentication_failed",   # invalid key, IP or permissions (Binance does not say which)
    "-2014": "authentication_failed", "-1022": "authentication_failed", "HTTP 401": "authentication_failed",
    "-1021": "clock_skew",              # refined by _timestamp_result: the same code for an old request
    "HTTP 451": "region_restricted",    # service unavailable from a restricted location
    "-1003": "venue_rate_limited", "HTTP 418": "venue_rate_limited",  # 418: IP banned for ignoring 429s
    "-1001": "venue_unavailable", "-1007": "venue_unavailable",
}

# The product AlgoRover trades here (perpetual swaps, venues/preflight.py); the check reads that account.
CHECK_VENUE_RECORD = {"account_type": "USDT_FUTURES"}

# The currency the account settles in: without it a strategy has no capital there.
SETTLEMENT_CURRENCY = "USDT"

# Why the permission step is skipped when the exchange has no such read for the key's environment.
UNCHECKED_PERMISSION_CODE = "environment_not_covered"

# Where the exchange manages its API keys: the page a refused or under-permitted key is fixed on.
# Demo keys are managed from the same account page.
KEY_PAGES = {"live": "https://www.binance.com/en/my/settings/api-management"}


async def websocket_check(config: Any) -> None:
    """Open the user data stream the execution client opens (``BinanceCommonExecutionClient``).

    HMAC futures keys use a REST listen key. The stream is only disconnected, never
    unsubscribed: closing the listen key would stop the stream of an engine that trades
    with the same key.
    """
    from nautilus_trader.adapters.binance.common.credentials import (
        get_api_key, get_api_secret, is_ed25519_private_key,
    )
    from nautilus_trader.adapters.binance.common.enums import (
        BinanceAccountType, BinanceEnvironment, BinanceKeyType,
    )
    from nautilus_trader.adapters.binance.common.urls import (
        get_usdm_ws_route_base_url, get_ws_api_base_url, get_ws_private_base_url,
    )
    from nautilus_trader.adapters.binance.factories import get_cached_binance_http_client
    from nautilus_trader.adapters.binance.websocket.user import BinanceUserDataWebSocketClient
    from nautilus_trader.common.component import LiveClock

    account_type = config.account_type
    environment = config.environment or BinanceEnvironment.LIVE
    api_key = config.api_key or get_api_key(account_type, environment)
    api_secret = config.api_secret or get_api_secret(account_type, environment)
    if config.key_type == BinanceKeyType.RSA:
        raise credential_check.CheckFailure("venue_unsupported", None, "RSA keys")
    ed25519 = config.key_type == BinanceKeyType.ED25519 or is_ed25519_private_key(api_secret)
    clock = LiveClock()
    stream_url = None
    if account_type.is_futures:
        stream_url = config.base_url_ws_stream or get_ws_private_base_url(
            account_type=account_type, environment=environment, is_us=config.us)
        if environment == BinanceEnvironment.LIVE and account_type == BinanceAccountType.USDT_FUTURES:
            stream_url = get_usdm_ws_route_base_url(stream_url, "private")
    http = None
    if account_type.is_futures and not ed25519:
        # Uncached: this check must not share (and later dispose) an engine's client.
        http = get_cached_binance_http_client.__wrapped__(
            clock=clock, account_type=account_type, api_key=api_key, api_secret=api_secret,
            key_type=config.key_type, base_url=config.base_url_http, environment=environment,
            is_us=config.us, proxy_url=config.proxy_url)
    client = BinanceUserDataWebSocketClient(
        clock=clock,
        base_url=config.base_url_ws or get_ws_api_base_url(account_type=account_type, environment=environment,
                                                           is_us=config.us),
        handler=lambda raw: None, api_key=api_key, api_secret=api_secret, loop=asyncio.get_running_loop(),
        is_futures=account_type.is_futures, stream_base_url=stream_url, is_ed25519=ed25519, http_client=http,
        account_type=account_type if http is not None else None, proxy_url=config.proxy_url)
    try:
        await client.connect()
        await client.session_logon()
        await client.subscribe_user_data_stream()
    finally:
        await client.disconnect()


async def permission_check(config: Any) -> bool | str:
    """Reading and, for the futures account AlgoRover trades, futures (False: no such endpoint here).

    Binance also reports ``enableFutures`` false for a key created before the futures account
    was opened: such a key never gains it and a new key is needed (the hint says so).
    """
    from algorover.venues.binance.account import read_binance_api_restrictions

    restrictions = await read_binance_api_restrictions(config, credential_check.REST_TIMEOUT_SECONDS)
    if restrictions is None:
        return False
    missing = [name for name, field, needed in (
        ("reading", "enableReading", True),
        ("futures", "enableFutures", bool(getattr(config.account_type, "is_futures", False))),
    ) if needed and restrictions.get(field) is not True]
    if missing:
        raise credential_check.CheckFailure("permission_missing", "apiRestrictions",
                           ", ".join(f"{name} not enabled" for name in missing), missing)
    return credential_check.WITHDRAWAL_ENABLED if restrictions.get("enableWithdrawals") is True else True


def refine_code(venue_code: str, code: str, error: BaseException) -> str:
    """-1021 is a clock problem only with evidence that the local clock is wrong (``_timestamp_result``)."""
    return credential_check._timestamp_result(error) if venue_code == "-1021" else code
