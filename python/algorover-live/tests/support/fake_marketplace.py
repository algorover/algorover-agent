"""A local stand-in for the Marketplace server in end-to-end tests.

Implements only the endpoints the Live product calls in the smoke flow: the dashboard
email login, the profile, token refresh, one catalog page, strategy detail, the package
download (with the integrity headers the installer verifies), installation history
sync and behavior events, plus the invite programme (the invite code of a login flow, the
account's invite page) and universal redeem codes. Any other request is answered 404 and kept
in ``unexpected``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import secrets
import threading
from typing import Any
from urllib.parse import urlsplit
import zipfile

INSTRUMENT_ID = "BTCUSDT-PERP.BINANCE"
BAR_TYPE = f"{INSTRUMENT_ID}-1-HOUR-LAST-EXTERNAL"
# A managed-sizing (workspace schema v2) strategy, as docs/live-strategy-workspace-v1.md
# describes published ones, that only subscribes to bars.
SOURCE = '''
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import BarType
from nautilus_trader.trading.strategy import Strategy


class {cls}Config(StrategyConfig, frozen=True):
    instrument_id: str = "BTCUSDT-PERP.BINANCE"
    bar_type: str = "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"
    initial_capital: float = 1000.0
    leverage: float = 1.0
    order_fraction: float = 0.1
    max_total_exposure_fraction: float = 0.5
    max_equivalent_leverage: float = 5.0


class {cls}(Strategy):
    def __init__(self, config: {cls}Config) -> None:
        super().__init__(config)

    def on_start(self) -> None:
        self.subscribe_bars(BarType.from_str(self.config.bar_type))
'''
PRESET = {
    "strategy": {"instrument_id": INSTRUMENT_ID, "bar_type": BAR_TYPE, "initial_capital": 1000.0, "leverage": 2.0,
                 "order_fraction": 0.1, "max_total_exposure_fraction": 0.5, "max_equivalent_leverage": 5.0},
    "backtest": {
        "markets": [{"instrument_id": INSTRUMENT_ID, "bar_type": BAR_TYPE, "venue": "BINANCE"}],
        "venues": {"BINANCE": {"starting_balance": 1000, "base_currency": "USDT", "account_type": "USDT_FUTURES",
                               "default_leverage": 2}},
    },
}

EMAIL_CODE = "246810"
USER = {"id": "e2e-user-1", "email": "e2e@example.test", "display_name": "E2E Tester"}
# The signed-in user's own invite code, and one of another account that a login flow may carry.
INVITE_CODE = "AR-7K3M-9QX2"
OTHER_INVITE_CODE = "AR-4T8W-2HNB"


def strategy_archive(name: str, *, preset: dict[str, Any] | None = None) -> bytes:
    """The ZIP the Marketplace serves: one native strategy package ``<name>/``."""
    class_name = "".join(part.title() for part in name.split("_"))
    files = {
        f"{name}/__init__.py": f"from .strategy import {class_name}, {class_name}Config\n",
        f"{name}/strategy.py": SOURCE.format(cls=class_name),
        f"{name}/configs/default.json": json.dumps(preset if preset is not None else PRESET, indent=2),
        f"{name}/marketplace.json": json.dumps({"slug": name.replace("_", "-"), "name": "E2E Trend",
                                                "summary": "End-to-end test strategy"}),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, text in sorted(files.items()):
            archive.writestr(zipfile.ZipInfo(path, (2026, 1, 1, 0, 0, 0)), text)
    return buffer.getvalue()


class FakeMarketplace:
    def __init__(self, *, slug: str, version: str, archive: bytes, port: int) -> None:
        self.slug, self.version, self.archive = slug, version, archive
        self.content_sha256 = hashlib.sha256(b"content:" + archive).hexdigest()
        self.requests: list[tuple[str, str]] = []
        self.unexpected: list[tuple[str, str]] = []
        self.installations: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        # Invite programme. ``referral_routes`` False answers like a Server from before invite codes.
        self.referral_routes = True
        self.referral_enabled = True
        self.invite_codes = {OTHER_INVITE_CODE}
        self.flow_referrals: dict[str, dict[str, Any]] = {}
        # Universal redeem codes: code -> {validity_days, status, claimed_strategy_slug}.
        self.universal_codes: dict[str, dict[str, Any]] = {}
        self.redeem_requests: list[dict[str, Any]] = []
        self._flows: set[str] = set()
        self._access: set[str] = set()
        self._refresh: set[str] = set()
        self._lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                owner._handle(self, "GET")

            def do_POST(self) -> None:  # noqa: N802
                owner._handle(self, "POST")

            def do_DELETE(self) -> None:  # noqa: N802
                owner._handle(self, "DELETE")

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.origin = f"http://127.0.0.1:{self.server.server_address[1]}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "FakeMarketplace":
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.server.shutdown()
        self.server.server_close()

    def listing(self) -> dict[str, Any]:
        return {"slug": self.slug, "version": self.version, "name": "E2E Trend", "summary": "End-to-end test strategy",
                "content_sha256": self.content_sha256, "venues": ["BINANCE"], "deployable_venues": ["BINANCE"],
                "assets": ["BTC"], "risk_profile": "balanced", "published_at": "2026-01-01T00:00:00Z"}

    def account_referral(self) -> dict[str, Any]:
        rewards = [{"role": "invitee", "code": code, "validity_days": item["validity_days"], "status": item["status"],
                    "claimed_strategy_slug": item["claimed_strategy_slug"], "claimed_at": None,
                    "issued_at": "2026-01-01T00:00:00.000Z"} for code, item in self.universal_codes.items()]
        return {"enabled": self.referral_enabled, "code": INVITE_CODE, "invited_count": 0,
                "inviter_validity_days": 20, "invitee_validity_days": 20, "invited": bool(rewards), "rewards": rewards}

    def _flow_referral(self, handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> None:
        if set(body) - {"flow_token", "csrf_token", "referral_code", "locale"} or not isinstance(body.get("referral_code"), str):
            return _json(handler, 400, {"error": {"code": "INVALID_REQUEST"}})
        if body.get("flow_token") not in self._flows:
            return _json(handler, 403, {"error": {"code": "AUTH_REQUIRED"}})
        if not self.referral_enabled:
            return _json(handler, 409, {"error": {"code": "REFERRAL_UNAVAILABLE"}})
        code = body["referral_code"]
        if code and code not in self.invite_codes:
            return _json(handler, 404, {"error": {"code": "REFERRAL_CODE_INVALID"}})
        with self._lock:
            if code:
                self.flow_referrals[body["flow_token"]] = {"referral_code": code, "locale": body.get("locale")}
            else:
                self.flow_referrals.pop(body["flow_token"], None)
        return _json(handler, 200, {"accepted": bool(code)})

    def _redeem_resolve(self, handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> None:
        with self._lock:
            self.redeem_requests.append(body)
        item = self.universal_codes.get(str(body.get("code")))
        if item is None:
            return _json(handler, 404, {"error": {"code": "REDEEM_CODE_INVALID"}})
        if body.get("accept_universal") is not True:
            return _json(handler, 409, {"error": {"code": "REDEEM_CODE_UPGRADE_REQUIRED"}})
        claimed = item["claimed_strategy_slug"]
        answer: dict[str, Any] = {
            "validity_days": item["validity_days"], "universal": True, "strategy": None, "agent": None,
            "code_status": {"unused": "available", "claimed": "used"}.get(item["status"], "disabled"),
            "claimed_strategy": {"slug": claimed, "name": "E2E Trend"} if claimed else None}
        if self._authorized(handler):
            answer["viewer"] = {"entitled": False, "expires_at": None, "expired": False, "used_by_viewer": bool(claimed)}
        return _json(handler, 200, answer)

    def _redeem_claim(self, handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> None:
        with self._lock:
            self.redeem_requests.append(body)
        item = self.universal_codes.get(str(body.get("code")))
        if item is None:
            return _json(handler, 404, {"error": {"code": "REDEEM_CODE_INVALID"}})
        if item["status"] != "unused":
            return _json(handler, 409, {"error": {"code": "REDEEM_CODE_ALREADY_USED" if item["status"] == "claimed"
                                                  else "REDEEM_CODE_DISABLED"}})
        if not body.get("strategy_slug"):
            return _json(handler, 409, {"error": {"code": "REDEEM_STRATEGY_REQUIRED"}})
        if body["strategy_slug"] != self.slug:
            return _json(handler, 409, {"error": {"code": "REDEEM_STRATEGY_NOT_ELIGIBLE"}})
        expires = datetime.now(timezone.utc) + timedelta(days=item["validity_days"])
        with self._lock:
            item.update(status="claimed", claimed_strategy_slug=self.slug)
        return _json(handler, 200, {"result": "claimed", "strategy": {"slug": self.slug, "name": "E2E Trend"},
                                    "entitlement": {"expires_at": expires.isoformat().replace("+00:00", "Z")}})

    def _tokens(self) -> dict[str, Any]:
        access, refresh = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        with self._lock:
            self._access.add(access)
            self._refresh.add(refresh)
        expires = datetime.now(timezone.utc) + timedelta(days=30)
        return {"access_token": access, "refresh_token": refresh, "expires_in": 3600,
                "session_expires_at": expires.isoformat().replace("+00:00", "Z")}

    def _authorized(self, handler: BaseHTTPRequestHandler) -> bool:
        header = handler.headers.get("Authorization") or ""
        return header.startswith("Bearer ") and header.removeprefix("Bearer ") in self._access

    def _handle(self, handler: BaseHTTPRequestHandler, method: str) -> None:
        path = urlsplit(handler.path).path
        with self._lock:
            self.requests.append((method, path))
        length = int(handler.headers.get("Content-Length") or 0)
        raw = handler.rfile.read(length) if length else b""
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return _json(handler, 400, {"error": {"code": "INVALID_JSON"}})
        route = (method, path)
        if route == ("POST", "/api/auth/dashboard/start"):
            flow_token = secrets.token_urlsafe(16)
            with self._lock:
                self._flows.add(flow_token)
            return _json(handler, 200, {"flow_token": flow_token, "csrf_token": secrets.token_urlsafe(16),
                                        "expires_in": 600})
        if path in {"/api/auth/dashboard/referral", "/api/account/referral"} and not self.referral_routes:
            return _json(handler, 404, {"message": f"Route {method}:{path} not found", "error": "Not Found",
                                        "statusCode": 404})
        if route == ("POST", "/api/auth/dashboard/referral"):
            return self._flow_referral(handler, body)
        if route == ("GET", "/api/account/referral"):
            if not self._authorized(handler):
                return _json(handler, 401, {"error": {"code": "INVALID_TOKEN"}})
            return _json(handler, 200, self.account_referral())
        if route == ("POST", "/api/live/redeem-codes/resolve"):
            return self._redeem_resolve(handler, body)
        if route == ("POST", "/api/account/redeem-codes/claim"):
            if not self._authorized(handler):
                return _json(handler, 401, {"error": {"code": "INVALID_TOKEN"}})
            return self._redeem_claim(handler, body)
        if route in {("POST", "/api/auth/dashboard/email/request"), ("POST", "/api/auth/dashboard/email/resend")}:
            return _json(handler, 200, {"accepted": True})
        if route == ("POST", "/api/auth/dashboard/email/confirm"):
            if body.get("code") != EMAIL_CODE:
                return _json(handler, 400, {"error": {"code": "INVALID_CODE"}})
            return _json(handler, 200, self._tokens())
        if route in {("POST", "/api/auth/dashboard/cancel"), ("POST", "/api/auth/logout"), ("POST", "/api/auth/logout-all")}:
            return _json(handler, 200, {"ok": True})
        if route == ("POST", "/api/auth/token/refresh"):
            if body.get("refresh_token") not in self._refresh:
                return _json(handler, 401, {"error": {"code": "INVALID_REFRESH_TOKEN"}})
            return _json(handler, 200, self._tokens())
        if route == ("GET", "/api/me"):
            if not self._authorized(handler):
                return _json(handler, 401, {"error": {"code": "INVALID_TOKEN"}})
            return _json(handler, 200, {"user": USER})
        if method == "GET" and path in {"/api/live/strategies", "/api/live/guest/strategies"}:
            return _json(handler, 200, {"strategies": [self.listing()], "total": 1, "page": 1, "page_size": 15})
        detail = f"/api/live/strategies/{self.slug}/{self.version}"
        if method == "GET" and path in {detail, detail.replace("/live/", "/live/guest/")}:
            return _json(handler, 200, {"strategy": self.listing()})
        if route == ("GET", f"{detail}/download"):
            if not self._authorized(handler):
                return _json(handler, 401, {"error": {"code": "INVALID_TOKEN"}})
            handler.send_response(200)
            handler.send_header("Content-Type", "application/zip")
            handler.send_header("Content-Length", str(len(self.archive)))
            handler.send_header("X-Package-SHA256", hashlib.sha256(self.archive).hexdigest())
            handler.send_header("X-Content-SHA256", self.content_sha256)
            handler.end_headers()
            handler.wfile.write(self.archive)
            return None
        if route == ("POST", "/api/account/installations"):
            with self._lock:
                self.installations.append(body)
            return _json(handler, 201, {"recorded": True})
        if route == ("GET", "/api/account/installations"):
            return _json(handler, 200, {"installations": self.installations})
        if route == ("POST", "/api/live/strategy-access"):
            # The test strategy is open to every account; a run asks before each backtest and deploy.
            return _json(handler, 200, {"items": [
                {"slug": slug, "mode": "open", "entitled": True if self._authorized(handler) else None,
                 "expires_at": None, "expired": False} for slug in body.get("slugs") or [] if slug == self.slug]})
        if route == ("POST", "/api/live/behavior-events"):
            with self._lock:
                self.events.append(body)
            return _json(handler, 202, {"accepted": True})
        with self._lock:
            self.unexpected.append(route)
        return _json(handler, 404, {"error": {"code": "NOT_FOUND"}})


def _json(handler: BaseHTTPRequestHandler, status: int, value: dict[str, Any]) -> None:
    data = json.dumps(value).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)
