"""OKX position mode: how the account's one-way or hedge setting is read."""

from __future__ import annotations

from typing import Any
from algorover.venues import position_mode as venues_position_mode


# OKX ``posMode`` values.
_OKX_MODE = {"net_mode": venues_position_mode.ONE_WAY, "long_short_mode": venues_position_mode.HEDGE}


async def read_mode(config: Any) -> str:
    from algorover.venues.account_readers import AccountSnapshotError
    from algorover.venues.okx.account import read_okx_account_config

    try:
        account = await read_okx_account_config(config)
    except AccountSnapshotError as error:
        raise venues_position_mode.PositionModeUnread(str(error)) from error
    mode = _OKX_MODE.get(str(account.get("posMode") or "").lower())
    if mode is None:
        raise venues_position_mode.PositionModeUnread("posMode")
    return mode
