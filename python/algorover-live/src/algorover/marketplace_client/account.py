"""What the Marketplace keeps for the signed-in account: redeem codes, strategy access and the installation history."""

from __future__ import annotations

import uuid
from typing import Any
from urllib.parse import quote
from algorover.identity import facade as auth
from algorover.marketplace_client import transport
from algorover.identity import pending_installations as identity_pending_installations


REDEEM_TIMEOUT_SECONDS = 15


def _optional_identity_post(path: str, payload: dict[str, Any], *, authenticated: bool) -> dict[str, Any]:
    """POST to a Server route that accepts an optional Bearer token: signed in, the answer includes the viewer."""
    if authenticated:
        # A read-only POST; the key only lets an expired access token refresh and replay once.
        return transport._json_object(transport._request(path, method="POST", payload=payload, structured_errors=True,
                                     timeout=REDEEM_TIMEOUT_SECONDS, idempotency_key=str(uuid.uuid4())))
    return transport._json_object(transport._guest_request(path, method="POST", payload=payload, structured_errors=True,
                                       timeout=REDEEM_TIMEOUT_SECONDS))


def redeem_resolve(code: str, *, authenticated: bool) -> dict[str, Any]:
    """Preview one agent redeem code without using it; the Server is the only code normalizer.
    ``accept_universal`` tells the Server this client can redeem a universal code (one bound to no
    strategy); without it the Server answers such a code with ``REDEEM_CODE_UPGRADE_REQUIRED``."""
    return _optional_identity_post("/api/live/redeem-codes/resolve", {"code": code, "accept_universal": True},
                                   authenticated=authenticated)


def redeem_claim(code: str, idempotency_key: str, strategy_slug: str | None = None) -> dict[str, Any]:
    """Bind the code to the signed-in account and grant its strategy; repeated calls return the same result.
    ``renew`` lets the code extend access this account already holds, valid or lapsed; without it the
    Server leaves the code unused. ``strategy_slug`` names the Invite-only strategy a universal code is
    spent on; a strategy code needs none."""
    payload: dict[str, Any] = {"code": code, "renew": True}
    if strategy_slug:
        payload["strategy_slug"] = strategy_slug
    return transport._json_object(transport._request("/api/account/redeem-codes/claim", method="POST", payload=payload,
                                 structured_errors=True, timeout=REDEEM_TIMEOUT_SECONDS,
                                 idempotency_key=idempotency_key))


def strategy_access(slugs: list[str], *, authenticated: bool) -> dict[str, Any]:
    """Access mode per strategy, and whether the signed-in account holds each (null when signed out)."""
    return _optional_identity_post("/api/live/strategy-access", {"slugs": slugs}, authenticated=authenticated)


def installation_history() -> dict[str, Any]:
    user_id, _ = transport._current_user()
    payload, _ = auth.authenticated_request("/api/account/installations")
    payload["pending_sync"] = identity_pending_installations.pending_installation_counts(user_id)
    payload["local_sync_issues"] = identity_pending_installations.pending_installation_issues(user_id)
    return payload


def clear_installation_history(strategy_slug: str) -> dict[str, Any]:
    user_id, _ = transport._current_user()
    payload, _ = auth.authenticated_request(f"/api/account/installations/{quote(strategy_slug, safe='')}", method="DELETE")
    identity_pending_installations.clear_pending_installations(user_id, strategy_slug)
    return payload
