"""Host binding to the trading service (docs/architecture/design/05 section 1.1, 10 section 4).

Operations whose binding starts with ``trading.`` are sent to the trading service
supervisor over the trading protocol. The Host itself does not know who is signed in or
how a preset resolves; both come from the Live product (``identity.status`` and
``strategy.configuration.resolve`` bindings), so this module stays independent of how
product services are hosted.
"""

from __future__ import annotations

import contextvars
from dataclasses import dataclass
import logging
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Callable

from algorover_core.trading.accounts import trading_account_key
from algorover_core.trading.endpoints import read_auth_token, supervisor_address, transport_family
from algorover_core.trading import protocol
from algorover_core.trading.protocol import ProtocolError
from algorover_core.trading.quantity_units import valid_unit
from algorover_core.trading.transport import TradingClient

from algorover_runtime_host.application.service import BindingFailure, BindingResult
from algorover_runtime_host.contracts.operation import EffectCertainty, RecoveryDirective

LOGGER = logging.getLogger("algorover.host.trading")
QUERY_TIMEOUT = 5.0
COMMAND_TIMEOUT = 15.0
PREPARE_TIMEOUT = 60.0
EVENTS_TIMEOUT = 30.0
# Several trading accounts run at once (ADR 0032) and share this client. Enough connections for a
# handful of accounts read together, and a bound on how many queries one account may have waiting for
# an answer: an engine that stops answering holds that many connections, never all of them.
POOL_SIZE = 12
ACCOUNT_QUERY_LIMIT = 3
# How long a query waits for one of its account's places before it is answered as not sent.
ACCOUNT_QUERY_WAIT_SECONDS = 2.0

# binding -> (protocol request, account scoped, fixed arguments)
# Mapping from Host operation bindings to tradingd protocol requests. Note that resume / stop both map to
# instance.set_desired and differ only in the fixed argument desired; for "account scoped" requests the Host
# has to compute trading_account_key.
_ROUTES: dict[str, tuple[str, bool, dict[str, Any]]] = {
    "trading.service.status": ("service.status", False, {}),
    "trading.settings.get": ("settings.get", False, {}),
    "trading.settings.set": ("settings.set", False, {}),
    "trading.engine.restart": ("engine.restart", True, {}),
    "trading.state.snapshot": ("state.snapshot", True, {}),
    "trading.market.view": ("market.view", True, {}),
    "trading.logs.tail": ("logs.tail", True, {}),
    "trading.events.list": ("events.list", True, {}),
    "trading.command.get": ("command.get", True, {}),
    "trading.orders.list": ("orders.list", True, {}),
    "trading.fills.list": ("fills.list", True, {}),
    "trading.positions.list": ("positions.list", True, {}),
    "trading.instance.get": ("instance.get", True, {}),
    "trading.instance.prepare": ("instance.prepare", True, {}),
    "trading.instance.start": ("instance.start", True, {}),
    "trading.instance.resume": ("instance.set_desired", True, {"desired": "running"}),
    "trading.instance.stop": ("instance.set_desired", True, {"desired": "stopped"}),
    "trading.instance.halt": ("instance.halt", True, {}),
    "trading.instance.release_halt": ("instance.release_halt", True, {}),
    "trading.instance.delete": ("instance.delete", True, {}),
    "trading.exposure.adopt": ("exposure.adopt", True, {}),
    "trading.exposure.flatten": ("exposure.flatten", True, {}),
    "trading.engine.archive_and_rebind": ("engine.archive_and_rebind", True, {}),
    # Not one protocol request: reads the account's instances, checks their entitlements, pushes them (instance.entitlement_update).
    "trading.entitlement.refresh": ("instance.entitlement_update", True, {}),
}
_QUERIES = protocol.QUERIES  # the protocol's own list: a new query cannot be mistaken for a command
# Attended commands whose confirmation shows what they will touch (the stop review, ADR 0022).
# Keyed by binding: resume is also ``instance.set_desired``.
_REVIEWED = {"trading.instance.stop": "stop", "trading.instance.halt": "halt", "trading.exposure.flatten": "flatten"}
_OPEN_INTENT_STATES = frozenset({"new", "submitting", "accepted", "partially_filled", "unresolved"})
_REVIEW_ROWS = 20
_LOCATOR = ("venue", "mode", "idempotency_key")
# Strategy entitlements (redeem-code expiry): deploys and resumes carry one, and the entitlements of the signed-in
# user's accounts are pushed again in the background (``EntitlementRefresher``) once the last push of an account is
# older than this, whether or not anyone reads its state (renewals, revocations on an unattended machine).
ENTITLEMENT_REFRESH_SECONDS = 600.0
# The first background round after the Host starts, and the next try while nobody is signed in, the trading service
# cannot be asked, or a round could not finish.
ENTITLEMENT_FIRST_DELAY_SECONDS = 5.0
ENTITLEMENT_RETRY_SECONDS = 30.0


def trading_operation_bindings(client: "TradingServiceClient", context: "ProductContext",
                               refresher: "EntitlementRefresher | None" = None) -> dict:
    """Live-profile bindings for every ``trading.`` binding of the registry; they share one entitlement refresher."""
    from algorover_core.contracts.runtime_manifest import RuntimeProfile

    shared = refresher if refresher is not None else EntitlementRefresher(client, context)
    return {(RuntimeProfile.LIVE, binding): TradingOperationBinding(binding, client, context, shared)
            for binding in _ROUTES}


class TradingServiceClient:
    """One lazily connected client to the environment's trading service supervisor."""

    def __init__(self, state_root: Path, environment: str, runtime_id: str) -> None:
        self.state_root = state_root
        self.environment = environment
        self.runtime_id = runtime_id
        self._client: TradingClient | None = None
        self._lock = threading.Lock()
        self._query_places: dict[str, threading.BoundedSemaphore] = {}  # trading account -> its concurrent queries

    def request(self, name: str, *, trading_account_key: str | None, arguments: dict[str, Any],
                idempotency_key: str | None, timeout: float) -> dict[str, Any]:
        # A long poll (events.list waiting for new events) waits by design: it takes no place, so it
        # cannot make the account's ordinary reads look stuck.
        long_poll = name == "events.list" and bool(arguments.get("wait_seconds"))
        if trading_account_key is None or name not in _QUERIES or long_poll:
            return self._send(name, trading_account_key, arguments, idempotency_key, timeout)
        with self._lock:
            place = self._query_places.setdefault(trading_account_key, threading.BoundedSemaphore(ACCOUNT_QUERY_LIMIT))
        if not place.acquire(timeout=min(timeout, ACCOUNT_QUERY_WAIT_SECONDS)):
            raise ProtocolError("trading_service_busy", "this trading account's queries are still waiting for answers",
                                {"delivery": "not_sent"})
        try:
            return self._send(name, trading_account_key, arguments, idempotency_key, timeout)
        finally:
            place.release()

    def _send(self, name: str, trading_account_key: str | None, arguments: dict[str, Any],
              idempotency_key: str | None, timeout: float) -> dict[str, Any]:
        with self._lock:
            if self._client is None:
                try:
                    token = read_auth_token(self.state_root)
                except (FileNotFoundError, PermissionError) as error:
                    raise ProtocolError("trading_service_unavailable", "the trading service is not installed") from error
                self._client = TradingClient(supervisor_address(self.environment, self.state_root), transport_family(), token,
                                             environment=self.environment, client_name="host-live",
                                             runtime_id=self.runtime_id, pool_size=POOL_SIZE)
            client = self._client
        return client.request(name, trading_account_key=trading_account_key, arguments=arguments,
                              idempotency_key=idempotency_key, timeout=timeout)

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                self._client.close()
                self._client = None


@dataclass(frozen=True)
class ProductContext:
    """How the binding asks the Live product for the signed-in account and a configuration."""

    account_ref: Callable[[], str]
    resolve_configuration: Callable[[dict[str, Any]], dict[str, Any]]
    # strategy slugs -> [{strategy_slug, entitlement}] (Live ``strategy.entitlement.check``)
    strategy_entitlements: Callable[[list[str]], list[dict[str, Any]]]
    # Renews the Server's company network proxy answer before a start (Live ``network.proxy.get``)
    refresh_network_proxy: Callable[[], None] = lambda: None
    # strategy slugs -> those whose installed package no longer exists (same Live answer); asked
    # only to explain a missing entitlement
    strategies_not_installed: Callable[[list[str]], list[str]] = lambda strategy_slugs: []


def product_context(identity_binding: Any, resolve_binding: Any, entitlement_binding: Any,
                    network_proxy_binding: Any = None) -> ProductContext:
    """Adapt the Live product's ``identity.status``, ``strategy.configuration.resolve``,
    ``strategy.entitlement.check`` and ``network.proxy.get`` bindings."""

    def account_ref() -> str:
        output = _completed_output(identity_binding.invoke({}))
        # state "unavailable": the Marketplace could not answer the renewal; Live keeps the saved
        # account bound, so local trading work goes on under it (remote checks fail on their own).
        known = output.get("authenticated") or output.get("state") == "unavailable"
        value = output.get("account_ref") if known else None
        if not isinstance(value, str) or not value:
            raise BindingFailure.known_no_effect("account_required", retry_safe=False, recovery=None)
        return value

    def resolve(arguments: dict[str, Any]) -> dict[str, Any]:
        return _completed_output(resolve_binding.invoke(arguments))

    def strategy_entitlements(strategy_slugs: list[str]) -> list[dict[str, Any]]:
        items = _completed_output(entitlement_binding.invoke({"strategy_slugs": strategy_slugs})).get("entitlements")
        if not isinstance(items, list) or not all(isinstance(item, dict) and isinstance(item.get("entitlement"), dict)
                                                  for item in items):
            raise BindingFailure.known_no_effect("owner_output_contract_violation", retry_safe=False, recovery=None)
        return items

    def strategies_not_installed(strategy_slugs: list[str]) -> list[str]:
        value = _completed_output(entitlement_binding.invoke({"strategy_slugs": strategy_slugs})).get("not_installed")
        return [slug for slug in value if isinstance(slug, str)] if isinstance(value, list) else []

    def refresh_network_proxy() -> None:
        if network_proxy_binding is None:
            return
        try:
            network_proxy_binding.invoke({"only_if_enabled": True})
        except BindingFailure:
            pass  # the engine uses the last answer; the start does not depend on this check

    return ProductContext(account_ref, resolve, strategy_entitlements, refresh_network_proxy, strategies_not_installed)


def _completed_output(result: Any) -> dict[str, Any]:
    if not isinstance(result, BindingResult) or result.status != "completed" or not isinstance(result.output, dict):
        raise BindingFailure.known_no_effect("owner_output_contract_violation", retry_safe=False, recovery=None)
    return result.output


class EntitlementRefresher:
    """Pushes strategy entitlements to the engines of the signed-in user's trading accounts (redeem-code expiry).

    One background thread, started and closed with the Host, pushes:

    - shortly after start, then for each account once its last push is ``interval`` old; the accounts are the
      engines of ``service.status`` that belong to the signed-in user and run (nobody needs to read state);
    - an account whose state is read when its last push is ``interval`` old (``refresh_if_due``);
    - every account at once, whatever the interval, after an entitlement changed (``refresh_everyone``).

    Nobody signed in or the trading service out of reach: the round is skipped quietly and tried again after
    ``retry`` (a pending ``refresh_everyone`` waits for it). Every push, the browser's ``trading.entitlement.refresh``
    included, runs under its account's lock and records its start: pushes of one account never overlap and one
    interval holds for all of them, while a push asked for one account does not wait for a round over the others
    (several trading accounts run at once, ADR 0032). A failed push is logged (``trading.entitlement.refresh_failed``) and counts as a push.
    """

    def __init__(self, client: TradingServiceClient, context: ProductContext, *,
                 interval: float = ENTITLEMENT_REFRESH_SECONDS, retry: float = ENTITLEMENT_RETRY_SECONDS,
                 first_delay: float = ENTITLEMENT_FIRST_DELAY_SECONDS) -> None:
        self._client = client
        self._context = context
        self.interval = interval
        self.retry = retry
        self.first_delay = first_delay
        self._pushed: dict[str, float] = {}  # account -> monotonic start of its last push
        self._due: set[str] = set()  # accounts a state read found due
        self._everyone = False  # an entitlement changed: push every account now
        self._lock = threading.Lock()  # guards the three above and the thread
        self._push_locks: dict[str, threading.Lock] = {}  # one push at a time per trading account
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        with self._lock:
            if self._thread is not None or self._stop.is_set():
                return
            self._thread = threading.Thread(target=self._run, name="algorover-entitlement-refresh", daemon=True)
            self._thread.start()

    def close(self, timeout: float = 5.0) -> None:
        """Stop the thread; a push in progress ends within its request timeouts (the thread is a daemon)."""
        self._stop.set()
        self._wake.set()
        with self._lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def _running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def push(self, key: str) -> list[str]:
        """Check the entitlements of every strategy the account's instances run and hand them to its
        engine now; returns the instances whose entitlement changed."""
        with self._lock:
            push_lock = self._push_locks.setdefault(key, threading.Lock())
        with push_lock:
            with self._lock:
                self._pushed[key] = time.monotonic()
            try:
                snapshot = self._client.request("state.snapshot", trading_account_key=key, arguments={},
                                                idempotency_key=None, timeout=QUERY_TIMEOUT)
                slugs = sorted({str((item.get("strategy") or {}).get("slug")) for item in snapshot.get("instances") or []
                                if isinstance(item, dict) and (item.get("strategy") or {}).get("slug")})
                if not slugs:
                    return []
                entitlements = {item["entitlement"].get("slug"): item["entitlement"]
                                for item in self._context.strategy_entitlements(slugs)}
                output = self._client.request("instance.entitlement_update", trading_account_key=key,
                                              arguments={"entitlements": [entitlements[slug] for slug in sorted(entitlements)]},
                                              idempotency_key="entitlement-" + secrets.token_hex(12),
                                              timeout=COMMAND_TIMEOUT)
            except ProtocolError as error:
                raise _failure(error, command=False) from error
            return list((output.get("result") or {}).get("instance_ids") or [])

    def refresh_if_due(self, key: str) -> None:
        """A state read of ``key``: the thread pushes it when its last push is ``interval`` old."""
        if not self._running():
            return
        with self._lock:
            last = self._pushed.get(key)
            if last is not None and time.monotonic() - last < self.interval:
                return
            self._pushed[key] = time.monotonic()  # a second read before the push does not ask again
            self._due.add(key)
        self._wake.set()

    def refresh_everyone(self) -> None:
        """An entitlement changed (a redeemed code): the thread pushes every account of the user now."""
        with self._lock:
            self._everyone = True
        self._wake.set()

    def _run(self) -> None:
        next_round = time.monotonic() + self.first_delay
        while True:
            self._wake.wait(max(0.0, next_round - time.monotonic()))
            self._wake.clear()
            if self._stop.is_set():
                return
            with self._lock:
                due, self._due = sorted(self._due), set()
                everyone, self._everyone = self._everyone, False
            if not everyone:  # a round for everyone covers these
                for key in due:
                    # Each push in a fresh context: Live binds the signed-in account to the calling context.
                    contextvars.Context().run(self._push_logged, key, "state_read")
            if everyone or time.monotonic() >= next_round:
                next_round = time.monotonic() + contextvars.Context().run(self._round, everyone)

    def _round(self, everyone: bool) -> float:
        """Push the accounts that are due (all of them when ``everyone``); returns seconds until the next round."""
        try:
            keys = self._accounts()
        except Exception as error:  # noqa: BLE001 - the thread must outlive any owner failure
            keys = None
            _log_refresh_failed(error, "round")
        if keys is None:
            if everyone:
                with self._lock:
                    self._everyone = True  # still owed once the user and the service can be reached
            return self.retry
        for key in keys:
            if self._stop.is_set():
                break
            with self._lock:
                last = self._pushed.get(key)
                if not everyone and last is not None and time.monotonic() - last < self.interval:
                    continue
                self._pushed[key] = time.monotonic()
            self._push_logged(key, "entitlement_changed" if everyone else "interval")
        with self._lock:
            starts = [self._pushed[key] for key in keys if key in self._pushed]
        if not starts:
            return self.interval
        return max(1.0, min(starts) + self.interval - time.monotonic())

    def _accounts(self) -> list[str] | None:
        """The signed-in user's trading accounts whose engine runs; None when nobody is signed in or
        the trading service cannot be asked."""
        try:
            account_ref = self._context.account_ref()
        except BindingFailure:
            return None
        try:
            status = self._client.request("service.status", trading_account_key=None, arguments={},
                                          idempotency_key=None, timeout=QUERY_TIMEOUT)
        except ProtocolError:
            return None
        engines = status.get("engines") if isinstance(status, dict) else None
        return sorted({engine["trading_account_key"] for engine in engines or []
                       if isinstance(engine, dict) and engine.get("account_ref") == account_ref
                       and engine.get("process") == "running" and isinstance(engine.get("trading_account_key"), str)})

    def _push_logged(self, key: str, trigger: str) -> None:
        try:
            self.push(key)
        except Exception as error:  # noqa: BLE001 - the next round tries again
            _log_refresh_failed(error, trigger)


def _log_refresh_failed(error: BaseException, trigger: str) -> None:
    LOGGER.warning("strategy entitlements not refreshed", extra={
        "event": "trading.entitlement.refresh_failed",
        "params": {"error": type(error).__name__, "code": getattr(error, "code", None), "trigger": trigger}})


class EntitlementChangeBinding:
    """A Live binding whose success changes the user's strategy entitlements (``redeem.code.claim``):
    a completed result has every trading account's entitlements pushed at once."""

    def __init__(self, owner: Any, refresher: EntitlementRefresher) -> None:
        self.owner = owner
        self.refresher = refresher

    def invoke(self, arguments: object) -> Any:
        result = self.owner.invoke(arguments)
        if isinstance(result, BindingResult) and result.status == "completed":
            self.refresher.refresh_everyone()
        return result


class TradingOperationBinding:
    def __init__(self, binding: str, client: TradingServiceClient, context: ProductContext,
                 refresher: EntitlementRefresher | None = None) -> None:
        self._request, self._account_scoped, self._fixed = _ROUTES[binding]
        self._binding = binding
        self._client = client
        self._context = context
        self._entitlements = refresher if refresher is not None else EntitlementRefresher(client, context)

    def invoke(self, arguments: object) -> BindingResult:
        if not isinstance(arguments, dict):
            raise BindingFailure.known_no_effect("invalid_input", retry_safe=False,
                                                 recovery=RecoveryDirective.from_dict({"kind": "correct_input"}))
        idempotency_key = arguments.get("idempotency_key") if self._request not in _QUERIES else None
        payload = {key: value for key, value in arguments.items() if key not in _LOCATOR}
        payload.update(self._fixed)
        key = None
        if self._account_scoped:
            account_ref, key = self._account_key(arguments)
            if self._binding == "trading.entitlement.refresh":
                return BindingResult.completed({"instance_ids": self._entitlements.push(key), "trading_account_key": key},
                                               EffectCertainty.APPLIED, retry_safe=False)
            if self._binding in {"trading.instance.prepare", "trading.instance.start", "trading.instance.resume"}:
                # The engine reads the account's company network proxy switch when it builds its node.
                self._context.refresh_network_proxy()
            if self._request == "instance.prepare":
                payload = self._prepare_arguments(arguments, account_ref)
                payload["strategy_entitlement"] = self._entitlement(payload["strategy_slug"])
            elif self._binding == "trading.instance.resume":
                payload["strategy_entitlement"] = self._entitlement(self._instance_strategy(key, payload.get("instance_id")))
        timeout = (PREPARE_TIMEOUT if self._request == "instance.prepare" else
                   EVENTS_TIMEOUT if self._request == "events.list" else
                   QUERY_TIMEOUT if self._request in _QUERIES else COMMAND_TIMEOUT)
        try:
            output = self._client.request(self._request, trading_account_key=key, arguments=payload,
                                          idempotency_key=idempotency_key, timeout=timeout)
        except ProtocolError as error:
            raise _failure(error, command=self._request not in _QUERIES) from error
        if self._request in _QUERIES:
            if self._request == "state.snapshot" and key is not None:
                self._entitlements.refresh_if_due(key)
            return BindingResult.completed(output, EffectCertainty.KNOWN_NO_EFFECT, retry_safe=True)
        if key is not None:
            output = {**output, "trading_account_key": key}
        return BindingResult.completed(output, EffectCertainty.APPLIED, retry_safe=False)

    def confirmation_details(self, arguments: object) -> dict[str, Any] | None:
        """What the user confirms: the frozen prepared intent of a start (``prepared.get``), or the
        review of a stop, halt or flatten (what it will touch at the exchange).

        Called before the confirmation is registered; an expired or unknown prepared
        intent fails here, so the user is never asked to confirm it.
        """
        if self._binding in _REVIEWED:
            return self._stop_review(arguments)
        if self._request != "instance.start":
            return None
        if not isinstance(arguments, dict):
            raise BindingFailure.known_no_effect("invalid_input", retry_safe=False,
                                                 recovery=RecoveryDirective.from_dict({"kind": "correct_input"}))
        _account_ref, key = self._account_key(arguments)
        try:
            output = self._client.request("prepared.get", trading_account_key=key,
                                          arguments={"prepared_ref": arguments.get("prepared_ref")},
                                          idempotency_key=None, timeout=QUERY_TIMEOUT)
        except ProtocolError as error:
            raise _failure(error, command=False) from error
        prepared = output.get("prepared") if isinstance(output, dict) else None
        if not isinstance(prepared, dict):
            raise BindingFailure.known_no_effect("owner_output_contract_violation", retry_safe=False, recovery=None)
        return {"kind": "trading_prepared_intent", "prepared": prepared}

    def _stop_review(self, arguments: object) -> dict[str, Any] | None:
        """The instance's (or instrument's) positions and open orders, read just before the user decides.

        A read that fails leaves the review incomplete; it never keeps the user from stopping.
        """
        if not isinstance(arguments, dict):
            return None
        try:
            _account_ref, key = self._account_key(arguments)
        except BindingFailure:
            return None

        def query(name: str, query_arguments: dict[str, Any]) -> dict[str, Any] | None:
            try:
                output = self._client.request(name, trading_account_key=key, arguments=query_arguments,
                                              idempotency_key=None, timeout=QUERY_TIMEOUT)
            except ProtocolError:
                return None
            return output if isinstance(output, dict) else None

        operation = _REVIEWED[self._binding]
        instance_id = arguments.get("instance_id") if isinstance(arguments.get("instance_id"), str) else None
        instrument_id = arguments.get("instrument_id") if isinstance(arguments.get("instrument_id"), str) else None
        instance = query("instance.get", {"instance_id": instance_id}) if instance_id else None
        market = query("market.view", {})
        snapshot = query("state.snapshot", {})

        def owned(item: Any) -> bool:
            if not isinstance(item, dict):
                return False
            return item.get("instance_id") == instance_id if instance_id else item.get("instrument_id") == instrument_id

        view = (instance or {}).get("instance") if isinstance((instance or {}).get("instance"), dict) else {}
        summary = (instance or {}).get("spec_summary") if isinstance((instance or {}).get("spec_summary"), dict) else {}
        positions = [item for item in (market or {}).get("positions") or [] if owned(item)][:_REVIEW_ROWS]
        orders = [item for item in (snapshot or {}).get("open_intents") or []
                  if owned(item) and item.get("state") in _OPEN_INTENT_STATES][:_REVIEW_ROWS]
        complete = market is not None and snapshot is not None and (instance is not None or instance_id is None)
        prices_known = bool((market or {}).get("node_running"))
        if str(arguments.get("venue", "")).upper() == "DYDX" and arguments.get("mode") == "demo":
            account = (market or {}).get("account")
            reconcile = (market or {}).get("reconcile")
            # A successful request does not mean the private stream and the account have been reconciled; an unverified empty list cannot prove there are no positions.
            verified = (isinstance(account, dict) and account.get("stale") is False
                        and isinstance(reconcile, dict) and reconcile.get("healthy") is True
                        and reconcile.get("stale") is False
                        and isinstance((market or {}).get("positions"), list)
                        and not (market or {}).get("readonly"))
            complete = bool(complete and verified and isinstance((snapshot or {}).get("open_intents"), list)
                            and (instance_id is None or view))
            if not verified:
                positions = []
                prices_known = False
        units = (market or {}).get("quantity_units")

        def unit_of(item: dict[str, Any]) -> dict[str, str] | None:
            return valid_unit(units.get(item.get("instrument_id"))) if isinstance(units, dict) else None

        return {
            "kind": "trading_stop_review",
            "operation": operation,
            "stop_policy": (arguments.get("stop_policy") or "keep") if operation == "stop" else None,
            "venue": str(arguments.get("venue", "")).upper(), "mode": arguments.get("mode"),
            "instance": None if not view else {
                "instance_id": view.get("instance_id"), "display_name": summary.get("display_name"),
                "strategy": view.get("strategy"), "actual_state": (view.get("actual") or {}).get("state"),
                "actual_reason": ((view.get("actual") or {}).get("reason") or {}).get("code"),
            },
            "instrument_id": instrument_id,
            # quantity_unit says what the quantity counts (coins, contracts of so many coins, shares); null
            # when the engine does not know the instrument's unit, and the quantity is then a plain number.
            "positions": [{**{key: item.get(key) for key in ("instrument_id", "side", "quantity", "avg_px_open", "mark_price",
                                                             "unrealized_pnl", "currency")},
                           "quantity_unit": unit_of(item)} for item in positions],
            "open_orders": [{**{key: item.get(key) for key in ("instrument_id", "side", "order_type", "quantity", "price",
                                                               "reduce_only", "state")},
                             "quantity_unit": unit_of(item)} for item in orders],
            "prices_known": prices_known,
            "complete": complete,
            "read_at": (market or {}).get("updated_at"),
        }

    def _entitlement(self, strategy_slug: str) -> dict[str, Any]:
        """The entitlement the engine checks before running ``strategy_slug`` (Live asks the Server
        about redeem-code strategies)."""
        items = self._context.strategy_entitlements([strategy_slug])
        entitlement = next((item["entitlement"] for item in items if item.get("strategy_slug") == strategy_slug), None)
        if entitlement is None:  # Live cannot tell which strategy governs it (a custom copy whose package is gone)
            # A deleted package is said as that: no redeem code brings it back.
            code = ("strategy_not_installed" if strategy_slug in self._context.strategies_not_installed([strategy_slug])
                    else "entitlement_required")
            raise BindingFailure.known_no_effect(code, retry_safe=False, recovery=None)
        return entitlement

    def _instance_strategy(self, key: str, instance_id: Any) -> str:
        try:
            output = self._client.request("instance.get", trading_account_key=key, arguments={"instance_id": instance_id},
                                          idempotency_key=None, timeout=QUERY_TIMEOUT)
        except ProtocolError as error:
            raise _failure(error, command=False) from error
        slug = ((output.get("instance") or {}).get("strategy") or {}).get("slug") if isinstance(output, dict) else None
        if not isinstance(slug, str) or not slug:
            raise BindingFailure.known_no_effect("owner_output_contract_violation", retry_safe=False, recovery=None)
        return slug

    def _account_key(self, arguments: dict[str, Any]) -> tuple[str, str]:
        account_ref = self._context.account_ref()
        try:
            return account_ref, trading_account_key(self._client.environment, account_ref,
                                                    str(arguments["venue"]).upper(), str(arguments["mode"]))
        except (KeyError, ValueError) as error:
            raise BindingFailure.known_no_effect("invalid_input", retry_safe=False,
                                                 recovery=RecoveryDirective.from_dict({"kind": "correct_input"})) from error

    def _prepare_arguments(self, arguments: dict[str, Any], account_ref: str) -> dict[str, Any]:
        resolved = self._context.resolve_configuration({
            "strategy_slug": arguments["strategy_slug"], "strategy_version": arguments["strategy_version"],
            "preset": arguments["preset"], "overrides": arguments["overrides"], "account_ref": account_ref,
        })
        configuration = resolved.get("resolved_configuration") or {}
        selected = str(configuration.get("venue") or "").upper()
        if selected and selected != str(arguments["venue"]).upper():
            raise BindingFailure.known_no_effect("configuration_invalid", retry_safe=False,
                                                 recovery=RecoveryDirective.from_dict({"kind": "correct_input"}))
        return {"account_ref": account_ref, "venue": str(arguments["venue"]).upper(), "mode": arguments["mode"],
                **{name: resolved[name] for name in ("strategy_slug", "strategy_version", "package_digest",
                                                     "config_schema_digest", "resolved_configuration")}}


def _failure(error: ProtocolError, *, command: bool) -> BindingFailure:
    sent_without_reply = error.code in {"trading_service_unavailable", "engine_unavailable", "protocol_invalid_message"} \
        and error.parameters.get("delivery") == "sent"
    if command and sent_without_reply:
        # The command reached the service or the engine and no answer came back; whether
        # the engine recorded it is unknown. The same idempotency key reads or repeats it safely.
        return BindingFailure.unknown("trading_command_outcome_unknown",
                                      recovery=RecoveryDirective.from_dict({"kind": "read_status",
                                                                            "reference_field": "idempotency_key"}))
    recovery = RecoveryDirective.from_dict({"kind": "retry_later", "minimum_delay_seconds": 2, "max_attempts": 5}) \
        if error.retry_safe else None
    # The parameters say what conflicted (for example {"actual": "stopping"}); the page words its message by them.
    parameters = {name: value for name, value in (error.parameters or {}).items() if name != "delivery"}
    return BindingFailure.known_no_effect(error.code, retry_safe=error.retry_safe, recovery=recovery,
                                          parameters=parameters or None)
