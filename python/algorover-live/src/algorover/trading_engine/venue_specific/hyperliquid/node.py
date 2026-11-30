"""Hyperliquid behaviour of the node session: the account read must be the signer's account."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from algorover.platform.logging import public_error_text
from algorover.trading_engine.venue_specific.base import NodeVenue

LOGGER = logging.getLogger("algorover.trading_engine.node")
OWNERSHIP_TIMEOUT = 12.0   # two public role reads of 5 s each, once per node start


async def ownership_refusal(session: Any) -> str | None:
    """Hyperliquid reads one account and trades the signer's: refuse before connecting when the
    two differ, since reconciling the wrong account would report its state as this strategy's.
    No answer is no finding: the startup's own reads then report a network that is down."""
    from algorover.venues.hyperliquid.account import read_ownership

    try:
        problem = await asyncio.wait_for(read_ownership(session.blueprint.exec_clients[session.blueprint.venue]),
                                         OWNERSHIP_TIMEOUT)
    except Exception as error:  # noqa: BLE001 - see above
        LOGGER.warning("account ownership read failed: %s", public_error_text(error))
        return None
    if problem is None:
        return None
    LOGGER.warning("node startup refused: %s", problem.code, extra={"params": {"role": problem.role}})
    session.engine.node_phase("connecting", problem.code,
                           {"role": problem.role, **({"account": problem.account} if problem.account else {})})
    return problem.code


class HyperliquidNodeVenue(NodeVenue):
    async def ownership_refusal(self, session: Any) -> str | None:
        return await ownership_refusal(session)


VENUE = HyperliquidNodeVenue
