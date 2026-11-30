"""Bitget position mode: how the account's one-way or hedge setting is read."""

from __future__ import annotations

import asyncio
import re
from typing import Any
from algorover.venues import position_mode as venues_position_mode


_BITGET_MODE = {"one_way_mode": venues_position_mode.ONE_WAY, "hedge_mode": venues_position_mode.HEDGE}


_BITGET_READ_SECONDS = 10.0


# Official REST codes. Any other code stays retryable: it is not known to be the user's to fix.
_BITGET_FAILURES = {"25620": venues_position_mode.PERMISSION_DENIED, "25245": venues_position_mode.ACCOUNT_UNSUPPORTED}


# The reader keeps Bitget's code as ``venue_code``; the native client's text is "Bitget API error <code>: <message>".
_BITGET_ERROR_CODE = re.compile(r"\berror (\d+):")


async def read_mode(config: Any) -> str:
    """The unified account's ``holdMode`` (``account_readers.read_bitget_account_settings``, the
    read the credential check also makes).

    The adapter trades ``/api/v3`` only, so a classic account is a failure here rather than a
    second endpoint: reading its mode would pass this check and then fail on every order.
    """
    from algorover.venues.bitget.account import BITGET_SWITCHING_MODES, read_bitget_account_settings

    try:
        data = await asyncio.wait_for(read_bitget_account_settings(config, int(_BITGET_READ_SECONDS)),
                                      _BITGET_READ_SECONDS)
    except Exception as error:  # noqa: BLE001 - every failure is classified below
        raise _bitget_failure(error) from error
    if not isinstance(data, dict):
        raise venues_position_mode.PositionModeUnread("holdMode")
    account_mode = str(data.get("accountMode") or "")
    if account_mode in BITGET_SWITCHING_MODES:
        raise venues_position_mode.PositionModeUnread(f"accountMode={account_mode}", venues_position_mode.ACCOUNT_SWITCHING)
    mode = _BITGET_MODE.get(str(data.get("holdMode") or ""))
    if mode is None:
        raise venues_position_mode.PositionModeUnread("holdMode")
    return mode


def _bitget_failure(error: Exception) -> venues_position_mode.PositionModeUnread:
    code = getattr(error, "venue_code", None)
    if not isinstance(code, str) or not code.isdigit():
        match = _BITGET_ERROR_CODE.search(str(error))
        code = match.group(1) if match else None
    if code is None:
        return venues_position_mode.PositionModeUnread(type(error).__name__)
    return venues_position_mode.PositionModeUnread(f"bitget_error_{code}", _BITGET_FAILURES.get(code, venues_position_mode.UNREADABLE))
