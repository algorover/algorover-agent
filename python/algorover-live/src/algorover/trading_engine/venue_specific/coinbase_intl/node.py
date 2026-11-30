"""Coinbase International behaviour of the node session."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from algorover.trading_engine.store import intents
from algorover.trading_engine.venue_specific.base import NodeVenue


class CoinbaseIntlNodeVenue(NodeVenue):
    strict_reports = True
    # An empty list is not a proven flat account.
    requires_position_report_per_instrument = True
    queries_by_journaled_order_id = True
    unknown_report_state = "unresolved"

    def gateway_created(self, session: Any, gateway: Any) -> None:
        client = session._exec_client()
        journal = session.engine.journal
        client.configure_protection_journal(Path(journal.path).with_name("coinbase-protection.sqlite3"))
        orders = intents.confirmed_order_ids_on(journal, session.blueprint.venue_account_id, session.blueprint.instruments)
        client.configure_startup_reconciliation(orders)

    async def reconcile_startup(self, session: Any, reconcile: Any, args: Any, kwargs: Any) -> bool:
        if not await reconcile(*args, **kwargs):
            return False
        await session._exec_client().complete_startup_reconciliation()
        return True

    def startup_incomplete_cause(self, session: Any) -> str | None:
        permission = session._exec_client().trading_permission
        if permission is None:
            return "permission_info_unavailable"
        return "coinbase_sync_pending" if permission else "permission_missing"

    def order_query_params(self, row: dict[str, Any] | None, instrument_id: str) -> dict[str, Any] | None:
        # Without a venue order id the adapter finds the order by what was sent and when.
        if row is None or row["instrument_id"] != instrument_id:
            return None
        created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
        params = {"coinbase_intent": {key: row[key] for key in ("side", "order_type", "quantity", "price")}}
        params["coinbase_intent"]["created_ms"] = int(created.timestamp() * 1000)
        return params


VENUE = CoinbaseIntlNodeVenue
