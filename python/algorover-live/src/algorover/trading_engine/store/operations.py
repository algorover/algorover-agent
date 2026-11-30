"""Platform operations: stops, flattens and risk cancels.

Every function takes ``db`` first: a ``Tx`` inside ``Journal.transaction()``, or the ``Journal`` itself
for a read on the reading connection. SQL for these tables lives only here.
"""

from __future__ import annotations

from typing import Any

from algorover.trading_engine.store.journal import read_all, read_one
from algorover.trading_engine.store.rows import OperationRow


# The states of a platform operation (the ``operations`` table's CHECK constraint lists the same).
OPERATION_STATES = ("active", "waiting", "exhausted", "done", "cancelled")


def open_risk_cancels(db: Any, instance_id: Any, instrument_id: Any) -> list[OperationRow]:
    return read_all(
        db,
        'SELECT * FROM operations WHERE instance_id = ? AND instrument_id = ? AND kind = '
        "'risk_cancel' AND state IN ('active','waiting','exhausted')",
        (instance_id, instrument_id))


def open_stops(db: Any, instance_id: Any) -> list[OperationRow]:
    return read_all(
        db,
        "SELECT * FROM operations WHERE instance_id = ? AND kind IN ('stop_keep','stop_flatten') "
        "AND state IN ('active','waiting','exhausted')",
        (instance_id,))


def open_stop(db: Any, instance_id: Any) -> OperationRow | None:
    return read_one(
        db,
        "SELECT * FROM operations WHERE instance_id = ? AND kind IN ('stop_keep','stop_flatten') "
        "AND state IN ('active','waiting','exhausted')",
        (instance_id,))


def open_flattens(db: Any, instrument_id: Any) -> list[OperationRow]:
    return read_all(
        db,
        "SELECT * FROM operations WHERE instrument_id = ? AND kind = 'flatten_instrument' AND "
        "state IN ('active','waiting','exhausted')",
        (instrument_id,))


def exhausted_flattens(db: Any, wait_reason: Any) -> list[OperationRow]:
    return read_all(
        db,
        "SELECT * FROM operations WHERE kind = 'flatten_instrument' AND state = 'exhausted' AND "
        'wait_reason = ?',
        (wait_reason,))


def flatten_running(db: Any, instrument_id: Any) -> dict[str, Any] | None:
    return read_one(
        db,
        "SELECT 1 FROM operations WHERE kind = 'flatten_instrument' AND instrument_id = ? AND "
        "state IN ('active','waiting')",
        (instrument_id,))


def in_states(db: Any, states: tuple[str, ...]) -> list[OperationRow]:
    """Operations in ``states``, oldest first."""
    marks = ",".join("?" for _ in states)
    return read_all(db, f"SELECT * FROM operations WHERE state IN ({marks}) ORDER BY created_at, operation_id", states)


def insert(tx: Any, row: dict[str, Any]) -> None:
    tx.insert("operations", row)


def update(tx: Any, operation_id: Any, changes: dict[str, Any]) -> None:
    tx.update("operations", "operation_id", operation_id, changes)


def current(tx: Any, read: dict[str, Any]) -> dict[str, Any] | None:
    return tx.one_current("operations", "operation_id", read)
