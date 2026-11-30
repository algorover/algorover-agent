"""Signed-in account, session status, logout and the browser login flow.

The login flow (email code or Google in the system browser) was served by the Live
Dashboard server; it is a set of product operations now (``identity.login.*``) so any
front end reaches it through the Host. Flow state stays in this process
(``identity.dashboard_login``); a restart expires open flows (``login_expired``).
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable

from algorover_core.runtime_operations import OwnerFailure

from algorover.identity.errors import failure_summary, log_extra
from algorover.platform.paths import active_account_key, bind_account_key
from algorover.identity import dashboard_flow as identity_dashboard_flow


LOGGER = logging.getLogger("algorover.auth")
_LOGIN_ID = re.compile(r"[A-Za-z0-9_-]{20,}")
# AuthError codes a caller can act on; everything else is reported as unavailable.
_LOGIN_FAILURES = {
    "INVALID_REQUEST": ("invalid_request", False),
    "INVALID_EMAIL_CODE": ("invalid_email_code", False),
    "AUTH_REQUIRED": ("login_expired", False),
    "LOGIN_EXPIRED": ("login_expired", False),
    "LOGIN_NOT_READY": ("login_not_ready", True),
    "GOOGLE_CREDENTIAL_INVALID": ("google_credential_invalid", False),
    # The Google sign-in was denied or cancelled in the browser (google_browser poll).
    "GOOGLE_LOGIN_FAILED": ("google_login_failed", False),
    "GOOGLE_PROVIDER_UNAVAILABLE": ("google_provider_unavailable", True),
    "GOOGLE_NOT_CONFIGURED": ("google_not_configured", False),
    "ACCOUNT_SWITCH_REQUIRES_LOGOUT": ("account_switch_requires_logout", False),
    "RATE_LIMITED": ("rate_limited", True),
    "SERVER_UPDATE_REQUIRED": ("server_update_required", False),
    "AUTH_SERVICE_UNAVAILABLE": ("auth_service_unavailable", True),
    "CREDENTIAL_STORE_ERROR": ("credential_store_error", True),
    "PROTOCOL_ERROR": ("auth_protocol_error", True),
    "BROWSER_OPEN_FAILED": ("browser_open_failed", False),
    # Invite codes (``identity.login.referral.set``, ``account.referral.get``).
    "REFERRAL_CODE_INVALID": ("referral_code_invalid", False),
    "REFERRAL_UNAVAILABLE": ("referral_unavailable", False),
}
_UI_LOCALES = frozenset({"en", "ko", "zh-CN", "zh-TW"})
_REFERRAL_CODE_MAX = 32
# An account read answered about the session itself: the page asks the user to sign in again.
_SESSION_CODES = frozenset({"AUTH_REQUIRED", "INVALID_TOKEN", "HTTP_401", "INVALID_REFRESH_TOKEN", "invalid_grant",
                            "CREDENTIALS_INVALID", "ACCOUNT_DISABLED"})


def _facade():
    from algorover.identity import facade

    return facade


def _session_status() -> dict[str, Any]:
    return _facade().status(maintain_installations=False)


def _session_account() -> str | None:
    """The signed-in account; resolving it binds it to the current request context."""
    current = active_account_key()
    if current is not None:
        return current
    _session_status()
    return active_account_key()


def _logout(*, all_devices: bool, local_only: bool) -> dict[str, Any]:
    return _facade().logout(all_devices=all_devices, local_only=local_only)


class IdentityService:
    def __init__(self, *, account_owner: Callable[[], str | None] | None = None,
                 status_owner: Callable[[], dict[str, Any]] | None = None,
                 logout_owner: Callable[..., dict[str, Any]] | None = None) -> None:
        self._account_owner = account_owner or _session_account
        self._status_owner = status_owner
        self._logout_owner = logout_owner or _logout

    # -- account ----------------------------------------------------------------------

    def current_account(self) -> str | None:
        """The signed-in account for this request, bound to its context (decision D17)."""
        try:
            account = self._account_owner()
        except OwnerFailure:
            raise
        except Exception as error:
            # A stale session or credential store must not escape as an untyped error: the
            # Host would report a generic owner outage and lose the retry contract.
            raise OwnerFailure("owner_temporarily_unavailable", retry_safe=True) from error
        if account is not None and active_account_key() != account:
            bind_account_key(account)  # released by the dispatcher's per-request binding
        return account

    def require_account(self) -> str:
        account = self.current_account()
        if account is None:
            raise OwnerFailure("account_required")
        return account

    def authenticated(self) -> bool:
        return self.status()["authenticated"]

    # -- operations -------------------------------------------------------------------

    def status_operation(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return self.status()

    def status(self) -> dict[str, Any]:
        if self._status_owner is not None:
            return self._status_owner()
        value = _session_status()
        authenticated = value.get("authenticated") is True
        result = {"authenticated": authenticated, "account_ref": active_account_key()}
        if value.get("state") == "unavailable":
            # The Marketplace did not answer the renewal: the session is neither confirmed nor
            # ended. The page keeps its account and pages and retries; only the stable code travels.
            result["state"] = "unavailable"
            result["reason"] = _LOGIN_FAILURES.get(str(value.get("reason")), ("auth_service_unavailable", True))[0]
        else:
            result["state"] = "authenticated" if authenticated else "unauthenticated"
        return result

    def profile(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """The signed-in user's display profile for the browser (``identity.profile.get``)."""
        value = _session_status()
        # The saved profile is still shown while the Marketplace cannot be asked (state unavailable).
        user = value.get("user") if value.get("authenticated") is True or value.get("state") == "unavailable" else None
        if not isinstance(user, dict):
            raise OwnerFailure("account_required")
        return {"account_ref": active_account_key(),
                **{key: user.get(key) for key in ("display_name", "email", "avatar_url")
                   if isinstance(user.get(key), (str, type(None)))}}

    def referral(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """The signed-in account's invite code, invited count and reward codes for the account center
        (``account.referral.get``). ``referral_unavailable``: the Server has no invite programme."""
        self.require_account()
        locale = _ui_locale(arguments)
        facade = _facade()
        try:
            return identity_dashboard_flow.account_referral(locale)
        except facade.AuthError as error:
            if error.code in _SESSION_CODES:
                code, retry_safe = "auth_required", False
            else:
                code, retry_safe = _LOGIN_FAILURES.get(error.code, ("auth_service_unavailable", True))
            LOGGER.warning("invite programme read failed as %s: %s", code, failure_summary(error),
                           extra={**log_extra("account.referral.failed", error, result="failed", reported=code),
                                  "operation_id": "account.referral.get"})
            raise OwnerFailure(code, retry_safe=retry_safe) from error

    def logout(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self._logout_owner(all_devices=bool(arguments.get("all_devices", False)),
                           local_only=bool(arguments.get("local_only", False)))
        return {"logged_out": True}

    def login_start(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._login("identity.login.start", lambda facade: identity_dashboard_flow.dashboard_login_start())

    def login_email_request(self, arguments: dict[str, Any]) -> dict[str, Any]:
        login_id = _login_id(arguments)
        return self._login("identity.login.email.request",
                           lambda facade: identity_dashboard_flow.dashboard_email_request(login_id, str(arguments["email"])))

    def login_email_confirm(self, arguments: dict[str, Any]) -> dict[str, Any]:
        login_id = _login_id(arguments)
        result = self._login("identity.login.email.confirm",
                             lambda facade: identity_dashboard_flow.dashboard_email_confirm(login_id, str(arguments["code"])))
        return {"authenticated": result.get("authenticated") is True, "account_ref": active_account_key()}

    def login_referral_set(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Bind the optional invite code of the sign-in form to the flow; "" clears it. The Server uses
        it only when the flow registers a new account."""
        login_id = _login_id(arguments)
        code = arguments.get("referral_code")
        if not isinstance(code, str) or len(code) > _REFERRAL_CODE_MAX:
            raise OwnerFailure("invalid_request")
        locale = _ui_locale(arguments)
        return self._login("identity.login.referral.set",
                           lambda facade: identity_dashboard_flow.dashboard_referral_set(login_id, code.strip(), locale))

    def login_email_resend(self, arguments: dict[str, Any]) -> dict[str, Any]:
        login_id = _login_id(arguments)
        return self._login("identity.login.email.resend", lambda facade: identity_dashboard_flow.dashboard_email_resend(login_id))

    def login_google_open(self, arguments: dict[str, Any]) -> dict[str, Any]:
        login_id = _login_id(arguments)
        renew = arguments.get("renew") is True
        return self._login("identity.login.google.open", lambda facade: identity_dashboard_flow.dashboard_google_open(login_id, renew=renew))

    def login_google_status(self, arguments: dict[str, Any]) -> dict[str, Any]:
        login_id = _login_id(arguments)
        value = self._login("identity.login.google.status", lambda facade: identity_dashboard_flow.dashboard_google_status(login_id))
        error = value.get("error") or None
        status = {"status": str(value.get("status", "expired")),
                  "error": _LOGIN_FAILURES.get(error, ("auth_service_unavailable", True))[0] if error else None}
        if "link_opened" in value:
            status["link_opened"] = value["link_opened"] is True
        return status

    def login_cancel(self, arguments: dict[str, Any]) -> dict[str, Any]:
        login_id = _login_id(arguments)
        return self._login("identity.login.cancel", lambda facade: identity_dashboard_flow.dashboard_login_cancel(login_id))

    @staticmethod
    def _login(operation: str, call: Callable[[Any], dict[str, Any]]) -> dict[str, Any]:
        facade = _facade()
        try:
            return call(facade)
        except facade.AuthError as error:
            code, retry_safe = _LOGIN_FAILURES.get(error.code, ("auth_service_unavailable", True))
            # The page only sees the stable code; the log keeps the original one (HTTP_502,
            # a transport cause, the Marketplace request id) under this request's id.
            LOGGER.warning("sign-in step %s failed as %s: %s", operation, code, failure_summary(error),
                           extra={**log_extra("auth.login.failed", error, result="failed", reported=code),
                                  "operation_id": operation})
            raise OwnerFailure(code, retry_safe=retry_safe) from error


def _ui_locale(arguments: dict[str, Any]) -> str | None:
    value = arguments.get("locale")
    if value is None:
        return None
    if value not in _UI_LOCALES:
        raise OwnerFailure("invalid_request")
    return str(value)


def _login_id(arguments: dict[str, Any]) -> str:
    value = arguments.get("login_id")
    if not isinstance(value, str) or not _LOGIN_ID.fullmatch(value):
        raise OwnerFailure("invalid_request")
    return value
