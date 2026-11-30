"""Strategy instances with their run segments, prepared specs, entitlements and saved strategy state.

Every function takes ``db`` first: a ``Tx`` inside ``Journal.transaction()``, or the ``Journal`` itself
for a read on the reading connection. SQL for these tables lives only here.
"""

from __future__ import annotations

from typing import Any

from algorover.trading_engine.store.journal import read_all, read_one
from algorover.trading_engine.store.rows import InstanceRow, PreparedRow, SegmentRow


def recent_segments(db: Any, instance_id: Any) -> list[SegmentRow]:
    return read_all(db, 'SELECT * FROM instance_segments WHERE instance_id = ? ORDER BY started_at DESC LIMIT 50', (instance_id,))


def has_segment(db: Any, instance_id: Any) -> dict[str, Any] | None:
    return read_one(db, 'SELECT 1 FROM instance_segments WHERE instance_id = ?', (instance_id,))


def end_segment_restarted(db: Any, ended_at: Any, instance_id: Any) -> Any:
    return db.execute(
        "UPDATE instance_segments SET ended_at = ?, end_reason = 'restarted' WHERE instance_id = "
        '? AND ended_at IS NULL',
        (ended_at, instance_id))


def end_open_segments(db: Any, ended_at: Any, end_reason: Any) -> Any:
    return db.execute('UPDATE instance_segments SET ended_at = ?, end_reason = ? WHERE ended_at IS NULL', (ended_at, end_reason))


def end_segment(db: Any, ended_at: Any, end_reason: Any, instance_id: Any) -> Any:
    return db.execute(
        'UPDATE instance_segments SET ended_at = ?, end_reason = ? WHERE instance_id = ? AND '
        'ended_at IS NULL',
        (ended_at, end_reason, instance_id))


def live(db: Any) -> list[InstanceRow]:
    return read_all(db, 'SELECT * FROM instances WHERE deleted_at IS NULL')


def starting(db: Any) -> list[InstanceRow]:
    return read_all(db, "SELECT * FROM instances WHERE deleted_at IS NULL AND actual = 'starting'")


def starting_or_running(db: Any) -> list[InstanceRow]:
    return read_all(db, "SELECT * FROM instances WHERE deleted_at IS NULL AND actual IN ('starting','running')")


def on_node(db: Any) -> list[InstanceRow]:
    return read_all(
        db,
        'SELECT * FROM instances WHERE deleted_at IS NULL AND actual IN '
        "('starting','running','stopping','flattening')")


def wanted_never_started(db: Any) -> list[InstanceRow]:
    return read_all(
        db,
        "SELECT * FROM instances WHERE deleted_at IS NULL AND desired = 'running' AND actual IN "
        "('pending','starting','failed') AND instance_id NOT IN (SELECT instance_id FROM "
        'instance_segments)')


def wanted_active(db: Any) -> list[InstanceRow]:
    return read_all(
        db,
        "SELECT * FROM instances WHERE deleted_at IS NULL AND desired = 'running' AND actual IN "
        "('pending','starting','running')")


def live_by_creation(db: Any) -> list[InstanceRow]:
    return read_all(db, 'SELECT * FROM instances WHERE deleted_at IS NULL ORDER BY created_at')


def by_id(db: Any, instance_id: Any) -> InstanceRow | None:
    return read_one(db, 'SELECT * FROM instances WHERE instance_id = ?', (instance_id,))


def live_by_id(db: Any, instance_id: Any) -> InstanceRow | None:
    return read_one(db, 'SELECT * FROM instances WHERE instance_id = ? AND deleted_at IS NULL', (instance_id,))


def short_code_taken(db: Any, short_code: Any) -> dict[str, Any] | None:
    return read_one(db, 'SELECT 1 FROM instances WHERE short_code = ?', (short_code,))


def actual_of(db: Any, instance_id: Any) -> dict[str, Any] | None:
    return read_one(db, 'SELECT actual FROM instances WHERE instance_id = ?', (instance_id,))


def desired_and_actual(db: Any, instance_id: Any) -> dict[str, Any] | None:
    return read_one(db, 'SELECT desired, actual FROM instances WHERE instance_id=?', (instance_id,))


def running_with_failures_since(db: Any, started_before: Any) -> list[dict[str, Any]]:
    return read_all(
        db,
        'SELECT i.* FROM instances i JOIN instance_segments s ON s.instance_id = i.instance_id '
        "WHERE i.deleted_at IS NULL AND i.actual = 'running' AND i.failure_count > 0 AND "
        's.ended_at IS NULL AND s.started_at < ?',
        (started_before,))


def ids_starting_or_running(db: Any) -> list[dict[str, Any]]:
    return read_all(
        db,
        'SELECT instance_id FROM instances WHERE deleted_at IS NULL AND actual IN '
        "('starting','running')")


def risk_rows(db: Any) -> list[dict[str, Any]]:
    return read_all(db, 'SELECT instance_id, actual, risk_reasons FROM instances WHERE deleted_at IS NULL')


def short_code_of(db: Any, instance_id: Any) -> dict[str, Any] | None:
    return read_one(db, 'SELECT instance_id, short_code FROM instances WHERE instance_id = ?', (instance_id,))


def running_specs(db: Any) -> list[dict[str, Any]]:
    return read_all(db, "SELECT instance_id, spec FROM instances WHERE deleted_at IS NULL AND actual = 'running'")


def strategy_slugs(db: Any) -> list[dict[str, Any]]:
    return read_all(
        db,
        'SELECT instance_id, strategy_slug FROM instances WHERE deleted_at IS NULL ORDER BY '
        'instance_id')


def latest_spec(db: Any) -> dict[str, Any] | None:
    return read_one(db, 'SELECT spec FROM instances ORDER BY created_at DESC LIMIT 1')


def live_specs(db: Any) -> list[dict[str, Any]]:
    return read_all(db, 'SELECT spec FROM instances WHERE deleted_at IS NULL')


def wanted_specs(db: Any) -> list[dict[str, Any]]:
    return read_all(db, "SELECT spec FROM instances WHERE deleted_at IS NULL AND desired = 'running'")


def spec_of(db: Any, instance_id: Any) -> dict[str, Any] | None:
    return read_one(db, 'SELECT spec FROM instances WHERE instance_id = ?', (instance_id,))


def prepared_by_ref(db: Any, prepared_ref: Any) -> PreparedRow | None:
    return read_one(db, 'SELECT * FROM prepared WHERE prepared_ref = ?', (prepared_ref,))


def save_entitlement(db: Any, instance_id: Any, entitlement: Any, updated_at: Any) -> Any:
    return db.execute(
        'INSERT INTO strategy_entitlements (instance_id, entitlement, updated_at) VALUES (?,?,?) '
        'ON CONFLICT(instance_id) DO UPDATE SET entitlement = excluded.entitlement, updated_at = '
        'excluded.updated_at',
        (instance_id, entitlement, updated_at))


def live_entitlements(db: Any) -> list[dict[str, Any]]:
    return read_all(
        db,
        'SELECT e.instance_id, e.entitlement FROM strategy_entitlements e JOIN instances i ON '
        'i.instance_id = e.instance_id WHERE i.deleted_at IS NULL')


def trim_strategy_states(db: Any, instance_id: Any, same_instance_id: Any, keep: Any) -> Any:
    return db.execute(
        'DELETE FROM strategy_state WHERE instance_id = ? AND saved_at NOT IN (SELECT saved_at '
        'FROM strategy_state WHERE instance_id = ? ORDER BY saved_at DESC LIMIT ?)',
        (instance_id, same_instance_id, keep))


def latest_strategy_state(db: Any, instance_id: Any) -> dict[str, Any] | None:
    return read_one(
        db,
        'SELECT kind, payload, package_digest FROM strategy_state WHERE instance_id = ? ORDER BY '
        'saved_at DESC LIMIT 1',
        (instance_id,))


def slot_rows(db: Any) -> list[dict[str, Any]]:
    """What admission and the resume block need of every instance that is not deleted."""
    return read_all(
        db,
        "SELECT instance_id, strategy_slug, actual, actual_reason, desired, deleted_at FROM instances "
        "WHERE deleted_at IS NULL")


def earliest_created(db: Any, instance_ids: list[Any]) -> Any:
    marks = ",".join("?" for _ in instance_ids)
    return read_one(db, f"SELECT MIN(created_at) AS at FROM instances WHERE instance_id IN ({marks})",
                    tuple(instance_ids))["at"]


def insert(tx: Any, row: dict[str, Any]) -> None:
    tx.insert("instances", row)


def update(tx: Any, instance_id: Any, changes: dict[str, Any]) -> None:
    tx.update("instances", "instance_id", instance_id, changes)


def current(tx: Any, read: dict[str, Any]) -> dict[str, Any] | None:
    return tx.one_current("instances", "instance_id", read)


def insert_segment(tx: Any, row: dict[str, Any]) -> None:
    tx.insert("instance_segments", row)


def insert_prepared(tx: Any, row: dict[str, Any]) -> None:
    tx.insert("prepared", row)


def update_prepared(tx: Any, prepared_ref: Any, changes: dict[str, Any]) -> None:
    tx.update("prepared", "prepared_ref", prepared_ref, changes)


def insert_strategy_state(tx: Any, row: dict[str, Any]) -> None:
    tx.insert("strategy_state", row)
