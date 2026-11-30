"""What every stage of a node session shares: timeouts, order status sets, the declared-instance record, and the venue hook lookup."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import logging
import sys
from typing import Any
from nautilus_trader.model.enums import OrderStatus, order_status_to_str
from nautilus_trader.trading.strategy import Strategy
from algorover.venues.capabilities import no_position_report_venues
from algorover.trading_engine.node.gateway import StrategyBinding
from algorover.trading_engine.venue_specific import node_venue


LOGGER = logging.getLogger("algorover.trading_engine.node")


CALL_TIMEOUT = 60.0


STEP_TIMEOUT = 30.0        # stop a strategy (save its state, on_stop)


STEP_SLACK = 5.0           # added to a step's own wait for the call into the node loop


SNAPSHOT_TIMEOUT = 20.0    # the direct account read of a snapshot (retry and fallback included)


ACCOUNT_REFRESH_SECONDS = 6.0  # the account alone is read this often between reconciliations (the page's equity)


# The demo baseline's two rounds of real requests take at most 90 seconds; leave the host reconciliation extra
# margin for processing and cancellation.
CANCEL_WAIT = 10.0


CANCEL_VERIFY = 10.0      # asking the venue about orders that stayed open locally after their cancel


CLOSE_WAIT = 20.0


LEGS_TIMEOUT = 10.0        # reading each position's margin mode before a close (OKX)


MONITOR_SECONDS = 1.0


_HELD_BY_VENUE = frozenset({OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED})


def _close_failure(order: Any) -> str | None:
    """Why a platform close order did not close its market; None when it filled or the venue holds it."""
    if order.status == OrderStatus.FILLED or order.status in _HELD_BY_VENUE:
        return None
    status = order_status_to_str(order.status).lower()
    return status if order.is_closed else f"not acknowledged by the venue ({status})"


def _venue(session: Any) -> Any:
    """The node hooks of the session's venue (``venue_specific``); the session names no venue."""
    return node_venue(getattr(getattr(session, "blueprint", None), "venue", ""),
                      getattr(getattr(getattr(session, "engine", None), "config", None), "mode", None))


def _position_check_interval(venue: str, timeouts: dict[str, float]) -> float | None:
    """Nautilus' periodic position check, or None on a venue whose execution client reports no positions."""
    return None if venue.upper() in no_position_report_venues() else timeouts["position_check"]


def _node_timeouts(configured: dict[str, float], venue: str, mode: str) -> dict[str, float]:
    """The Nautilus timeouts of one node; a venue may extend them (``NodeVenue.node_timeouts``)."""
    return node_venue(venue, mode).node_timeouts(dict(configured))


FILL_WINDOW = timedelta(hours=2)


_OPEN_STATUSES = {OrderStatus.SUBMITTED, OrderStatus.ACCEPTED, OrderStatus.TRIGGERED, OrderStatus.PENDING_UPDATE,
                  OrderStatus.PENDING_CANCEL, OrderStatus.PARTIALLY_FILLED}


_REPORT_STATES = {
    OrderStatus.INITIALIZED: "accepted", OrderStatus.SUBMITTED: "accepted", OrderStatus.ACCEPTED: "accepted",
    OrderStatus.TRIGGERED: "accepted", OrderStatus.PENDING_UPDATE: "accepted", OrderStatus.PENDING_CANCEL: "accepted",
    OrderStatus.PARTIALLY_FILLED: "partially_filled", OrderStatus.FILLED: "filled", OrderStatus.CANCELED: "cancelled",
    OrderStatus.EXPIRED: "expired", OrderStatus.REJECTED: "rejected", OrderStatus.DENIED: "rejected",
    OrderStatus.RELEASED: "accepted", OrderStatus.EMULATED: "accepted",
}


# What the venue reports for an order that can no longer trade or be cancelled.
_ENDED_STATUSES = frozenset({OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.EXPIRED, OrderStatus.REJECTED})


@dataclass
class _Declared:
    instance: dict[str, Any]
    strategy: Strategy
    binding: StrategyBinding
    resume: str
    last_saved: bytes | None = None


def _problem_text(problem: dict[str, Any]) -> str:
    """One line for the phase detail: step, class, venue code, reference and the safe error text."""
    code = f"{problem['code']} {problem['venue_code']}" if problem.get("venue_code") else problem["code"]
    return f"{problem['step'].replace('_', ' ')} failed: {code} [{problem['diagnostic_ref']}] {problem['detail']}"


def clear_adapter_caches() -> None:
    """Give the next node new adapter HTTP clients and instrument providers.

    Adapter factories cache them per process (``functools.lru_cache``), and a stopping
    client may disable its HTTP client for good: OKX's ``_disconnect`` cancels the client's
    cancellation token, after which every request on it fails at once ("Request canceled").
    The engine builds many nodes in one process (D11), so each node starts from new ones,
    as each run did when it had its own process.
    """
    for name, module in list(sys.modules.items()):
        if not (name.startswith("nautilus_trader.adapters.") and name.endswith(".factories")):
            continue
        for value in list(vars(module).values()):
            if getattr(value, "__module__", None) == name and callable(getattr(value, "cache_clear", None)):
                value.cache_clear()
