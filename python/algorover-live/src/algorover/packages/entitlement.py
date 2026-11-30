"""Strategy entitlements: may this account run this strategy now (redeem-code expiry).

Live asks the Marketplace Server (``POST /api/live/strategy-access``) before a backtest, deploy
or resume of a redeem-code strategy; open strategies are never asked about. The answer travels
as a plain entitlement: Live checks it before a backtest, the trading engine before a deploy or
resume and again while instances run (reduce only once it lapses).

Nothing here is signed. The Runtime runs on the user's own computer, so this is a product rule
that keeps honest users within their redeem-code validity, not a security boundary.

Entitlement = ``{"slug", "mode" (open | redeem_code), "entitled", "expires_at" (ISO time or null)}``;
``expires_at`` null on a redeem-code strategy the account holds means it does not expire.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Any

MODES = ("open", "redeem_code")
_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class EntitlementInvalid(ValueError):
    """The entitlement is not an object of the shape above."""


@dataclass(frozen=True)
class StrategyEntitlement:
    slug: str
    mode: str
    entitled: bool
    expires_at: datetime | None

    @classmethod
    def open(cls, slug: str) -> "StrategyEntitlement":
        return cls(slug=slug, mode="open", entitled=True, expires_at=None)

    def to_dict(self) -> dict[str, Any]:
        return {"slug": self.slug, "mode": self.mode, "entitled": self.entitled,
                "expires_at": None if self.expires_at is None else _iso(self.expires_at)}


def parse_entitlement(value: object) -> StrategyEntitlement:
    if not isinstance(value, dict):
        raise EntitlementInvalid("entitlement must be an object")
    slug, mode, entitled = value.get("slug"), value.get("mode"), value.get("entitled")
    if not isinstance(slug, str) or not _SLUG.fullmatch(slug):
        raise EntitlementInvalid("entitlement slug is invalid")
    if mode not in MODES:
        raise EntitlementInvalid("entitlement mode is invalid")
    if not isinstance(entitled, bool):
        raise EntitlementInvalid("entitlement entitled is invalid")
    return StrategyEntitlement(slug=slug, mode=str(mode), entitled=entitled, expires_at=_time(value.get("expires_at")))


def entitlement_verdict(entitlement: StrategyEntitlement, now: datetime) -> str | None:
    """None when the strategy may run at ``now``; otherwise the failure code:
    ``entitlement_expired`` (an entitlement existed and has lapsed) or ``entitlement_required``."""
    if entitlement.mode == "open":
        return None
    if entitlement.entitled and (entitlement.expires_at is None or now < entitlement.expires_at):
        return None
    return "entitlement_expired" if entitlement.expires_at is not None else "entitlement_required"


def _time(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 40:
        raise EntitlementInvalid("entitlement expires_at is invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise EntitlementInvalid("entitlement expires_at is invalid") from error
    if parsed.tzinfo is None:
        raise EntitlementInvalid("entitlement expires_at has no time zone")
    return parsed.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
