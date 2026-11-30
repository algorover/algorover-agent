"""Commands and their idempotency keys.

Every function takes ``db`` first: a ``Tx`` inside ``Journal.transaction()``, or the ``Journal`` itself
for a read on the reading connection. SQL for these tables lives only here.
"""

from __future__ import annotations

from typing import Any

from algorover.trading_engine.store.journal import read_one
from algorover.trading_engine.store.rows import CommandRow


def by_id(db: Any, command_id: Any) -> CommandRow | None:
    return read_one(db, 'SELECT * FROM commands WHERE command_id = ?', (command_id,))


def by_idempotency_key(db: Any, name: Any, idempotency_key: Any) -> dict[str, Any] | None:
    return read_one(
        db,
        'SELECT c.* FROM idempotency i JOIN commands c ON c.command_id = i.command_id WHERE '
        'i.name = ? AND i.idempotency_key = ?',
        (name, idempotency_key))


def insert(tx: Any, row: dict[str, Any]) -> None:
    tx.insert("commands", row)


def update(tx: Any, command_id: Any, changes: dict[str, Any]) -> None:
    tx.update("commands", "command_id", command_id, changes)


def insert_idempotency(tx: Any, row: dict[str, Any]) -> None:
    tx.insert("idempotency", row)
