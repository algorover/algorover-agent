"""The Dashboard's sign-in flow: email code, Google, referral, and saving the tokens the Server issues."""

from __future__ import annotations

import time
from typing import Any, Callable, TypeVar
from urllib.parse import urlencode
import webbrowser
import uuid
from algorover.platform.config import marketplace_origin
from algorover.platform.paths import activate_account
from algorover.identity.errors import AuthError, failure_summary, is_transient, log_extra
from algorover.identity import dashboard_login, google_browser
from algorover.identity import facade
from algorover.identity import token_files


T = TypeVar("T")


def _dashboard_flow(login_id: str) -> dict[str, Any]:
    return dashboard_login.flow(login_id)


def dashboard_login_cancel(login_id: str) -> dict[str, bool]:
    # Close locally before the network call so a late confirmation cannot save tokens.
    with dashboard_login.FLOW_LOCK:
        flow = dashboard_login.FLOWS.pop(login_id, None)
    if flow:
        facade._request("/api/auth/dashboard/cancel", method="POST", payload={"flow_token": flow["flow_token"], "csrf_token": flow["csrf_token"]})
    return {"canceled": True}


def dashboard_login_start() -> dict[str, Any]:
    with dashboard_login.START_LOCK:
        with dashboard_login.FLOW_LOCK:
            previous_flows = list(dashboard_login.FLOWS.values())
            dashboard_login.FLOWS.clear()
        for previous in previous_flows:
            try:
                facade._request("/api/auth/dashboard/cancel", method="POST", payload={"flow_token": previous["flow_token"], "csrf_token": previous["csrf_token"]})
            except AuthError as exc:
                if exc.code != "HTTP_404": raise
        try:
            remote, _ = facade._request("/api/auth/dashboard/start", method="POST", payload={})
        except AuthError as exc:
            if exc.status == 404:
                raise AuthError("SERVER_UPDATE_REQUIRED", status=503) from exc
            raise
        required = ("flow_token", "csrf_token")
        if any(not isinstance(remote.get(key), str) or not remote[key] for key in required):
            raise AuthError("PROTOCOL_ERROR")
        expires_in = remote.get("expires_in")
        if not isinstance(expires_in, int) or expires_in <= 0:
            raise AuthError("PROTOCOL_ERROR")
        login_id = uuid.uuid4().hex
        now = time.time()
        with dashboard_login.FLOW_LOCK:
            dashboard_login.FLOWS[login_id] = {
                **{key: remote[key] for key in required},
                "expires_at": now + expires_in,
            }
        return {"login_id": login_id, "expires_in": expires_in}


def dashboard_email_request(login_id: str, email: str) -> dict[str, Any]:
    flow = _dashboard_flow(login_id)
    payload = {"flow_token": flow["flow_token"], "csrf_token": flow["csrf_token"], "email": email}
    result, _ = facade._request("/api/auth/dashboard/email/request", method="POST", payload=payload)
    return {"accepted": result.get("accepted") is True}


def dashboard_referral_set(login_id: str, referral_code: str, locale: str | None = None) -> dict[str, bool]:
    """Bind an invite code to the open flow ("" clears it). The Server applies it only when the flow
    registers a new account, and words the invitee's reward email in ``locale``."""
    flow = _dashboard_flow(login_id)
    payload = {"flow_token": flow["flow_token"], "csrf_token": flow["csrf_token"], "referral_code": referral_code}
    if locale:
        payload["locale"] = locale
    try:
        result, _ = facade._request("/api/auth/dashboard/referral", method="POST", payload=payload)
    except AuthError as exc:
        # A Server from before invite codes has no such route; an unknown code is a 404 that names itself.
        if exc.status == 404 and exc.code != "REFERRAL_CODE_INVALID":
            raise AuthError("REFERRAL_UNAVAILABLE", status=404, request_id=exc.request_id) from exc
        raise
    return {"accepted": result.get("accepted") is True}


def account_referral(locale: str | None = None) -> dict[str, Any]:
    """The signed-in account's invite code, invited count and reward codes (``GET /api/account/referral``).
    ``locale`` is remembered by the Server for the inviter's reward emails."""
    path = "/api/account/referral" + (f"?{urlencode({'locale': locale})}" if locale else "")
    try:
        answer, _ = facade.authenticated_request(path)
    except AuthError as exc:
        if exc.status == 404:  # a Server from before invite codes
            raise AuthError("REFERRAL_UNAVAILABLE", status=404, request_id=exc.request_id) from exc
        raise
    return answer


def dashboard_email_resend(login_id: str) -> dict[str, Any]:
    flow = _dashboard_flow(login_id)
    result, _ = facade._request("/api/auth/dashboard/email/resend", method="POST", payload={
        "flow_token": flow["flow_token"], "csrf_token": flow["csrf_token"],
    })
    return {"accepted": result.get("accepted") is True, "restart_required": result.get("restart_required") is True}


def _save_dashboard_tokens(login_id: str, tokens: dict[str, Any]) -> dict[str, Any]:
    if (any(not isinstance(tokens.get(key), str) or not tokens[key] for key in ("access_token", "refresh_token", "session_expires_at"))
            or type(tokens.get("expires_in")) is not int or tokens["expires_in"] <= 0):
        _revoke_late_login(tokens)
        with dashboard_login.FLOW_LOCK:
            dashboard_login.FLOWS.pop(login_id, None)
        raise AuthError("PROTOCOL_ERROR")
    try:
        profile = _new_login_profile(str(tokens["access_token"]))
    except AuthError:
        _revoke_late_login(tokens)
        with dashboard_login.FLOW_LOCK:
            dashboard_login.FLOWS.pop(login_id, None)
        raise
    candidate = profile.get("user")
    user = candidate if isinstance(candidate, dict) else None
    if user and isinstance(user.get("id"), int):
        user = {**user, "id": str(user["id"])}
    if not user or not isinstance(user.get("id"), str) or not user["id"]:
        _revoke_late_login(tokens)
        with dashboard_login.FLOW_LOCK:
            dashboard_login.FLOWS.pop(login_id, None)
        raise AuthError("PROTOCOL_ERROR")
    try:
        path, _ = token_files._paths()
        with token_files._credential_lock(), dashboard_login.FLOW_LOCK:
            _dashboard_flow(login_id)
            previous = token_files._read_metadata_unlocked()
            if previous:
                previous_user = previous.get("user")
                previous_user_id = previous_user.get("id") if isinstance(previous_user, dict) else None
                if isinstance(previous_user_id, int):
                    previous_user_id = str(previous_user_id)
                if previous_user_id != user["id"]:
                    raise AuthError("ACCOUNT_SWITCH_REQUIRES_LOGOUT", status=409)
            token_files._save_unlocked(path, tokens, user, login_id=login_id)
            activate_account(user["id"], marketplace_origin())
            dashboard_login.FLOWS.pop(login_id, None)
    except (AuthError, OSError) as exc:
        _revoke_late_login(tokens)
        with dashboard_login.FLOW_LOCK:
            dashboard_login.FLOWS.pop(login_id, None)
        if isinstance(exc, OSError):
            raise token_files._credential_store_error("dashboard_save", exc) from exc
        raise
    return {"authenticated": True, "user": user}


def _ask_again(call: Callable[[], T], *, event: str) -> T:
    """A Marketplace call answered the same way when repeated; a lost answer is asked again."""
    for attempt, delay in enumerate((1, 2), start=1):
        try:
            return call()
        except AuthError as exc:
            if not is_transient(exc):
                raise
            token_files.LOGGER.warning("marketplace answer lost, asking again (attempt %s): %s", attempt, failure_summary(exc),
                           extra=log_extra(event, exc, result="retry", attempt=attempt))
        time.sleep(delay)
    return call()


def _new_login_profile(access_token: str) -> dict[str, Any]:
    """The account of freshly issued tokens."""
    return _ask_again(lambda: facade._request("/api/me", token=access_token)[0], event="auth.login.profile_retry")


def dashboard_email_confirm(login_id: str, code: str) -> dict[str, Any]:
    flow = _dashboard_flow(login_id)
    payload = {"flow_token": flow["flow_token"], "csrf_token": flow["csrf_token"], "code": code}
    # The Marketplace answers a repeated confirmation of the same flow with the same tokens
    # for a short while, so a confirmation whose answer was lost is sent again.
    tokens = _ask_again(lambda: facade._request("/api/auth/dashboard/email/confirm", method="POST", payload=payload)[0],
                        event="auth.login.email_confirm_retry")
    return _save_dashboard_tokens(login_id, tokens)


def dashboard_google_open(login_id: str, *, renew: bool = False) -> dict[str, Any]:
    with dashboard_login.START_LOCK:
        return google_browser.open_login(login_id, origin=marketplace_origin(), request=facade._request,
                                         save=_save_dashboard_tokens, open_browser=webbrowser.open, renew=renew)


def dashboard_google_status(login_id: str) -> dict[str, str]:
    with dashboard_login.FLOW_LOCK:
        flow = dashboard_login.FLOWS.get(login_id)
        if flow:
            if float(flow.get("expires_at", 0)) <= time.time():
                return {"status": "expired", "error": "LOGIN_EXPIRED"}
            status = {"status": str(flow.get("google_status", "pending")),
                      "error": str(flow.get("google_error", ""))}
            if flow.get("google_link"):
                status["link_opened"] = flow.get("google_link_opened") is True
            return status
    with token_files._credential_lock():
        saved = token_files._read_metadata_unlocked()
    return {"status": "authenticated" if saved and saved.get("login_id") == login_id else "expired"}


def _revoke_late_login(tokens: dict[str, Any]) -> None:
    refresh = tokens.get("refresh_token")
    if isinstance(refresh, str) and refresh:
        try:
            facade._request("/api/auth/logout", method="POST", payload={"refresh_token": refresh})
        except AuthError:
            pass
