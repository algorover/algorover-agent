"""Hyperliquid steps of the credential check: error codes, permissions and the private stream login."""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable
from algorover.platform.logging import public_error_text
from algorover.venues import credential_check

# The currency the account settles in: without it a strategy has no capital there.
SETTLEMENT_CURRENCY = "USDC"

# The permission step checks more than the key's permissions here.
PERMISSION_STEP_NAME = "account_ownership"


async def permission_check(config: Any) -> bool:
    """The private key must act on the configured address (``hyperliquid_account``)."""
    from algorover.venues.hyperliquid.account import read_ownership

    problem = await read_ownership(config)
    if problem is not None:
        detail = f"role={problem.role}" + (f", linked account {problem.account}" if problem.account else "")
        raise credential_check.CheckFailure(problem.code, None, detail, account=problem.account)
    return True


async def funding_warnings(config: Any, rows: list[dict[str, Any]], currency: str,
                           ) -> tuple[list[dict[str, str]], str | None]:
    """Hyperliquid's warnings and the account mode they were judged under (None: mode unknown).

    The combined balance read already counts spot USDC, so having none at all is one finding.
    Where that USDC sits only matters for a standard-mode account, which keeps spot and
    perpetual balances apart: there the perpetual state must hold value. A unified or
    portfolio-margin account shares one balance, and the exchange reports it (with what open
    orders and positions hold) in the spot clearinghouse state, so the perpetual state's zeros
    say nothing; its finding is a balance that is wholly on hold. A failed read is no finding:
    the balances above already answered, and these reads only refine them.
    """
    from algorover.venues.hyperliquid.account import (
        UNIFIED_MODES,
        holds_perp_funds,
        read_abstraction,
        unified_free_funds,
    )

    if not credential_check._holds(rows, currency):
        return [{"code": "hyperliquid_account_empty", "currency": currency}], None
    mode = await _hyperliquid_read("account mode", read_abstraction(config))
    if mode is None:
        return [], None
    if mode in UNIFIED_MODES:
        free = await _hyperliquid_read("spot account", unified_free_funds(config, currency))
        if free is not None and free <= 0:
            return [{"code": "hyperliquid_funds_on_hold", "currency": currency}], mode
        return [], mode
    perp_funded = await _hyperliquid_read("perp account", holds_perp_funds(config))
    if perp_funded is False:
        return [{"code": "hyperliquid_funds_in_spot", "currency": currency}], mode
    return [], mode


async def _hyperliquid_read(what: str, read: Awaitable[Any]) -> Any:
    """One public read with its timeout; None when it did not answer (logged, no finding)."""
    try:
        return await asyncio.wait_for(read, credential_check.REST_TIMEOUT_SECONDS)
    except Exception as error:  # noqa: BLE001
        credential_check.LOGGER.warning("hyperliquid %s read failed: %s", what, public_error_text(error))
        return None
