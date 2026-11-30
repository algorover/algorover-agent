"""Google browser handoff over the existing Dashboard flow and token store."""
from __future__ import annotations

import logging
import os
import sys
from threading import Thread
import time
from typing import Any, Callable
from urllib.parse import urlsplit, parse_qs

from algorover.identity import dashboard_login
from algorover.identity.errors import AuthError, failure_summary, is_transient, log_extra


LOGGER = logging.getLogger("algorover.auth")
POLL_SECONDS = 2
MAX_RETRY_SECONDS = 15


def browser_available() -> bool:
    """Whether this machine can show a browser window to the person signing in.

    Linux and other Unix systems without a graphical session (a VPS reached through an SSH
    tunnel) have no browser to show: ``webbrowser`` would fall back to a console browser
    such as lynx or w3m, which would spend the one-use sign-in ticket where nobody sees it.
    """
    if sys.platform.startswith(("win", "darwin")):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def open_login(login_id: str, *, origin: str, request: Callable[..., Any],
               save: Callable[..., Any], open_browser: Callable[..., Any], renew: bool = False) -> dict[str, Any]:
    """Start Google sign-in; the Host polls the Marketplace for the result either way.

    With a browser on this machine the sign-in page opens there. Without one the result
    carries the sign-in address so the Dashboard can offer it as a link the person opens
    in the browser they are using (the Marketplace callback does not come back here).

    The link is one-use: the Marketplace spends its ticket when the browser follows it,
    before any Google account is chosen. ``renew`` asks the Marketplace for a fresh ticket on
    the same flow (the earlier link stays spent); the poller already running keeps polling.
    """
    flow = dashboard_login.flow(login_id)
    with dashboard_login.FLOW_LOCK:
        current = dashboard_login.FLOWS.get(login_id)
        renewing = bool(current and current.get("google_status") == "pending" and current.get("google_link"))
        if current and current.get("google_status") == "pending" and not (renew and renewing):
            return _started(current.get("google_link"))
        if current and not renewing:
            current["google_status"] = "starting"
    try:
        setup, _ = request("/api/auth/dashboard/google/browser/start", method="POST", payload={
            "flow_token": flow["flow_token"], "csrf_token": flow["csrf_token"],
        })
    except AuthError as exc:
        if exc.status == 404:
            raise AuthError("SERVER_UPDATE_REQUIRED", status=503) from exc
        raise
    raw_url = setup.get("url")
    if not isinstance(raw_url, str):
        raise AuthError("PROTOCOL_ERROR")
    url, expected = urlsplit(raw_url), urlsplit(origin)
    query = parse_qs(url.query)
    if ((url.scheme, url.netloc) != (expected.scheme, expected.netloc)
            or url.path != "/api/auth/google/browser" or url.fragment or len(raw_url) > 2048
            or set(query) != {"ticket"} or len(query["ticket"]) != 1):
        raise AuthError("PROTOCOL_ERROR")
    with dashboard_login.FLOW_LOCK:
        current = dashboard_login.FLOWS.get(login_id)
        if not current:
            raise AuthError("LOGIN_EXPIRED")
        if renewing:
            if current.get("google_status") != "pending":
                raise AuthError("LOGIN_EXPIRED")
            current.update(google_link=raw_url, google_link_opened=False)
            return _started(raw_url)
        current.update(google_status="pending", google_link_opened=False,
                       google_deadline=min(float(flow["expires_at"]), time.time() + 600))
    opened = False
    if browser_available():
        try:
            opened = bool(open_browser(raw_url, new=2))
        except Exception:
            opened = False
    # The link is handed to a browser on another machine, so only an HTTPS Marketplace
    # address qualifies; a loopback HTTP origin only exists on this machine.
    link = None if opened or url.scheme != "https" else raw_url
    with dashboard_login.FLOW_LOCK:
        current = dashboard_login.FLOWS.get(login_id)
        if current and not opened and link is None:
            current.update(google_status="failed", google_error="BROWSER_OPEN_FAILED")
        elif current:
            current["google_link"] = link
    if not opened and link is None:
        raise AuthError("BROWSER_OPEN_FAILED")
    Thread(target=poll_login, args=(login_id,), kwargs={"request": request, "save": save},
           name="algorover-google-login", daemon=True).start()
    return _started(link)


def _started(link: Any) -> dict[str, Any]:
    """The open answer; the sign-in address only when no browser here was opened for it."""
    if isinstance(link, str):
        return {"opened": True, "status": "pending", "browser_opened": False, "authorization_url": link}
    return {"opened": True, "status": "pending", "browser_opened": True}


def poll_login(login_id: str, *, request: Callable[..., Any], save: Callable[..., Any]) -> None:
    # A lost answer is retried until the flow deadline: the Marketplace answers the same
    # flow credentials with the same tokens for a short while after it first issued them.
    failures = 0
    while True:
        with dashboard_login.FLOW_LOCK:
            current = dashboard_login.FLOWS.get(login_id)
            if not current or current.get("google_status") != "pending":
                return
            if time.time() >= float(current.get("google_deadline", 0)):
                current.update(google_status="expired", google_error="LOGIN_EXPIRED")
                return
            flow = dict(current)
        try:
            result, _ = request("/api/auth/dashboard/google/browser/poll", method="POST", payload={
                "flow_token": flow["flow_token"], "csrf_token": flow["csrf_token"],
            }, timeout=20)
            if result.get("ok") is True:
                # Save rechecks the active flow while holding the credential + flow locks.
                save(login_id, result)
                return
            state = result.get("status")
            if state != "pending":
                raise AuthError("LOGIN_EXPIRED" if state == "expired" else "GOOGLE_LOGIN_FAILED")
            failures = 0
            if result.get("link_opened") is True:
                # The one-use link was followed (older Marketplaces never say so): the
                # Dashboard offers a fresh link instead of the spent one.
                with dashboard_login.FLOW_LOCK:
                    current = dashboard_login.FLOWS.get(login_id)
                    if current and current.get("google_status") == "pending" and current.get("google_link"):
                        current["google_link_opened"] = True
        except AuthError as exc:
            if not is_transient(exc):
                LOGGER.warning("google login poll failed: %s", failure_summary(exc),
                               extra=log_extra("auth.google.poll_failed", exc, result="failed"))
                _fail(login_id, exc.code)
                return
            failures += 1
            LOGGER.warning("google login answer lost, polling again (attempt %s): %s", failures, failure_summary(exc),
                           extra=log_extra("auth.google.poll_retry", exc, result="retry", attempt=failures))
        except Exception:
            LOGGER.exception("google login poll failed", extra={"event": "auth.google.poll_failed", "result": "failed"})
            _fail(login_id, "INTERNAL_ERROR")
            return
        time.sleep(min(POLL_SECONDS * 2 ** failures, MAX_RETRY_SECONDS) if failures else POLL_SECONDS)


def _fail(login_id: str, code: str) -> None:
    with dashboard_login.FLOW_LOCK:
        current = dashboard_login.FLOWS.get(login_id)
        if current:
            current.update(google_status="failed", google_error=code)
