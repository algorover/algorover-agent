"""The lookup cards (ADR 0023): the Marketplace leaderboard, the installed strategies, the metric glossary.

The leaderboard pages the catalog in the owner's order (``catalog.strategy.browse``, the Dashboard's
own read); it never re-ranks. On Live it also marks redeem-code strategies and can list only those
(or only the ones without a code); whether this account unlocked one is ``catalog.strategy.access``.
The installed list is the Dashboard's ``strategy.installed.view``.
The glossary has no owner: its words are the card's.
"""

from __future__ import annotations

import re

from algorover_runtime_host.application.views import Applied, ViewContext
from algorover_core.contracts.errors import ContractError, ViewParameterError

from .common import (
    ViewOwners,
    failure_code,
    is_number,
    items,
    mapping,
    number,
    numbers,
    output_of,
    require_choice,
    require_params,
    text,
)

LOCALES = ("en", "zh-CN", "zh-TW", "ko")
SORTS = ("return", "drawdown", "sharpe", "published")
ACCESS_MODES = ("redeem_code", "open")
PAGE_SIZE = 5
_SHA = re.compile(r"[0-9a-f]{64}")
GLOSSARY = (
    "return_pct", "annualized_return_pct", "max_drawdown_pct", "sharpe", "sortino", "profit_factor", "win_rate",
    "realized_pnl", "trades_per_30d", "median_holding_minutes", "max_consecutive_losses", "worst_trade_pct",
    "capacity_usd", "match_score", "order_fraction", "max_total_exposure_fraction", "max_equivalent_leverage",
    "leverage", "starting_balance", "fee_bps",
)


def _locale(params: dict[str, object]) -> str:
    return require_choice(params.get("locale", "en"), LOCALES, "locale")


def project_strategy(item: dict[str, object]) -> dict[str, object] | None:
    """One catalog card: the exact identity the Dashboard opens, and the owner's evidence."""
    slug, version, sha = item.get("slug"), item.get("version"), item.get("content_sha256")
    if not isinstance(slug, str) or not isinstance(version, str):
        return None
    from algorover_core.venue_catalog import dashboard_venues

    # Exchanges withheld from the Dashboard are not offered on a card either, whatever the package declares.
    venues = dashboard_venues(item.get("deployable_venues"))
    return {
        "slug": slug[:80], "version": version[:64],
        "content_sha256": sha if isinstance(sha, str) and _SHA.fullmatch(sha) else None,
        "name": text(item.get("name"), 200) or slug[:80], "summary": text(item.get("summary"), 300),
        "risk_profile": text(item.get("risk_profile"), 32),
        **numbers(item, ("return_pct", "annualized_return_pct", "max_drawdown_pct", "sharpe", "capacity_usd")),
        "backtest_start": text(item.get("backtest_start"), 32), "backtest_end": text(item.get("backtest_end"), 32),
        "venues": [venue[:32] for venue in venues if isinstance(venue, str)][:8],
    }


class LeaderboardView:
    """Params: optionally ``sort`` (return, drawdown, sharpe, published), ``query``, ``locale`` and, on Live,
    ``access`` (redeem_code or open) to list only strategies obtained that way."""

    name = "leaderboard"

    def __init__(self, owners: ViewOwners) -> None:
        self._owners = owners

    def initial_state(self, params: dict[str, object], context: ViewContext) -> dict[str, object]:
        require_params(params, set(), {"sort", "query", "locale", "access"})
        sort = require_choice(params.get("sort", "return"), SORTS, "sort")
        query = params.get("query", "")
        access = params.get("access")
        if not isinstance(query, str) or len(query) > 128:
            raise ViewParameterError("query", "query is text of at most 128 characters")
        if access is not None:
            require_choice(access, ACCESS_MODES, "access")
        return {"locale": _locale(params), "sort": sort, "query": query, "access": access, "page": 1, "total": None,
                "strategies": None, "unavailable": None, "refreshed_at": None}

    def status(self, state: dict[str, object], pending: bool) -> str:
        if pending:
            return "working"
        return "unavailable" if state.get("unavailable") else "ready"

    def refresh(self, state: dict[str, object], context: ViewContext) -> dict[str, object] | None:
        if state.get("strategies") is not None or state.get("unavailable"):
            return None
        return self._read(state, context)

    def apply(self, state: dict[str, object], action: str, payload: dict[str, object], context: ViewContext) -> Applied:
        if action == "page":
            page, sort = payload.get("page", state["page"]), payload.get("sort", state["sort"])
            if set(payload) - {"page", "sort"} or type(page) is not int or not 1 <= page <= 1000 or sort not in SORTS:
                raise ContractError("view_action_invalid", "page or order is invalid")
            total = state.get("total")
            if is_number(total) and sort == state["sort"] and page > max(1, -(-int(total) // PAGE_SIZE)):
                raise ContractError("view_action_invalid", "page is beyond the catalog")
            moved = {**state, "page": page if sort == state["sort"] else 1, "sort": sort}
            return Applied(moved, effect=lambda: self._read(moved, context))
        if action == "refresh" and not payload:
            return Applied(state, effect=lambda: self._read(state, context))
        raise ContractError("view_action_invalid", "action is not available for the leaderboard")

    def settle(self, state: dict[str, object], result: object, context: ViewContext) -> dict[str, object]:
        return result if isinstance(result, dict) else {**state, "unavailable": {"code": "owner_unavailable"}}

    def interrupted(self, state: dict[str, object]) -> dict[str, object]:
        return state

    def summary(self, view_id: str, state: dict[str, object], status: str) -> str:
        return ""

    def describe(self, state: dict[str, object], status: str) -> str:
        if status == "unavailable":
            return f"AlgoRover leaderboard is unavailable: {(state.get('unavailable') or {}).get('code')}."
        shown = "; ".join(f"{index}. {item['slug']}@{item['version']}{_access_note(item)}" for index, item in
                          enumerate(state.get("strategies") or [], (state["page"] - 1) * PAGE_SIZE + 1))
        scope = {"redeem_code": " of strategies that need a redeem code", "open": " of strategies without a redeem code"}
        return (f"AlgoRover leaderboard{scope.get(state.get('access'), '')} by {state['sort']}, page {state['page']} of "
                f"{state.get('total')} strategies (Marketplace order, not a recommendation): {shown or 'none'}.")

    def _read(self, state: dict[str, object], context: ViewContext) -> dict[str, object]:
        arguments: dict[str, object] = {"sort": state["sort"], "page": state["page"], "page_size": PAGE_SIZE, "locale": state["locale"]}
        if state["query"]:
            arguments["query"] = state["query"]
        # Every page names each strategy's access mode; a view made for one mode lists only it.
        arguments["access"] = state.get("access") or "all"
        outcome = self._owners.run(context.profile, "catalog.strategy.browse", arguments)
        output = output_of(outcome)
        if output is None:
            return {**state, "unavailable": {"code": failure_code(outcome)}, "refreshed_at": context.now}
        page = items(output.get("strategies"), PAGE_SIZE)
        strategies = [card for card in (project_strategy(item) for item in page) if card]
        strategies = self._with_access(context, page, strategies)
        return {**state, "strategies": strategies, "total": number(output.get("total")), "unavailable": None,
                "refreshed_at": context.now}

    def _with_access(self, context: ViewContext, page: list[dict[str, object]],
                     strategies: list[dict[str, object]]) -> list[dict[str, object]]:
        """The page's access modes, and for redeem-code ones whether this account unlocked them (None if unknown)."""
        modes = {item.get("slug"): item.get("access_mode") for item in page}
        locked = [card["slug"] for card in strategies if modes.get(card["slug"]) == "redeem_code"]
        entitled: dict[object, object] = {}
        if locked:
            # Signed out, or the lookup failed: the card says only that a code is needed.
            output = output_of(self._owners.run(context.profile, "catalog.strategy.access", {"slugs": locked})) or {}
            entitled = {item.get("slug"): item.get("entitled") for item in items(output.get("items"), PAGE_SIZE)}
        marked = []
        for card in strategies:
            mode = modes.get(card["slug"])
            if mode == "redeem_code":
                unlocked = entitled.get(card["slug"])
                card = {**card, "access_mode": mode, "entitled": unlocked if isinstance(unlocked, bool) else None}
            elif mode == "open":
                card = {**card, "access_mode": mode}
            marked.append(card)
        return marked


def _access_note(item: dict[str, object]) -> str:
    """How the model reads a strategy's access: whether it needs a code, and if this account unlocked it."""
    if item.get("access_mode") != "redeem_code":
        return ""
    unlocked = item.get("entitled")
    return " (redeem code, unlocked)" if unlocked is True else " (redeem code, locked)" if unlocked is False else " (redeem code)"


class InstalledView:
    """Params: optionally ``locale``. The strategies installed on this computer."""

    name = "installed"

    def __init__(self, owners: ViewOwners) -> None:
        self._owners = owners

    def initial_state(self, params: dict[str, object], context: ViewContext) -> dict[str, object]:
        require_params(params, set(), {"locale"})
        return {"locale": _locale(params), "strategies": None, "unavailable": None, "refreshed_at": None}

    def status(self, state: dict[str, object], pending: bool) -> str:
        if pending:
            return "working"
        return "unavailable" if state.get("unavailable") else "ready"

    def refresh(self, state: dict[str, object], context: ViewContext) -> dict[str, object] | None:
        if state.get("strategies") is not None or state.get("unavailable"):
            return None
        return self._read(state, context)

    def apply(self, state: dict[str, object], action: str, payload: dict[str, object], context: ViewContext) -> Applied:
        if action == "refresh" and not payload:
            return Applied(state, effect=lambda: self._read(state, context))
        raise ContractError("view_action_invalid", "action is not available for installed strategies")

    def settle(self, state: dict[str, object], result: object, context: ViewContext) -> dict[str, object]:
        return result if isinstance(result, dict) else {**state, "unavailable": {"code": "owner_unavailable"}}

    def interrupted(self, state: dict[str, object]) -> dict[str, object]:
        return state

    def summary(self, view_id: str, state: dict[str, object], status: str) -> str:
        return ""

    def describe(self, state: dict[str, object], status: str) -> str:
        if status == "unavailable":
            return f"AlgoRover installed strategies are unavailable: {(state.get('unavailable') or {}).get('code')}."
        shown = ", ".join(f"{item['slug']}@{item['version']}" for item in state.get("strategies") or [] if item.get("version"))
        return f"AlgoRover installed strategies: {shown or 'none'}."

    def _read(self, state: dict[str, object], context: ViewContext) -> dict[str, object]:
        outcome = self._owners.run(context.profile, "strategy.installed.view", {"locale": state["locale"]})
        output = output_of(outcome)
        if output is None:
            return {**state, "unavailable": {"code": failure_code(outcome)}, "refreshed_at": context.now}
        strategies = []
        for item in items(output.get("strategies"), 100):
            marker = mapping(item.get("marketplace"))
            custom = mapping(item.get("custom"))
            slug = marker.get("slug") if isinstance(marker.get("slug"), str) else item.get("slug")
            if not isinstance(slug, str):
                continue
            version = marker.get("version") if isinstance(marker.get("version"), str) else item.get("version")
            sha = marker.get("content_sha256")
            strategies.append({
                "slug": slug[:80], "version": version[:64] if isinstance(version, str) else None,
                "content_sha256": sha if isinstance(sha, str) and _SHA.fullmatch(sha) else None,
                "name": text(item.get("display_name"), 200) or text(item.get("name"), 200) or slug[:80],
                "summary": text(item.get("summary"), 300), "source": text(item.get("source"), 32),
                "risk_profile": text(item.get("risk_profile"), 32), "capacity_usd": number(item.get("capacity_usd")),
                "presets": [preset[:64] for preset in item.get("presets") or [] if isinstance(preset, str)][:8],
                "custom": {"id": text(custom.get("id"), 16), "revision": number(custom.get("revision")),
                           "label": text(custom.get("label"), 80)} if custom else None,
            })
        return {**state, "strategies": strategies[:30], "unavailable": None, "refreshed_at": context.now}


class GlossaryView:
    """Params: optionally ``metrics`` (names from the glossary) and ``locale``; no owner."""

    name = "glossary"

    def initial_state(self, params: dict[str, object], context: ViewContext) -> dict[str, object]:
        require_params(params, set(), {"metrics", "locale"})
        metrics = params.get("metrics", list(GLOSSARY))
        if not isinstance(metrics, list) or not metrics or len(metrics) > len(GLOSSARY):
            raise ViewParameterError("metrics", "metrics is a non-empty list of metric names", allowed=GLOSSARY)
        unknown = [item for item in metrics if item not in GLOSSARY]
        if unknown:
            raise ViewParameterError("metrics", "some metric names are not in the glossary", allowed=GLOSSARY, unknown=unknown)
        return {"locale": _locale(params), "metrics": list(dict.fromkeys(metrics))}

    def status(self, state: dict[str, object], pending: bool) -> str:
        return "ready"

    def apply(self, state: dict[str, object], action: str, payload: dict[str, object], context: ViewContext) -> Applied:
        raise ContractError("view_action_invalid", "the glossary has no actions")

    def settle(self, state: dict[str, object], result: object, context: ViewContext) -> dict[str, object]:
        return state

    def interrupted(self, state: dict[str, object]) -> dict[str, object]:
        return state

    def summary(self, view_id: str, state: dict[str, object], status: str) -> str:
        return ""

    def describe(self, state: dict[str, object], status: str) -> str:
        return f"AlgoRover metric glossary shown for: {', '.join(state['metrics'])}."
