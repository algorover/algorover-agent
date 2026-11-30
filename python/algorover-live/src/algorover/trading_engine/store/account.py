"""Account-level records: meta keys and account snapshots.

Every function takes ``db`` first: a ``Tx`` inside ``Journal.transaction()``, or the ``Journal`` itself
for a read on the reading connection. SQL for these tables lives only here.
"""

from __future__ import annotations

import json
from typing import Any

from algorover.trading_engine.store.journal import read_all, read_one

# meta key prefix: what a quantity of the instrument counts (algorover.venues.quantity_units), written by
# the node that loaded the instrument and read when no node runs.
QUANTITY_UNIT_MARK = "quantity_unit:"


def save_snapshot(db: Any, ts: Any, payload: Any) -> Any:
    return db.execute('INSERT OR REPLACE INTO account_snapshots (ts, payload) VALUES (?, ?)', (ts, payload))


def latest_snapshot(db: Any) -> dict[str, Any] | None:
    return read_one(db, 'SELECT ts, payload FROM account_snapshots ORDER BY ts DESC LIMIT 1')


def delete_meta(db: Any, key: Any) -> Any:
    return db.execute('DELETE FROM meta WHERE key = ?', (key,))


def meta_keys_between(db: Any, first: Any, after_last: Any) -> list[dict[str, Any]]:
    return read_all(db, 'SELECT key FROM meta WHERE key >= ? AND key < ?', (first, after_last))


def save_quantity_units(db: Any, units: dict[str, dict[str, str]]) -> None:
    for instrument_id, unit in units.items():
        db.execute('INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value',
                   (QUANTITY_UNIT_MARK + instrument_id, json.dumps(unit, sort_keys=True)))


def quantity_units(db: Any) -> dict[str, Any]:
    """Instrument id -> stored unit, for every instrument a node of this account has loaded."""
    rows = read_all(db, 'SELECT key, value FROM meta WHERE key >= ? AND key < ?',
                    (QUANTITY_UNIT_MARK, QUANTITY_UNIT_MARK[:-1] + ";"))
    units: dict[str, Any] = {}
    for row in rows:
        try:
            units[row["key"][len(QUANTITY_UNIT_MARK):]] = json.loads(row["value"])
        except ValueError:
            continue
    return units


def rebind_requested(db: Any) -> dict[str, Any] | None:
    return read_one(db, "SELECT value FROM meta WHERE key = 'rebind_requested'")


def meta_values(db: Any, first_key: Any, second_key: Any) -> list[dict[str, Any]]:
    return read_all(db, 'SELECT value FROM meta WHERE key IN (?, ?)', (first_key, second_key))


def holds_trading_records(db: Any) -> bool:
    """Whether the journal has any intent, fill or exposure."""
    return any(read_one(db, f"SELECT 1 FROM {table} LIMIT 1") for table in ("intents", "fills", "exposures"))
