"""One account position-mode reading for every venue the dashboard can select.

A strategy names one mode (``HEDGING`` or ``NETTING``) and every exchange uses that same
requirement. Deploy compares it with the account before a node is created:

- an exchange that can be asked is asked;
- an exchange that only has one mode returns that mode with no request;
- an exchange that has both modes and no query stays unknown, and a mismatch waits until
  the exchange rejects an order;
- a query that fails stops the deploy, with a failure code that says what the user can do.

``one_way`` is a single net position. ``hedge`` keeps a long and a short position apart.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from algorover.venues.registry import venue_module


ONE_WAY = "one_way"


HEDGE = "hedge"


_REQUIRED = {"NETTING": ONE_WAY, "HEDGING": HEDGE}


UNREADABLE = "position_mode_unreadable"


PERMISSION_DENIED = "position_mode_permission_denied"


ACCOUNT_UNSUPPORTED = "position_mode_account_unsupported"


ACCOUNT_SWITCHING = "position_mode_account_switching"


class PositionModeUnread(Exception):
    """A venue that can be queried did not return a position mode.

    ``code`` is the protocol failure prepare reports. The text is a short diagnostic that
    never carries a response body.
    """

    def __init__(self, detail: str, code: str = UNREADABLE) -> None:
        super().__init__(detail)
        self.code = code


@dataclass(frozen=True)
class PositionModeReading:
    """``mode`` is ``one_way``, ``hedge``, or None when the account was not read.

    ``source`` is ``fixed`` (the venue has only that mode), ``account`` (read from the
    exchange), or ``unqueryable``.
    """

    mode: str | None
    source: str


def required_position_mode(oms_type: str | None) -> str | None:
    """The account mode a preset's ``oms_type`` needs, or None when the preset does not say."""
    if not oms_type:
        return None
    return _REQUIRED.get(str(oms_type).upper())


def position_mode_kind(venue: str) -> str:
    """``fixed``, ``account`` or ``unqueryable`` for a dashboard venue. Unknown venues are unqueryable."""
    declared = venue_module(str(venue).upper(), "position_mode")
    if hasattr(declared, "FIXED_MODE"):
        return "fixed"
    if hasattr(declared, "read_mode"):
        return "account"
    return "unqueryable"


def read_account_position_mode(venue: str, mode: str, venue_record: dict[str, Any]) -> PositionModeReading:
    """The account mode deploy should compare with the strategy. Raises ``PositionModeUnread``.

    The venue's ``position_mode`` module says how: ``FIXED_MODE`` (the market has one mode),
    ``fixed_mode_for(venue_record)`` (some of its account types have one mode), ``read_mode(config)``
    (the account is asked). A venue with neither has both modes and no read here: it stays unknown."""
    name = str(venue).upper()
    declared = venue_module(name, "position_mode")
    fixed_for = getattr(declared, "fixed_mode_for", None)
    fixed = fixed_for(venue_record) if fixed_for is not None else getattr(declared, "FIXED_MODE", None)
    if fixed is not None:
        return PositionModeReading(fixed, "fixed")
    if not hasattr(declared, "read_mode"):
        return PositionModeReading(None, "unqueryable")
    return _run(_query(name, mode, venue_record))


def _run(awaitable: Any) -> PositionModeReading:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(awaitable)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(awaitable)).result()


async def _query(venue: str, mode: str, venue_record: dict[str, Any]) -> PositionModeReading:
    from algorover_core.trading.protocol import ProtocolError

    from algorover.venues.node_blueprint import build_blueprint

    try:
        blueprint = build_blueprint(venue=venue, mode=mode, venue_record=venue_record, markets=[])
    except ProtocolError as error:
        raise PositionModeUnread(error.code) from error
    config = blueprint.exec_clients[blueprint.venue]
    return PositionModeReading(await venue_module(venue, "position_mode").read_mode(config), "account")
