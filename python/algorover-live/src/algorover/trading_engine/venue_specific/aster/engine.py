"""Aster behaviour of the account engine.

Aster has no trusted recovery baseline: an empty report never proves an empty account, a fill is journaled
by its own trade identity in one transaction with its intent, and the journal is never archived and
rebound automatically.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import re
import sqlite3
import time
from typing import Any

from algorover_core.trading.protocol import ProtocolError
from algorover_core.trading.states import now_iso

from algorover.trading_engine.store.journal import JournalUnavailable, new_id
from algorover.trading_engine.venue_specific.aster.fill_journal import record_fill
from algorover.trading_engine.venue_specific.base import EngineVenue
from algorover.trading_engine.store import intents as intents_store
from algorover.trading_engine.store import fills as fills_store
from algorover.trading_engine.store import account as account_store

# Speed up read-only reconciliation only for a short while after a new Aster fill is journaled; the
# existing healthy-confirmation count and the normal interval are kept.
FILL_RECONCILE_INTERVAL_SECONDS = 5.0
FILL_RECONCILE_WINDOW_SECONDS = 30.0


def absence_confirmable(intent: dict[str, Any], snapshot: Any, *, now: datetime) -> bool:
    """Extra proof for an Aster not-found; a missing range, a partial fill, or an age past the query retention period is never taken as not sent."""
    instrument = intent["instrument_id"]
    if (not snapshot.healthy or snapshot.account_clear is not True or snapshot.open_orders
            or instrument not in snapshot.instruments or instrument not in snapshot.positions
            or intent.get("venue_order_id") or intent["client_order_id"] in snapshot.fills_client_order_ids):
        return False
    try:
        created = datetime.fromisoformat(intent["created_at"].replace("Z", "+00:00"))
        age = now - created
        amounts = [Decimal(str(value)) for value in (snapshot.positions[instrument],
                   intent["filled_quantity"], intent["reconciled_filled"])]
        return (created.tzinfo is not None and timedelta(0) <= age < timedelta(days=7)
                and all(value.is_finite() and value == 0 for value in amounts))
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return False


def request_reconcile(engine: Any) -> None:
    """Called only after the fill transaction commits; concurrent notifications are merged, and the
    node thread does no network read."""
    with engine._lock:
        engine._aster_reconcile_until = time.monotonic() + FILL_RECONCILE_WINDOW_SECONDS
        engine._aster_reconcile_generation += 1
    engine.wake()


def register_intents(engine: Any, intents: list[dict[str, Any]]) -> str | None:
    """Only for an Aster batch that has not been forwarded; on a duplicate nothing of the batch is
    written and the existing state is returned."""
    if engine.config.venue.upper() != "ASTER":
        raise ValueError("atomic Aster intent registration requires ASTER")
    try:
        with engine.journal.transaction() as tx:
            seen: set[str] = set()
            for intent in intents:
                client_order_id = intent["client_order_id"]
                if client_order_id in seen:
                    return "new"
                seen.add(client_order_id)
                existing = intents_store.state_of(tx, client_order_id)
                if existing is not None:
                    return existing["state"]
            now = now_iso()
            for intent in intents:
                row = {"intent_id": new_id("oi"), "venue_order_id": None, "state": "new", "filled_quantity": "0",
                       "absent_cycles": 0, "last_query_at": None, "created_at": now, "updated_at": now,
                       "command_id": None, "price": None, **intent}
                row["reduce_only"] = 1 if intent.get("reduce_only") else 0
                intents_store.insert(tx, row)
                tx.emit("intent.changed", row["intent_id"], row)
    except sqlite3.Error as error:
        raise JournalUnavailable("Aster intent batch could not be journaled") from error
    return None


class AsterEngineVenue(EngineVenue):
    strict_snapshots = True
    preserves_unhealthy_claims = True
    evidence_confirmed_stops = frozenset({"stop_keep"})
    # Aster requires an explicit zero-position report for every instrument.
    explicit_flat_positions = True

    verifies_instance_accounts = True
    builds_first_node_from_pending_instances = True

    def check_journal_rebinding(self) -> None:
        # Aster has no trusted recovery baseline yet; archiving must not hide unknown or unresolved orders.
        raise JournalUnavailable("Aster journal rebinding is blocked pending verified recovery")

    def blueprint_options(self, specs: list[dict[str, Any]]) -> dict[str, Any]:
        return {"expected_accounts": [spec.get("aster_account_id") for spec in specs]}

    def init_engine(self, engine: Any) -> None:
        engine._aster_reconcile_until = 0.0
        engine._aster_reconcile_generation = 0

    def engine_view(self, engine: Any, view: dict[str, Any]) -> dict[str, Any]:
        view["actions"] = [item for item in view["actions"] if item.get("action") != "archive_and_rebind"]
        return view

    def refuse_command(self, engine: Any, name: str) -> None:
        if name == "engine.archive_and_rebind":
            raise ProtocolError("venue_capability_insufficient", "Aster account recovery is not verified",
                                {"venue": "ASTER", "capability": "archive_and_rebind"})

    def freeze_account_identity(self, engine: Any, spec: dict[str, Any]) -> None:
        from algorover.venues.aster.node_config import current_aster_identity
        spec["aster_account_id"] = current_aster_identity(engine.config.mode)

    def require_account_identity(self, engine: Any, spec: dict[str, Any]) -> None:
        from algorover.venues.aster.node_config import current_aster_identity, require_aster_identity
        require_aster_identity([spec.get("aster_account_id")], current_aster_identity(engine.config.mode))

    def bind_venue_account(self, engine: Any, venue_account_id: str, *, verified_snapshot: bool) -> bool | None:
        # The full main-account fingerprint is accepted only after this run's healthy reconciliation;
        # an old account or an old truncated fingerprint is never rebound automatically.
        if verified_snapshot and re.fullmatch(r"[0-9a-f]{64}", venue_account_id):
            with engine.journal.transaction() as tx:
                bound = tx.meta("venue_account_id")
                if bound is None and not account_store.holds_trading_records(tx):
                    tx.set_meta("venue_account_id", venue_account_id)
                    return True
                if bound == venue_account_id:
                    return True
        engine._set_phase("failed", "venue_account_mismatch")
        return False

    def fast_reconcile(self, engine: Any, now: float) -> Any:
        with engine._lock:
            generation = engine._aster_reconcile_generation
            fast = (now <= engine._aster_reconcile_until
                    and now - engine._last_reconcile >= FILL_RECONCILE_INTERVAL_SECONDS)
        return generation if fast else None

    def fast_reconcile_done(self, engine: Any, token: Any) -> None:
        if any(Decimal(row["filled_quantity"]) != Decimal(row["reconciled_filled"])
               for row in intents_store.unreconciled_fills(engine.journal)):
            return
        with engine._lock:
            # A new fill during the query has its own window; the old cycle must not clear its wake-up
            # request.
            if token == engine._aster_reconcile_generation:
                engine._aster_reconcile_until = 0.0

    def absence_unprovable(self, engine: Any, tx: Any, intent: dict[str, Any], snapshot: Any, now: Any) -> bool:
        # A complete empty-account proof and zero fills are required before the multi-cycle absence rule
        # may apply.
        return (not absence_confirmable(intent, snapshot, now=now)
                or fills_store.any_of_order(tx, intent["client_order_id"]))

    def record_fill(self, engine: Any, fill: dict[str, Any]) -> tuple[bool, bool | None]:
        if fill["venue"] != "ASTER":
            return False, None
        with engine.journal.transaction() as tx:
            inserted = record_fill(engine, tx, fill)
        if inserted:
            request_reconcile(engine)
        return True, inserted

    def backfill_fill(self, engine: Any, tx: Any, row: dict[str, Any]) -> int | None:
        if row["venue"] != "ASTER":
            return None
        return int(record_fill(engine, tx, row, external_allowed=True))

    def fills_backfilled(self, engine: Any, added: int) -> None:
        request_reconcile(engine)

    def commission_reports_failed(self, engine: Any) -> None:
        # The reconciliation entry point swallows exceptions; trading must not continue after a failed
        # commit, query or event notification.
        engine.journal_failed()

    def check_commission_report(self, trade_id: Any, commission: Any, instrument_id: Any, venue_order_id: Any) -> None:
        if any(value is None or not str(value).strip() or str(value) == "None"
               for value in (trade_id, commission, instrument_id, venue_order_id)):
            raise JournalUnavailable("Aster commission report identity is incomplete")

    def commission_without_fill(self) -> None:
        # When REST shows an unrecorded fill, it must not be assumed to belong to another account, nor
        # may its effect on state be ignored.
        raise JournalUnavailable("Aster commission report has no journaled fill")

    def check_commission_fill(self, tx: Any, current: dict[str, Any], instrument_id: str | None,
                              venue_order_id: str | None) -> None:
        order = intents_store.venue_identity(tx, current.get("client_order_id"))
        if (not instrument_id or not current.get("instrument_id") or not current.get("client_order_id")
                or current["client_order_id"] == "None" or current["instrument_id"] != instrument_id
                or order is None or order.get("instrument_id") != instrument_id
                or not order.get("venue_order_id") or order["venue_order_id"] != venue_order_id):
            # Keeps a commission from being attributed to another instrument or order.
            raise JournalUnavailable("Aster commission fill identity is incomplete or conflicting")


VENUE = AsterEngineVenue
