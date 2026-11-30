"""Orchestration for the Live Identity components."""

from __future__ import annotations

import base64
import os
import time
from typing import Any
from urllib.request import HTTPRedirectHandler, Request, build_opener
from algorover.platform.config import marketplace_origin
from algorover.platform.paths import activate_account, deactivate_account
from algorover.identity import client as identity_client
from algorover.identity.errors import AuthError, failure_summary, is_transient, log_extra
from algorover.identity import installation_outbox
from algorover.identity import dashboard_login
from algorover.identity import session as identity_session
from algorover.identity import pending_installations
from algorover.identity import token_files


MAX_AUTH_RESPONSE_BYTES = 1024 * 1024


MAX_AUTH_ERROR_BYTES = 16 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


_SAFE_OPENER = build_opener(_NoRedirect)


def urlopen(request: Request, *, timeout: int):  # test seam; deliberately rejects redirects
    return _SAFE_OPENER.open(request, timeout=timeout)


def sync_pending_installations(*, token: str, user_id: str) -> None:
    installation_outbox.sync(
        token=token,
        user_id=user_id,
        lock=token_files._credential_lock,
        read_items=pending_installations._read_pending_unlocked,
        write_items=pending_installations._write_pending_unlocked,
        request=_request,
        read_credentials=_read_credentials_for_outbox,
        refresh_credentials=_refresh_credentials_for_outbox,
    )


def _read_credentials_for_outbox() -> dict[str, Any] | None:
    with token_files._credential_lock():
        return token_files._read_unlocked()


def _refresh_credentials_for_outbox(credentials: dict[str, Any]) -> dict[str, Any]:
    with token_files._credential_lock():
        return _refresh_unlocked(token_files._read_unlocked() or credentials)


def save_credentials(tokens: dict[str, Any], user: dict[str, Any] | None = None) -> None:
    path, _ = token_files._paths()
    with token_files._credential_lock():
        token_files._save_unlocked(path, tokens, user)
    if isinstance(user, dict) and isinstance(user.get("id"), str):
        activate_account(user["id"], marketplace_origin())


def clear_credentials() -> None:
    path, _ = token_files._paths()
    with token_files._credential_lock():
        token_files._validate_file(path)
        token_files._clear_unlocked(path)
    deactivate_account()


def logout(*, all_devices: bool = False, local_only: bool = False) -> dict[str, Any]:
    """Revoke remote credentials before clearing local state.

    A remote failure deliberately leaves local credentials intact so the user can
    retry or explicitly choose local-only cleanup.
    """
    if local_only:
        clear_credentials()
        with dashboard_login.FLOW_LOCK:
            dashboard_login.FLOWS.clear()
        return {
            "logged_out": True,
            "local_only": True,
            "warning": "Remote tokens may still be valid.",
        }
    path, _ = token_files._paths()
    with token_files._credential_lock():
        credentials = token_files._read_unlocked()
        if not credentials:
            deactivate_account()
            with dashboard_login.FLOW_LOCK:
                dashboard_login.FLOWS.clear()
            result = {"logged_out": True, "all": all_devices}
            return result
        if all_devices:
            token = credentials.get("access_token")
            if not isinstance(token, str) or float(credentials.get("access_expires_at", 0)) <= time.time():
                token = str(_refresh_unlocked(credentials)["access_token"])
            _request("/api/auth/logout-all", method="POST", token=token)
        else:
            refresh = credentials.get("refresh_token")
            if not isinstance(refresh, str) or not refresh:
                raise AuthError("CREDENTIALS_INVALID")
            _request("/api/auth/logout", method="POST", payload={"refresh_token": refresh})
        token_files._clear_unlocked(path)
    deactivate_account()
    with dashboard_login.FLOW_LOCK:
        dashboard_login.FLOWS.clear()
    result = {"logged_out": True, "all": all_devices}
    return result


def _request(path: str, *, method: str = "GET", payload: dict[str, Any] | None = None, token: str | None = None,
             idempotency_key: str | None = None, timeout: int = 20) -> tuple[dict[str, Any], dict[str, str]]:
    return identity_client.request(
        marketplace_origin(),
        path,
        urlopen=urlopen,
        method=method,
        payload=payload,
        token=token,
        idempotency_key=idempotency_key,
        timeout=timeout,
        max_response_bytes=MAX_AUTH_RESPONSE_BYTES,
        max_error_bytes=MAX_AUTH_ERROR_BYTES,
    )


def _refresh_unlocked(credentials: dict[str, Any]) -> dict[str, Any]:
    refresh = credentials.get("refresh_token")
    if not isinstance(refresh, str) or not refresh:
        raise AuthError("CREDENTIALS_INVALID")
    tokens, _ = _request("/api/auth/token/refresh", method="POST", payload={"refresh_token": refresh})
    path, _ = token_files._paths()
    token_files._save_unlocked(path, tokens, credentials.get("user"))
    return tokens


def refresh_access_token() -> str:
    path, _ = token_files._paths()
    with token_files._credential_lock():
        credentials = token_files._read_unlocked()
        if not credentials:
            raise AuthError("AUTH_REQUIRED")
        try:
            tokens = _refresh_unlocked(credentials)
        except AuthError as exc:
            if exc.code in {"invalid_grant", "INVALID_TOKEN", "ACCOUNT_DISABLED", "CREDENTIALS_INVALID", "INVALID_REFRESH_TOKEN"}:
                token_files._clear_unlocked(path)
            raise
        return str(tokens["access_token"])


def authenticated_request(path: str, *, method: str = "GET", payload: dict[str, Any] | None = None,
                          idempotency_key: str | None = None, timeout: int = 20) -> tuple[dict[str, Any], dict[str, str]]:
    return identity_session.authenticated_request(
        path,
        method=method,
        payload=payload,
        idempotency_key=idempotency_key,
        timeout=timeout,
        access_token=access_token,
        refresh_access_token=refresh_access_token,
        request=_request,
    )


def skip_auth_enabled() -> bool:
    """Return True when local research may bypass Marketplace login.

    Set ``ALGOROVER_SKIP_AUTH=1`` (also accepts ``true`` / ``yes`` / ``on``) to skip
    product authentication for CLI commands such as ``backtest`` and ``data``.
    This does not grant Marketplace install or remote admin privileges.
    """
    value = os.environ.get("ALGOROVER_SKIP_AUTH", "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def authorize_backtest() -> None:
    """Authorize a backtest with an explicit admin token or the normal user session."""
    if skip_auth_enabled():
        return
    if "SUPER_ADMIN_TOKEN" not in os.environ:
        access_token(interactive=True)
        return
    token = os.environ.get("SUPER_ADMIN_TOKEN", "")
    try:
        decoded = base64.b64decode(token, validate=True)
    except (ValueError, TypeError) as exc:
        raise AuthError("ADMIN_TOKEN_INVALID") from exc
    if base64.b64encode(decoded).decode() != token or len(decoded) < 32:
        raise AuthError("ADMIN_TOKEN_INVALID")
    try:
        result, _ = _request("/api/admin/auth/check", token=token)
    except AuthError as exc:
        if exc.status in {401, 403}:
            raise AuthError("ADMIN_TOKEN_INVALID", status=exc.status) from exc
        raise
    if result != {"authenticated": True, "actor": "marketplace_admin"}:
        raise AuthError("ADMIN_AUTH_INVALID")


def status(
    *,
    validate_remote: bool = False,
    maintain_installations: bool = True,
) -> dict[str, Any]:
    try:
        path, _ = token_files._paths()
        with token_files._credential_lock():
            credentials = token_files._read_unlocked()
            if not credentials:
                deactivate_account()
                return {"authenticated": False, "reason": "NO_CREDENTIALS"}
            if float(credentials.get("access_expires_at", 0)) <= time.time():
                try:
                    _refresh_unlocked(credentials)
                    credentials = token_files._read_unlocked() or {}
                except AuthError as exc:
                    if is_transient(exc):
                        return _status_unavailable(credentials, exc)
                    if str(exc) in {"invalid_grant", "INVALID_TOKEN", "ACCOUNT_DISABLED", "CREDENTIALS_INVALID", "INVALID_REFRESH_TOKEN"}:
                        token_files._clear_unlocked(path)
                    reason = {
                        "ACCOUNT_DISABLED": "ACCOUNT_DISABLED",
                        "AUTH_SERVICE_UNAVAILABLE": "AUTH_SERVICE_UNAVAILABLE",
                        "CREDENTIAL_STORE_ERROR": "CREDENTIAL_STORE_ERROR",
                        "CREDENTIALS_INVALID": "CREDENTIALS_INVALID",
                    }.get(str(exc), "REFRESH_REJECTED")
                    deactivate_account()
                    return {"authenticated": False, "reason": reason}
            user = credentials.get("user")
            user_missing = not isinstance(user, dict) or not isinstance(user.get("id"), str) or not user["id"]
            if validate_remote or user_missing:
                try:
                    profile, _ = _request("/api/me", token=str(credentials["access_token"]))
                    candidate = profile.get("user")
                    if isinstance(candidate, dict) and isinstance(candidate.get("id"), int):
                        candidate = {**candidate, "id": str(candidate["id"])}
                    if not isinstance(candidate, dict) or not isinstance(candidate.get("id"), str) or not candidate["id"]:
                        raise AuthError("PROTOCOL_ERROR")
                    if not user_missing and candidate["id"] != user["id"]:
                        raise AuthError("CREDENTIALS_INVALID")
                    user = candidate
                    if user_missing:
                        token_files._save_unlocked(path, {
                            "access_token": credentials["access_token"],
                            "expires_in": max(1, int(float(credentials["access_expires_at"]) - time.time())),
                            "refresh_token": credentials["refresh_token"],
                            "session_expires_at": credentials["session_expires_at"],
                        }, user, login_id=credentials.get("login_id"))
                        credentials = token_files._read_unlocked() or credentials
                except AuthError as exc:
                    if is_transient(exc):
                        return _status_unavailable(credentials, exc)
                    if exc.code in {"AUTH_REQUIRED", "INVALID_TOKEN", "HTTP_401", "ACCOUNT_DISABLED", "CREDENTIALS_INVALID", "INVALID_REFRESH_TOKEN"}:
                        token_files._clear_unlocked(path)
                    deactivate_account()
                    reason = "AUTH_SERVICE_UNAVAILABLE" if exc.code == "AUTH_SERVICE_UNAVAILABLE" else (
                        "ACCOUNT_DISABLED" if exc.code == "ACCOUNT_DISABLED" else "REFRESH_REJECTED"
                    )
                    return {"authenticated": False, "reason": reason}
            assert isinstance(user, dict) and isinstance(user.get("id"), str)
            activate_account(user["id"], marketplace_origin())
            result = {"authenticated": True, "user": user, "access_expires_at": credentials.get("access_expires_at")}
        user = result.get("user")
        if (
            maintain_installations
            and isinstance(user, dict)
            and isinstance(user.get("id"), str)
        ):
            try:
                pending_installations.reconcile_prepared_installations(user["id"])
                sync_pending_installations(token=str(credentials["access_token"]), user_id=user["id"])
            except AuthError:
                pass
        result["pending_installations"] = pending_installations.pending_installation_counts(user["id"] if isinstance(user, dict) else None)
        return result
    except AuthError as exc:
        deactivate_account()
        return {"authenticated": False, "reason": str(exc)}


def _status_unavailable(credentials: dict[str, Any], exc: AuthError) -> dict[str, Any]:
    """The Marketplace could not answer the renewal or the check (no answer, 5xx, rate limit).

    Nothing says the session ended, so the saved credentials stay and the account stays bound
    for local work; remote work keeps failing until the next status check renews the token.
    The caller sees ``state: "unavailable"`` with the transient code, not a sign-out.
    """
    user = credentials.get("user")
    if isinstance(user, dict) and isinstance(user.get("id"), str) and user["id"]:
        activate_account(user["id"], marketplace_origin())
    else:
        user = None
    token_files.LOGGER.warning("session status unavailable, keeping the saved session: %s", failure_summary(exc),
                   extra=log_extra("auth.status.unavailable", exc, result="unavailable"))
    return {"authenticated": False, "state": "unavailable", "reason": exc.code,
            **({"user": user} if user else {})}


def access_token(*, interactive: bool = False) -> str:
    current = status()
    if not current.get("authenticated"):
        raise AuthError("LOGIN_REQUIRES_DASHBOARD" if interactive else "AUTH_REQUIRED", status=409 if interactive else 401)
    path, _ = token_files._paths()
    with token_files._credential_lock():
        credentials = token_files._read_unlocked() or {}
        token = credentials.get("access_token")
        if not isinstance(token, str):
            raise AuthError("CREDENTIALS_INVALID")
        return token


def login() -> dict[str, Any]:
    raise AuthError("LOGIN_REQUIRES_DASHBOARD", status=409)
