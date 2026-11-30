"""Order intents: every order the engine or a strategy sent, by client order id.

Every function takes ``db`` first: a ``Tx`` inside ``Journal.transaction()``, or the ``Journal`` itself
for a read on the reading connection. SQL for these tables lives only here.
"""

from __future__ import annotations

from typing import Any

from algorover_core.trading.states import INTENT_TERMINAL
from algorover.trading_engine.store.journal import read_all, read_one
from algorover.trading_engine.store.rows import IntentRow


def all_rows(db: Any) -> list[IntentRow]:
    return read_all(db, 'SELECT * FROM intents')


def by_client_order_id(db: Any, client_order_id: Any) -> IntentRow | None:
    return read_one(db, 'SELECT * FROM intents WHERE client_order_id = ?', (client_order_id,))


def reported_as(db: Any, client_order_id: Any, venue_order_id: Any, instrument_id: Any) -> list[IntentRow]:
    return read_all(
        db,
        'SELECT * FROM intents WHERE client_order_id = ? OR (venue_order_id = ? AND instrument_id '
        '= ?)',
        (client_order_id, venue_order_id, instrument_id))


def of_instance_on_instrument(db: Any, instance_id: Any, instrument_id: Any) -> list[IntentRow]:
    return read_all(db, 'SELECT * FROM intents WHERE instance_id = ? AND instrument_id = ?', (instance_id, instrument_id))


def to_reconcile(db: Any, widen: Any, flatten_wait_reason: Any) -> list[dict[str, Any]]:
    return read_all(
        db,
        "SELECT * FROM intents WHERE state = 'unresolved' OR (state IN "
        "('accepted','partially_filled') AND (? OR EXISTS (SELECT 1 FROM operations WHERE kind = "
        "'flatten_instrument' AND state = 'exhausted' AND wait_reason = ?)))",
        (widen, flatten_wait_reason))


def accepted_with_absence(db: Any) -> list[IntentRow]:
    return read_all(
        db,
        "SELECT * FROM intents WHERE state IN ('accepted','partially_filled') AND absent_cycles > "
        '0')


def in_submission(db: Any) -> list[IntentRow]:
    return read_all(db, "SELECT * FROM intents WHERE state IN ('new','submitting')")


def in_submission_before(db: Any, cutoff: Any) -> list[IntentRow]:
    return read_all(db, "SELECT * FROM intents WHERE state IN ('new','submitting') AND updated_at < ?", (cutoff,))


def open_summary(db: Any) -> list[IntentRow]:
    return read_all(
        db,
        'SELECT * FROM intents WHERE state IN '
        "('new','submitting','accepted','partially_filled','unresolved') ORDER BY created_at "
        'LIMIT 200')


def exists(db: Any, client_order_id: Any) -> dict[str, Any] | None:
    return read_one(db, 'SELECT 1 FROM intents WHERE client_order_id = ?', (client_order_id,))


def any_open(db: Any) -> dict[str, Any] | None:
    return read_one(
        db,
        'SELECT 1 FROM intents WHERE state IN '
        "('new','submitting','accepted','partially_filled','unresolved') LIMIT 1")


def client_order_id_of(db: Any, venue_order_id: Any) -> dict[str, Any] | None:
    return read_one(db, 'SELECT client_order_id FROM intents WHERE venue_order_id = ?', (venue_order_id,))


def ledger_of_instance(db: Any, instance_id: Any) -> list[dict[str, Any]]:
    return read_all(
        db,
        'SELECT client_order_id, instrument_id, state, filled_quantity, quantity, side, '
        'reduce_only FROM intents WHERE instance_id = ? ORDER BY client_order_id',
        (instance_id,))


def unreconciled_fills(db: Any) -> list[dict[str, Any]]:
    return read_all(
        db,
        'SELECT filled_quantity, reconciled_filled FROM intents WHERE filled_quantity != '
        'reconciled_filled')


def unresolved_instruments(db: Any) -> list[dict[str, Any]]:
    return read_all(db, "SELECT instrument_id FROM intents WHERE state = 'unresolved'")


def quantity_of(db: Any, client_order_id: Any) -> dict[str, Any] | None:
    return read_one(db, 'SELECT quantity FROM intents WHERE client_order_id = ?', (client_order_id,))


def state_of(db: Any, client_order_id: Any) -> dict[str, Any] | None:
    return read_one(db, 'SELECT state FROM intents WHERE client_order_id = ?', (client_order_id,))


def order_identity(db: Any, client_order_id: Any) -> dict[str, Any] | None:
    return read_one(
        db,
        'SELECT venue_order_id, instrument_id, side, order_type, quantity, price, created_at FROM '
        'intents WHERE client_order_id = ?',
        (client_order_id,))


def clear_absence_evidence(db: Any) -> Any:
    return db.execute(
        'UPDATE intents SET absent_cycles = 0, absence_first_at = NULL, absence_last_at = NULL '
        "WHERE state IN ('unresolved','accepted','partially_filled')")


def advance_reconciled(db: Any, reconciled_filled: Any, client_order_id: Any, previous: Any) -> Any:
    return db.execute(
        'UPDATE intents SET reconciled_filled = ? WHERE client_order_id = ? AND reconciled_filled '
        '= ?',
        (reconciled_filled, client_order_id, previous))


def reconcile_all_of_instrument(db: Any, instrument_id: Any) -> Any:
    return db.execute('UPDATE intents SET reconciled_filled = filled_quantity WHERE instrument_id = ?', (instrument_id,))


# The terminal states as a literal list (fixed constants, not user input).
_TERMINAL = ",".join(f"'{state}'" for state in sorted(INTENT_TERMINAL))


def not_terminal(db: Any) -> list[IntentRow]:
    """Every intent that still awaits a result."""
    return read_all(db, f"SELECT * FROM intents WHERE state NOT IN ({_TERMINAL})")


def any_not_terminal(db: Any) -> bool:
    return read_one(db, f"SELECT 1 FROM intents WHERE state NOT IN ({_TERMINAL}) LIMIT 1") is not None


def not_terminal_of_instance(db: Any, instance_id: Any) -> list[IntentRow]:
    return read_all(db, f"SELECT * FROM intents WHERE instance_id = ? AND state NOT IN ({_TERMINAL})", (instance_id,))


def finished_of_other_instances(db: Any, instrument_id: Any, instance_id: Any) -> list[dict[str, Any]]:
    """Client order ids of finished orders on the instrument that are not ``instance_id``'s."""
    return read_all(
        db,
        f"SELECT client_order_id FROM intents WHERE instrument_id = ? AND instance_id IS NOT ? "
        f"AND state IN ({_TERMINAL}) ORDER BY client_order_id", (instrument_id, instance_id))


def owners_among(db: Any, instance_ids: list[Any]) -> list[dict[str, Any]]:
    """Order ids and the owning instance, for the intents of ``instance_ids``."""
    marks = ",".join("?" for _ in instance_ids)
    return read_all(
        db, f"SELECT client_order_id, venue_order_id, instance_id FROM intents WHERE instance_id IN ({marks})",
        tuple(instance_ids))


def confirmed_order_ids_on(db: Any, venue_account_id: str, instruments: tuple[str, ...]) -> list[dict[str, Any]]:
    """Startup reconciliation uses only records in the same trading account that already have a venue order id, including filled platform flatten orders."""
    if not instruments:
        return []
    marks = ",".join("?" for _ in instruments)
    return read_all(db, "SELECT instrument_id, side, client_order_id, venue_order_id FROM intents "
                    f"WHERE venue_order_id IS NOT NULL AND instrument_id IN ({marks}) "
                    "AND EXISTS (SELECT 1 FROM meta WHERE key = 'venue_account_id' AND value = ?)",
                    (*instruments, venue_account_id))


def earliest_open_on(db: Any, instruments: list[Any]) -> Any:
    """Creation time of the oldest intent on ``instruments`` that still awaits a result, or None."""
    marks = ",".join("?" for _ in instruments)
    return read_one(
        db,
        f"SELECT MIN(created_at) AS at FROM intents WHERE instrument_id IN ({marks}) "
        f"AND state NOT IN ({_TERMINAL})", tuple(instruments))["at"]


def created_at_of_open(db: Any) -> list[dict[str, Any]]:
    return read_all(db, f"SELECT created_at FROM intents WHERE state NOT IN ({_TERMINAL})")


def resting_platform_closes(db: Any, instruments: list[Any]) -> list[dict[str, Any]]:
    """The platform's reduce-only orders resting on ``instruments``."""
    marks = ",".join("?" for _ in instruments)
    return read_all(
        db,
        "SELECT client_order_id, instrument_id FROM intents WHERE origin = 'platform' AND reduce_only = 1 "
        f"AND state IN ('accepted','partially_filled') AND instrument_id IN ({marks}) ORDER BY client_order_id",
        tuple(instruments))


def order_types(db: Any, client_order_ids: tuple[Any, ...]) -> list[dict[str, Any]]:
    marks = ",".join("?" * len(client_order_ids))
    return read_all(db, f"SELECT client_order_id, order_type FROM intents WHERE client_order_id IN ({marks})",
                    client_order_ids)


def page(db: Any, limit: int, offset: int) -> list[IntentRow]:
    """Intents, newest first."""
    return read_all(db, "SELECT * FROM intents ORDER BY created_at DESC LIMIT ? OFFSET ?", (limit, offset))


def insert(tx: Any, row: dict[str, Any]) -> None:
    tx.insert("intents", row)


def update(tx: Any, intent_id: Any, changes: dict[str, Any]) -> None:
    tx.update("intents", "intent_id", intent_id, changes)


def current(tx: Any, read: dict[str, Any]) -> dict[str, Any] | None:
    """The row as it is now when it is still the row that was read, else None (``Tx.one_current``)."""
    return tx.one_current("intents", "intent_id", read)


def by_venue_order_id(db: Any, venue_order_id: Any) -> IntentRow | None:
    return read_one(db, "SELECT * FROM intents WHERE venue_order_id = ?", (venue_order_id,))


def fill_progress(db: Any, intent_id: Any) -> dict[str, Any] | None:
    return read_one(db, "SELECT filled_quantity, venue_order_id FROM intents WHERE intent_id = ?", (intent_id,))


def venue_identity(db: Any, client_order_id: Any) -> dict[str, Any] | None:
    return read_one(db, "SELECT venue_order_id, instrument_id FROM intents WHERE client_order_id = ?", (client_order_id,))


def pending_openings(db: Any, instance_id: Any, instrument_id: Any) -> list[dict[str, Any]]:
    """The instance's opening orders on the instrument whose result is not known yet."""
    return read_all(
        db,
        "SELECT client_order_id FROM intents WHERE instance_id = ? AND instrument_id = ? "
        "AND reduce_only = 0 AND state IN ('new', 'submitting', 'unresolved')", (instance_id, instrument_id))


def fill_accounting(db: Any, instance_id: Any, instrument_id: Any) -> list[dict[str, Any]]:
    """Filled and reconciled quantities of the instance's intents on the instrument."""
    return read_all(
        db,
        "SELECT instance_id, side, filled_quantity, reconciled_filled FROM intents "
        "WHERE instance_id = ? AND instrument_id = ?", (instance_id, instrument_id))
