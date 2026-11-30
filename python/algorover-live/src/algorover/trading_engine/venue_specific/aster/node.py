"""Aster behaviour of the node session."""

from __future__ import annotations

from typing import Any

from nautilus_trader.model.data import BarType
from nautilus_trader.model.identifiers import InstrumentId

from algorover.trading_engine.venue_specific.base import NodeVenue


def opening_health(session: Any, *, require_running: bool = True) -> bool:
    """Strategies may open only when both the Aster data and execution clients explicitly prove their connection and recovery state."""
    if (require_running and session._state != "running") or session.node is None:
        return False
    try:
        kernel = session.node.kernel
        for engine in (kernel.data_engine, kernel.exec_engine):
            clients = list(engine._clients.values())
            if len(clients) != 1:
                return False
            client = clients[0]
            check = getattr(client, "opening_health_ok", None)
            if client.is_connected is not True or not callable(check) or check() is not True:
                return False
        # Freshness is proven by the venue event time and the bars actually consumed; an old push still in
        # the queue cannot pass for healthy.
        now_ns = kernel.clock.timestamp_ns()
        for value in session.blueprint.instruments:
            quote = kernel.cache.quote_tick(InstrumentId.from_str(value))
            if quote is None or not -5_000_000_000 <= now_ns - quote.ts_event <= 30_000_000_000:
                return False
        config = session.blueprint.data_clients["ASTER"]
        for value in config.required_bar_types:
            bar_type = BarType.from_str(value)
            step_ns = int(bar_type.spec.timedelta.total_seconds() * 1_000_000_000)
            bar = kernel.cache.bar(bar_type)
            if bar is None or bar.ts_event != (now_ns // step_ns) * step_ns:
                return False
        return True
    except Exception:  # noqa: BLE001 - openings stay closed without adapter health evidence
        return False


class AsterNodeVenue(NodeVenue):
    binds_on_verified_snapshot = True
    strict_reports = True
    # An empty list is not a proven flat account.
    requires_position_report_per_instrument = True

    def gateway_created(self, session: Any, gateway: Any) -> None:
        # Intents are journaled strictly: a batch in one transaction, and every event against its intent.
        gateway._strict_journal = True

    def opening_probe(self, session: Any) -> Any:
        return lambda *, require_running=True: opening_health(session, require_running=require_running)

    def order_not_found(self, error: BaseException) -> bool:
        from nautilus_trader.adapters.aster.http import AsterError

        # An explicit business-level not-found is only an absence candidate; a network failure or an
        # unknown effect must not pass for not-found.
        return isinstance(error, AsterError) and error.venue_code == "-2013" and not error.unknown


VENUE = AsterNodeVenue
