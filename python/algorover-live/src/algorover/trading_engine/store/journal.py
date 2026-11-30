"""Journal of one trading account (docs/architecture/design/06).

One SQLite database per trading account. Every state change is one transaction that
updates the state tables and appends the resulting full state object to ``events``, so
the event stream and the current state can never disagree. Writes are serialised by a
process-local lock (the engine thread and the Nautilus node thread both write); readers
use their own connections and never block writers (WAL).
"""

from __future__ import annotations

import time
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import queue
import re
import secrets
import sqlite3
import stat
import threading
from typing import Any, Callable, Iterator

from algorover_core.trading.states import COMMAND_OPEN, INTENT_TERMINAL, now_iso

SCHEMA_VERSION = 11
BACKUPS_KEPT = 2
IDEMPOTENCY_DAYS = 30
EVENT_DAYS = 90
EVENTS_MIN_KEPT = 100_000
HISTORY_DAYS = 365
# meta key prefix: the fill is a placeholder Nautilus inferred from an order report, not a venue fill record
# (07 section 7).
INFERRED_FILL_MARK = "inferred_fill:"
STRATEGY_STATES_KEPT = 3
ACCOUNT_SNAPSHOT_DAYS = 30
# Read-only connections shared by all threads (each holds the database, WAL and shm files).
READERS = 8

_SCHEMA_V1 = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  type TEXT NOT NULL,
  subject TEXT NOT NULL,
  payload TEXT NOT NULL
);
CREATE TABLE commands (
  command_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  arguments_digest TEXT NOT NULL,
  arguments TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('accepted','executing','applied','rejected','failed')),
  progress TEXT,
  reason TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE idempotency (
  name TEXT NOT NULL,
  idempotency_key TEXT NOT NULL,
  command_id TEXT NOT NULL REFERENCES commands,
  expires_at TEXT NOT NULL,
  PRIMARY KEY (name, idempotency_key)
);
CREATE TABLE prepared (
  prepared_ref TEXT PRIMARY KEY,
  mode TEXT NOT NULL CHECK (mode IN ('demo','live')),
  spec TEXT NOT NULL,
  risk_digest TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  consumed_by TEXT
);
CREATE TABLE instances (
  instance_id TEXT PRIMARY KEY,
  short_code TEXT NOT NULL UNIQUE,
  mode TEXT NOT NULL,
  strategy_slug TEXT NOT NULL,
  strategy_version TEXT NOT NULL,
  package_digest TEXT NOT NULL,
  spec TEXT NOT NULL,
  desired TEXT NOT NULL CHECK (desired IN ('running','stopped')),
  stop_policy TEXT CHECK (stop_policy IN ('keep','flatten')),
  actual TEXT NOT NULL,
  actual_reason TEXT,
  actual_parameters TEXT NOT NULL DEFAULT '{}',
  risk_mode TEXT NOT NULL,
  risk_reasons TEXT NOT NULL,
  failure_count INTEGER NOT NULL DEFAULT 0,
  last_failure_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  deleted_at TEXT
);
CREATE TABLE instance_segments (
  segment_id TEXT PRIMARY KEY,
  instance_id TEXT NOT NULL REFERENCES instances,
  started_at TEXT NOT NULL,
  ended_at TEXT,
  end_reason TEXT,
  starting_equity TEXT
);
CREATE TABLE intents (
  intent_id TEXT PRIMARY KEY,
  instance_id TEXT REFERENCES instances,
  command_id TEXT REFERENCES commands,
  client_order_id TEXT NOT NULL UNIQUE,
  venue_order_id TEXT,
  instrument_id TEXT NOT NULL,
  side TEXT NOT NULL,
  order_type TEXT NOT NULL,
  quantity TEXT NOT NULL,
  price TEXT,
  reduce_only INTEGER NOT NULL,
  origin TEXT NOT NULL CHECK (origin IN ('strategy','platform')),
  state TEXT NOT NULL,
  filled_quantity TEXT NOT NULL DEFAULT '0',
  absent_cycles INTEGER NOT NULL DEFAULT 0,
  last_query_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX intents_open ON intents(state)
  WHERE state IN ('new','submitting','accepted','partially_filled','unresolved');
CREATE INDEX intents_command ON intents(command_id);
CREATE TABLE exposures (
  instrument_id TEXT PRIMARY KEY,
  state TEXT NOT NULL CHECK (state IN ('syncing','flat','owned','unattributed')),
  instance_id TEXT REFERENCES instances,
  position_qty TEXT NOT NULL,
  open_orders INTEGER NOT NULL,
  empty_cycles INTEGER NOT NULL DEFAULT 0,
  detail TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE strategy_state (
  instance_id TEXT NOT NULL REFERENCES instances,
  saved_at TEXT NOT NULL,
  package_digest TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('auto','stateful')),
  payload BLOB NOT NULL,
  PRIMARY KEY (instance_id, saved_at)
);
CREATE TABLE fills (
  trade_id TEXT NOT NULL,
  venue TEXT NOT NULL,
  client_order_id TEXT,
  instance_id TEXT,
  instrument_id TEXT NOT NULL,
  side TEXT NOT NULL,
  quantity TEXT NOT NULL,
  price TEXT NOT NULL,
  commission TEXT,
  ts_event TEXT NOT NULL,
  PRIMARY KEY (venue, trade_id)
);
CREATE TABLE account_snapshots (ts TEXT PRIMARY KEY, payload TEXT NOT NULL);
"""
# v2: fill details the trading page shows (order type, maker/taker) and the realized P&L
# of closed positions, kept per instance for the life of the instance (D53).
_SCHEMA_V2 = """
ALTER TABLE fills ADD COLUMN order_type TEXT;
ALTER TABLE fills ADD COLUMN liquidity_side TEXT;
CREATE TABLE closed_positions (
  position_id TEXT NOT NULL,
  ts_closed TEXT NOT NULL,
  instance_id TEXT,
  instrument_id TEXT NOT NULL,
  realized_pnl TEXT NOT NULL,
  currency TEXT NOT NULL,
  PRIMARY KEY (position_id, ts_closed)
);
"""
# v3: reconcile.completed is journaled only when health changes (protocol 1.2); the earlier
# one-per-minute rows had no reader and would crowd the trading page's activity list.
_SCHEMA_V3 = """
DELETE FROM events WHERE type = 'reconcile.completed';
"""
# v4: platform operations (stops, flattens, risk cancels) are durable records with steps,
# attempts and a wait reason (docs/architecture/design/04 section 3.5, 06 section 2). Stops and
# flattens already in progress become operations that start again from their first step
# (every step reads the current state first, so repeating one is safe).
_SCHEMA_V4 = """
CREATE TABLE operations (
  operation_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('stop_keep','stop_flatten','flatten_instrument','risk_cancel')),
  instance_id TEXT REFERENCES instances,
  instrument_id TEXT,
  command_id TEXT REFERENCES commands,
  state TEXT NOT NULL CHECK (state IN ('active','waiting','exhausted','done','cancelled')),
  step TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  checks INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TEXT,
  wait_reason TEXT,
  last_error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX operations_open ON operations(state) WHERE state IN ('active','waiting','exhausted');
INSERT INTO operations (operation_id, kind, instance_id, instrument_id, command_id, state, step, attempts, checks,
                        next_attempt_at, wait_reason, last_error, created_at, updated_at)
  SELECT 'op_v4' || instance_id, CASE WHEN actual = 'flattening' THEN 'stop_flatten' ELSE 'stop_keep' END,
         instance_id, NULL, NULL, 'active', 'stop_strategy', 0, 0, NULL, NULL, NULL, updated_at, updated_at
  FROM instances WHERE deleted_at IS NULL AND actual IN ('stopping', 'flattening');
INSERT INTO operations (operation_id, kind, instance_id, instrument_id, command_id, state, step, attempts, checks,
                        next_attempt_at, wait_reason, last_error, created_at, updated_at)
  SELECT 'op_v4' || command_id, 'flatten_instrument', NULL, json_extract(arguments, '$.instrument_id'), command_id,
         'active', 'cancel_all', 0, 0, NULL, NULL, NULL, updated_at, updated_at
  FROM commands WHERE state = 'executing' AND name = 'exposure.flatten';
"""
# v5: every fill of our intents is counted into its exposure exactly once (``reconciled_filled``,
# docs/architecture/design/07 section 7), replacing ``detail.flat_since``; an exposure counts the
# healthy cycles a view it does not expect persists, not only empty reports. Existing positions
# are taken as accounted.
_SCHEMA_V5 = """
ALTER TABLE intents ADD COLUMN reconciled_filled TEXT NOT NULL DEFAULT '0';
UPDATE intents SET reconciled_filled = filled_quantity;
ALTER TABLE exposures RENAME COLUMN empty_cycles TO unconfirmed_cycles;
UPDATE exposures SET detail = json_remove(detail, '$.flat_since');
"""
# v6: the fill that closed a position shows the position's realized P&L in the trading page's fills list;
# positions closed before have no closing fill and show none.
_SCHEMA_V6 = """
ALTER TABLE closed_positions ADD COLUMN closing_trade_id TEXT;
"""
# v7: signed strategy leases (redeem-code expiry); replaced by plain entitlements in v8.
_SCHEMA_V7 = """
ALTER TABLE prepared ADD COLUMN strategy_lease TEXT;
CREATE TABLE strategy_leases (
  instance_id TEXT PRIMARY KEY REFERENCES instances,
  lease_slug TEXT NOT NULL,
  token TEXT NOT NULL,
  issued_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"""
# v8: strategy entitlements (redeem-code expiry, trading_engine/rules/entitlements.py) replace v7's signed leases. A
# prepared deployment keeps the entitlement it was checked with until it is started; every instance keeps its
# latest one. Instances with a v7 lease have none and are not restricted until the Host pushes one.
_SCHEMA_V8 = """
DROP TABLE strategy_leases;
DELETE FROM meta WHERE key = 'lease_server_time';
ALTER TABLE prepared RENAME COLUMN strategy_lease TO strategy_entitlement;
UPDATE prepared SET strategy_entitlement = NULL;
CREATE TABLE strategy_entitlements (
  instance_id TEXT PRIMARY KEY REFERENCES instances,
  entitlement TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"""
# v9: old counts have no matching time evidence and must be collected again after the upgrade, to avoid an
# early verdict.
_SCHEMA_V9 = """
ALTER TABLE intents ADD COLUMN absence_first_at TEXT;
ALTER TABLE intents ADD COLUMN absence_last_at TEXT;
UPDATE intents SET absent_cycles = 0;
"""
# v10: old intents have no trusted data and stay NULL; venue or strategy defaults must not be inferred.
_SCHEMA_V10 = """
ALTER TABLE intents ADD COLUMN time_in_force TEXT;
ALTER TABLE intents ADD COLUMN post_only INTEGER;
"""
# v11: a closed position records its contract terms (multiplier, whether inverse, P&L currency precision), so
# the P&L can be re-recorded from them after an inferred fill is replaced by the venue fill (EP-516).
# Only nullable columns are added: an older Runtime opening a v11 journal reads and writes as usual; closes
# recorded before the upgrade are NULL and are not re-recorded.
_SCHEMA_V11 = """
ALTER TABLE closed_positions ADD COLUMN multiplier TEXT;
ALTER TABLE closed_positions ADD COLUMN inverse INTEGER;
ALTER TABLE closed_positions ADD COLUMN precision INTEGER;
"""
_MIGRATIONS: dict[int, str] = {1: _SCHEMA_V1, 2: _SCHEMA_V2, 3: _SCHEMA_V3, 4: _SCHEMA_V4, 5: _SCHEMA_V5, 6: _SCHEMA_V6,
                               7: _SCHEMA_V7, 8: _SCHEMA_V8, 9: _SCHEMA_V9, 10: _SCHEMA_V10, 11: _SCHEMA_V11}
_JSON_COLUMNS = {"spec", "risk_reasons", "detail", "arguments", "progress", "payload", "actual_parameters",
                 "entitlement", "strategy_entitlement"}


def _valid_backup(path: Path) -> bool:
    """Verify a backup's integrity, version and core tables read-only; unknown files take no part in rotation."""
    match = re.fullmatch(r"journal\.backup-(\d+)(?:-[0-9a-f]{16})?\.sqlite3", path.name)
    if not match:
        return False
    version = int(match.group(1))
    if version < 1 or version > SCHEMA_VERSION:
        return False
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return False
        if os.name != "nt" and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
            return False
        # An immutable read does not merge the WAL; with leftover log files the main file cannot be proven to
        # be a complete snapshot.
        if any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")):
            return False
        connection = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            integrity = connection.execute("PRAGMA integrity_check").fetchall()
            row = connection.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            tables = {item[0] for item in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            required = {"meta", "events", "commands", "idempotency", "prepared", "instances", "instance_segments",
                        "intents", "exposures", "strategy_state", "fills", "account_snapshots"}
            if version >= 2:
                required.add("closed_positions")
            if version >= 4:
                required.add("operations")
            if version == 7:
                required.add("strategy_leases")
            if version >= 8:
                required.add("strategy_entitlements")
            columns = {"intents": {"intent_id", "client_order_id", "state", "absent_cycles"}}
            if version >= 5:
                columns["intents"].add("reconciled_filled")
            if version >= 9:
                columns["intents"].update({"absence_first_at", "absence_last_at"})
            if version >= 10:
                columns["intents"].update({"time_in_force", "post_only"})
            if version == 7:
                columns["prepared"] = {"strategy_lease"}
            if version >= 8:
                columns["prepared"] = {"strategy_entitlement"}
            if version >= 6:
                columns["closed_positions"] = {"closing_trade_id"}
            if version >= 11:
                columns["closed_positions"].update({"multiplier", "inverse", "precision"})
            columns_present = all(expected <= {item[1] for item in connection.execute(f"PRAGMA table_info({table})")}
                                  for table, expected in columns.items())
            return (integrity == [("ok",)] and row is not None and row[0] == match.group(1)
                    and required <= tables and columns_present)
        finally:
            connection.close()
    except (OSError, sqlite3.Error, ValueError):
        return False


def inferred_fill_mark(venue: str, trade_id: str) -> str:
    """The meta key that marks the fill ``(venue, trade_id)`` as inferred."""
    return f"{INFERRED_FILL_MARK}{venue}:{trade_id}"


def _statements(script: str) -> list[str]:
    # executescript() would COMMIT the open transaction; run statements one by one instead.
    return [statement.strip() for statement in script.split(";") if statement.strip()]


def new_id(prefix: str) -> str:
    """A new row id: the prefix, the creation time in milliseconds and random bytes, so ids sort by time."""
    return f"{prefix}_{int(time.time() * 1000):012x}{secrets.token_hex(7)}"


def parse_time(value: str) -> datetime:
    """A journal timestamp (ISO 8601, ``Z`` for UTC) as an aware datetime."""
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def read_one(db: Any, sql: str, parameters: tuple = ()) -> dict[str, Any] | None:
    """One row: inside a transaction through ``Tx.one``, otherwise on the journal's reading connection."""
    reader = getattr(db, "one", None) or db.query_one
    return reader(sql, parameters) if parameters else reader(sql)


def read_all(db: Any, sql: str, parameters: tuple = ()) -> list[dict[str, Any]]:
    """All rows: inside a transaction through ``Tx.all``, otherwise on the journal's reading connection."""
    reader = getattr(db, "all", None) or db.query_all
    return reader(sql, parameters) if parameters else reader(sql)


class JournalUnavailable(Exception):
    """The journal cannot be written; the engine halts trading (06 section 3 item 5)."""


def stored_identity(path: Path) -> dict[str, str] | None:
    """The account identity and rebind marker a journal file holds, read without opening it for writing.

    None for an empty SQLite file: it is schema 0 and can be left to the normal ``Journal`` initialization;
    there is no rebind marker to archive in that case."""
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            objects = dict(connection.execute(
                "SELECT name, type FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'"))
            if "meta" not in objects:
                if objects:
                    raise JournalUnavailable("cannot verify journal without metadata before rebinding")
                return None
            if objects["meta"] != "table":
                raise JournalUnavailable("cannot verify journal metadata table before rebinding")
            return dict(connection.execute("SELECT key, value FROM meta WHERE key IN "
                                           "('rebind_requested','environment','account_ref','venue','mode',"
                                           "'trading_account_key')"))
    except sqlite3.Error as error:
        raise JournalUnavailable("cannot verify journal identity before rebinding") from error


def _decode_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    value = dict(row)
    for key in _JSON_COLUMNS & set(value):
        if isinstance(value[key], str):
            value[key] = json.loads(value[key])
    return value


def _encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


class Tx:
    """Operations inside one write transaction. Emitted events are published after commit."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self.events: list[dict[str, Any]] = []

    def execute(self, sql: str, parameters: tuple | dict = ()) -> sqlite3.Cursor:
        return self.connection.execute(sql, parameters)

    def emit(self, event_type: str, subject: str, payload: dict[str, Any]) -> int:
        ts = now_iso()
        cursor = self.execute("INSERT INTO events (ts, type, subject, payload) VALUES (?,?,?,?)",
                              (ts, event_type, subject, _encode(payload)))
        seq = int(cursor.lastrowid)
        self.events.append({"seq": seq, "ts": ts, "type": event_type, "subject": subject, "payload": payload})
        return seq

    def meta(self, key: str) -> str | None:
        row = self.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else row[0]

    def set_meta(self, key: str, value: str) -> None:
        self.execute("INSERT INTO meta (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (key, value))

    def one(self, sql: str, parameters: tuple = ()) -> dict[str, Any] | None:
        return _decode_row(self.execute(sql, parameters).fetchone())

    def one_current(self, table: str, key_column: str, read: dict[str, Any]) -> dict[str, Any] | None:
        """Re-read ``read`` (a row the caller read earlier) inside this transaction; None when it
        is gone or changed since (06 section 3: compare-and-set). The caller then gives up this
        write and decides again from current facts on its next pass."""
        current = self.one(f"SELECT * FROM {table} WHERE {key_column} = ?", (read[key_column],))
        if current is None or any(current.get(column) != read.get(column)
                                  for column in ("updated_at", "state") if column in read):
            return None
        return current

    def all(self, sql: str, parameters: tuple = ()) -> list[dict[str, Any]]:
        return [_decode_row(row) for row in self.execute(sql, parameters).fetchall()]

    def insert(self, table: str, values: dict[str, Any]) -> None:
        columns = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        self.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(_column_value(k, v) for k, v in values.items()))

    def update(self, table: str, key_column: str, key: str, values: dict[str, Any]) -> None:
        assignments = ", ".join(f"{column} = ?" for column in values)
        encoded = tuple(_column_value(k, v) for k, v in values.items())
        cursor = self.execute(f"UPDATE {table} SET {assignments} WHERE {key_column} = ?", (*encoded, key))
        if cursor.rowcount != 1:
            raise KeyError(f"{table} row {key} not found")


def _column_value(column: str, value: Any) -> Any:
    """JSON columns store dicts/lists as JSON text; blobs and scalars pass through."""
    if column in _JSON_COLUMNS and isinstance(value, (dict, list)):
        return _encode(value)
    return value


class Journal:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._listeners: list[Callable[[list[dict[str, Any]]], None]] = []
        # Every protocol connection and subscription runs on its own thread; a reader per
        # thread would keep three open files per thread until garbage collection, and a
        # service manager's low open-file limit (256 on macOS) is reached. Readers are
        # pooled instead and borrowed for one query at a time.
        self._idle_readers: queue.LifoQueue[sqlite3.Connection] = queue.LifoQueue()
        self._reader_slots = threading.BoundedSemaphore(READERS)
        self._closed = False
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        existed = self.path.exists()
        self._connection = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=30)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA synchronous=FULL")
        self._connection.execute("PRAGMA foreign_keys=ON")
        if os.name != "nt":
            self.path.chmod(0o600)
        self._migrate(existed)

    def _migrate(self, existed: bool) -> None:
        current = self._schema_version()
        if current >= SCHEMA_VERSION:
            return
        if existed and current > 0:
            self._backup(current)
        for version in range(current + 1, SCHEMA_VERSION + 1):
            with self._lock:
                self._connection.execute("BEGIN IMMEDIATE")
                try:
                    for statement in _statements(_MIGRATIONS[version]):
                        if self._column_already_added(statement):
                            continue
                        self._connection.execute(statement)
                    self._connection.execute(
                        "INSERT INTO meta (key, value) VALUES ('schema_version', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (str(version),))
                    self._connection.execute("COMMIT")
                except BaseException:
                    self._connection.execute("ROLLBACK")
                    raise

    def _column_already_added(self, statement: str) -> bool:
        """A journal written by another build can already hold a column this migration adds; adding it twice fails."""
        match = re.fullmatch(r"ALTER TABLE (\w+) ADD COLUMN (\w+)\b.*", " ".join(statement.split()), re.IGNORECASE)
        if match is None:
            return False
        table, column = match.groups()
        return any(row[1] == column for row in self._connection.execute(f"PRAGMA table_info({table})"))

    def _schema_version(self) -> int:
        table = self._connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
        if table is None:
            return 0
        row = self._connection.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        return int(row[0]) if row else 0

    def _backup(self, version: int) -> None:
        directory = self.path.parent.resolve(strict=True)
        info = directory.stat()
        if os.name != "nt" and (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022):
            raise JournalUnavailable("journal backup directory is not private to the current user")
        if os.name != "nt":
            # Guard against an untrusted ancestor directory being swapped, which would bypass the ownership and
            # permission checks of the target directory.
            for ancestor in directory.parents:
                parent_info = ancestor.stat()
                if parent_info.st_uid not in (0, os.geteuid()) or (parent_info.st_mode & 0o022 and
                                                                  not parent_info.st_mode & stat.S_ISVTX):
                    raise JournalUnavailable("journal backup has an unsafe parent directory")
        target = directory / f"journal.backup-{version}.sqlite3"
        protected = None
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(target, flags, 0o600)
        except FileExistsError:
            # Do not overwrite the old backup and do not follow a symlink of the same name; allocate a separate
            # file for this migration.
            existing = target.lstat()
            if not stat.S_ISREG(existing.st_mode):
                raise JournalUnavailable("existing journal backup is not a regular file")
            if os.name != "nt" and existing.st_uid != os.geteuid():
                raise JournalUnavailable("existing journal backup has unsafe owner")
            if os.name != "nt" and ((info.st_mode & 0o010 and existing.st_mode & 0o040) or
                                    (info.st_mode & 0o001 and existing.st_mode & 0o004)):
                # Other accounts can read the old backup by traversing the directory; leave the old file
                # untouched and require the user to tighten the directory permissions first.
                raise JournalUnavailable("existing journal backup is readable through the account directory; "
                                         "restrict directory permissions before migration")
            # Older versions may have created a 0644 file; keep it as is and out of rotation, while the new
            # backup is still created exclusively with 0600.
            protected = target if _valid_backup(target) else None
            target = directory / f"journal.backup-{version}-{secrets.token_hex(8)}.sqlite3"
            fd = os.open(target, flags, 0o600)
        os.close(fd)
        try:
            backup = sqlite3.connect(target)
            try:
                self._connection.backup(backup)
            finally:
                backup.close()
            if not _valid_backup(target):
                raise JournalUnavailable("new journal backup failed integrity or schema verification")
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        # Rotate only backups confirmed safe and complete; abnormal files are neither deleted nor counted
        # against the retention quota.
        if os.name == "nt":
            return  # Windows ACLs are not verified; do not delete based on old files with unclear permissions.
        backups = sorted((p for p in directory.glob("journal.backup-*.sqlite3")
                          if p not in (target, protected) and _valid_backup(p)),
                         key=lambda p: p.stat().st_mtime)
        limit = BACKUPS_KEPT - 1 - (1 if protected is not None else 0)
        for old in backups[:-limit] if limit else backups:
            old.unlink(missing_ok=True)

    @property
    def write_lock(self) -> Any:
        """The lock every write transaction holds. A caller that must order an in-memory change with the
        journal's writes may hold it; it is reentrant, so a transaction inside is allowed."""
        return self._lock

    def add_listener(self, listener: Callable[[list[dict[str, Any]]], None]) -> None:
        self._listeners.append(listener)

    @contextmanager
    def transaction(self) -> Iterator[Tx]:
        with self._lock:
            try:
                self._connection.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as error:
                raise JournalUnavailable(str(error)) from error
            tx = Tx(self._connection)
            try:
                yield tx
                self._connection.execute("COMMIT")
            except sqlite3.OperationalError as error:
                self._rollback()
                raise JournalUnavailable(str(error)) from error
            except BaseException:
                self._rollback()
                raise
        if tx.events:
            for listener in list(self._listeners):
                listener(tx.events)

    def _rollback(self) -> None:
        try:
            self._connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    @contextmanager
    def reading(self) -> Iterator[sqlite3.Connection]:
        """A pooled read-only connection for one query (at most ``READERS`` open)."""
        self._reader_slots.acquire()
        try:
            try:
                connection = self._idle_readers.get_nowait()
            except queue.Empty:
                connection = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, isolation_level=None,
                                             check_same_thread=False, timeout=30)
                connection.row_factory = sqlite3.Row
            try:
                yield connection
            finally:
                if self._closed:
                    connection.close()
                else:
                    self._idle_readers.put(connection)
        finally:
            self._reader_slots.release()

    def query_one(self, sql: str, parameters: tuple = ()) -> dict[str, Any] | None:
        with self.reading() as connection:
            return _decode_row(connection.execute(sql, parameters).fetchone())

    def query_all(self, sql: str, parameters: tuple = ()) -> list[dict[str, Any]]:
        with self.reading() as connection:
            return [_decode_row(row) for row in connection.execute(sql, parameters).fetchall()]

    def events_since(self, since_seq: int, limit: int = 500, types: tuple[str, ...] = ()) -> list[dict[str, Any]]:
        where = "seq > ?" + (f" AND type IN ({','.join('?' * len(types))})" if types else "")
        return self.query_all(f"SELECT seq, ts, type, subject, payload FROM events WHERE {where} ORDER BY seq LIMIT ?",
                              (since_seq, *types, limit))

    def events_before(self, before_seq: int, limit: int, types: tuple[str, ...] = ()) -> list[dict[str, Any]]:
        """The newest ``limit`` events below ``before_seq``, newest first."""
        where = "seq < ?" + (f" AND type IN ({','.join('?' * len(types))})" if types else "")
        return self.query_all(f"SELECT seq, ts, type, subject, payload FROM events WHERE {where} ORDER BY seq DESC LIMIT ?",
                              (before_seq, *types, limit))

    def oldest_event_seq(self) -> int:
        with self.reading() as connection:
            row = connection.execute("SELECT MIN(seq) FROM events").fetchone()
        return int(row[0]) if row and row[0] is not None else 0

    def last_event_seq(self) -> int:
        with self.reading() as connection:
            row = connection.execute("SELECT MAX(seq) FROM events").fetchone()
        return int(row[0]) if row and row[0] is not None else 0

    def prune(self, now: datetime | None = None) -> dict[str, int]:
        """Delete expired history in short transactions (06 section 5)."""
        now = now or datetime.now(timezone.utc)
        iso = lambda delta: (now - delta).isoformat().replace("+00:00", "Z")  # noqa: E731
        removed: dict[str, int] = {}
        terminal = ",".join(f"'{state}'" for state in sorted(INTENT_TERMINAL))
        open_commands = ",".join(f"'{state}'" for state in sorted(COMMAND_OPEN))
        steps = [
            ("idempotency", "DELETE FROM idempotency WHERE expires_at < ?", (now.isoformat().replace("+00:00", "Z"),)),
            ("intents", f"DELETE FROM intents WHERE state IN ({terminal}) AND updated_at < ?", (iso(timedelta(days=HISTORY_DAYS)),)),
            ("fills", "DELETE FROM fills WHERE ts_event < ?", (iso(timedelta(days=HISTORY_DAYS)),)),
            # Once a fill row is pruned, its inferred mark is of no use either.
            ("inferred_fill_marks",
             "DELETE FROM meta WHERE key >= ? AND key < ? "
             "AND key NOT IN (SELECT ? || venue || ':' || trade_id FROM fills)",
             (INFERRED_FILL_MARK, INFERRED_FILL_MARK[:-1] + ";", INFERRED_FILL_MARK)),
            ("commands",
             f"DELETE FROM commands WHERE state NOT IN ({open_commands}) AND updated_at < ? "
             "AND NOT EXISTS (SELECT 1 FROM intents WHERE intents.command_id = commands.command_id) "
             "AND NOT EXISTS (SELECT 1 FROM idempotency WHERE idempotency.command_id = commands.command_id) "
             "AND NOT EXISTS (SELECT 1 FROM operations WHERE operations.command_id = commands.command_id)",
             (iso(timedelta(days=HISTORY_DAYS)),)),
            ("operations", "DELETE FROM operations WHERE state IN ('done','cancelled') AND updated_at < ?",
             (iso(timedelta(days=HISTORY_DAYS)),)),
            ("prepared", "DELETE FROM prepared WHERE expires_at < ?", (iso(timedelta(days=1)),)),
            ("account_snapshots", "DELETE FROM account_snapshots WHERE ts < ?", (iso(timedelta(days=ACCOUNT_SNAPSHOT_DAYS)),)),
            ("events",
             "DELETE FROM events WHERE ts < ? AND seq <= (SELECT MAX(seq) FROM events) - ?",
             (iso(timedelta(days=EVENT_DAYS)), EVENTS_MIN_KEPT)),
        ]
        for name, sql, parameters in steps:
            with self.transaction() as tx:
                removed[name] = tx.execute(sql, parameters).rowcount
        with self.transaction() as tx:
            rows = tx.execute(
                "SELECT instance_id, saved_at FROM strategy_state s WHERE (SELECT COUNT(*) FROM strategy_state t "
                "WHERE t.instance_id = s.instance_id AND t.saved_at > s.saved_at) >= ?", (STRATEGY_STATES_KEPT,)).fetchall()
            for instance_id, saved_at in rows:
                tx.execute("DELETE FROM strategy_state WHERE instance_id = ? AND saved_at = ?", (instance_id, saved_at))
            removed["strategy_state"] = len(rows)
        return removed

    def close(self) -> None:
        self._closed = True
        while True:
            try:
                self._idle_readers.get_nowait().close()
            except queue.Empty:
                break
        with self._lock:
            self._connection.close()
