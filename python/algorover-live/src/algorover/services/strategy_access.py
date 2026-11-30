"""Agent redeem codes and per-strategy access (``redeem.code.*``, ``catalog.strategy.access``).

The Server owns codes, entitlements and the download gate; this service only forwards the
signed-in or anonymous request. Claiming is browser-only, so the model can never use a code.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from pathlib import Path
from typing import Any, Callable

from algorover_core.runtime_operations import OwnerFailure
from algorover.packages.entitlement import (
    EntitlementInvalid,
    StrategyEntitlement,
    entitlement_verdict,
    parse_entitlement,
)

from algorover.services.identity import IdentityService
from algorover.packages.installed import PackageError, access_slug, recorded_access_mode, strategy_directory

LOGGER = logging.getLogger("algorover.strategy_access")
# Codes that mean the Server answered about the account, not that it was unreachable.
_ACCOUNT_CODES = frozenset({"AUTH_REQUIRED", "INVALID_TOKEN", "INSUFFICIENT_SCOPE", "LOGIN_EXPIRED"})


def _current(item: dict[str, Any]) -> dict[str, Any]:
    """``item`` with ``entitled`` meaning the strategy may be used now. The Server's ``entitled`` is true
    for any active entitlement, lapsed or not, because clients from before redeem-code validity go by it;
    ``expired`` is what tells a lapsed one apart. Null (signed out) stays null."""
    entitled = item.get("entitled")
    return {**item, "entitled": entitled and item.get("expired") is not True} if isinstance(entitled, bool) else item


class StrategyAccessService:
    def __init__(self, identity: IdentityService, strategies_root: Callable[[], Path]) -> None:
        self.identity = identity
        self.strategies_root = strategies_root

    def resolve(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Preview a code: its strategy, agent and status; the viewer fields only when signed in.
        A universal code names no strategy, so its viewer has no entitlement to bring up to date."""
        from algorover.marketplace_client.account import redeem_resolve

        answer = redeem_resolve(str(arguments["code"]), authenticated=self.identity.authenticated())
        viewer = answer.get("viewer")
        return {**answer, "viewer": _current(viewer)} if isinstance(viewer, dict) else answer

    def claim(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Use a code for the signed-in account; the Server binds it and grants the strategy atomically.
        ``strategy_slug`` is the Invite-only strategy a universal code is spent on."""
        from algorover.marketplace_client.account import redeem_claim

        self.identity.require_account()
        strategy_slug = arguments.get("strategy_slug")
        return redeem_claim(str(arguments["code"]), str(arguments["idempotency_key"]),
                            str(strategy_slug) if strategy_slug else None)

    def access(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Access mode and entitlement for the strategies on one catalog page."""
        from algorover.marketplace_client.account import strategy_access

        answer = strategy_access([str(slug) for slug in arguments["slugs"]], authenticated=self.identity.authenticated())
        items = answer.get("items")
        if not isinstance(items, list):
            return answer
        return {**answer, "items": [_current(item) if isinstance(item, dict) else item for item in items]}

    # -- run entitlements (redeem-code expiry) -----------------------------------------------

    def entitlements(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Whether the account may run each installed strategy now (``strategy.entitlement.check``).
        The Host attaches them to deploy and resume commands and pushes them to engines whose
        instances run them. A strategy whose source can no longer be told (a custom copy whose package
        is gone) is left out, so one such instance does not stop the others being checked; the Host
        refuses to deploy or resume it. ``not_installed`` names the asked strategies whose package
        directory no longer exists (deleted or uninstalled), so that refusal can say so."""
        root = self.strategies_root()
        slugs: list[str] = []
        not_installed: list[str] = []
        for slug in dict.fromkeys(str(value) for value in arguments["strategy_slugs"]):
            if not strategy_directory(root, slug).is_dir():
                not_installed.append(slug)
            try:
                access_slug(root, slug)
            except PackageError:
                LOGGER.warning("strategy source unknown", extra={"event": "strategy.access.source_unknown",
                                                                 "params": {"strategy_slug": slug}})
                continue
            slugs.append(slug)
        return {"entitlements": self.entitlements_for(slugs) if slugs else [], "not_installed": not_installed}

    def require_runnable(self, strategy_slug: str) -> None:
        """Refuse a run of ``strategy_slug`` unless its entitlement allows it now (backtests)."""
        for item in self.entitlements_for([strategy_slug]):
            verdict = entitlement_verdict(parse_entitlement(item["entitlement"]), datetime.now(timezone.utc))
            if verdict is not None:
                raise OwnerFailure(verdict)

    def entitlements_for(self, strategy_slugs: list[str]) -> list[dict[str, Any]]:
        """``[{strategy_slug, entitlement}]``; a custom copy carries its source strategy's entitlement.

        A strategy installed as open runs without asking. Any other (redeem-code, or installed
        before its access mode was recorded) is asked about every time, and is refused when the
        Server cannot be reached: a redeem-code strategy never runs on an old answer."""
        root = self.strategies_root()
        try:
            mapping = {slug: access_slug(root, slug) for slug in dict.fromkeys(strategy_slugs)}
        except PackageError as error:
            raise OwnerFailure(error.code) from error
        known = {slug: StrategyEntitlement.open(slug) for slug in set(mapping.values())
                 if recorded_access_mode(root, slug) == "open"}
        asked = sorted(set(mapping.values()) - set(known))
        if asked:
            known.update(self._ask(asked))
        return [{"strategy_slug": slug, "entitlement": known[mapping[slug]].to_dict()} for slug in mapping]

    def _ask(self, slugs: list[str]) -> dict[str, StrategyEntitlement]:
        from algorover.marketplace_client.transport import MarketplaceRequestError
        from algorover.marketplace_client.account import strategy_access

        self.identity.require_account()
        try:
            answer = strategy_access(slugs, authenticated=True)
        except MarketplaceRequestError as error:
            if error.code in _ACCOUNT_CODES or (error.status is not None and 400 <= error.status < 500):
                raise
            LOGGER.warning("strategy access unavailable", extra={"event": "strategy.access.unavailable", "code": error.code})
            raise OwnerFailure("strategy_access_unavailable", retry_safe=True) from error
        items = {item.get("slug"): item for item in answer.get("items") or [] if isinstance(item, dict)}
        result: dict[str, StrategyEntitlement] = {}
        for slug in slugs:
            item = items.get(slug)
            if item is None or item.get("mode") not in {"open", "redeem_code"}:
                raise OwnerFailure("strategy_access_unavailable", retry_safe=True)
            try:
                result[slug] = parse_entitlement({
                    "slug": slug, "mode": item["mode"],
                    # The Server's ``expired`` uses its own clock; ``expires_at`` is shown for the engine's later checks.
                    "entitled": _current(item).get("entitled") is True,
                    "expires_at": item.get("expires_at") if item["mode"] == "redeem_code" else None,
                })
            except EntitlementInvalid as error:
                raise OwnerFailure("strategy_access_unavailable", retry_safe=True) from error
        return result
