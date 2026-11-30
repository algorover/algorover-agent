"""Upbit behaviour of the node session: the fee of orders whose fills were journaled with a zero fee."""

from __future__ import annotations

import logging
from typing import Any, Callable

from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import GenerateFillReports
from nautilus_trader.model.identifiers import InstrumentId, VenueOrderId

from algorover.trading_engine.rules.reconcile import _commission_is_zero
from algorover.trading_engine.venue_specific.base import NodeVenue
from algorover.trading_engine.store import fills as fills_store

LOGGER = logging.getLogger("algorover.trading_engine.node")
# Orders whose zero-fee fills are read back per snapshot (``backfill_commissions``): one REST call each.
COMMISSION_ORDERS_PER_SNAPSHOT = 5
COMMISSION_ATTEMPTS = 3  # reads of one order per session before it waits for the next session


async def backfill_commissions(session: Any, correct: Callable[..., None]) -> bool:
    """Read back the fee of Upbit orders whose journaled fills still say 0 (EP-557).

    Nautilus 1.231.18 and earlier read a per-trade fee field Upbit trades do not have, so every
    fill was journaled with a zero commission. Upbit keeps each order's ``paid_fee``, and the
    adapter's fill report for one order (``venue_order_id``) splits it across the order's trades.
    Only orders with a zero-commission fill on an instrument this node loaded are asked (the adapter
    reports no fills for another); each is read once per session, at most
    ``COMMISSION_ORDERS_PER_SNAPSHOT`` per snapshot so reconciliation is not held up, and a
    read that fails is tried again by later snapshots up to ``COMMISSION_ATTEMPTS`` times.
    A real zero fee stays zero and is read again in the next session. Returns True once nothing
    is left to ask.
    """
    loaded = set(session.blueprint.instruments)
    rows = fills_store.commissions_by_venue_order(session.engine.journal, session.blueprint.venue)
    done = getattr(session, "_commission_orders_asked", None)
    if done is None:
        done = session._commission_orders_asked = set()
    failed = getattr(session, "_commission_order_failures", None)
    if failed is None:
        failed = session._commission_order_failures = {}

    def eligible(order: str) -> bool:
        return order not in done and failed.get(order, 0) < COMMISSION_ATTEMPTS

    pending = sorted({(str(row["venue_order_id"]), str(row["instrument_id"])) for row in rows
                      if str(row["instrument_id"]) in loaded and _commission_is_zero(row.get("commission"))
                      and eligible(str(row["venue_order_id"]))})
    client = session._exec_client()
    for venue_order_id, instrument_id in pending[:COMMISSION_ORDERS_PER_SNAPSHOT]:
        try:
            reports = await client.generate_fill_reports(GenerateFillReports(
                instrument_id=InstrumentId.from_str(instrument_id), venue_order_id=VenueOrderId(venue_order_id),
                start=None, end=None, command_id=UUID4(), ts_init=session.node.kernel.clock.timestamp_ns()))
        except Exception:
            LOGGER.exception("fill commission backfill failed for order %s", venue_order_id)
            failed[venue_order_id] = failed.get(venue_order_id, 0) + 1
            continue
        done.add(venue_order_id)
        correct(session.blueprint.venue, reports)
    return not any(eligible(order) for order, _instrument in pending)


class UpbitNodeVenue(NodeVenue):
    def init_session(self, session: Any) -> None:
        session._commission_orders_asked = set()    # orders read back this session
        session._commission_order_failures = {}     # order -> failed reads this session

    def commission_backfill(self, session: Any) -> Any:
        return backfill_commissions


VENUE = UpbitNodeVenue
