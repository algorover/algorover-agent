"""On-disk cache of the instruments each exchange lists, one file per (venue, mode) (PRD 4.7, AC-09).

The ``venue-listing`` inspect subprocess writes the file; the Host and the trading engine only read it, so
this module is pure standard library. A listing is trusted for 24 hours; a file that cannot be read or that
has another schema counts as missing. A failed fetch leaves the last good listing alone and is recorded in
a sibling ``.error.json`` file, which the next success removes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
from typing import Any

SCHEMA = "algorover-venue-listing-v1"
ERROR_SCHEMA = "algorover-venue-listing-error-v1"
MAX_AGE = timedelta(hours=24)
DIRECTORY = "venue-listings"


@dataclass(frozen=True)
class Listing:
    venue: str
    mode: str
    fetched_at: datetime
    instrument_ids: frozenset[str]

    def fresh(self, now: datetime) -> bool:
        return now - self.fetched_at < MAX_AGE


@dataclass(frozen=True)
class ListingFailure:
    venue: str
    mode: str
    failed_at: datetime
    code: str
    detail: str | None


def listing_path(root: Path, venue: str, mode: str) -> Path:
    return Path(root) / DIRECTORY / f"{venue.upper()}-{mode}.json"


def error_path(listing_file: Path) -> Path:
    return listing_file.with_name(listing_file.stem + ".error.json")


def listing_record(venue: str, mode: str, instrument_ids: list[str], now: datetime) -> dict[str, Any]:
    return {"schema": SCHEMA, "venue": venue.upper(), "mode": mode, "fetched_at": _format(now),
            "instrument_ids": sorted(set(instrument_ids))}


def failure_record(venue: str, mode: str, code: str, detail: str | None, now: datetime) -> dict[str, Any]:
    return {"schema": ERROR_SCHEMA, "venue": venue.upper(), "mode": mode, "failed_at": _format(now),
            "code": code, "detail": detail}


def read_listing(path: Path, venue: str, mode: str) -> Listing | None:
    """The cached listing, or ``None`` when the file is missing, unreadable, or not this venue's and mode's."""
    value = _read(path)
    if value is None or value.get("schema") != SCHEMA or value.get("venue") != venue.upper() \
            or value.get("mode") != mode:
        return None
    ids, fetched = value.get("instrument_ids"), _parse(value.get("fetched_at"))
    if fetched is None or not isinstance(ids, list) or not ids or not all(isinstance(item, str) for item in ids):
        return None
    return Listing(venue.upper(), mode, fetched, frozenset(ids))


def read_failure(path: Path, venue: str, mode: str) -> ListingFailure | None:
    value = _read(error_path(path))
    if value is None or value.get("schema") != ERROR_SCHEMA or value.get("venue") != venue.upper() \
            or value.get("mode") != mode:
        return None
    failed = _parse(value.get("failed_at"))
    if failed is None or not isinstance(value.get("code"), str):
        return None
    detail = value.get("detail")
    return ListingFailure(venue.upper(), mode, failed, value["code"], detail if isinstance(detail, str) else None)


def _read(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _format(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(text: Any) -> datetime | None:
    try:
        return datetime.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    """Replace ``path`` with ``value`` in one step, so a reader never sees half a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, separators=(",", ":"), sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
