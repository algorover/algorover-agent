"""Marketplace catalog reads: search, discover, strategy details, recommendations, funding opportunities and activities."""

from __future__ import annotations

import json
from typing import Any
from algorover.marketplace_client import transport


RISK_PROFILE_ALIASES = {
    "conservative": "conservative",
    "balanced": "balanced",
    "aggressive": "aggressive",
    "稳健": "conservative",
    "平衡": "balanced",
    "激进": "aggressive",
}


# Online catalog reads fail fast so the Runtime can return a bounded failure or
# lexical fallback before the Host request/resolver deadlines expire.
CATALOG_SEARCH_TIMEOUT_SECONDS = 2.0


# The Dashboard's catalog page has no peer deadline: each attempt may take a slow
# cross-border TLS handshake, and one that got no response at all is sent again.
CATALOG_BROWSE_TIMEOUT_SECONDS = 4.0


CATALOG_BROWSE_ATTEMPTS = 2


def _access_parameters(access: str | None, access_order: str | None) -> dict[str, str]:
    """The Live access view: present only when asked for, so other responses keep the server's plain shape."""
    if access not in {None, "all", "redeem_code", "open"}:
        raise ValueError("Invalid Marketplace access")
    if access_order not in {None, "redeem_code_first"} or (access_order is not None and access is None):
        raise ValueError("Invalid Marketplace access order")
    return {key: value for key, value in (("access", access), ("access_order", access_order)) if value is not None}


def search(*, query: str = "", asset: str = "", venue: str = "", category: str = "", data_type: str = "", risk_profile: str = "", min_capacity_usd: float | None = None, sort: str | None = None, locale: str = "", recommendable_only: bool = False, page: int = 1, page_size: int = 30,
           access: str | None = None, access_order: str | None = None,
           timeout: float = CATALOG_SEARCH_TIMEOUT_SECONDS, attempts: int = 1) -> dict[str, Any]:
    normalized_risk_profile = RISK_PROFILE_ALIASES.get(risk_profile.strip().lower(), risk_profile.strip().lower())
    if not isinstance(page, int) or isinstance(page, bool) or page < 1:
        raise ValueError("Marketplace page must be a positive integer")
    if not isinstance(page_size, int) or isinstance(page_size, bool) or page_size < 1 or page_size > 100:
        raise ValueError("Marketplace page size must be between 1 and 100")
    if sort not in {None, "relevance", "published", "return", "drawdown", "sharpe"}:
        raise ValueError("Invalid Marketplace sort")
    if type(recommendable_only) is not bool:
        raise ValueError("Marketplace recommendable_only must be a boolean")
    parameters = {"q": query, "asset": asset, "venue": venue, "category": category, "data_type": data_type, "risk_profile": normalized_risk_profile, "min_capacity_usd": "" if min_capacity_usd is None else str(min_capacity_usd), "locale": locale, "recommendable_only": "true" if recommendable_only else "false", "page": str(page), "page_size": str(page_size)}
    if sort is not None:
        parameters["sort"] = sort
    parameters.update(_access_parameters(access, access_order))
    payload = transport._read_catalog("/api/live/strategies", attempts, lambda: transport._request(
        "/api/live/strategies", parameters, structured_errors=True, timeout=timeout))
    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Marketplace returned an invalid response.") from exc


def guest_search(*, query: str = "", asset: str = "", venue: str = "", category: str = "", data_type: str = "", risk_profile: str = "", min_capacity_usd: float | None = None, sort: str | None = None, locale: str = "", recommendable_only: bool = False, page: int = 1, page_size: int = 30,
                 access: str | None = None, access_order: str | None = None,
                 timeout: float = CATALOG_SEARCH_TIMEOUT_SECONDS, attempts: int = 1) -> dict[str, Any]:
    normalized_risk_profile = RISK_PROFILE_ALIASES.get(risk_profile.strip().lower(), risk_profile.strip().lower())
    if not isinstance(page, int) or isinstance(page, bool) or page < 1:
        raise ValueError("Marketplace page must be a positive integer")
    if not isinstance(page_size, int) or isinstance(page_size, bool) or page_size < 1 or page_size > 100:
        raise ValueError("Marketplace page size must be between 1 and 100")
    if sort not in {None, "relevance", "published", "return", "drawdown", "sharpe"}:
        raise ValueError("Invalid Marketplace sort")
    if type(recommendable_only) is not bool:
        raise ValueError("Marketplace recommendable_only must be a boolean")
    parameters = {"q": query, "asset": asset, "venue": venue, "category": category, "data_type": data_type, "risk_profile": normalized_risk_profile, "min_capacity_usd": "" if min_capacity_usd is None else str(min_capacity_usd), "locale": locale, "recommendable_only": "true" if recommendable_only else "false", "page": str(page), "page_size": str(page_size)}
    if sort is not None:
        parameters["sort"] = sort
    parameters.update(_access_parameters(access, access_order))
    payload = transport._read_catalog("/api/live/guest/strategies", attempts, lambda: transport._guest_request(
        "/api/live/guest/strategies", parameters, structured_errors=True, timeout=timeout))
    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Marketplace returned an invalid response.") from exc


def discover(request: dict[str, Any]) -> dict[str, Any]:
    payload = transport._request(
        "/api/live/strategies/discover",
        method="POST",
        payload=_bounded_discover_request(request),
        structured_errors=True,
        timeout=CATALOG_SEARCH_TIMEOUT_SECONDS,
    )
    return _discover_response(payload)


def guest_discover(request: dict[str, Any]) -> dict[str, Any]:
    payload = transport._guest_request(
        "/api/live/guest/strategies/discover",
        method="POST",
        payload=_bounded_discover_request(request),
        structured_errors=True,
        timeout=CATALOG_SEARCH_TIMEOUT_SECONDS,
    )
    return _discover_response(payload)


def _bounded_discover_request(request: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(request, dict):
        raise ValueError("Marketplace discovery request must be an object")
    try:
        encoded = json.dumps(request, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("Marketplace discovery request must be JSON-compatible") from exc
    if len(encoded) > 32 * 1024:
        raise ValueError("Marketplace discovery request exceeds 32 KiB")
    return dict(request)


def _discover_response(payload: bytes) -> dict[str, Any]:
    try:
        result = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Marketplace returned an invalid discovery response.") from exc
    if not isinstance(result, dict) or result.get("contract_version") != "2.1":
        raise RuntimeError("Marketplace returned an invalid discovery response.")
    return result


def inspect(slug: str, version: str, *, locale: str = "") -> dict[str, Any]:
    payload = transport._request(f"/api/live/strategies/{slug}/{version}", {"locale": locale})
    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Marketplace returned an invalid response.") from exc


def guest_inspect(slug: str, version: str, *, locale: str = "") -> dict[str, Any]:
    payload = transport._guest_request(f"/api/live/guest/strategies/{slug}/{version}", {"locale": locale})
    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Marketplace returned an invalid response.") from exc


def recommend(questionnaire: dict[str, Any]) -> dict[str, Any]:
    """Return the server-ranked three-card recommendation for one V2 questionnaire."""
    payload = transport._request(
        "/api/live/recommendations", method="POST", payload=questionnaire, structured_errors=True,
    )
    try:
        result = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Marketplace returned an invalid response.") from exc
    if not isinstance(result, dict):
        raise RuntimeError("Marketplace returned an invalid response.")
    return result


def guest_recommend(questionnaire: dict[str, Any]) -> dict[str, Any]:
    """Return public Live recommendations without requiring an AlgoRover account."""
    payload = transport._guest_request(
        "/api/live/guest/recommendations", method="POST", payload=questionnaire, structured_errors=True,
    )
    try:
        result = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Marketplace returned an invalid response.") from exc
    if not isinstance(result, dict):
        raise RuntimeError("Marketplace returned an invalid response.")
    return result


# The chat tool waits for the answer inside one tool call, so it uses the page's bounded
# attempts: a slow cross-border handshake may pass on the second one.
FUNDING_TIMEOUT_SECONDS = 4.0


FUNDING_ATTEMPTS = 2


FUNDING_PATH = "/api/v1/funding-opportunities"


def funding_opportunities(*, sort: str, order: str, limit: int, asset: str | None = None,
                          exchange: str | None = None, direction: str | None = None,
                          min_open_interest_usd: float | None = None,
                          timeout: float = FUNDING_TIMEOUT_SECONDS, attempts: int = FUNDING_ATTEMPTS) -> dict[str, Any]:
    """The Server's public funding opportunities, filtered and cut to ``limit`` by the Server.

    Anonymous: the endpoint needs no account. The whole list is about 2 MB, so a limit is always sent.
    """
    parameters = {"sort": sort, "order": order, "limit": str(limit), "asset": asset or "",
                  "exchange": exchange or "", "direction": direction or ""}
    if min_open_interest_usd is not None:
        # The Server accepts plain decimals only (no exponent), with at most 8 decimal places.
        parameters["minOpenInterestUsd"] = f"{min_open_interest_usd:.8f}".rstrip("0").rstrip(".")
    payload = transport._read_catalog(FUNDING_PATH, attempts, lambda: transport._guest_request(
        FUNDING_PATH, parameters, structured_errors=True, timeout=timeout))
    try:
        value = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Marketplace returned an invalid response.") from exc
    if not isinstance(value, dict):
        raise RuntimeError("Marketplace returned an invalid response.")
    return value


def volatility(asset: str) -> dict[str, Any]:
    if asset not in ("BTC", "ETH"):
        raise ValueError("Unsupported volatility asset.")
    path = f"/api/v1/volatility/assets/{asset}"
    payload = transport._guest_request(path, {"days": "3"}, structured_errors=True, timeout=4)
    body = json.loads(payload)
    data = body["data"]
    if body["quality"]["status"] != "fresh" or data["asset"] != asset:
        raise ValueError("Volatility snapshot is unavailable.")
    return {key: data[key] for key in
            ("asset", "ts", "thresholds", "forecast", "headline", "advice", "p_hi", "now")}


# The sidebar asks for the activities on its own, beside the page's first reads: one short attempt,
# and a failed read only means no activity card this time.
ACTIVITIES_TIMEOUT_SECONDS = 4.0


ACTIVITIES_PATH = "/api/v1/activities"


def activities(*, timeout: float = ACTIVITIES_TIMEOUT_SECONDS) -> dict[str, Any]:
    """The activities the Server currently publishes. Anonymous: the endpoint needs no account."""
    payload = transport._read_catalog(ACTIVITIES_PATH, 1, lambda: transport._guest_request(
        ACTIVITIES_PATH, {}, structured_errors=True, timeout=timeout))
    try:
        value = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Marketplace returned an invalid response.") from exc
    if not isinstance(value, dict):
        raise RuntimeError("Marketplace returned an invalid response.")
    return value
