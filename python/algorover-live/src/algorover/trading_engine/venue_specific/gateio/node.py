"""Gate.io behaviour of the node session."""

from __future__ import annotations

from typing import Any

from algorover.trading_engine.venue_specific.base import NodeVenue


class GateioNodeVenue(NodeVenue):
    # After a rebuild the cache may lack the old order mapping; the venue order id persisted from the
    # order acknowledgement avoids a full-history scan.
    queries_by_journaled_order_id = True

    async def cancel_uncached_orders(self, session: Any, instrument_ids: Any, keep: Any) -> bool:
        # Close-all conditional orders have no fixed quantity and cannot enter the Nautilus cache; Gate
        # cancels them by the operation's instruments.
        cancel_uncached = getattr(session._exec_client(), "cancel_uncached_price_orders", None)
        if cancel_uncached is not None:
            return await cancel_uncached(instrument_ids, keep)
        return True

    def open_order_reader(self, client: Any) -> Any:
        # Gate additionally returns the open-order facts that never entered the Nautilus cache, for the
        # whole-account and per-instrument checks.
        return getattr(client, "generate_account_order_status_reports", client.generate_order_status_reports)


VENUE = GateioNodeVenue
