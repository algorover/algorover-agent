"""Exchange API key check: can the trading engine use these credentials?

Runs in the inspection subprocess (``python -m algorover.inspect check-credentials``),
never in the Host (decision D16), with the account's settings loaded the way the engine
loads them (``account_environment.load_venue_environment``). Steps stop at the first
failure:

1. ``fields``: every credential field the adapter needs is set;
2. ``rest``: one account read (``account_readers.read_initial_balances``, the
   starting-capital read) -- network, proxy, key, secret, passphrase, demo/live
   environment, IP whitelist and clock all show up here. It is signed where the venue
   requires that; Hyperliquid's is public, so it says nothing about the private key
   (dYdX only: a ``signer`` step follows ``fields``: the private key must derive a wallet
   address offline, which is shown; ``account_ownership`` checks delegated signing on chain;
   an Indexer 404 for the wallet and subaccount is ``account_empty``);
3. ``permissions``: what the exchange says the key may do (Binance live ``apiRestrictions``:
   reading and futures; OKX ``account/config``: trade permission and an account mode that
   trades swaps; Bybit live ``user/query-api``: not read-only, contract or derivatives trade
   granted; Bitget ``account/settings``: a unified account that is not mid-switch; Kalshi
   ``margin/enabled`` and ``api_keys``: perpetuals enabled for the account, ``read`` and ``write``/``write::trade``
   scopes). When the account read was refused without naming the permission (Binance ``-2015``
   names key, IP and permission at once; Bybit ``10005`` names no permission; Kalshi answers 403),
   this step tells which. Gate has no key-permission endpoint: its labels (``FORBIDDEN`` on the futures account read,
   ``READ_ONLY``) already name the missing permission. On Hyperliquid the step is
   ``account_ownership``: whether the private key acts on the address (``hyperliquid_account``);
4. ``websocket``: the private stream login the execution client performs (OKX, Binance).

A passing check also warns when the account cannot start a strategy yet (``warnings``):
``balance_empty`` (no settlement currency in the futures account: funds left in the spot or
funding account), ``account_empty`` (no funds at all), ``hyperliquid_account_empty``,
``hyperliquid_funds_in_spot`` (standard-mode account: USDC only in spot) and
``hyperliquid_funds_on_hold`` (unified account: the shared USDC is wholly occupied). Hyperliquid's
warnings are judged under the account mode the exchange reports (``account_mode``: its own
``userAbstraction`` word, such as ``unifiedAccount`` or ``disabled``).
A live key that may also withdraw is warned about (``withdrawal_enabled``: Binance
``enableWithdrawals``, OKX ``perm`` naming ``withdraw``, Bybit ``permissions.Wallet`` naming
``Withdraw``, Deribit scope ``wallet:read_write``); the check still passes. Bitget, Gate and
Kalshi do not say whether a key may withdraw.

Nothing is ordered or changed at the exchange. The result names one ``RESULTS`` code, the
exchange's own code and a detail safe to show (no secrets, no signed URLs).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import logging
import re
import time
from typing import Any, Awaitable, Callable
from algorover.platform.logging import public_error_text, public_text
from algorover.platform.network_proxy import company_proxy_url
from algorover.venues.registry import venue_hook
from algorover_core.trading.accounts import LIVE


LOGGER = logging.getLogger(__name__)


RESULTS = (
    "ok", "partial", "credentials_missing", "credentials_invalid", "network_unreachable", "region_restricted",
    "authentication_failed", "environment_mismatch", "ip_not_allowed", "clock_skew", "timestamp_rejected",
    "permission_missing", "account_mode_unsupported",
    "venue_rate_limited", "venue_unavailable", "venue_unsupported", "unknown_error",
    "account_empty", "account_address_is_agent", "account_key_mismatch", "account_type_unsupported",
)


REST_TIMEOUT_SECONDS = 10


WEBSOCKET_TIMEOUT_SECONDS = 10


# A step's wait covers the self-signed reads' own retries (account_readers.READ_DEADLINE_SECONDS: three
# attempts through a proxy that may drop one), so the step reports the read's last error, not a bare timeout.
STEP_DEADLINE_SECONDS = 5


BALANCES_SHOWN = 5


# The account a check reads unless the venue names another (its ``CHECK_VENUE_RECORD``).
_DEFAULT_RECORD = {"account_type": "MARGIN"}


def _trait(venue: str, name: str, default: Any = None) -> Any:
    """What the venue's ``credentials`` module declares under ``name`` (a fact or a step of its own), else ``default``."""
    value = venue_hook(venue, "credentials", name)
    return default if value is None else value


_CODE_IN_TEXT = re.compile(r"""['"]code['"]\s*:\s*['"]?(-?\d+)""")


_STATUS_IN_TEXT = re.compile(r"\b(?:status(?: code)?|HTTP)\s*[:=]?\s*(\d{3})\b", re.IGNORECASE)


_NETWORK_TEXT = re.compile(r"timed? ?out|timeout|connection (?:refused|reset|closed|error)|connect error|dns|"
                           r"name resolution|nodename|proxy|tunnel|network is unreachable|no route to host|"
                           r"error sending request|certificate|tls|ssl", re.IGNORECASE)


# Binance's two -1021 messages: "Timestamp for this request was 1000ms ahead of the server's
# time." (the local clock runs ahead) and "Timestamp for this request is outside of the
# recvWindow." (the request arrived too late: a slow clock or a slow network).
_TIMESTAMP_AHEAD = re.compile(r"ahead of the server", re.IGNORECASE)


class CheckFailure(Exception):
    def __init__(self, code: str, venue_code: str | None = None, detail: str | None = None,
                 missing: list[str] | None = None, account: str | None = None,
                 venue_message: str | None = None, timing: dict[str, int] | None = None) -> None:
        super().__init__(code)
        self.code, self.venue_code, self.detail = code, venue_code, detail
        self.missing = list(missing or [])  # permission_missing: which permission (futures, trade, reading)
        self.account = account  # masked: the account an address or a key is linked to
        self.venue_message = venue_message  # the exchange's own words, redacted (AccountSnapshotError)
        self.timing = dict(timing or {})  # recv_window_ms, request_age_ms of a signed request

    def fields(self) -> dict[str, Any]:
        """The evidence worth showing with ``code``/``venue_code``/``detail``: only what is known."""
        return {**({"missing": self.missing} if self.missing else {}),
                **({"account": self.account} if self.account else {}),
                **({"venue_message": self.venue_message} if self.venue_message else {}),
                **self.timing}


def _timestamp_result(error: BaseException) -> str:
    """``clock_skew`` only with evidence that the local clock is wrong, else ``timestamp_rejected``.

    Evidence: the exchange said the timestamp was ahead of its clock, or the request was
    younger than the receive window when the answer arrived (by the local clock) and the
    exchange still called it too old, so the local clock lags by at least the difference.
    Otherwise the request may simply have spent longer than the window in transit (proxy,
    VPN, queueing), which no clock setting fixes.
    """
    message = getattr(error, "venue_message", None)
    if isinstance(message, str) and _TIMESTAMP_AHEAD.search(message):
        return "clock_skew"
    window, age = getattr(error, "recv_window_ms", None), getattr(error, "request_age_ms", None)
    if isinstance(window, int) and isinstance(age, int) and age < window:
        return "clock_skew"
    return "timestamp_rejected"


def classify(venue: str, error: BaseException) -> CheckFailure:
    """The result code of an exchange call that failed."""
    if isinstance(error, CheckFailure):
        return error
    text = str(error)
    detail = f"{type(error).__name__}: {public_text(text)}" if text else type(error).__name__
    venue_code = getattr(error, "venue_code", None)
    own_code = _trait(venue, "error_code")
    if own_code is not None and (carried := own_code(error)) is not None:
        venue_code = carried
    if venue_code is None:
        match = _CODE_IN_TEXT.search(text)
        venue_code = match.group(1) if match else None
    adapter_text = _trait(venue, "CODE_IN_ADAPTER_TEXT")
    if venue_code is None and adapter_text is not None:
        match = adapter_text.search(text)
        venue_code = match.group(1) if match else None
    match = _STATUS_IN_TEXT.search(text) or _STATUS_IN_TEXT.search(venue_code or "")
    status = match.group(1) if match else None
    if status is None and venue_code is not None and re.fullmatch(r"[1-5]\d{2}", venue_code):
        status = venue_code  # Bitget reports an unparsable answer by its HTTP status
    table = venue_hook(venue, "credentials", "CODES") or {}
    venue_message = getattr(error, "venue_message", None)
    timing = {name: value for name in ("recv_window_ms", "request_age_ms")
              if isinstance(value := getattr(error, name, None), int)}
    for candidate in (venue_code, f"HTTP {status}" if status else None):
        if candidate and candidate in table:
            code = table[candidate]
            refine = _trait(venue, "refine_code")
            if refine is not None:
                code = refine(candidate, code, error)
            return CheckFailure(code, candidate, detail, _trait(venue, "MISSING_BY_CODE", {}).get(candidate),
                                venue_message=venue_message, timing=timing)
    reason = text if type(error).__name__ == "AccountSnapshotError" else ""
    if reason == "empty_response":
        return CheckFailure("account_empty", venue_code, detail)
    empty_text = _trait(venue, "ACCOUNT_EMPTY_TEXT")
    if empty_text is not None and empty_text in text:
        return CheckFailure("account_empty", venue_code or "HTTP 404", detail)
    if reason == "authentication_failed" or status == "401":
        return CheckFailure("authentication_failed", venue_code, detail)
    if reason.startswith("unsupported") or reason in {"startup_unsupported", "unsupported_key_type"}:
        return CheckFailure("venue_unsupported", venue_code, detail)
    if status == "429":
        return CheckFailure("venue_rate_limited", venue_code or "HTTP 429", detail)
    if status is not None and status.startswith("5"):
        return CheckFailure("venue_unavailable", venue_code or f"HTTP {status}", detail)
    if isinstance(error, (TimeoutError, ConnectionError, OSError)) or _NETWORK_TEXT.search(text):
        return CheckFailure("network_unreachable", venue_code, detail)
    return CheckFailure("unknown_error", venue_code or (f"HTTP {status}" if status else None), detail)


def check_credentials(venue: str, mode: str) -> dict[str, Any]:
    """Run the check for ``venue``/``mode`` with the credentials in the process environment."""
    return _presented(venue.upper(), mode, asyncio.run(_check(venue.upper(), mode)))


# Results a user fixes on the exchange's API key page.
_KEY_PAGE_RESULTS = frozenset({"permission_missing", "authentication_failed", "ip_not_allowed", "environment_mismatch"})


def _presented(venue: str, mode: str, result: dict[str, Any]) -> dict[str, Any]:
    """Add what a page needs to show the result without knowing the venue: the venue's own name for a
    step (``label``) and, for a result fixed at the exchange, its API key page (``key_page``)."""
    labels = _trait(venue, "STEP_LABELS", {})
    for step in result["steps"]:
        if step.get("step") in labels:
            step["label"] = labels[step["step"]]
    pages = _trait(venue, "KEY_PAGES", {})
    page = pages.get(mode) or pages.get(LIVE)
    if result.get("result") in _KEY_PAGE_RESULTS and page:
        result["key_page"] = page
    return result


async def _check(venue: str, mode: str) -> dict[str, Any]:
    from algorover.venues.environment import resolve_proxy_url

    steps: list[dict[str, Any]] = []
    result: dict[str, Any] = {"venue": venue, "mode": mode, "result": "ok", "steps": steps, "balances": [],
                              "checked_at": _now()}

    def failed_step(step: str, failure: CheckFailure, started: float | None) -> dict[str, Any]:
        return {"step": step, "status": "failed", "code": failure.code, "venue_code": failure.venue_code,
                "detail": failure.detail, "elapsed_ms": _elapsed(started), **failure.fields()}

    def failed(step: str, failure: CheckFailure, started: float | None = None) -> dict[str, Any]:
        steps.append(failed_step(step, failure, started))
        result["result"] = failure.code
        return result

    permissions = _permission_check(venue)
    permission_name = _trait(venue, "PERMISSION_STEP_NAME", "permissions")
    unverified_permission = _trait(venue, "unverified_permission_step", lambda _failure: None)
    private_subscription = _trait(venue, "PERMISSION_STEP_IS_PRIVATE_SUBSCRIPTION", False)
    settlement_currency = _trait(venue, "SETTLEMENT_CURRENCY")

    async def permission_step() -> CheckFailure | None:
        """Run the permission step; its failure, or None when it passed or does not apply."""
        if permissions is None:
            steps.append({"step": permission_name, "status": "skipped", "code": "check_not_implemented"})
            return None
        started = time.monotonic()
        try:
            checked = await asyncio.wait_for(permissions(config), _step_deadline())
        except Exception as error:  # noqa: BLE001
            failure = classify(venue, error)
            if (unverified := unverified_permission(failure)) is not None:
                steps.extend([failed_step("websocket", failure, started), unverified])
            else:
                if private_subscription and failure.code == "permission_missing" and failure.missing == ["trade"]:
                    steps.append({"step": "private_subscription", "status": "passed"})
                steps.append(failed_step(permission_name, failure, started))
            return failure
        if checked == WITHDRAWAL_ENABLED and mode == LIVE:
            # The check still passes: AlgoRover never withdraws, and the user is told to turn it off.
            result.setdefault("warnings", []).append({"code": WITHDRAWAL_ENABLED})
        # Only adds the check scope; the existing passed/skipped decision and the
        # permissions-unknown marker are kept.
        steps.append({"step": permission_name, "status": "passed" if checked else "skipped",
                      **({"elapsed_ms": _elapsed(started)} if checked else {
                          "code": _trait(venue, "UNCHECKED_PERMISSION_CODE", "permission_info_unavailable")})})
        if private_subscription:
            steps.append({"step": "private_subscription", "status": "passed"})
        if _trait(venue, "UNCHECKED_PERMISSIONS_ARE_UNVERIFIED", False) and not checked:
            # When the current key returns no permissions, keep them unknown; the front end shows this as a note on the check's scope.
            result.setdefault("warnings", []).append({"code": "permissions_unverified"})
        return None

    try:
        config = _exec_config(venue, mode)
    except CheckFailure as failure:
        return failed("fields", failure)
    steps.append({"step": "fields", "status": "passed"})
    signer_address = _trait(venue, "signer_address")
    if signer_address is not None:
        # The balance read uses only the public address and never touches the private key; whether
        # the private key derives an address can only be confirmed locally.
        try:
            signer = signer_address(config)
        except CheckFailure as failure:
            return failed("signer", failure)
        steps.append({"step": "signer", "status": "passed", "detail": signer})

    from algorover.venues.account_readers import read_initial_balances

    # When a local step (required fields, signer address) fails, the exchange was never contacted
    # and the result carries no connection path; requests are only sent from here on.
    result["via_proxy"] = bool(resolve_proxy_url())
    result["via_company_proxy"] = bool(company_proxy_url())

    started = time.monotonic()
    try:
        rows = await asyncio.wait_for(read_initial_balances(venue, config, mode, "USDT",
                                                            timeout_seconds=REST_TIMEOUT_SECONDS),
                                      _step_deadline())
    except Exception as error:  # noqa: BLE001 - every exchange failure is a result
        refused = classify(venue, error)
        failed("rest", refused, started)
        if (unverified := unverified_permission(refused)) is not None:
            steps.append(unverified)
            return result
        if refused.code == "authentication_failed" or (refused.code == "permission_missing" and not refused.missing):
            # One refusal code for a bad key, an IP outside the whitelist and a missing permission
            # (Binance -2015), or "permission denied" without saying which (Bybit 10005): ask the
            # exchange what the key may do, and name the permission.
            known = await permission_step()
            if known is not None and known.code in {"permission_missing", "account_mode_unsupported"}:
                result["result"] = known.code
        return result
    rest_step: dict[str, Any] = {"step": "rest", "status": "passed", "elapsed_ms": _elapsed(started)}
    if _trait(venue, "BALANCE_READ_IS_PARTIAL", False):
        result["result"] = "partial"
    steps.append(rest_step)
    result["balances"] = _balances(rows)
    refused = await permission_step()
    if refused is not None:
        result["result"] = refused.code
        return result
    own_funding = _trait(venue, "funding_warnings")
    if own_funding is not None and settlement_currency is not None:
        warnings, account_mode = await own_funding(config, rows, settlement_currency)
        if account_mode is not None:
            result["account_mode"] = account_mode
    elif _trait(venue, "SETTLEMENT_TOTAL_MAY_BE_UNKNOWN", False) and not any(
            row.get("currency") == settlement_currency and row.get("total") is not None for row in rows):
        warnings = []
    else:
        warnings = await _funding_warnings(venue, config, rows)
    if _trait(venue, "PERMISSIONS_ALWAYS_UNVERIFIED", False):
        warnings = [*warnings, {"code": "permissions_unverified"}]
    if warnings:
        result.setdefault("warnings", []).extend(warnings)

    websocket = _websocket_check(venue)
    if websocket is None:
        if not private_subscription:
            steps.append({"step": "websocket", "status": "skipped", "code": "check_not_implemented"})
        return result
    started = time.monotonic()
    try:
        await asyncio.wait_for(websocket(config), WEBSOCKET_TIMEOUT_SECONDS + 5)
    except Exception as error:  # noqa: BLE001
        return failed("websocket", classify(venue, error), started)
    steps.append({"step": "websocket", "status": "passed", "elapsed_ms": _elapsed(started)})
    return result


def _step_deadline() -> float:
    """How long one REST step may take: the longer of one bounded read and the retrying self-signed reads."""
    from algorover.venues.account_readers import READ_DEADLINE_SECONDS

    return max(REST_TIMEOUT_SECONDS, READ_DEADLINE_SECONDS) + STEP_DEADLINE_SECONDS


def _exec_config(venue: str, mode: str) -> Any:
    """The execution client configuration the engine would build (``venues.node_blueprint.build_blueprint``)."""
    from algorover_core.trading.protocol import ProtocolError

    from algorover.venues.adapters import resolve_adapter
    from algorover.venues.node_blueprint import build_blueprint
    from algorover.venues.environment import credential_requirements

    try:
        adapter = resolve_adapter(venue)
    except Exception as error:  # noqa: BLE001 - an unknown venue cannot be checked
        raise CheckFailure("venue_unsupported", None, type(error).__name__) from error
    own_config = _trait(venue, "exec_config")
    if own_config is not None:
        return own_config(adapter, mode)
    missing = [item["field"] for item in credential_requirements(adapter, mode) if item["required"] and not item["configured"]]
    if missing:
        raise CheckFailure("credentials_missing", None, ", ".join(missing))
    try:
        blueprint = build_blueprint(venue=venue, mode=mode, venue_record=_trait(venue, "CHECK_VENUE_RECORD", _DEFAULT_RECORD),
                                    markets=[])
    except ProtocolError as error:
        raise CheckFailure("credentials_missing" if error.code == "credentials_missing" else "venue_unsupported",
                           None, error.code) from error
    except Exception as error:  # noqa: BLE001 - a config that cannot build is a result, not a dead check process
        value_error_code = _trait(venue, "CONFIG_VALUE_ERROR_CODE")
        if isinstance(error, ValueError) and value_error_code is not None:
            raise CheckFailure(value_error_code, None, public_text(str(error))) from error
        raise CheckFailure("unknown_error", None, public_error_text(error)) from error
    return blueprint.exec_clients[blueprint.venue]


def _websocket_check(venue: str) -> Callable[[Any], Awaitable[None]] | None:
    """The venue's private stream check (``credentials.websocket_check``), or None when it has none."""
    return venue_hook(venue, "credentials", "websocket_check")


def _permission_check(venue: str) -> Callable[[Any], Awaitable[bool | str]] | None:
    """The venue's permission check (``credentials.permission_check``), or None when it has none."""
    return venue_hook(venue, "credentials", "permission_check")


# A permission check answers True (what trading needs is granted), False (the exchange has no
# such read for this key or environment), or WITHDRAWAL_ENABLED: granted, and the key may also
# withdraw, which AlgoRover never needs.
WITHDRAWAL_ENABLED = "withdrawal_enabled"


async def _funding_warnings(venue: str, config: Any, rows: list[dict[str, Any]]) -> list[dict[str, str]]:
    """What a passing check must still say: the account cannot start a strategy with these funds."""

    currency = _trait(venue, "SETTLEMENT_CURRENCY")
    own_funding = _trait(venue, "funding_warnings")
    if own_funding is not None and currency is not None:
        warnings, _mode = await own_funding(config, rows, currency)
        return warnings
    if currency is not None:
        return [] if _holds(rows, currency) else [{"code": "balance_empty", "currency": currency}]
    return [{"code": "account_empty"}] if _holds_nothing(rows) else []


def _balances(rows: list[dict[str, Any]]) -> list[dict[str, str]]:
    """The largest non-zero totals, to recognise the account (demo or live, which one)."""
    shown = []
    for row in rows:
        try:
            total = Decimal(str(row.get("total")))
        except (InvalidOperation, ValueError):
            continue
        if total != 0:
            shown.append((total, {"currency": str(row.get("currency")), "total": str(row.get("total"))}))
    return [item for _total, item in sorted(shown, key=lambda pair: -pair[0])[:BALANCES_SHOWN]]


def _holds_nothing(rows: list[dict[str, Any]]) -> bool:
    """Whether every total is a proven zero. An unknown total (None) proves nothing."""
    for row in rows:
        try:
            if Decimal(str(row.get("total"))) != 0:
                return False
        except (InvalidOperation, ValueError):
            return False
    return True


def _holds(rows: list[dict[str, Any]], currency: str) -> bool:
    """Whether the account read shows a positive total of ``currency``."""
    for row in rows:
        if str(row.get("currency", "")).upper() != currency:
            continue
        try:
            if Decimal(str(row.get("total"))) > 0:
                return True
        except (InvalidOperation, ValueError):
            continue
    return False


def _elapsed(started: float | None) -> int | None:
    return None if started is None else int((time.monotonic() - started) * 1000)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
