"""Strategy entitlements in the account engine (redeem-code expiry).

A redeem-code strategy may run only while the account's entitlement is valid. Live asks the
Marketplace Server and the Host attaches the answer (``algorover.packages.entitlement``) to
every deploy (``instance.prepare``) and resume (``instance.set_desired`` running), and pushes
newer answers with ``instance.entitlement_update``. Open strategies carry an open entitlement and
are never restricted by it.

The engine keeps each instance's entitlement in the journal (``strategy_entitlements``). When it
no longer lets the strategy run, the instance gets the ``entitlement_expired`` risk reason: level 2,
reduce only, so it can still close positions and stop but opens nothing new. A renewed entitlement
clears the reason. Instances that have none (deployed before entitlements were kept) are left
alone until the Host pushes one.

Expiry is compared with the local clock: the Runtime runs on the user's computer, so this is a
product rule, not a security boundary.
"""

# Module note: the account-engine part of strategy entitlements (redeem-code validity).
# - Live obtains the entitlement from the Server (open strategies are not asked about); it is passed in plain,
#   unsigned. Deploy (prepare/start) and resume must carry an entitlement; an expired or missing one is refused.
# - Running instances: entitlement expires -> add the risk reason entitlement_expired (L2 reduce-only: may close
#   and stop, no new positions); after renewal the Host pushes a new entitlement -> the reason is cleared.
# - Instances with no entitlement record are not restricted until the Host pushes one.

from __future__ import annotations

from datetime import datetime

from algorover.packages.entitlement import (
    EntitlementInvalid,
    StrategyEntitlement,
    entitlement_verdict,
    parse_entitlement,
)
from algorover_core.trading.protocol import ProtocolError

MAX_ENTITLEMENTS_PER_UPDATE = 100


def verify(value: object, *, access_slug: str) -> StrategyEntitlement:
    """The entitlement in ``value`` when it is for ``access_slug``; otherwise ``arguments_invalid``.
    Whether it lets the strategy run is ``require_runnable``'s question."""
    entitlement = parse(value)
    if entitlement.slug != access_slug:
        raise ProtocolError("arguments_invalid", "the entitlement is for another strategy")
    return entitlement


def parse(value: object) -> StrategyEntitlement:
    if value is None:
        raise ProtocolError("arguments_invalid", "a strategy entitlement is required")
    try:
        return parse_entitlement(value)
    except EntitlementInvalid as error:
        raise ProtocolError("arguments_invalid", str(error)) from error


def require_runnable(entitlement: StrategyEntitlement, now: datetime) -> None:
    """Refuse a deploy or resume the entitlement does not allow at ``now``."""
    verdict = entitlement_verdict(entitlement, now)
    if verdict is not None:
        parameters = {"strategy_slug": entitlement.slug}
        if entitlement.expires_at is not None:
            parameters["expires_at"] = entitlement.to_dict()["expires_at"]
        raise ProtocolError(verdict, "the strategy's entitlement does not allow running it", parameters)


def expired(entitlement: StrategyEntitlement, now: datetime) -> bool:
    return entitlement_verdict(entitlement, now) is not None
