"""Marketplace catalog: discover, search, inspect and recommend strategies.

Signed-in users query with their session; everyone else uses the guest endpoints.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from algorover_core.venue_catalog import CATALOG, dashboard_venues, named_venue, shown_on_dashboard
from algorover_core.venue_catalog import without_conversation_hidden_venues

from algorover.services.identity import IdentityService
from algorover.marketplace_client import catalog as marketplace_client_catalog
from algorover.packages import listing


class CatalogService:
    def __init__(self, identity: IdentityService, *,
                 search_owner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
                 discover_owner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
                 inspect_owner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
                 recommend_owner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
                 strategies_root: Callable[[], Path] | None = None) -> None:
        self.identity = identity
        # Where the account's strategies are installed: what a page or detail answer says about an
        # installed version is remembered there (``packages.listing``).
        self._strategies_root = strategies_root
        self._search = search_owner or self._marketplace_search
        self._discover = discover_owner or self._marketplace_discover
        self._inspect = inspect_owner or self._marketplace_inspect
        self._recommend = recommend_owner or self._marketplace_recommend

    def discover(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """``catalog.strategy.discover``; an exchange filter the catalog cannot answer is left out and reported.

        See ``selectable_venue``: the Server would match the filter against declared exchanges only and
        answer "none" for an exchange nearly every strategy can be set up on.
        """
        request, relaxed = _without_selectable_venue_filter(arguments)
        result = self._discover(request)
        return _with_relaxed_venue_note(result, relaxed, str(arguments.get("locale", ""))) if relaxed else result

    def search(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"strategies": _public_strategies(self._search(arguments))}

    def volatility(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return marketplace_client_catalog.volatility(arguments["asset"])

    def browse(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """One page of the catalog with totals and display text, for the browser (``catalog.strategy.browse``)."""
        owner = marketplace_client_catalog.search if self.identity.authenticated() else marketplace_client_catalog.guest_search
        capacity = arguments.get("min_capacity_usd")
        query = str(arguments.get("query", ""))
        page = owner(query=query, venue=_declared_venue_filter(arguments.get("venue", "")),
                     risk_profile=str(arguments.get("risk_profile", "")),
                     min_capacity_usd=float(capacity) if capacity is not None else None, sort=arguments.get("sort"),
                     locale=str(arguments.get("locale", "")), page=int(arguments.get("page", 1)),
                     page_size=int(arguments.get("page_size", 30)), access=arguments.get("access"),
                     access_order=arguments.get("access_order"),
                     timeout=marketplace_client_catalog.CATALOG_BROWSE_TIMEOUT_SECONDS, attempts=marketplace_client_catalog.CATALOG_BROWSE_ATTEMPTS)
        self._remember(page.get("strategies") if isinstance(page, dict) else None,
                       str(arguments.get("locale", "")), ("name", "summary"))
        page = without_hidden_venues(page)
        # The search words are an exchange name: the page tells the user what such a search can and cannot find.
        named = selectable_venue(query)
        return {**page, "query_venue": named} if named is not None and isinstance(page, dict) else page

    def inspect(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """``catalog.strategy.inspect``: the server owner's MCP shape, ``{strategy}``.

        The answer is read in a conversation, so its compatibility evidence leaves out the exchanges
        that are not to be named there (``venue_catalog.WITHHELD``).
        """
        detail = self._inspect({"slug": arguments["slug"], "version": arguments["version"]})
        return {"strategy": without_conversation_hidden_venues(_public_strategy(_strategy_of(detail)))}

    def detail(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """``catalog.strategy.detail``: the same version with display text in ``locale``, for the browser."""
        detail = self._inspect({"slug": arguments["slug"], "version": arguments["version"],
                                "locale": str(arguments.get("locale", ""))})
        self._remember([_strategy_of(detail)], str(arguments.get("locale", "")), listing.FIELDS)
        return without_hidden_venues({"strategy": _strategy_of(detail)})

    def _remember(self, strategies: Any, locale: str, fields: tuple[str, ...]) -> None:
        """Record the Marketplace's text of the listed strategies that are installed here, so an
        installed strategy is named as the Marketplace names it. A list page shortens the
        description, so it passes ``fields`` without it."""
        if self._strategies_root is None or not isinstance(strategies, list):
            return
        try:
            root = self._strategies_root()
        except Exception:  # noqa: BLE001 - no account directory yet: nothing is installed
            return
        for strategy in strategies:
            listing.record(root, strategy, locale, fields=fields)

    def recommend(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._recommend(arguments)

    def _marketplace_search(self, arguments: dict[str, Any]) -> dict[str, Any]:
        owner = marketplace_client_catalog.search if self.identity.authenticated() else marketplace_client_catalog.guest_search
        return owner(
            query=str(arguments.get("query", "")), asset=str(arguments.get("asset", "")),
            venue=_declared_venue_filter(arguments.get("venue", "")), category=str(arguments.get("category", "")),
            data_type=str(arguments.get("data_type", "")), risk_profile=str(arguments.get("risk_profile", "")),
            min_capacity_usd=arguments.get("min_capacity_usd"), sort=arguments.get("sort"),
            locale=str(arguments["locale"]), recommendable_only=bool(arguments["recommendable_only"]),
            page_size=int(arguments["limit"]),
        )

    def _marketplace_discover(self, arguments: dict[str, Any]) -> dict[str, Any]:
        owner = marketplace_client_catalog.discover if self.identity.authenticated() else marketplace_client_catalog.guest_discover
        return owner(dict(arguments))

    def _marketplace_inspect(self, arguments: dict[str, Any]) -> dict[str, Any]:
        owner = marketplace_client_catalog.inspect if self.identity.authenticated() else marketplace_client_catalog.guest_inspect
        return owner(str(arguments["slug"]), str(arguments["version"]), locale=str(arguments.get("locale", "")))

    def _marketplace_recommend(self, arguments: dict[str, Any]) -> dict[str, Any]:
        owner = marketplace_client_catalog.recommend if self.identity.authenticated() else marketplace_client_catalog.guest_recommend
        return owner(dict(arguments))


# One entry of ``relaxed_filters`` (at most 128 characters), in the language of the request.
_RELAXED_VENUE_NOTE = {
    "en": "Not filtered by {venues}: after install, choose any exchange that lists the strategy's market.",
    "zh-CN": "未按 {venues} 筛选：安装后可在策略配置页选择已上线该品种的交易所。",
    "zh-TW": "未依 {venues} 篩選：安裝後可在策略設定頁選擇已上線該品種的交易所。",
    "ko": "{venues} 필터는 적용하지 않았습니다. 설치 후 해당 종목이 상장된 거래소를 선택할 수 있습니다.",
}
_NOTE_LIMIT = 128
_RELAXED_LIMIT = 16


def selectable_venue(value: Any) -> str | None:
    """The catalog id of the crypto exchange ``value`` names, when presets are derived onto it.

    A preset is rewritten for these exchanges on the user's machine (ADR 0024), so the exchanges a
    package declares, which are all the Server catalog indexes, do not say which strategies can run
    there. ``None`` for anything else: a broker (only a broker benchmark runs on one), an exchange
    withheld from the Dashboard, or text that is not exactly one exchange name.
    """
    if not isinstance(value, str):
        return None
    name = named_venue(value)
    profile = CATALOG.get(name) if name else None
    if profile is None or profile.asset_class != "crypto" or not shown_on_dashboard(profile.venue):
        return None
    return profile.venue


def _declared_venue_filter(value: Any) -> str:
    """The ``venue`` filter to send: empty for an exchange the declared-exchange index cannot answer for."""
    venue = str(value or "")
    return "" if selectable_venue(venue) is not None else venue


def _without_selectable_venue_filter(arguments: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Discover arguments without ``filters.venue`` when it names a selectable exchange, and those exchanges.

    The filter matches any of its exchanges, so one selectable exchange makes the whole filter one the
    catalog cannot answer; the remaining filters are sent unchanged.
    """
    filters = arguments.get("filters")
    venues = filters.get("venue") if isinstance(filters, dict) else None
    if not isinstance(venues, list):
        return arguments, []
    relaxed = list(dict.fromkeys(name for name in map(selectable_venue, venues) if name is not None))
    if not relaxed:
        return arguments, []
    request = {key: value for key, value in arguments.items() if key != "filters"}
    remaining = {key: value for key, value in filters.items() if key != "venue"}
    if remaining:
        request["filters"] = remaining
    return request, relaxed


def _with_relaxed_venue_note(result: Any, venues: list[str], locale: str) -> Any:
    """The discover result with one ``relaxed_filters`` entry naming the exchanges that were not filtered by."""
    notes = result.get("relaxed_filters") if isinstance(result, dict) else None
    if not isinstance(notes, list) or len(notes) >= _RELAXED_LIMIT:
        return result
    template = _RELAXED_VENUE_NOTE.get(locale, _RELAXED_VENUE_NOTE["en"])
    for count in range(len(venues), 0, -1):
        names = ", ".join(venues[:count]) + ("" if count == len(venues) else ", …")
        note = template.format(venues=names)
        if len(note) <= _NOTE_LIMIT:
            return {**result, "relaxed_filters": [*notes, note]}
    return result


def without_hidden_venues(payload: dict[str, Any]) -> dict[str, Any]:
    """The browser payload with Dashboard-hidden exchanges removed from every ``deployable_venues``.

    Published packages still declare those exchanges (the server catalog is the publisher's claim, not
    the Dashboard's offer); the MCP ``search``/``inspect`` shapes keep the server's ``deployable_venues``.
    """
    if not isinstance(payload, dict):
        return payload
    result = dict(payload)
    items = result.get("strategies")
    if isinstance(items, list):
        result["strategies"] = [_item_without_hidden_venues(item) for item in items]
    if isinstance(result.get("strategy"), dict):
        result["strategy"] = _item_without_hidden_venues(result["strategy"])
    return result


def _item_without_hidden_venues(item: Any) -> Any:
    if not isinstance(item, dict) or "deployable_venues" not in item:
        return item
    return {**item, "deployable_venues": dashboard_venues(item.get("deployable_venues"))}


def _strategy_of(result: dict[str, Any]) -> dict[str, Any]:
    """The strategy of a detail response (the server wraps it with the requested and resolved locale)."""
    strategy = result.get("strategy") if isinstance(result, dict) else None
    if not isinstance(strategy, dict):
        raise ValueError("Marketplace strategy response is invalid")
    return strategy


def _public_strategy(strategy: dict[str, Any]) -> dict[str, Any]:
    """Without the server's UI localization helper, which the MCP inspect contract does not carry."""
    return {key: value for key, value in strategy.items() if key != "content_locale"}


def _public_strategies(result: dict[str, Any]) -> list[dict[str, Any]]:
    strategies = result.get("strategies") if isinstance(result, dict) else None
    if not isinstance(strategies, list) or any(not isinstance(item, dict) for item in strategies):
        raise ValueError("Marketplace strategies response is invalid")
    # Server catalog responses include UI localization helpers which are not part of
    # the stable MCP/peer contract. Keep that boundary exact before Host validation.
    return [
        {key: value for key, value in item.items() if key not in {"content_locale", "description"}}
        for item in strategies
    ]
