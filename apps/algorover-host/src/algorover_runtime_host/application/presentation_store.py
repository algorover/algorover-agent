"""Durable state of in-chat cards (ADR 0020): one bounded JSON file per record.

What a card shows is kept here, never what makes an operation executable: a
confirmation's callable, arguments and binding identity stay in Host memory.
Writes are best effort (a full disk must not block a stop or flatten), reads
treat anything unreadable as absent.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import tempfile
from threading import Lock
import time
from typing import Callable, Iterator, Mapping, Protocol

from algorover_core.contracts.errors import ContractError

LOGGER = logging.getLogger(__name__)

RECORD_SCHEMA = "algorover-presentation-record-v1"
RECORD_SCHEMA_VERSION = 1
MAX_RECORD_BYTES = 64 * 1024
VIEWS = "views"
CONFIRMATIONS = "confirmations"
_KEY_PATTERNS = {
    VIEWS: re.compile(r"view_[0-9a-f]{32}"),
    CONFIRMATIONS: re.compile(r"rr_[A-Za-z0-9_-]{16,128}"),
}


@dataclass(frozen=True)
class Retention:
    max_records: int
    max_age_seconds: float


DEFAULT_RETENTION: Mapping[str, Retention] = {
    VIEWS: Retention(200, 30 * 86_400),
    CONFIRMATIONS: Retention(500, 30 * 86_400),
}


def require_key(kind: str, key: str) -> str:
    """The key is a file name: only the exact reference shapes the Host issues are accepted."""
    pattern = _KEY_PATTERNS.get(kind)
    if pattern is None or not isinstance(key, str) or pattern.fullmatch(key) is None:
        raise ContractError("invalid_reference", "presentation reference is invalid")
    return key


class PresentationStore(Protocol):
    """Per-profile storage of card records in files."""

    def read(self, kind: str, key: str) -> dict[str, object] | None: ...

    def write(self, kind: str, key: str, record: dict[str, object]) -> None: ...

    def records(self, kind: str) -> Iterator[tuple[str, dict[str, object]]]: ...


class MemoryPresentationStore:
    """Process-lifetime store for tests and for applications composed without a state root."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._rows: dict[tuple[str, str], str] = {}

    def read(self, kind: str, key: str) -> dict[str, object] | None:
        require_key(kind, key)
        with self._lock:
            text = self._rows.get((kind, key))
        return None if text is None else json.loads(text)

    def write(self, kind: str, key: str, record: dict[str, object]) -> None:
        require_key(kind, key)
        text = _encode(record)
        if len(text.encode("utf-8")) > MAX_RECORD_BYTES:  # the same bound as the file store
            raise ContractError("presentation_record_too_large", "presentation record exceeds 64 KiB")
        with self._lock:
            self._rows[(kind, key)] = text

    def records(self, kind: str) -> Iterator[tuple[str, dict[str, object]]]:
        with self._lock:
            rows = [(key, text) for (row_kind, key), text in self._rows.items() if row_kind == kind]
        for key, text in sorted(rows):
            yield key, json.loads(text)


class FilePresentationStore:
    """``<product state>/presentation/<kind>/<key>.json``: atomic replace, 0600, bounded and pruned."""

    _PRUNE_EVERY = 32

    def __init__(
        self,
        root: Path,
        *,
        clock: Callable[[], float] = time.time,
        retention: Mapping[str, Retention] = DEFAULT_RETENTION,
    ) -> None:
        self.root = root
        self._clock = clock
        self._retention = dict(retention)
        self._lock = Lock()
        self._writes_since_prune: dict[str, int] = {}

    def read(self, kind: str, key: str) -> dict[str, object] | None:
        path = self._path(kind, key)
        with self._lock:
            return _read_record(path, kind, key)

    def write(self, kind: str, key: str, record: dict[str, object]) -> None:
        path = self._path(kind, key)
        envelope = {
            "schema": RECORD_SCHEMA,
            "schema_version": RECORD_SCHEMA_VERSION,
            "kind": kind,
            "key": key,
            "record": record,
        }
        data = _encode(envelope).encode("utf-8")
        if len(data) > MAX_RECORD_BYTES:
            raise ContractError("presentation_record_too_large", "presentation record exceeds 64 KiB")
        with self._lock:
            directory = path.parent
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            if directory.is_symlink() or self.root.is_symlink():
                raise ContractError("presentation_store_invalid", "presentation directory is a symbolic link")
            _atomic_write(path, data)
            count = self._writes_since_prune.get(kind, self._PRUNE_EVERY) + 1
            if count > self._PRUNE_EVERY:
                self._prune_locked(kind, keep=key)
                count = 0
            self._writes_since_prune[kind] = count

    def records(self, kind: str) -> Iterator[tuple[str, dict[str, object]]]:
        directory = self._directory(kind)
        with self._lock:
            names = sorted(_record_names(directory))
        for name in names:
            key = name.removesuffix(".json")
            with self._lock:
                record = _read_record(directory / name, kind, key)
            if record is not None:
                yield key, record

    def _directory(self, kind: str) -> Path:
        if kind not in _KEY_PATTERNS:
            raise ContractError("invalid_reference", "presentation kind is invalid")
        return self.root / kind

    def _path(self, kind: str, key: str) -> Path:
        return self._directory(kind) / f"{require_key(kind, key)}.json"

    def _prune_locked(self, kind: str, *, keep: str) -> None:
        """Drop records past the age limit, then the oldest beyond the count limit."""
        retention = self._retention[kind]
        directory = self._directory(kind)
        now = self._clock()
        rows: list[tuple[float, Path]] = []
        try:
            entries = list(os.scandir(directory))
        except OSError:
            return
        for entry in entries:
            path = Path(entry.path)
            try:
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    continue
                modified = entry.stat(follow_symlinks=False).st_mtime
            except OSError:
                continue
            if entry.name.startswith(".presentation-"):
                if now - modified > 3600:  # an interrupted write's temporary file
                    path.unlink(missing_ok=True)
                continue
            if not entry.name.endswith(".json"):
                continue
            if now - modified > retention.max_age_seconds and entry.name != f"{keep}.json":
                path.unlink(missing_ok=True)
                continue
            rows.append((modified, path))
        excess = len(rows) - retention.max_records
        if excess > 0:
            for _, path in sorted(rows)[:excess]:
                if path.name != f"{keep}.json":
                    path.unlink(missing_ok=True)


def _encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _record_names(directory: Path) -> list[str]:
    try:
        return [name for name in os.listdir(directory) if name.endswith(".json") and not name.startswith(".")]
    except OSError:
        return []


def _read_record(path: Path, kind: str, key: str) -> dict[str, object] | None:
    """A missing, oversized, corrupt or newer-format file reads as absent and is left in place."""
    try:
        metadata = path.lstat()
    except OSError:
        return None
    if not path.is_file() or path.is_symlink() or metadata.st_size > MAX_RECORD_BYTES:
        LOGGER.warning("presentation record ignored", extra={
            "event": "host.presentation.record_ignored", "kind": kind, "reason": "not_a_bounded_file"})
        return None
    try:
        value = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        LOGGER.warning("presentation record ignored", extra={
            "event": "host.presentation.record_ignored", "kind": kind, "reason": "unreadable"})
        return None
    if (
        not isinstance(value, dict)
        or value.get("schema") != RECORD_SCHEMA
        or value.get("schema_version") != RECORD_SCHEMA_VERSION
        or value.get("kind") != kind
        or value.get("key") != key
        or not isinstance(value.get("record"), dict)
    ):
        LOGGER.warning("presentation record ignored", extra={
            "event": "host.presentation.record_ignored", "kind": kind, "reason": "unknown_format"})
        return None
    return value["record"]


def _atomic_write(path: Path, data: bytes) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=".presentation-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name != "nt":
            os.chmod(temporary, 0o600)
        for attempt in range(5):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                # Windows refuses to replace a file another handle has open; readers are brief.
                if os.name != "nt" or attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        Path(temporary).unlink(missing_ok=True)
