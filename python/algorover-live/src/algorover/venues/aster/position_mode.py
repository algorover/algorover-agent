"""Aster position mode: how the account's one-way or hedge setting is read."""

from __future__ import annotations

from typing import Any
from algorover.venues import position_mode as venues_position_mode


async def read_mode(config: Any) -> str:
    from algorover.venues.aster.account import client

    value = await client(config).request("GET", "/fapi/v3/positionSide/dual", private=True)
    if type(value.get("dualSidePosition")) is not bool:
        raise venues_position_mode.PositionModeUnread("Aster returned an invalid position mode")
    return venues_position_mode.HEDGE if value["dualSidePosition"] else venues_position_mode.ONE_WAY
