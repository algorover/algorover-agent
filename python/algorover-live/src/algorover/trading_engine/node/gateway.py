"""Intent gateway between strategies and the Nautilus execution path (docs/architecture/design/08 section 4).

Prototype Q2: submit, submit-list and modify commands enter through ``RiskEngine.execute``;
cancel, cancel-all and batch-cancel only through ``ExecEngine.execute`` (approved submits
pass through it again on their way to the client). Orders carrying an emulation trigger go
to ``OrderEmulator.execute`` instead and, once triggered, straight to ``ExecEngine.execute``,
past every check below; the gateway therefore also takes that endpoint and refuses emulated
orders of strategies (17: no emulated orders). The gateway replaces these message bus
endpoints and, for every command:

1. classifies it as a strategy command (by strategy id) or a platform command (issued
   inside ``platform()`` for a user stop/flatten command);
2. applies the graded risk reasons of the owning instance (L2 reduce-only, L3 halted) and
   the V3 exposure limit (to submits and to modifies that grow an order's remaining
   notional); strategy commands issued while the instance is stopping are suppressed
   (17 section 4);
3. journals every order as an intent **before** it is forwarded; a journal failure denies
   the order (06 section 3 item 2).

Order events are mapped back onto intents and fills. Everything runs on the node's event
loop thread.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import logging
import pickle
from typing import Any, Callable, Iterator

from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import (
    BatchCancelOrders, CancelAllOrders, CancelOrder, ModifyOrder, SubmitOrder, SubmitOrderList,
)
from nautilus_trader.model.enums import TriggerType, liquidity_side_to_str, order_side_to_str, order_type_to_str, time_in_force_to_str
from nautilus_trader.model.events import OrderCancelRejected, OrderModifyRejected

from algorover.venues.capabilities import supports_order_modification
from algorover.trading_engine.store.journal import JournalUnavailable
from algorover.trading_engine.venue_specific import engine_venue, gateway_venue
from algorover.trading_engine.rules.reconcile import (
    USD_EQUIVALENT_CURRENCIES,
    closed_position_pnl,
    inferred_reconciliation_fill,
    pnl_text,
)
from algorover.trading_engine.rules.risk import decide_strategy_intent
from algorover.trading_engine.store import exposures as exposures_store
from algorover.trading_engine.store import intents as intents_store

LOGGER = logging.getLogger("algorover.trading_engine.node.gateway")

EMULATOR_ENDPOINT = "OrderEmulator.execute"
EMULATION_UNSUPPORTED = "emulation_unsupported"
SIGNAL_INSTRUMENT_ORDER = "signal_instrument_order"
# A strategy issues its own orders only while starting or running. Its on_stop orders are
# never sent, however the stop came about: a platform stop, a rebuild, or Nautilus shutting
# the kernel down on its own (graceful_shutdown_on_exception) — the platform handles what
# stays at the venue (17 section 4).
TRADING_STATES = frozenset({"STARTING", "RUNNING", "RESUMING"})

_EVENT_STATES = {
    "OrderSubmitted": "submitting", "OrderAccepted": "accepted", "OrderRejected": "rejected",
    "OrderDenied": "rejected", "OrderCanceled": "cancelled", "OrderExpired": "expired",
}


@dataclass(frozen=True)
class StrategyBinding:
    instance_id: str
    strategy_id: str
    instruments: tuple[str, ...]
    exposure_guard: Any = None        # algorover_backtest_core ExposureGuard or None
    # The package's multi-market declaration (17 section 6.3); the defaults are a package without one.
    signal_instruments: frozenset[str] = frozenset()   # markets the strategy reads and never trades
    opening_requires_all: bool = False                  # an opening needs every market of the instance unrestricted


@dataclass(frozen=True)
class _PlatformScope:
    instance_id: str | None
    command_id: str | None


class IntentGateway:
    def __init__(self, kernel: Any, engine: Any, bindings: list[StrategyBinding],
                 snapshot_problem: Callable[[str, bool], None] | None = None,
                 opening_health: Callable[[], bool] | None = None, *, strict_journal: bool = False,
                 reserve_order_id: Callable[[str], Any] | None = None,
                 opening_allowed: Callable[[], bool] | None = None) -> None:
        self.kernel = kernel
        self.engine = engine
        self._opening_health = opening_health
        self._strict_journal = strict_journal
        self._reserve_order_id = reserve_order_id
        self._opening_allowed = opening_allowed
        # Session risk goes through the node session's change cache, which also clears it.
        self._snapshot_problem = snapshot_problem or (
            lambda instance_id, active: engine.risk_event(instance_id, "snapshot_unavailable", "*", active))
        self.cache = kernel.cache
        self._by_strategy = {binding.strategy_id: binding for binding in bindings}
        self._platform: _PlatformScope | None = None
        self._stopping: set[str] = set()
        self._strategies: dict[str, Any] = {}
        # Holds only the tokens of actions that have not reached the execution side yet; a later rejection
        # must not clear an earlier in-flight operation.
        self._pending_operation_tokens: dict[str, str] = {}
        self._original_risk: Callable[[Any], None] | None = None
        self._original_exec: Callable[[Any], None] | None = None
        self._original_dequeue: Callable[[Any], None] | None = None
        self._original_emulator: Callable[[Any], None] | None = None

    def install(self) -> None:
        msgbus = self.kernel.msgbus
        self._strategies = {str(strategy.id): strategy for strategy in self.kernel.trader.strategies()}
        self._original_risk = self.kernel.risk_engine.execute
        self._original_exec = self.kernel.exec_engine.execute
        _venue(self).install(self)
        msgbus.deregister("RiskEngine.execute", self._original_risk)
        msgbus.register("RiskEngine.execute", self._on_risk_execute)
        msgbus.deregister("ExecEngine.execute", self._original_exec)
        msgbus.register("ExecEngine.execute", self._on_exec_execute)
        emulator = getattr(self.kernel, "emulator", None)
        if emulator is not None and EMULATOR_ENDPOINT in msgbus.endpoints():
            self._original_emulator = emulator.execute
            msgbus.deregister(EMULATOR_ENDPOINT, self._original_emulator)
            msgbus.register(EMULATOR_ENDPOINT, self._on_emulator_execute)
        msgbus.subscribe("events.order.*", self._on_order_event)
        msgbus.subscribe("events.position.*", self._on_position_event)

    @contextmanager
    def platform(self, instance_id: str | None, command_id: str | None = None) -> Iterator[None]:
        """Commands issued inside this block are platform intents for a user command."""
        previous = self._platform
        self._platform = _PlatformScope(instance_id, command_id)
        try:
            yield
        finally:
            self._platform = previous

    def suppress_strategy(self, instance_id: str, active: bool) -> None:
        """While an instance stops, its own commands (``on_stop``) are suppressed."""
        with engine_venue(getattr(self.engine, "config", None)).state_guard(self.engine):
            (self._stopping.add if active else self._stopping.discard)(instance_id)

    def stopping(self, instance_id: str) -> bool:
        """Whether the platform is stopping this instance: every platform stop suppresses it first."""
        return instance_id in self._stopping

    def binding_for(self, strategy_id: Any) -> StrategyBinding | None:
        return self._by_strategy.get(str(strategy_id))

    def _strict_journal_unavailable(self) -> bool:
        # Cannot wait for the control thread's next tick: an order in the asynchronous risk queue may reach the
        # execution side first.
        return self._strict_journal and self.engine.platform_blocked() == "journal_unavailable"

    def _on_risk_execute(self, command: Any) -> None:
        if not isinstance(command, (SubmitOrder, SubmitOrderList, ModifyOrder)):
            self._original_risk(command)
            return
        if self._strict_journal_unavailable():
            if isinstance(command, ModifyOrder):
                order = self.cache.order(command.client_order_id)
                if order is not None:
                    self._reject_modify(command, order, "journal_unavailable")
            else:
                self.kernel.risk_engine._deny_command(command, "journal_unavailable")
            return
        scope = self._platform
        binding = self.binding_for(command.strategy_id)
        if scope is None and binding is None:
            self._original_risk(command)  # external/unknown strategy: nothing of ours
            return
        if isinstance(command, ModifyOrder):
            order = self.cache.order(command.client_order_id)
            reason = self._strategy_denial(binding, order, is_cancel=False) if scope is None and order else None
            if reason is None and scope is None and order is not None and binding.exposure_guard is not None:
                reason = self._exposure_denial(binding, command)
            if reason is not None:
                self._reject_modify(command, order, reason)
                return
            self._original_risk(command)
            return
        orders = list(command.order_list.orders) if isinstance(command, SubmitOrderList) else [command.order]
        if scope is not None:
            reason = self.engine.platform_blocked()
        elif any(_emulated(order) for order in orders):
            reason = EMULATION_UNSUPPORTED
        else:
            reason = next((r for r in (self._strategy_denial(binding, order, is_cancel=False) for order in orders)
                           if r is not None), None)
            if reason is None and binding.exposure_guard is not None:
                reason = self._exposure_denial(binding, command)
            if reason is None:
                reason = self._unconfirmed_opening(binding, orders)
            if reason is None:
                reason = self._pending_opening(binding, orders)
            if reason is None:
                reason = self._unrestored_position(binding, orders)
        if reason is None and getattr(self, "_opening_allowed", None) is not None:
            try:
                if self._opening_allowed() is not True:
                    reason = "order_unresolved"
            except Exception:
                reason = "order_unresolved"
        if reason is None:
            reason = self._journal(orders, binding, scope)
        if reason is not None:
            if scope is None:
                for order in orders:
                    self._record_blocked(binding, order, reason, "submit")
            self.kernel.risk_engine._deny_command(command, reason)
            return
        if scope is None and binding.exposure_guard is not None:
            from algorover_backtest_core.exposure_gate import reserve_approved_opening_orders
            reserve_approved_opening_orders(self.cache, command)
        self._original_risk(command)

    def _unconfirmed_opening(self, binding: StrategyBinding, orders: list[Any]) -> str | None:
        """Block a new opening while a previous one is absent from the open list and from fills."""
        if all(bool(order.is_reduce_only) for order in orders):
            return None
        block = getattr(self.engine.reconciler, "opening_block", None)
        if block is None:
            return None
        return block(binding.instance_id, str(orders[0].instrument_id))

    def _pending_opening(self, binding: StrategyBinding, orders: list[Any]) -> str | None:
        """Block another opening while an earlier one has no venue acknowledgement.

        A submit that timed out after the venue accepted it must stay unresolved.
        Marking that intent rejected lets the strategy place a second order.
        """
        if all(bool(order.is_reduce_only) for order in orders):
            return None
        journal = getattr(self.engine, "journal", None)
        query = getattr(journal, "query_all", None)
        if not callable(query):
            return None
        for order in orders:
            if order.is_reduce_only:
                continue
            try:
                rows = intents_store.pending_openings(journal, binding.instance_id, str(order.instrument_id))
            except Exception:  # noqa: BLE001 - an unreadable journal cannot prove the book is clear
                LOGGER.exception("pending opening check failed")
                return "order_unresolved"
            client_order_id = str(order.client_order_id)
            if any(str(row.get("client_order_id")) != client_order_id for row in rows or ()):
                return "order_unresolved"
        return None

    def _unrestored_position(self, binding: StrategyBinding, orders: list[Any]) -> str | None:
        """EP-606: refuse an opening while the strategy's own view is flat but the journal says it holds.

        After a keep-position resume the venue and the journal still carry the instance's position,
        yet the strategy may not see it (the rebuilt node left it EXTERNAL, or its state did not
        restore). An opening then stacks a second position on the first. The journal's expectation is
        the accounted quantity plus the instance's own fills not yet accounted, so closing and then
        reversing inside one cycle is not refused. Reduce-only orders always pass."""
        journal = getattr(self.engine, "journal", None)
        query_one = getattr(journal, "query_one", None)
        query_all = getattr(journal, "query_all", None)
        if not callable(query_one) or not callable(query_all):
            return None
        from nautilus_trader.model.identifiers import StrategyId

        from algorover.trading_engine.rules.reconcile import unaccounted_fills

        for instrument in {str(order.instrument_id) for order in orders if not order.is_reduce_only}:
            try:
                exposure = exposures_store.held_position(journal, instrument, binding.instance_id)
                if exposure is None:
                    continue
                intents = intents_store.fill_accounting(journal, binding.instance_id, instrument)
                expected = Decimal(str(exposure.get("position_qty") or "0")) + unaccounted_fills(intents).get(
                    binding.instance_id, Decimal(0))
            except Exception:  # noqa: BLE001 - an unreadable journal cannot prove the strategy sees its position
                LOGGER.exception("position restore check failed")
                return "order_unresolved"
            if expected == 0:
                continue
            if not self.cache.positions_open(instrument_id=_instrument(instrument),
                                             strategy_id=StrategyId(binding.strategy_id)):
                return "position_not_restored"
        return None

    def _strategy_denial(self, binding: StrategyBinding, order: Any, *, is_cancel: bool) -> str | None:
        strategy = self._strategies.get(binding.strategy_id)
        stopped = strategy is not None and strategy.state.name not in TRADING_STATES
        if binding.instance_id in self._stopping or stopped:
            self.engine.note("stop_policy_suppressed", binding.instance_id,
                             {"instance_id": binding.instance_id, "client_order_id": str(order.client_order_id),
                              "command": "cancel" if is_cancel else "order"})
            return "stop_policy_suppressed"
        reasons = self.engine.instances.risk_for(binding.instance_id)
        instrument = str(order.instrument_id)
        # Multi-market: an instrument declared signal-only accepts no submit or modify from the strategy
        # (cancels go through risk control as usual). Stop-flatten and ownership both assume "the strategy does
        # not trade this instrument", so the declaration must be enforced here rather than trusting strategy code.
        if not is_cancel and instrument in binding.signal_instruments:
            return SIGNAL_INSTRUMENT_ORDER
        blocked = decide_strategy_intent(reasons, instrument, reduce_only=bool(order.is_reduce_only),
                                         is_cancel=is_cancel, all_markets=binding.opening_requires_all)
        if blocked is not None:
            # Blocked by another market (all_markets): that market's reason is the one to report.
            return reasons.top_reason(instrument) or reasons.top_reason() or blocked
        return self._opening_denial(order) if not is_cancel else None

    def _opening_denial(self, order: Any) -> str | None:
        if self._opening_health is None or order.is_reduce_only:
            return None
        # The connection or recovery state must be confirmed at the moment an opening is approved; both an
        # exception and an unknown state refuse.
        try:
            if self._opening_health() is True:
                return None
        except Exception:  # noqa: BLE001 - fail closed when health cannot be proven
            pass
        return _venue(self).opening_health_reason

    def _exposure_denial(self, binding: StrategyBinding, command: Any) -> str | None:
        from algorover_backtest_core.exposure_gate import (
            deny_exposure_increasing_modify, deny_exposure_increasing_order,
        )

        check = deny_exposure_increasing_modify if isinstance(command, ModifyOrder) else deny_exposure_increasing_order
        try:
            denied = check(
                binding.exposure_guard, command, portfolio=self.kernel.portfolio, cache=self.cache,
                instrument_ids=[_instrument(value) for value in binding.instruments])
        except Exception:  # noqa: BLE001 - an unprovable exposure check denies the opening
            LOGGER.exception("exposure snapshot failed")
            self._snapshot_problem(binding.instance_id, True)
            return "snapshot_unavailable"
        return "exposure_limit" if denied else None

    def _journal(self, orders: list[Any], binding: StrategyBinding | None, scope: _PlatformScope | None) -> str | None:
        # With a strict journal a batch is registered in one go before forwarding; an intent already sent
        # to the execution engine is never rolled back or deleted.
        if self._strict_journal and len(orders) > 1:
            try:
                existing = _venue(self).register_batch(
                    self.engine, [self._intent_payload(order, binding, scope) for order in orders])
            except JournalUnavailable:
                self.engine.journal_failed()
                return "journal_unavailable"
            return None if existing is None else "retry_of_rejected" if existing == "rejected" else "invalid_order"
        for order in orders:
            intent = self._intent_payload(order, binding, scope)
            try:
                existing = self.engine.ledger.register_intent(intent)
            except JournalUnavailable:
                self.engine.journal_failed()
                return "journal_unavailable"
            if existing is not None:
                return "retry_of_rejected" if existing == "rejected" else "invalid_order"
            if _venue(self).reserves_order_ids:
                try:
                    if self._reserve_order_id is None:
                        raise ValueError("client order id store is unavailable")
                    self._reserve_order_id(str(order.client_order_id))
                except Exception:
                    # No order has been forwarded yet; keep the journal evidence and block synchronously, never
                    # falling back to a temporary encoding.
                    self.engine.journal_failed()
                    return "journal_unavailable"
        return None

    def _intent_payload(self, order: Any, binding: StrategyBinding | None, scope: _PlatformScope | None) -> dict:
        return {
            "client_order_id": str(order.client_order_id),
            "instance_id": scope.instance_id if scope is not None else binding.instance_id,
            "command_id": scope.command_id if scope is not None else None,
            "instrument_id": str(order.instrument_id),
            "side": order_side_to_str(order.side),
            "order_type": order_type_to_str(order.order_type),
            "quantity": str(order.quantity),
            "price": str(order.price) if getattr(order, "has_price", False) and order.price is not None else None,
            # Store the order's real time in force and post-only flag; recovery cannot infer them from venue
            # defaults.
            "time_in_force": time_in_force_to_str(order.time_in_force),
            "post_only": bool(order.is_post_only),
            "reduce_only": bool(order.is_reduce_only),
            "origin": "platform" if scope is not None else "strategy",
        }

    def _reject_modify(self, command: ModifyOrder, order: Any, reason: str) -> None:
        binding = self.binding_for(command.strategy_id)
        if self._platform is None and binding is not None:
            self._record_blocked(binding, order, reason, "modify")
        now = self.kernel.clock.timestamp_ns()
        self.kernel.msgbus.send("ExecEngine.process", OrderModifyRejected(
            order.trader_id, order.strategy_id, order.instrument_id, order.client_order_id, order.venue_order_id,
            order.account_id, reason, UUID4(), now, now))
        self._operation_not_sent(order)

    def _operation_not_sent(self, order: Any) -> None:
        """A cancel or modify the local gateway explicitly blocked never reaches the venue, so the original order state can be restored."""
        token = self._pending_operation_tokens.pop(str(order.client_order_id), None)
        if token is None:
            return
        state = "partially_filled" if order.filled_qty.as_decimal() > 0 else "accepted"
        self._intent(str(order.client_order_id), state, filled=str(order.filled_qty), operation_not_sent=token)

    def _record_blocked(self, binding: StrategyBinding, order: Any, reason: str, operation: str) -> None:
        if reason == "journal_unavailable":
            return  # The engine already reported the journal failure; do not write to the failed journal again.
        details = {"instance_id": binding.instance_id, "instrument_id": str(order.instrument_id),
                   "reason": reason, "operation": operation}
        if binding.opening_requires_all:
            # Which market's restriction blocked an order on another market (all_markets).
            top = self.engine.instances.risk_for(binding.instance_id).top()
            if top is not None and top.code == reason and top.scope not in {"*", str(order.instrument_id)}:
                details["blocking_instrument_id"] = top.scope
        _venue(self).blocked_details(order, details)
        self.engine.note("strategy.order_blocked", binding.instance_id, details)

    def _on_exec_execute(self, command: Any) -> None:
        _venue(self).exec_execute(self, command)

    def _on_exec_execute_checked(self, command: Any) -> None:
        if self._strict_journal_unavailable():
            if isinstance(command, ModifyOrder):
                order = self.cache.order(command.client_order_id)
                if order is not None:
                    self._reject_modify(command, order, "journal_unavailable")
                return
            if isinstance(command, (SubmitOrder, SubmitOrderList)):
                self.kernel.risk_engine._deny_command(command, "journal_unavailable")
                return
            if isinstance(command, (CancelOrder, CancelAllOrders, BatchCancelOrders)) and self._platform is None:
                self._reject_cancels(command, "journal_unavailable")
                return
        # LiveRiskEngine queues asynchronously; check once more before executing, so a disconnect during the
        # queue wait does not still send the order.
        binding = self.binding_for(command.strategy_id) if self._opening_health is not None and self._platform is None else None
        if binding is not None and isinstance(command, ModifyOrder):
            order = self.cache.order(command.client_order_id)
            reason = self._opening_denial(order) if order is not None else None
            if reason is not None:
                self._reject_modify(command, order, reason)
                return
        if isinstance(command, (SubmitOrder, SubmitOrderList)):
            orders = list(command.order_list.orders) if isinstance(command, SubmitOrderList) else [command.order]
            reason = next((r for r in (self._opening_denial(order) for order in orders) if r is not None), None) \
                if binding is not None else None
            if reason is not None:
                for order in orders:
                    self._record_blocked(binding, order, reason, "submit")
                self.kernel.risk_engine._deny_command(command, reason)
                return
            try:
                for order in orders:
                    self._intent(str(order.client_order_id), "submitting",
                                 **({"strict": True, "dispatch": True} if self._strict_journal else {}))
            except JournalUnavailable:
                self.engine.journal_failed()
                self.kernel.risk_engine._deny_command(command, "journal_unavailable")
                return
            self._original_exec(command)
            return
        if not isinstance(command, (CancelOrder, CancelAllOrders, BatchCancelOrders)) or self._platform is not None:
            if (self._platform is not None and isinstance(command, (CancelOrder, CancelAllOrders, BatchCancelOrders))
                    and self._pending_operation_tokens):
                for order in self._cancel_targets(command):
                    self._pending_operation_tokens.pop(str(order.client_order_id), None)
            self._original_exec(command)
            return
        binding = self.binding_for(command.strategy_id)
        if binding is None:
            self._original_exec(command)
            return
        orders = self._cancel_targets(command)
        strategy = self._strategies.get(binding.strategy_id)
        if (_venue(self).rejects_cancels_of_stopping_strategy
                and (binding.instance_id in self._stopping or
                     (strategy is not None and strategy.state.name not in TRADING_STATES))):
            # Even an empty target list must not pass through: the adapter's batch cancel could cover other
            # instances on the same instrument.
            owned = [order for order in orders if str(order.strategy_id) == binding.strategy_id]
            self._reject_cancels(command, "stop_policy_suppressed", orders=owned)
            return
        reason = next((r for r in (self._strategy_denial(binding, order, is_cancel=True) for order in orders)
                       if r is not None), None)
        if reason is None:
            if self._pending_operation_tokens:
                # Once an action is forwarded, a later local rejection can no longer be used to deem it not
                # sent.
                for order in orders:
                    self._pending_operation_tokens.pop(str(order.client_order_id), None)
            self._original_exec(command)
            return
        self._reject_cancels(command, reason, orders=orders)

    def _reject_cancels(self, command: Any, reason: str, *, orders: list[Any] | None = None) -> None:
        # Platform emergency cancels are still kept; an unknown order is not forwarded to the venue, and no
        # cancel acknowledgement may be fabricated for it.
        now = self.kernel.clock.timestamp_ns()
        for order in self._cancel_targets(command) if orders is None else orders:
            if order.is_pending_cancel:
                self.kernel.msgbus.send("ExecEngine.process", OrderCancelRejected(
                    order.trader_id, order.strategy_id, order.instrument_id, order.client_order_id,
                    order.venue_order_id, order.account_id, reason, UUID4(), now, now))
                self._operation_not_sent(order)

    def _cancel_targets(self, command: Any) -> list[Any]:
        if isinstance(command, CancelOrder):
            order = self.cache.order(command.client_order_id)
            return [order] if order is not None else []
        if isinstance(command, BatchCancelOrders):
            return [order for cancel in command.cancels
                    if (order := self.cache.order(cancel.client_order_id)) is not None]
        return [order for order in self.cache.orders_open(instrument_id=command.instrument_id,
                                                          strategy_id=command.strategy_id)]

    def _on_emulator_execute(self, command: Any) -> None:
        if self._strict_journal_unavailable():
            if isinstance(command, ModifyOrder):
                order = self.cache.order(command.client_order_id)
                if order is not None:
                    self._reject_modify(command, order, "journal_unavailable")
                return
            if isinstance(command, (SubmitOrder, SubmitOrderList)):
                self.kernel.risk_engine._deny_command(command, "journal_unavailable")
                return
            if isinstance(command, (CancelOrder, CancelAllOrders, BatchCancelOrders)) and self._platform is None:
                self._reject_cancels(command, "journal_unavailable")
                return
        binding = self.binding_for(command.strategy_id) if self._platform is None else None
        if binding is None or not isinstance(command, (SubmitOrder, SubmitOrderList, ModifyOrder)):
            self._original_emulator(command)
            return
        LOGGER.warning("emulated order refused", extra={
            "event": "trading.gateway.emulation_refused",
            "params": {"instance_id": binding.instance_id, "command": type(command).__name__}})
        if isinstance(command, ModifyOrder):
            order = self.cache.order(command.client_order_id)
            if order is None:
                self._original_emulator(command)  # the emulator logs the unknown order
                return
            self._reject_modify(command, order, EMULATION_UNSUPPORTED)
            return
        orders = list(command.order_list.orders) if isinstance(command, SubmitOrderList) else [command.order]
        for order in orders:
            self._record_blocked(binding, order, EMULATION_UNSUPPORTED, "submit")
        self.kernel.risk_engine._deny_command(command, EMULATION_UNSUPPORTED)

    def _on_order_event(self, event: Any) -> None:
        name = type(event).__name__
        # Nautilus may report our order under the venue's echo of its id (Gate.io keeps 28 bytes
        # of the text): the intent is found by the venue order id then.
        client_order_id = self.engine.ledger.intent_client_order_id(
            str(event.client_order_id), _optional(getattr(event, "venue_order_id", None)))
        try:
            config = getattr(self.engine, "config", None)
            venue = str(getattr(config, "venue", "")).upper()
            if _venue(self).order_event(self, name, event, client_order_id):
                pass
            elif name == "OrderUpdated" and supports_order_modification(venue):
                self.engine.ledger.order_terms(client_order_id, _optional(event.venue_order_id), str(event.instrument_id),
                                        event.quantity, event.price, event.ts_event)
            elif name in _EVENT_STATES:
                if name in {"OrderRejected", "OrderDenied", "OrderCanceled", "OrderExpired"}:
                    self._pending_operation_tokens.pop(client_order_id, None)
                self._intent(client_order_id, _EVENT_STATES[name],
                             venue_order_id=_optional(getattr(event, "venue_order_id", None)),
                             reason=getattr(event, "reason", None),
                             **({"strict": True} if self._strict_journal and name != "OrderDenied" else {}))
            elif name == "OrderFilled":
                self._fill(event, client_order_id)
        except JournalUnavailable:
            self.engine.journal_failed()
        except Exception:
            event_venue = str(getattr(getattr(event, "instrument_id", None), "venue", ""))
            label = _venue(self).fatal_fill_error(name, event_venue)
            if label is None:
                raise
            # A subscriber may raise after the commit; do not infer a transaction rollback, block immediately
            # and wait for the replay to verify.
            LOGGER.exception("%s fill processing failed", label)
            self.engine.journal_failed()

    def _on_position_event(self, event: Any) -> None:
        """A closed position's realized P&L is journaled for its instance (trading page, D53)."""
        # Positions Nautilus holds under EXTERNAL are reconciliation bookkeeping (a restored
        # position before its instance claims it), not trading results.
        if type(event).__name__ != "PositionClosed" or str(event.strategy_id) == "EXTERNAL":
            return
        binding = self.binding_for(event.strategy_id)
        # The fill that closed it is the position's last one (a reversal's single fill too: Nautilus
        # splits it, and the closing part keeps the trade id). This arrives after that fill's OrderFilled.
        position = self._position_as_closed(event)
        currency = event.realized_pnl.currency
        closing = position.last_event if position is not None else None
        try:
            self.engine.ledger.position_closed({
                "position_id": str(event.position_id), "ts_closed": _iso(event.ts_closed),
                "instance_id": binding.instance_id if binding else None, "instrument_id": str(event.instrument_id),
                "realized_pnl": booked_realized_pnl(position),
                "currency": str(currency),
                "closing_trade_id": _optional(position.last_trade_id) if position is not None else None,
                # An inferred closing fill is not journaled when the venue's fills were backfilled first; the
                # engine then books the close on that order's last journaled fill (EP-516).
                "closing_client_order_id": self.engine.ledger.intent_client_order_id(
                    str(closing.client_order_id), _optional(getattr(closing, "venue_order_id", None)))
                if closing is not None else None,
                # The engine checks these fills are all the instance's own; otherwise it recomputes the P&L
                # from the instance's journaled fills with the contract's terms (EP-498).
                "trade_ids": [str(trade_id) for trade_id in position.trade_ids] if position is not None else [],
                "multiplier": str(position.multiplier) if position is not None else None,
                "inverse": bool(position.is_inverse) if position is not None else False,
                "precision": currency.precision,
            })
        except JournalUnavailable:
            self.engine.journal_failed()

    def _position_as_closed(self, event: Any) -> Any:
        """The position as ``event`` closed it; None when Nautilus no longer holds that state.

        Nautilus publishes position events once it has handled the whole fill. By then a reversal has
        reopened the NETTING position under the same id, and the closed state is the snapshot Nautilus
        took just before reusing the id (only the latest is unpickled; a grid's id collects many).
        """
        position = self.cache.position(event.position_id)
        if position is not None and position.ts_opened == event.ts_opened:
            return position
        snapshots = self.cache.position_snapshot_bytes(event.position_id)
        snapshot = pickle.loads(snapshots[-1]) if snapshots else None
        return snapshot if snapshot is not None and snapshot.ts_opened == event.ts_opened else None

    def _intent(self, client_order_id: str, state: str, **values: Any) -> None:
        self.engine.ledger.intent_event(client_order_id, state, **values)

    def _fill(self, event: Any, client_order_id: str) -> None:
        order = self.cache.order(event.client_order_id)
        # A startup alignment fill often reuses the first real venue order id, so it resolves to
        # that intent. Recording it, or copying its filled quantity onto the intent, counts the
        # open position a second time.
        if inferred_reconciliation_fill({
            "trade_id": str(event.trade_id),
            "venue": str(event.instrument_id.venue),
            "liquidity_side": liquidity_side_to_str(event.liquidity_side),
            "commission": str(event.commission) if event.commission is not None else None,
            "reconciliation": bool(getattr(event, "reconciliation", False)),
            "tags": getattr(order, "tags", None),
        }):
            LOGGER.info("ignored reconciliation fill", extra={
                "event": "trading.fill.ignored",
                "params": {"trade_id": str(event.trade_id), "client_order_id": client_order_id,
                           "instrument_id": str(event.instrument_id), "reason": "reconciliation"}})
            return
        binding = self.binding_for(event.strategy_id)
        fill = {
            "trade_id": str(event.trade_id), "venue": str(event.instrument_id.venue),
            "client_order_id": client_order_id,
            "instance_id": binding.instance_id if binding else None,
            "instrument_id": str(event.instrument_id), "side": order_side_to_str(event.order_side),
            "quantity": str(event.last_qty), "price": str(event.last_px),
            "commission": str(event.commission) if event.commission is not None else None,
            "order_type": order_type_to_str(event.order_type),
            "liquidity_side": liquidity_side_to_str(event.liquidity_side),
            "ts_event": _iso(event.ts_event),
        }
        config = getattr(self.engine, "config", None)
        strict = getattr(self, "_strict_journal", False)
        if strict or fill["venue"] == str(getattr(config, "venue", "")).upper():
            fill["venue_order_id"] = _optional(getattr(event, "venue_order_id", None))
        # Nautilus marks fills it replays or infers at startup reconciliation. The journal compares them with
        # what it already holds for the order (Alpaca reports no fills, so every restart infers them).
        replayed = {"replayed_filled_after": str(order.filled_qty)} \
            if getattr(event, "reconciliation", False) and order is not None else {}
        self.engine.ledger.fill_recorded(fill, **replayed)
        if strict:
            # The fill and the intent's cumulative quantity were already written atomically; the cache's
            # cumulative quantity must not overwrite the journal.
            return
        if _venue(self).fill_recorded(self, event, fill):
            return
        if order is not None:
            state = "filled" if order.is_closed and order.leaves_qty.as_decimal() == 0 else "partially_filled"
            if state == "filled":
                self._pending_operation_tokens.pop(str(event.client_order_id), None)
            self._intent(client_order_id, state, filled=str(order.filled_qty),
                         venue_order_id=_optional(order.venue_order_id),
                         **({"strict": True} if self._strict_journal else {}))


def _venue(gateway: Any) -> Any:
    """The gateway hooks of the account's venue (``venue_specific``); the gateway names no venue."""
    return gateway_venue(getattr(gateway.engine, "config", None))


def _emulated(order: Any) -> bool:
    return getattr(order, "emulation_trigger", TriggerType.NO_TRIGGER) != TriggerType.NO_TRIGGER


def _iso(nanoseconds: int) -> str:
    return datetime.fromtimestamp(nanoseconds / 1e9, timezone.utc).isoformat().replace("+00:00", "Z")


def _optional(value: Any) -> str | None:
    return None if value is None else str(value)


def booked_realized_pnl(position: Any) -> str | None:
    """Return the position's realized P&L including fees as a string; None when the position is missing or cannot be recomputed."""
    if position is None or position.realized_pnl is None:
        return None
    realized = position.realized_pnl
    currency = realized.currency
    # Same-currency fees were already deducted by Nautilus, and other non-USD-equivalent currencies are not
    # converted here either. Keep the original value on these paths, so the accounting semantics other venues
    # already have do not change.
    if not any(fee.as_decimal() != 0 and fee.currency.code != currency.code
               and fee.currency.code in USD_EQUIVALENT_CURRENCIES
               and currency.code in USD_EQUIVALENT_CURRENCIES for fee in position.commissions()):
        return str(realized.as_decimal())
    # Money is already rounded to the settlement currency, so the decimals of the price difference cannot be
    # recovered from it. Replay only the current position's fills, compute the raw price difference and all
    # fees with Decimal, and round once at the end; the historical database is neither read nor repaired.
    fills = [{"trade_id": str(event.trade_id), "side": event.order_side.name,
              "quantity": str(event.last_qty), "price": str(event.last_px),
              "commission": str(event.commission), "ts_event": _iso(event.ts_event)}
             for event in position.events]
    amount = closed_position_pnl(
        fills, str(position.last_trade_id), currency=currency.code,
        multiplier=Decimal(str(position.multiplier)), inverse=bool(position.is_inverse), require_closed=False)
    if amount is None:
        return None
    # Keep the position P&L adjustments Nautilus already applied, such as funding fees, so the recomputation
    # from fills does not drop them.
    amount += sum((adjustment.pnl_change.as_decimal() for adjustment in position.adjustments
                   if adjustment.pnl_change is not None), Decimal(0))
    return pnl_text(amount, currency.precision)


def _instrument(value: str) -> Any:
    from nautilus_trader.model.identifiers import InstrumentId

    return InstrumentId.from_str(value)
