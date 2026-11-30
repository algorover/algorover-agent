"""Messages of the Host <-> trading service protocol (docs/architecture/design/05 section 4).

Every message is one JSON object. Builders return plain dictionaries; ``validate``
checks a received message before any handler sees it, so malformed input is
rejected at the boundary instead of deep inside the engine.
"""

from __future__ import annotations

import json
import re
from typing import Any

PROTOCOL = "algorover-trading"
PROTOCOL_MAJOR = 1
PROTOCOL_MINOR = 20  # 1.1: market.view, logs.tail; 1.2: events.list before_seq + types, market.view reconcile;
                    # 1.3: prepared.get, logs.tail include_process_output, delivery on unreachable failures;
                    # 1.4: action.blocked, resume admitted like start (instance_limit_reached);
                    # 1.5: reconcile.check (a venue view pending a second look, then settled);
                    # 1.6: position.closed (fills.list shows the position's realized P&L on its closing fill)
                    # 1.7: per-instrument risk projection, failure recovery notes, state context on risk events, and
                    #      strategy.order_blocked
                    # 1.8: reconcile.completed and market.view reconcile carry the unhealthy reason problem (step,
                    #      category, venue code, detail, diagnostic id)
                    # 1.9: engine.get (engine state + seq, the supervisor's liveness probe); instance.admission_changed
                    #      (one account-level event when the slots change)
                    # 1.10: fill.commission_corrected (after a venue report rewrites a fill's commission, the trading
                    #       page refreshes that column; it is not recorded as a new fill)
                    # 1.11: strategy entitlement credential (redeem code validity): instance.prepare / resume carry
                    #       strategy_lease, instance.lease_update, risk reason entitlement_expired, error codes
                    #       entitlement_required / entitlement_expired / strategy_lease_invalid
                    # 1.12: credential signature removed: strategy_lease -> strategy_entitlement (plaintext
                    #       {slug, mode, entitled, expires_at}), instance.lease_update -> instance.entitlement_update,
                    #       strategy_lease_invalid deleted (a format error = arguments_invalid)
                    # 1.13: several trading accounts running at once (ADR 0032): removed trading_account_busy, engine
                    #       state acquiring, capability max_active_engines and node_permit_holder of service.status;
                    #       added memory of service.status and service.memory_changed
                    # 1.14: several markets on one venue (ADR 0033): realized_pnl_by_market of market.view (realized
                    #       P&L per instrument); the view of an instance that declares live_capabilities.multi_market
                    #       carries signal_instruments, and restrictions are linked per the declaration;
                    #       strategy.order_blocked gains the reason signal_instrument_order, and a linked block
                    #       carries blocking_instrument_id
                    # 1.15: market.view.account.preferred_currency is optional and names the wallet currency the
                    #       account card shows; a missing row stays unknown
                    # 1.16: each row of market.view.account.rows carries equity (equity including unrealized P&L, the
                    #       main number of the account card; null when there is no such reading); while the node
                    #       runs the account is read every 6 seconds (kept in memory only), and read_at is the time
                    #       of that read
                    # 1.17: stop and flatten while the market is closed: once the venue accepts the closing orders the
                    #       instance is stopped with reason close_pending (parameter detail is the instruments still
                    #       queued) and gives up its account slot; action cancel_close (a stop that keeps the
                    #       position, cancelling the closing orders); blocked of resume gains close_pending; stop jobs
                    #       no longer have the reason waiting_for_venue_fill
                    # 1.18: fills.list takes an optional group: "order", merging by order (total quantity, average
                    #       price, commission totals per currency, closing P&L, per-fill detail) (EP-516)
                    # 1.19: the instance view carries short_code and created_at (two instances of one strategy version
                    #       are told apart on the trading page)
                    # 1.20: market.view carries quantity_units (instrument id -> what a quantity counts: a coin, a
                    #       contract of ``multiplier`` coins, a share), so pages label quantities and show contract
                    #       quantities as coins; an instrument without an entry stays a plain number
MAX_MESSAGE_BYTES = 1024 * 1024
ENVIRONMENTS = ("production", "local")

# Protocol requests fall into four classes: service commands / account commands / service queries /
# account queries.
# A command must carry an idempotency key of 16-128 characters (the engine de-duplicates by it); a
# query must not. Account-level requests must carry trading_account_key.
# A client with a different major version may only query and call service.drain (so an old service
# can still be drained in the middle of an upgrade).
SERVICE_COMMANDS = frozenset({
    "service.drain", "service.resume_after_upgrade", "settings.set", "engine.restart",
    # Supervisor -> engine only (the supervisor refuses it from other clients).
    "power.resumed",
})
ACCOUNT_COMMANDS = frozenset({
    "engine.archive_and_rebind", "instance.prepare", "instance.start", "instance.set_desired",
    "instance.halt", "instance.release_halt", "instance.delete", "exposure.adopt", "exposure.flatten",
    "instance.entitlement_update",
})
COMMANDS = SERVICE_COMMANDS | ACCOUNT_COMMANDS
SERVICE_QUERIES = frozenset({"service.status", "settings.get"})
ACCOUNT_QUERIES = frozenset({
    "state.snapshot", "engine.get", "events.list", "command.get", "orders.list", "fills.list", "positions.list", "instance.get",
    "market.view", "logs.tail", "prepared.get",
})
QUERIES = SERVICE_QUERIES | ACCOUNT_QUERIES
ACCOUNT_SCOPED = ACCOUNT_COMMANDS | ACCOUNT_QUERIES
# A client speaking a different major version may still inspect and drain the service
# so an interrupted upgrade can be completed (05 section 4.2).
READ_ONLY_ALLOWED = QUERIES | {"service.drain"}

EVENT_TYPES = frozenset({
    "engine.state_changed", "account.rebound", "contract_violation", "stop_policy_suppressed",
    "instance.state_changed", "instance.risk_changed", "instance.admission_changed", "exposure.changed", "intent.changed",
    "fill.recorded", "fill.commission_corrected",
    "account.balance_changed", "command.state_changed", "reconcile.completed", "reconcile.check", "reconcile.discrepancy",
    "strategy_state_too_large", "position.closed", "strategy.order_blocked",
})
SERVICE_EVENT_TYPES = frozenset({"service.state_changed", "service.power_changed", "service.memory_changed",
                                 "service.engine_changed"})

# code -> retry_safe (05 section 5 plus transport-level failures)
ERRORS: dict[str, bool] = {
    "trading_service_unavailable": True,
    # Every request connection is in use by slower requests; nothing was sent.
    "trading_service_busy": True,
    "trading_service_version_mismatch": False,
    "instance_limit_reached": False,
    "instance_not_found": False,
    "instance_state_conflict": False,
    "prepared_intent_expired": False,
    "prepared_intent_not_found": False,
    "exposure_conflict": False,
    "idempotency_conflict": False,
    "idempotency_key_required": False,
    "engine_unavailable": True,
    "venue_capability_insufficient": False,
    # The account's position mode was read and does not match the strategy. The user changes the
    # account (or the strategy); retrying the same deployment does not.
    "position_mode_mismatch": False,
    # The venue can be queried, but this attempt did not get an answer (network, auth, or an
    # unexpected payload). Retrying can succeed.
    "position_mode_unreadable": True,
    # The exchange refused the read for a reason the user fixes at the exchange (API key permission,
    # account type). Retrying the same deployment does not help until that changes.
    "position_mode_permission_denied": False,
    "position_mode_account_unsupported": False,
    # The account is moving between account modes. The exchange finishes it within minutes.
    "position_mode_account_switching": True,
    "venue_account_mismatch": False,
    # The exchange does not list a market the configuration trades / its listing could not be fetched (retry).
    "instrument_not_listed": False,
    "venue_listing_unavailable": True,
    "strategy_contract_unsupported": False,
    "strategy_package_changed": False,
    "strategy_not_installed": False,
    # Strategy entitlements (redeem-code expiry): the account holds no valid entitlement, or its entitlement has lapsed.
    "entitlement_required": False,
    "entitlement_expired": False,
    "credentials_missing": False,
    # The saved API key failed the credential check at prepare (refused, under-permitted, wrong environment):
    # the user fixes it at the exchange or on the credentials page; the same deployment does not pass by retrying.
    "credential_check_failed": False,
    "configuration_invalid": False,
    "journal_unavailable": False,
    "command_not_found": False,
    "arguments_invalid": False,
    "unknown_request": False,
    "read_only_connection": False,
    "environment_mismatch": False,
    "protocol_invalid_message": False,
    "internal_error": False,
}

_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_TRADING_ACCOUNT_KEY = re.compile(r"^ta_[0-9a-f]{32}$")
_IDEMPOTENCY_KEY = re.compile(r"^[\x21-\x7e]{16,128}$")


class ProtocolError(Exception):
    """A protocol-level failure with a code from ``ERRORS``."""

    def __init__(self, code: str, detail: str = "", parameters: dict[str, Any] | None = None) -> None:
        if code not in ERRORS:
            raise ValueError(f"unknown trading protocol error {code!r}")
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail
        self.parameters = dict(parameters or {})

    @property
    def retry_safe(self) -> bool:
        return ERRORS[self.code]


def encode(message: dict[str, Any]) -> bytes:
    data = json.dumps(message, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_MESSAGE_BYTES:
        raise ProtocolError("protocol_invalid_message", "message exceeds 1 MB")
    return data


def decode(data: bytes) -> dict[str, Any]:
    if len(data) > MAX_MESSAGE_BYTES:
        raise ProtocolError("protocol_invalid_message", "message exceeds 1 MB")
    try:
        value = json.loads(data.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError) as error:
        raise ProtocolError("protocol_invalid_message", "message is not UTF-8 JSON") from error
    if not isinstance(value, dict):
        raise ProtocolError("protocol_invalid_message", "message must be a JSON object")
    return value


def _reject_constant(name: str) -> None:
    raise ValueError(f"non-finite number {name}")


# -- builders ---------------------------------------------------------------------

def hello(*, environment: str, client: str, runtime_id: str,
          major: int = PROTOCOL_MAJOR, minor: int = PROTOCOL_MINOR) -> dict[str, Any]:
    return {"type": "hello", "protocol": PROTOCOL, "major": major, "minor": minor,
            "environment": environment, "client": client, "runtime_id": runtime_id}


def welcome(*, environment: str, runtime_id: str, read_only: bool, capabilities: dict[str, Any],
            service: dict[str, Any]) -> dict[str, Any]:
    return {"type": "welcome", "protocol": PROTOCOL, "major": PROTOCOL_MAJOR, "minor": PROTOCOL_MINOR,
            "environment": environment, "runtime_id": runtime_id, "read_only": read_only,
            "capabilities": capabilities, "service": service}


def refused(code: str, detail: str = "") -> dict[str, Any]:
    ProtocolError(code)  # validates the code
    return {"type": "refused", "code": code, "detail": detail}


def request(request_id: str, name: str, *, trading_account_key: str | None = None,
            arguments: dict[str, Any] | None = None, idempotency_key: str | None = None) -> dict[str, Any]:
    message = {"type": "request", "id": request_id, "name": name, "trading_account_key": trading_account_key,
               "arguments": dict(arguments or {}), "idempotency_key": idempotency_key}
    validate(message)
    return message


def response_ok(request_id: str, result: dict[str, Any]) -> dict[str, Any]:
    return {"type": "response", "id": request_id, "ok": True, "result": result}


def response_error(request_id: str, error: ProtocolError) -> dict[str, Any]:
    return {"type": "response", "id": request_id, "ok": False, "error": {
        "code": error.code, "detail": error.detail, "parameters": error.parameters, "retry_safe": error.retry_safe,
    }}


def subscribe(request_id: str, accounts: dict[str, int]) -> dict[str, Any]:
    message = {"type": "subscribe", "id": request_id, "accounts": dict(accounts)}
    validate(message)
    return message


def event(trading_account_key: str, seq: int, event_type: str, ts: str, payload: dict[str, Any]) -> dict[str, Any]:
    if event_type not in EVENT_TYPES:
        raise ValueError(f"unknown event type {event_type!r}")
    return {"type": "event", "trading_account_key": trading_account_key, "seq": seq, "event_type": event_type,
            "ts": ts, "payload": payload}


def service_event(event_type: str, ts: str, payload: dict[str, Any]) -> dict[str, Any]:
    if event_type not in SERVICE_EVENT_TYPES:
        raise ValueError(f"unknown service event type {event_type!r}")
    return {"type": "service_event", "event_type": event_type, "ts": ts, "payload": payload}


def resync(trading_account_key: str, reason: str, last_seq: int | None = None) -> dict[str, Any]:
    """Events continue after ``last_seq`` (when given): subscribers reset their cursor to it."""
    message: dict[str, Any] = {"type": "resync", "trading_account_key": trading_account_key, "reason": reason}
    if last_seq is not None:
        message["last_seq"] = last_seq
    return message


# -- validation -------------------------------------------------------------------

def is_trading_account_key(value: object) -> bool:
    return isinstance(value, str) and bool(_TRADING_ACCOUNT_KEY.fullmatch(value))


def validate(message: dict[str, Any]) -> dict[str, Any]:
    kind = message.get("type")
    if kind == "hello":
        _require(message, {"type", "protocol", "major", "minor", "environment", "client", "runtime_id"})
        if message["protocol"] != PROTOCOL:
            raise ProtocolError("protocol_invalid_message", "unknown protocol")
        if not all(isinstance(message[key], int) and message[key] >= 0 for key in ("major", "minor")):
            raise ProtocolError("protocol_invalid_message", "invalid protocol version")
        if message["environment"] not in ENVIRONMENTS:
            raise ProtocolError("protocol_invalid_message", "invalid environment")
        if not isinstance(message["client"], str) or not _ID.fullmatch(message["client"]):
            raise ProtocolError("protocol_invalid_message", "invalid client name")
        if not isinstance(message["runtime_id"], str) or len(message["runtime_id"]) > 128:
            raise ProtocolError("protocol_invalid_message", "invalid runtime id")
    elif kind == "request":
        _require(message, {"type", "id", "name", "trading_account_key", "arguments", "idempotency_key"})
        if not isinstance(message["id"], str) or not _ID.fullmatch(message["id"]):
            raise ProtocolError("protocol_invalid_message", "invalid request id")
        name = message["name"]
        if name not in COMMANDS | QUERIES:
            raise ProtocolError("unknown_request", str(name)[:64])
        key = message["trading_account_key"]
        if name in ACCOUNT_SCOPED and not is_trading_account_key(key):
            raise ProtocolError("arguments_invalid", "trading_account_key is required")
        if name not in ACCOUNT_SCOPED and key is not None and name != "engine.restart":
            raise ProtocolError("arguments_invalid", "trading_account_key is not allowed")
        if name == "engine.restart" and not is_trading_account_key(key):
            raise ProtocolError("arguments_invalid", "trading_account_key is required")
        if not isinstance(message["arguments"], dict):
            raise ProtocolError("arguments_invalid", "arguments must be an object")
        idempotency_key = message["idempotency_key"]
        if name in COMMANDS:
            if not isinstance(idempotency_key, str) or not _IDEMPOTENCY_KEY.fullmatch(idempotency_key):
                raise ProtocolError("idempotency_key_required", name)
        elif idempotency_key is not None:
            raise ProtocolError("arguments_invalid", "queries do not take an idempotency key")
    elif kind == "subscribe":
        _require(message, {"type", "id", "accounts"})
        accounts = message["accounts"]
        if not isinstance(accounts, dict) or len(accounts) > 64:
            raise ProtocolError("protocol_invalid_message", "invalid subscription")
        for key, since in accounts.items():
            if not is_trading_account_key(key) or not isinstance(since, int) or since < 0:
                raise ProtocolError("protocol_invalid_message", "invalid subscription cursor")
    else:
        raise ProtocolError("protocol_invalid_message", "unknown message type")
    return message


def _require(message: dict[str, Any], keys: set[str]) -> None:
    if set(message) != keys:
        raise ProtocolError("protocol_invalid_message", f"expected keys {sorted(keys)}")
