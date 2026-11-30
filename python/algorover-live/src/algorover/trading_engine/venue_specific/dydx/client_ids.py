"""Persistent numeric order IDs shared by the same dYdX subaccount on this machine."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import threading
from typing import Iterable

MAX_CLIENT_ID = (1 << 32) - 1001
CLIENT_METADATA = (1 << 32) - 1
_SCHEMA_VERSION = 2
# Keeps the old schema's table contract; current order allocation neither reads nor consumes this table.
_CREATE_LEGACY_QUOTA = (
    "CREATE TABLE IF NOT EXISTS demo_one_shot_quota ("
    "singleton INTEGER PRIMARY KEY CHECK (singleton = 1), "
    "authorization_id TEXT NOT NULL, intent_id TEXT NOT NULL, local_id TEXT NOT NULL, "
    "numeric_id INTEGER NOT NULL REFERENCES used_ids(numeric_id))"
)


class DydxClientIdError(RuntimeError):
    """Allocation is refused when account exclusivity, the history observation or persistence cannot be proven."""


def default_store_root() -> Path:
    """Every Runtime on this machine uses the system user directory; it must not depend on each one's HOME setting."""
    if os.name != "posix":
        raise DydxClientIdError("dYdX client ID store requires POSIX")
    import pwd

    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".algorover-dydx-client-ids"


def _private_dir(path: Path) -> None:
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise DydxClientIdError("dYdX client ID directory is not private")


def _private_file(path: Path, *, create: bool) -> int:
    flags = os.O_RDWR | os.O_NOFOLLOW
    if create:
        flags |= os.O_CREAT
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        linked = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) & 0o077
                or (info.st_dev, info.st_ino) != (linked.st_dev, linked.st_ino)):
            raise DydxClientIdError("dYdX client ID file is not private")
        return fd
    except BaseException:
        os.close(fd)
        raise


class DydxEvidenceLease:
    """The sampling lock closes with the object holding it and cannot be reused by the venue account."""

    def __init__(self, fd: int) -> None:
        self._fd: int | None = fd

    def close(self) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            os.close(fd)

    def fileno(self) -> int:
        if self._fd is None:
            raise DydxClientIdError("dYdX evidence lease is closed")
        return self._fd


def acquire_evidence_lease(account_fingerprint: str) -> DydxEvidenceLease:
    """Serialize the read-only preview and recovery sampling of the same account across processes; fails at once when busy."""
    import fcntl

    if not isinstance(account_fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", account_fingerprint) is None:
        raise DydxClientIdError("invalid dYdX evidence scope")
    scope = hashlib.sha256(f"dydx-testnet-4\0{account_fingerprint}".encode()).hexdigest()
    root = default_store_root()
    try:
        _private_dir(root)
        directory = root / scope
        _private_dir(directory)
        fd = _private_file(directory / "evidence.lock", create=True)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return DydxEvidenceLease(fd)
        except BaseException:
            os.close(fd)
            raise
    except (OSError, DydxClientIdError) as error:
        raise DydxClientIdError("dYdX evidence sampling unavailable") from error


def _validate_observation(observed_client_ids: Iterable[int], complete: bool) -> set[int]:
    if complete is not True:
        raise DydxClientIdError("dYdX observed order history is incomplete")
    observed: set[int] = set()
    for value in observed_client_ids:
        # bool is a subtype of int and must be rejected before deduplication, so that True is not confused with 1.
        if type(value) is not int or value < 0 or value > (1 << 32) - 1:
            raise DydxClientIdError("invalid dYdX observed client ID")
        observed.add(value)
    return observed


def _validate_verified_mappings(observed: set[int], mappings: Iterable[tuple[int, str, str]]) -> dict[int, tuple[str, str]]:
    verified: dict[int, tuple[str, str]] = {}
    for item in mappings:
        if (not isinstance(item, (tuple, list)) or len(item) != 3
                or type(item[0]) is not int or item[0] not in observed
                or not isinstance(item[1], str) or not item[1]
                or not isinstance(item[2], str) or not item[2]):
            raise DydxClientIdError("invalid dYdX verified local order mapping")
        number, intent_id, local_id = item
        mapping = (intent_id, local_id)
        if number in verified and verified[number] != mapping:
            raise DydxClientIdError("conflicting dYdX verified local order mappings")
        verified[number] = mapping
    return verified


def _record_observed_in_tx(connection: sqlite3.Connection, observed: set[int],
                           verified: dict[int, tuple[str, str]]) -> None:
    """Check and record only inside the caller's write transaction; on any conflict none of the batch may be committed."""
    new_ids: list[tuple[int]] = []
    for number in observed:
        row = connection.execute(
            "SELECT intent_id, local_id, metadata FROM used_ids WHERE numeric_id = ?", (number,),
        ).fetchone()
        if row is None:
            if number in verified:
                raise DydxClientIdError("dYdX verified local mapping was not reserved")
            new_ids.append((number,))
        elif row == (None, None, None):
            if number in verified:
                raise DydxClientIdError("dYdX historical ID cannot be a local mapping")
        elif (row[2] != CLIENT_METADATA or verified.get(number) != (row[0], row[1])
              or not row[0] or not row[1]):
            # The number and metadata are no proof of a lifecycle; the verification result comes from the caller.
            raise DydxClientIdError("dYdX observed client ID conflicts with a local allocation")
    connection.executemany("INSERT INTO used_ids (numeric_id) VALUES (?)", new_ids)


class DydxClientIdStore:
    """Holds the per-account lock until closed; a reservation returns only after it is committed; used IDs are never deleted."""

    def __init__(self, lock_fd: int, scope: str, directory: Path) -> None:
        self._connection: sqlite3.Connection | None = None
        self._lock_fd = lock_fd
        self._scope = scope
        self._directory = directory
        self._mutex = threading.RLock()
        self._closed = False

    @classmethod
    def acquire(cls, root: Path, chain_id: str, account_fingerprint: str, *, existing_only: bool = False) -> DydxClientIdStore:
        """Take the exclusive account lock first; the caller must read the snapshot while holding it, then call initialize."""
        if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
            raise DydxClientIdError("dYdX client ID store requires POSIX file locks")
        import fcntl

        if (not isinstance(chain_id, str) or not chain_id.strip() or chain_id != chain_id.strip()
                or not isinstance(account_fingerprint, str)
                or re.fullmatch(r"[0-9a-f]{64}", account_fingerprint) is None):
            raise DydxClientIdError("invalid dYdX account scope")
        scope = hashlib.sha256(f"{chain_id}\0{account_fingerprint}".encode()).hexdigest()
        root = Path(root)
        if not root.is_absolute():
            raise DydxClientIdError("dYdX client ID store root must be absolute")
        if not existing_only:
            root.mkdir(mode=0o700, exist_ok=True)
        elif not root.exists():
            raise DydxClientIdError("dYdX existing ID store is missing")
        _private_dir(root)
        init_fd = _private_file(root / "init.lock", create=not existing_only)
        account_fd = -1
        try:
            # The global initialization lock only protects creating the account directory; the account lock is held for the whole observation and trading phase.
            try:
                # Read-only recovery runs inside the async coordinator; when the initialization lock is busy it goes straight to pending and must not block the event loop.
                fcntl.flock(init_fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if existing_only else 0))
            except BlockingIOError:
                raise DydxClientIdError("dYdX ID store initialization is in progress") from None
            directory = root / scope
            if existing_only:
                created = False
            else:
                try:
                    directory.mkdir(mode=0o700)
                    created = True
                except FileExistsError:
                    created = False
            _private_dir(directory)
            if created:
                # Tell "database not created for the first time yet" clearly apart from "the old account database was deleted".
                fd = os.open(directory / "uninitialized", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
                dir_fd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            account_fd = _private_file(directory / "account.lock", create=not existing_only)
            try:
                fcntl.flock(account_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise DydxClientIdError("dYdX subaccount is already in use on this machine") from None
            store = cls(account_fd, scope, directory)
            account_fd = -1
            return store
        except OSError as error:
            raise DydxClientIdError(f"dYdX client ID store unavailable: {type(error).__name__}") from error
        finally:
            if account_fd >= 0:
                os.close(account_fd)
            os.close(init_fd)

    def open_existing_readonly(self) -> None:
        """Open the existing ID database read-only under the account flock; creates, migrates and allocates nothing."""
        with self._mutex:
            if self._closed or self._connection is not None:
                raise DydxClientIdError("dYdX client ID store is closed or already initialized")
            database = self._directory / "ids.sqlite3"
            connection = None
            try:
                fd = _private_file(database, create=False)
                os.close(fd)
                # immutable mode does not replay the WAL; with a non-empty WAL the database is unusable, since unchecked mappings cannot be ignored.
                wal = self._directory / "ids.sqlite3-wal"
                if os.path.lexists(wal):
                    wal_fd = _private_file(wal, create=False)
                    try:
                        if os.fstat(wal_fd).st_size:
                            raise DydxClientIdError("dYdX ID store has an uncheckpointed WAL")
                    finally:
                        os.close(wal_fd)
                connection = sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True,
                                             isolation_level=None, check_same_thread=False, timeout=5)
                identity = connection.execute("SELECT scope, version, next_id FROM identity").fetchall()
                columns = [(row[1], row[2].upper(), row[5]) for row in connection.execute("PRAGMA table_info('used_ids')")]
                unique_columns = {tuple(info[2] for info in connection.execute(
                    "SELECT * FROM pragma_index_info(?)", (index[1],)))
                    for index in connection.execute("PRAGMA index_list('used_ids')") if index[2] == 1 and index[4] == 0}
                if (connection.execute("PRAGMA quick_check").fetchall() != [("ok",)] or len(identity) != 1
                        or identity[0][0] != self._scope or identity[0][1] not in (1, _SCHEMA_VERSION)
                        or type(identity[0][2]) is not int or not 1 <= identity[0][2] <= MAX_CLIENT_ID + 1
                        or columns != [("numeric_id", "INTEGER", 1), ("intent_id", "TEXT", 0),
                                       ("local_id", "TEXT", 0), ("metadata", "INTEGER", 0)]
                        or not {("intent_id",), ("local_id",)} <= unique_columns):
                    raise DydxClientIdError("dYdX ID store identity or integrity failed")
                self._connection, connection = connection, None
            except (OSError, sqlite3.Error) as error:
                raise DydxClientIdError("dYdX existing ID store unavailable") from error
            finally:
                if connection is not None:
                    connection.close()

    @classmethod
    def open(cls, root: Path, chain_id: str, account_fingerprint: str, observed_client_ids: Iterable[int],
             observation_complete: bool, *,
             verified_local_mappings: Iterable[tuple[int, str, str]] = ()) -> DydxClientIdStore:
        """Kept for old callers; callers that need the lock held over the observation period must use acquire and initialize."""
        observed = _validate_observation(observed_client_ids, observation_complete)
        store = cls.acquire(root, chain_id, account_fingerprint)
        try:
            store.initialize(observed, observation_complete=True, verified_local_mappings=verified_local_mappings)
            return store
        except BaseException:
            store.close()
            raise

    def initialize(self, observed_client_ids: Iterable[int], observation_complete: bool, *,
                   verified_local_mappings: Iterable[tuple[int, str, str]] = ()) -> None:
        """Import the observed IDs under the account lock already held; "complete" refers only to the range of this query."""
        observed = _validate_observation(observed_client_ids, observation_complete)
        verified = _validate_verified_mappings(observed, verified_local_mappings)
        with self._mutex:
            if self._closed or self._connection is not None:
                raise DydxClientIdError("dYdX client ID store is closed or already initialized")
            self._initialize_locked(observed, verified)

    def _initialize_locked(self, observed: set[int], verified: dict[int, tuple[str, str]]) -> None:
        connection = None
        try:
            directory = self._directory
            database = directory / "ids.sqlite3"
            marker = directory / "initialization_started"
            marker_exists = os.path.lexists(marker)
            database_exists = os.path.lexists(database)
            if not database_exists and verified:
                raise DydxClientIdError("dYdX verified local mapping was not reserved")
            uninitialized = directory / "uninitialized"
            if not marker_exists and not database_exists:
                # Only a new directory explicitly marked as never initialized may get an empty database.
                fd = _private_file(uninitialized, create=False)
                os.close(fd)
            if marker_exists:
                fd = _private_file(marker, create=False)
                os.close(fd)
            if marker_exists and not database_exists:
                # Once initialization has started, an empty database cannot stand in for lost history; an interruption needs explicit recovery.
                raise DydxClientIdError("dYdX client ID database is missing")
            if not marker_exists:
                # Persist the marker first, then create the database; an existing database from an old version gets the marker added too.
                fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
                dir_fd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            if not database_exists:
                fd = os.open(database, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            else:
                fd = _private_file(database, create=False)
            os.close(fd)
            connection = sqlite3.connect(database, isolation_level=None, check_same_thread=False, timeout=30)
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("PRAGMA foreign_keys=ON")
            if not database_exists:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("CREATE TABLE identity (scope TEXT NOT NULL, version INTEGER NOT NULL, next_id INTEGER NOT NULL)")
                connection.execute("CREATE TABLE used_ids (numeric_id INTEGER PRIMARY KEY, intent_id TEXT UNIQUE, local_id TEXT UNIQUE, metadata INTEGER)")
                connection.execute(_CREATE_LEGACY_QUOTA)
                # A random starting point lowers the chance of colliding with unknown old IDs; it does not claim to prove the old history is complete.
                start = secrets.randbelow(MAX_CLIENT_ID // 2) + 1
                connection.execute("INSERT INTO identity VALUES (?, ?, ?)", (self._scope, _SCHEMA_VERSION, start))
                _record_observed_in_tx(connection, observed, verified)
                connection.execute("COMMIT")
            else:
                integrity = connection.execute("PRAGMA quick_check").fetchall()
                identity = connection.execute("SELECT scope, version, next_id FROM identity").fetchall()
                if (integrity != [("ok",)] or len(identity) != 1 or identity[0][0] != self._scope
                        or identity[0][1] not in (1, _SCHEMA_VERSION)
                        or type(identity[0][2]) is not int or not 1 <= identity[0][2] <= MAX_CLIENT_ID + 1):
                    raise DydxClientIdError("dYdX client ID database identity or integrity failed")
                connection.execute("BEGIN IMMEDIATE")
                if identity[0][1] != _SCHEMA_VERSION:
                    # The v1 upgrade keeps the old compatible structure; existing tables and data are not modified.
                    connection.execute(_CREATE_LEGACY_QUOTA)
                    connection.execute("UPDATE identity SET version = ? WHERE scope = ?", (_SCHEMA_VERSION, self._scope))
                # Uses the same rule as the incremental import at run time; a conflict rolls back together with the migration.
                _record_observed_in_tx(connection, observed, verified)
                connection.execute("COMMIT")
            self._connection = connection
            connection = None
        except (OSError, sqlite3.Error) as error:
            raise DydxClientIdError(f"dYdX client ID store unavailable: {type(error).__name__}") from error
        finally:
            if connection is not None:
                connection.close()

    def reserve(self, intent_id: str, local_client_id: str) -> tuple[int, int]:
        """Reserve and return ``(numeric_client_id, client_metadata)``; a repeated intent returns the original value."""
        if not isinstance(intent_id, str) or not intent_id or not isinstance(local_client_id, str) or not local_client_id:
            raise DydxClientIdError("invalid dYdX intent identity")
        with self._mutex:
            if self._closed or self._connection is None:
                raise DydxClientIdError("dYdX client ID store is closed or not initialized")
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                row = self._connection.execute("SELECT local_id, numeric_id, metadata FROM used_ids WHERE intent_id = ?", (intent_id,)).fetchone()
                if row is not None:
                    if row[0] != local_client_id:
                        raise DydxClientIdError("dYdX intent identity changed")
                    self._connection.execute("COMMIT")
                    return int(row[1]), int(row[2])
                if self._connection.execute("SELECT 1 FROM used_ids WHERE local_id = ?", (local_client_id,)).fetchone():
                    raise DydxClientIdError("dYdX local order ID was already allocated")
                next_id = self._connection.execute("SELECT next_id FROM identity WHERE scope = ?", (self._scope,)).fetchone()
                if next_id is None:
                    raise DydxClientIdError("dYdX client ID scope is missing")
                numeric_id = next_id[0]
                while numeric_id <= MAX_CLIENT_ID and self._connection.execute(
                    "SELECT 1 FROM used_ids WHERE numeric_id = ?", (numeric_id,)
                ).fetchone():
                    numeric_id += 1
                if numeric_id > MAX_CLIENT_ID:
                    raise DydxClientIdError("dYdX numeric client IDs exhausted")
                self._connection.execute("INSERT INTO used_ids VALUES (?, ?, ?, ?)",
                                         (numeric_id, intent_id, local_client_id, CLIENT_METADATA))
                self._connection.execute("UPDATE identity SET next_id = ? WHERE scope = ?", (numeric_id + 1, self._scope))
                self._connection.execute("COMMIT")
                return numeric_id, CLIENT_METADATA
            except BaseException as error:
                if self._connection.in_transaction:
                    self._connection.execute("ROLLBACK")
                if isinstance(error, sqlite3.Error):
                    raise DydxClientIdError("dYdX client ID reservation failed") from error
                raise

    def lookup(self, intent_id: str, local_client_id: str) -> tuple[int, int]:
        """Read only the persisted mapping; never allocate implicitly."""
        with self._mutex:
            if self._closed or self._connection is None:
                raise DydxClientIdError("dYdX client ID store is closed or not initialized")
            row = self._connection.execute("SELECT numeric_id, metadata FROM used_ids WHERE intent_id = ? AND local_id = ?",
                                           (intent_id, local_client_id)).fetchone()
            if row is None:
                raise DydxClientIdError("dYdX client ID mapping is missing")
            return int(row[0]), int(row[1])

    def verify_reserved_mapping(self, intent_id: str, local_client_id: str, numeric_id: int, metadata: int) -> bool:
        """Strictly verify the unique mapping this account has reserved; creates and modifies no number."""
        with self._mutex:
            if (self._closed or self._connection is None or not isinstance(intent_id, str) or not intent_id
                    or not isinstance(local_client_id, str) or not local_client_id
                    or type(numeric_id) is not int or not 1 <= numeric_id <= MAX_CLIENT_ID
                    or type(metadata) is not int or metadata != CLIENT_METADATA):
                return False
            try:
                rows = self._connection.execute("SELECT numeric_id, intent_id, local_id, metadata FROM used_ids "
                                                "WHERE numeric_id=? OR intent_id=? OR local_id=?",
                                                (numeric_id, intent_id, local_client_id)).fetchall()
                return rows == [(numeric_id, intent_id, local_client_id, metadata)]
            except sqlite3.Error:
                return False

    def record_observed_ids(self, observed_client_ids: Iterable[int],
                            verified_local_mappings: Iterable[tuple[int, str, str]]) -> None:
        """Record newly observed IDs atomically; for local mappings the caller must have verified the venue order identity.

        Each item of verified_local_mappings is ``(numeric_id, intent_id, local_client_id)``.
        An equal numeric ID or metadata alone does not prove that two orders belong to the same lifecycle.
        """
        observed = _validate_observation(observed_client_ids, True)
        verified = _validate_verified_mappings(observed, verified_local_mappings)

        with self._mutex:
            if self._closed or self._connection is None:
                raise DydxClientIdError("dYdX client ID store is closed or not initialized")
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                _record_observed_in_tx(self._connection, observed, verified)
                self._connection.execute("COMMIT")
            except BaseException as error:
                if self._connection.in_transaction:
                    self._connection.execute("ROLLBACK")
                if isinstance(error, sqlite3.Error):
                    raise DydxClientIdError("dYdX observed client IDs could not be recorded") from error
                raise

    def close(self) -> None:
        with self._mutex:
            if not self._closed:
                self._closed = True
                try:
                    if self._connection is not None:
                        self._connection.close()
                finally:
                    os.close(self._lock_fd)
