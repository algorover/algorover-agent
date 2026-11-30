"""Exposures: which instance owns the position on each instrument.

Every function takes ``db`` first: a ``Tx`` inside ``Journal.transaction()``, or the ``Journal`` itself
for a read on the reading connection. SQL for these tables lives only here.
"""

from __future__ import annotations

from typing import Any

from algorover.trading_engine.store.journal import read_all, read_one
from algorover.trading_engine.store.rows import ExposureRow


def all_rows(db: Any) -> list[ExposureRow]:
    return read_all(db, 'SELECT * FROM exposures')


def ordered(db: Any) -> list[ExposureRow]:
    return read_all(db, 'SELECT * FROM exposures ORDER BY instrument_id')


def of_instance(db: Any, instance_id: Any) -> list[ExposureRow]:
    return read_all(db, 'SELECT * FROM exposures WHERE instance_id = ?', (instance_id,))


def by_instrument(db: Any, instrument_id: Any) -> ExposureRow | None:
    return read_one(db, 'SELECT * FROM exposures WHERE instrument_id = ?', (instrument_id,))


def not_flat(db: Any) -> list[ExposureRow]:
    return read_all(db, "SELECT * FROM exposures WHERE state != 'flat' ORDER BY instrument_id")


def held_or_with_orders(db: Any) -> list[ExposureRow]:
    return read_all(
        db,
        "SELECT * FROM exposures WHERE state IN ('owned','unattributed','syncing') OR open_orders "
        '> 0')


def any_unsettled(db: Any) -> dict[str, Any] | None:
    return read_one(
        db,
        "SELECT 1 FROM exposures WHERE state != 'flat' OR unconfirmed_cycles != 0 OR open_orders "
        '!= 0')


def owned_details(db: Any, instance_id: Any) -> list[dict[str, Any]]:
    return read_all(db, "SELECT instrument_id, detail FROM exposures WHERE state = 'owned' AND instance_id = ?", (instance_id,))


def position_owners(db: Any) -> list[dict[str, Any]]:
    return read_all(
        db,
        'SELECT instrument_id, instance_id, position_qty FROM exposures WHERE state IN '
        "('owned','syncing') AND instance_id IS NOT NULL")


def confirmation_states(db: Any) -> list[dict[str, Any]]:
    return read_all(db, 'SELECT instrument_id, state, unconfirmed_cycles FROM exposures')


def owners_among(db: Any, instance_ids: list[Any]) -> list[dict[str, Any]]:
    """Instruments held by ``instance_ids`` (owned, or syncing after a restart)."""
    marks = ",".join("?" for _ in instance_ids)
    return read_all(
        db,
        f"SELECT instrument_id, instance_id FROM exposures WHERE state IN ('owned', 'syncing') "
        f"AND instance_id IN ({marks})", tuple(instance_ids))


def page_with_position(db: Any, limit: int, offset: int) -> list[ExposureRow]:
    return read_all(
        db, "SELECT * FROM exposures WHERE position_qty NOT IN ('0', '0.0') ORDER BY instrument_id LIMIT ? OFFSET ?",
        (limit, offset))


def insert(tx: Any, row: dict[str, Any]) -> None:
    tx.insert("exposures", row)


def update(tx: Any, instrument_id: Any, changes: dict[str, Any]) -> None:
    tx.update("exposures", "instrument_id", instrument_id, changes)


def current(tx: Any, read: dict[str, Any]) -> dict[str, Any] | None:
    return tx.one_current("exposures", "instrument_id", read)


def held_position(db: Any, instrument_id: Any, instance_id: Any) -> dict[str, Any] | None:
    """The position quantity the instance holds on the instrument (owned, or syncing after a restart)."""
    return read_one(
        db,
        "SELECT position_qty FROM exposures WHERE instrument_id = ? AND instance_id = ? "
        "AND state IN ('owned', 'syncing')", (instrument_id, instance_id))
