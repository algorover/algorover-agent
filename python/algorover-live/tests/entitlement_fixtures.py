"""Strategy entitlements (``algorover.packages.entitlement``) and Server access answers, for tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def entitlement(slug: str, *, mode: str = "redeem_code", entitled: bool = True,
                expires_in: timedelta | None = timedelta(days=30), now: datetime | None = None) -> dict[str, Any]:
    expires = None if mode == "open" or expires_in is None else iso((now or datetime.now(timezone.utc)) + expires_in)
    return {"slug": slug, "mode": mode, "entitled": entitled, "expires_at": expires}


def open_entitlement(slug: str) -> dict[str, Any]:
    return entitlement(slug, mode="open")


def access_answer(slugs: list[str], *, mode: str = "redeem_code", entitled: bool = True,
                  expires_in: timedelta | None = timedelta(days=30), expired: bool = False) -> dict[str, Any]:
    """What ``marketplace_client.account.strategy_access`` returns for a signed-in account."""
    expires = None if mode == "open" or expires_in is None else iso(datetime.now(timezone.utc) + expires_in)
    return {"items": [{"slug": slug, "mode": mode, "entitled": True if mode == "open" else entitled,
                       "expires_at": expires, "expired": expired} for slug in slugs]}


def open_access(slugs: list[str], **_: Any) -> dict[str, Any]:
    """The Server saying every strategy is open: for tests that run strategies but are not about access."""
    return access_answer(slugs, mode="open")
