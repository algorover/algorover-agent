"""dYdX demo behaviour of the intent gateway.

Between risk approval and the adapter there is an asynchronous queue: the demo account re-checks every
strategy submit under the order gate, both when it reaches ``ExecEngine.execute`` and when it is dequeued.
A locally started cancel or modify freezes its order as unresolved until the venue confirms it.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from functools import partial
from typing import Any

from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import SubmitOrder, SubmitOrderList
from nautilus_trader.model.enums import order_side_to_str, order_type_to_str, time_in_force_to_str

from algorover.trading_engine.venue_specific.base import GatewayVenue


def install_dequeue_guard(gateway: Any) -> None:
    """The live execution queue calls the adapter only after dequeuing, so risk must be re-checked at that boundary."""
    execution = gateway.kernel.exec_engine
    if not hasattr(execution, "_cmd_queue") or not callable(getattr(execution, "_execute_command", None)):
        raise RuntimeError("dYdX live execution queue guard is unavailable")
    gateway._original_dequeue = execution._execute_command
    gateway._dequeue_guard = partial(on_dequeued, gateway)
    execution._execute_command = gateway._dequeue_guard


def on_dequeued(gateway: Any, command: Any) -> None:
    if not isinstance(command, (SubmitOrder, SubmitOrderList)):
        gateway._original_dequeue(command)
        return
    with gateway.engine._dydx_order_gate:
        binding = gateway.binding_for(command.strategy_id)
        orders = list(command.order_list.orders) if isinstance(command, SubmitOrderList) else [command.order]
        for order in orders:
            # The platform scope has ended by the time the command was enqueued; the origin must be decided
            # from the persisted intent.
            intent = gateway.engine.journal.query_one("SELECT origin, instance_id, instrument_id, side, order_type, quantity, price, time_in_force, post_only, reduce_only, state FROM intents WHERE client_order_id = ?",
                                                   (str(order.client_order_id),))
            try:
                order_price = str(order.price) if getattr(order, "has_price", False) and order.price is not None else None
                saved_price = intent.get("price") if intent is not None else None
                price_matches = (saved_price is None and order_price is None) or (
                    saved_price is not None and order_price is not None and Decimal(saved_price) == Decimal(order_price))
                matches = (intent is not None and intent["instrument_id"] == str(order.instrument_id)
                           and intent["side"] == order_side_to_str(order.side)
                           and intent["order_type"] == order_type_to_str(order.order_type)
                           and Decimal(intent["quantity"]) == Decimal(str(order.quantity))
                           and price_matches and intent["time_in_force"] == time_in_force_to_str(order.time_in_force)
                           and intent["post_only"] is not None and bool(intent["post_only"]) == bool(order.is_post_only)
                           and bool(intent["reduce_only"]) == bool(order.is_reduce_only)
                           and intent["state"] == "submitting")
            except (InvalidOperation, ValueError, TypeError, KeyError):
                matches = False
            if matches and intent["origin"] == "platform":
                continue
            if not matches or intent["origin"] != "strategy" or binding is None or intent["instance_id"] != binding.instance_id:
                reason = "order_unresolved"
            else:
                reason = gateway._strategy_denial(binding, order, is_cancel=False)
            if reason is not None:
                if binding is not None:
                    gateway._record_blocked(binding, order, reason, "submit")
                gateway.kernel.risk_engine._deny_command(command, reason)
                return
        gateway._original_dequeue(command)


class DydxDemoGatewayVenue(GatewayVenue):
    reserves_order_ids = True
    # Even an empty target list must not pass through: the adapter's batch cancel could cover other
    # instances on the same instrument.
    rejects_cancels_of_stopping_strategy = True

    def install(self, gateway: Any) -> None:
        install_dequeue_guard(gateway)

    def blocked_details(self, order: Any, details: dict[str, Any]) -> None:
        # Tie it to the initialization event of the locally refused, never-sent order, so an order id reused
        # after a restart cannot be mismatched with an old audit record.
        details["client_order_id"] = str(order.client_order_id)
        if order.events:
            details["initial_event_id"] = str(order.events[0].id)

    def exec_execute(self, gateway: Any, command: Any) -> None:
        if gateway._platform is not None or not isinstance(command, (SubmitOrder, SubmitOrderList)):
            gateway._on_exec_execute_checked(command)
            return
        # There may be an asynchronous queue between risk approval and the execution side; re-check the
        # unresolved risk under the same gate before forwarding.
        with gateway.engine._dydx_order_gate:
            binding = gateway.binding_for(command.strategy_id)
            if binding is not None:
                orders = list(command.order_list.orders) if isinstance(command, SubmitOrderList) else [command.order]
                reason = next((r for r in (gateway._strategy_denial(binding, order, is_cancel=False) for order in orders)
                               if r is not None), None)
                if reason is not None:
                    for order in orders:
                        gateway._record_blocked(binding, order, reason, "submit")
                    gateway.kernel.risk_engine._deny_command(command, reason)
                    return
            gateway._on_exec_execute_checked(command)

    def order_event(self, gateway: Any, name: str, event: Any, client_order_id: str) -> bool:
        if name in {"OrderPendingCancel", "OrderPendingUpdate"}:
            # Freeze only on locally initiated cancel/modify events; an ordinary untriggered conditional
            # order is not such an event.
            operation = "cancel" if name == "OrderPendingCancel" else "update"
            token = f"{operation}:{UUID4()}"
            gateway._pending_operation_tokens[client_order_id] = token
            gateway._intent(client_order_id, "unresolved", pending_operation=token)
            return True
        if name == "OrderModifyRejected" and getattr(event, "reason", None) == "Order modification not supported by dYdX":
            # The adapter explicitly did not send the unsupported modify; restore the order's own last
            # visible fill state.
            order = gateway.cache.order(event.client_order_id)
            if order is not None:
                gateway._operation_not_sent(order)
            return True
        return False

    def fatal_fill_error(self, name: str, event_venue: str) -> str | None:
        return "dYdX" if name == "OrderFilled" and event_venue == "DYDX" else None

    def fill_recorded(self, gateway: Any, event: Any, fill: dict[str, Any]) -> bool:
        # Only a dYdX fill of the demo account; other fills keep the original fields and cumulative logic.
        if str(event.instrument_id.venue) != "DYDX":
            return False
        # The fill and the intent were handled in one transaction; the cache's cumulative quantity must not
        # advance the intent a second time.
        with gateway.engine._dydx_order_gate:
            intent = gateway.engine.journal.query_one(
                "SELECT state, venue_order_id FROM intents WHERE client_order_id = ?", (str(event.client_order_id),))
            # Clear the in-memory token only once the journal confirms the order is fully filled; a partial
            # fill may still have a cancel in flight.
            if (intent is not None and intent["state"] == "filled"
                    and intent["venue_order_id"] == fill["venue_order_id"]):
                gateway._pending_operation_tokens.pop(str(event.client_order_id), None)
        return True


# Only the demo account has gateway hooks.
VENUE_BY_MODE = {"demo": DydxDemoGatewayVenue}
