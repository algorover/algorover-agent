"""Which strategy instances use an installed strategy (asks the trading service).

Replaces the per-strategy ``running.json`` registry of v1 trading runs. Removing or
replacing a strategy package is refused while an instance of the signed-in user would
run it again: desired ``running``, or not yet fully stopped. Removing it is also refused
while a stopped instance still holds positions or orders (``strategy_holdings``).

Also the product's other read-only questions to the trading service: each account's engine
and snapshot, and an account's log tail (failure diagnostics).

Several trading accounts run at once (ADR 0032): the accounts are read side by side, so the wait
is the slowest account's and not the sum of all of them.

A read that never reached the trading service (the connection was refused or every connection was
busy) is sent again: one lost connection attempt is not "the service cannot be asked".
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
import time
from typing import Any

from algorover_core.trading.endpoints import read_auth_token, supervisor_address, transport_family
from algorover_core.trading.footprint import footprints
from algorover_core.trading.protocol import ProtocolError
from algorover_core.trading.transport import TradingClient

from algorover.platform.paths import active_account_key, state_root


# Accounts read at once: the client's own connection count (``transport.POOL_SIZE``).
ACCOUNT_READS = 4
# How long one account's snapshot is waited for by a page read.
SNAPSHOT_TIMEOUT_SECONDS = 5.0
# The check before a package is replaced or removed runs in a task process or the CLI, which have no
# Host deadline: it waits longer, and also for an engine that is starting or restarting (the
# supervisor holds such a request for up to its ``ENGINE_WAIT_SECONDS``, 10 s).
USAGE_CHECK_TIMEOUT_SECONDS = 15.0
WAITED_PROCESS_STATES = frozenset({"starting", "backoff"})
# Waits before a read that never reached the service is sent again (two more attempts).
READ_RETRY_SECONDS = (0.2, 0.5)
NOT_DELIVERED_CODES = frozenset({"trading_service_unavailable", "trading_service_busy"})
# Instances named in a refusal (its failure parameters stay small).
REFUSAL_INSTANCES = 10


class StrategyUsageUnknown(RuntimeError):
    """The trading service could not be asked; the package cannot be proven unused. ``engine`` is
    the trading account that did not answer, when the failure belongs to one account."""

    def __init__(self, reason: str, engine: dict[str, Any] | None = None) -> None:
        super().__init__(reason if engine is None else f"{reason}: {engine.get('venue')} {engine.get('mode')}")
        self.reason = reason
        self.engine = engine


class StrategyUsageRefusal(ValueError):
    """The package may not be replaced or removed now. ``code`` and ``parameters`` are the failure
    a caller reports (``strategy_in_use``, ``strategy_has_exposure`` or
    ``trading_service_unavailable``); the message is the command line's text."""

    def __init__(self, message: str, code: str, parameters: dict[str, Any]) -> None:
        super().__init__(message)
        self.code = code
        self.parameters = parameters


def _environment() -> str:
    return "local" if os.environ.get("ALGOROVER_ENV") == "local" else "production"


def _client() -> TradingClient | None:
    """A client of the trading service; None when it has never run for this state root."""
    try:
        token = read_auth_token(state_root())
    except (FileNotFoundError, PermissionError):
        return None
    environment = _environment()
    return TradingClient(supervisor_address(environment, state_root()), transport_family(), token, environment=environment,
                         client_name="live-product", runtime_id=os.environ.get("ALGOROVER_RUNTIME_ID", "unknown"))


def _read(client: TradingClient, name: str, *, timeout: float, trading_account_key: str | None = None) -> dict[str, Any]:
    """One read of the trading service, sent again when it never got there: several accounts are
    read at once, and a connection the service did not accept in time is refused, not queued."""
    for wait in (*READ_RETRY_SECONDS, None):
        try:
            return client.request(name, trading_account_key=trading_account_key, timeout=timeout)
        except ProtocolError as error:
            if (wait is None or error.code not in NOT_DELIVERED_CODES
                    or error.parameters.get("delivery") != "not_sent"):
                raise
            time.sleep(wait)
    raise AssertionError("unreachable")


def account_trading_snapshots(account_ref: str | None = None, *, partial: bool = False,
                              timeout: float = SNAPSHOT_TIMEOUT_SECONDS,
                              ) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
    """``(engine entry of service.status, state.snapshot or None)`` for each trading account of
    ``account_ref`` (default: the signed-in user). Empty when the trading service never ran;
    raises ``StrategyUsageUnknown`` when it cannot be asked.

    The accounts are read at the same time. An account whose running engine does not answer raises
    ``StrategyUsageUnknown`` naming it (a package cannot be proven unused without every account);
    with ``partial`` it is returned without a snapshot instead, so a caller that only reports what
    it can see (failure diagnostics) keeps the other accounts.

    ``timeout`` is the wait for one account. A caller that can wait longer than the supervisor
    holds a request for a starting engine also asks the accounts whose engine is starting or
    restarting, instead of getting no snapshot for them."""
    client = _client()
    if client is None:
        return []  # the trading service has never run for this state root
    account = account_ref if account_ref is not None else active_account_key()
    asked = {"running"} | (WAITED_PROCESS_STATES if timeout >= USAGE_CHECK_TIMEOUT_SECONDS else set())

    def snapshot(engine: dict[str, Any]) -> dict[str, Any] | ProtocolError | None:
        if engine.get("process") not in asked:
            return None
        try:
            return _read(client, "state.snapshot", trading_account_key=engine["trading_account_key"], timeout=timeout)
        except ProtocolError as error:
            return error

    try:
        try:
            status = _read(client, "service.status", timeout=SNAPSHOT_TIMEOUT_SECONDS)
        except ProtocolError as error:
            raise StrategyUsageUnknown(error.code) from error
        engines = [engine for engine in status.get("engines", []) if account is None or engine.get("account_ref") == account]
        if not engines:
            return []
        with ThreadPoolExecutor(max_workers=min(ACCOUNT_READS, len(engines)), thread_name_prefix="trading-usage") as readers:
            snapshots = list(readers.map(snapshot, engines))
    finally:
        client.close()
    result: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
    for engine, answer in zip(engines, snapshots):
        if isinstance(answer, ProtocolError):
            if not partial:
                raise StrategyUsageUnknown(answer.code, engine) from answer
            answer = None
        result.append((engine, answer))
    return result


def account_trading_logs(trading_account_key: str, *, include_process_output: bool,
                         lines: int = 500) -> dict[str, Any]:
    """``logs.tail`` of one trading account (engine and node log, optionally the engine's process
    output). The supervisor answers it from the log files while the engine is not running.
    Raises ``StrategyUsageUnknown`` when the trading service cannot be asked."""
    client = _client()
    if client is None:
        raise StrategyUsageUnknown("trading_service_unavailable")
    try:
        return client.request("logs.tail", trading_account_key=trading_account_key, timeout=10,
                              arguments={"lines": lines, "include_process_output": include_process_output})
    except ProtocolError as error:
        raise StrategyUsageUnknown(error.code) from error
    finally:
        client.close()


def strategy_instances(strategy_name: str, *, timeout: float = SNAPSHOT_TIMEOUT_SECONDS) -> list[dict[str, Any]]:
    """Instances of the signed-in user whose strategy is ``strategy_name`` and that are not stopped."""
    wanted = strategy_name.replace("-", "_")
    found: list[dict[str, Any]] = []
    for engine, snapshot in account_trading_snapshots(timeout=timeout):
        if snapshot is None:
            raise StrategyUsageUnknown(f"engine_{engine.get('process')}", engine)
        for instance in snapshot.get("instances", []):
            if str(instance["strategy"]["slug"]).replace("-", "_") != wanted:
                continue
            if instance["desired"]["state"] == "stopped" and instance["actual"]["state"] == "stopped":
                continue
            found.append({"instance_id": instance["instance_id"], "venue": engine["venue"], "mode": engine["mode"],
                          "actual": instance["actual"]["state"]})
    return found


def strategy_holdings(strategy_name: str, *, timeout: float = SNAPSHOT_TIMEOUT_SECONDS) -> list[dict[str, Any]]:
    """Stopped instances of the signed-in user whose strategy is ``strategy_name`` and that still own
    positions or orders at the venue (the engine's rule for refusing ``instance.delete``). Deleting
    the package would leave them with nothing that can run again to manage what they hold."""
    wanted = strategy_name.replace("-", "_")
    found: list[dict[str, Any]] = []
    for engine, snapshot in account_trading_snapshots(timeout=timeout):
        if snapshot is None:
            raise StrategyUsageUnknown(f"engine_{engine.get('process')}", engine)
        left = footprints(snapshot.get("open_intents", []), snapshot.get("exposures", []))
        for instance in snapshot.get("instances", []):
            if str(instance["strategy"]["slug"]).replace("-", "_") != wanted:
                continue
            footprint = left.get(instance["instance_id"])
            if footprint is None or footprint.empty:
                continue
            found.append({"instance_id": instance["instance_id"], "venue": engine["venue"], "mode": engine["mode"],
                          "actual": instance["actual"]["state"], "instruments": sorted(footprint.instruments)})
    return found


def require_strategy_unused(strategy_name: str, action: str) -> None:
    """Raise ``StrategyUsageRefusal`` (a ``ValueError``: a user-facing refusal) when trading instances
    use the strategy; removing it is also refused while a stopped instance still holds positions or
    orders. The refusal says which instances, or which trading account could not be asked."""
    wait = USAGE_CHECK_TIMEOUT_SECONDS
    try:
        instances = strategy_instances(strategy_name, timeout=wait)
        holdings = strategy_holdings(strategy_name, timeout=wait) if action == "remove" and not instances else []
    except StrategyUsageUnknown as error:
        engine = error.engine or {}
        account = {key: str(engine[key]) for key in ("venue", "mode", "process") if engine.get(key)}
        raise StrategyUsageRefusal(
            f"cannot {action} this strategy while the trading service is unreachable ({error})",
            "trading_service_unavailable", {"action": action, **account}) from error
    if instances:
        listed = ", ".join(f"{item['instance_id']} ({item['mode']} {item['venue']}, {item['actual']})" for item in instances)
        raise StrategyUsageRefusal(
            f"stop the trading instances using this strategy before you {action} it: {listed}",
            "strategy_in_use", {"action": action, "instances": _named(instances), "count": len(instances)})
    if holdings:
        listed = ", ".join(f"{item['instance_id']} ({item['mode']} {item['venue']}: {', '.join(item['instruments'])})"
                           for item in holdings)
        raise StrategyUsageRefusal(
            f"close the positions and orders its stopped instances still hold before you {action} it: {listed}",
            "strategy_has_exposure", {"action": action, "instances": _named(holdings), "count": len(holdings)})


def _named(instances: list[dict[str, Any]]) -> list[dict[str, str]]:
    """What a refusal says about each instance: its trading account and state, no identifiers."""
    return [{"venue": str(item["venue"]), "mode": str(item["mode"]), "state": str(item["actual"])}
            for item in instances[:REFUSAL_INSTANCES]]
