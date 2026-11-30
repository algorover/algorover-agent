"""Gate.io position mode: how the account's one-way or hedge setting is read."""

from __future__ import annotations

from typing import Any
from algorover.venues import position_mode as venues_position_mode


async def read_mode(config: Any) -> str:
    from nautilus_trader.adapters.gateio.http import create_gateio_http_client

    client = create_gateio_http_client(
        api_key=config.api_key, api_secret=config.api_secret, base_url=config.base_url_http,
        demo=config.resolved_environment().is_demo,
    )
    try:
        settles = _gate_settles(config)
        modes = set()
        for settle in settles:
            if hasattr(client, "get_dual_mode"):
                dual = await client.get_dual_mode(settle)
            else:
                account = await client.get_futures_account(settle)
                dual = account.get("in_dual_mode") if isinstance(account, dict) else getattr(account, "in_dual_mode", None)
            if not isinstance(dual, bool):
                raise venues_position_mode.PositionModeUnread("in_dual_mode")
            modes.add(venues_position_mode.HEDGE if dual else venues_position_mode.ONE_WAY)
    except venues_position_mode.PositionModeUnread:
        raise
    except Exception as error:  # noqa: BLE001
        raise venues_position_mode.PositionModeUnread(type(error).__name__) from error
    finally:
        cancel = getattr(client, "cancel_all_requests", None)
        if callable(cancel):
            cancel()
    if len(modes) != 1:
        raise venues_position_mode.PositionModeUnread("mixed_settle")
    return modes.pop()


def _gate_settles(config: Any) -> tuple[str, ...]:
    found = []
    for item in getattr(config, "product_types", ()) or ():
        settle = getattr(item, "settle", None)
        if settle and str(settle).lower() not in found:
            found.append(str(settle).lower())
    return tuple(found or ["usdt"])
