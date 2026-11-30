"""One saved backtest run as ``backtest.result.list`` lists it."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def run_list_item(path: Path, value: dict[str, Any]) -> dict[str, Any]:
    """``path`` is the run directory (its name is the run_ref), ``value`` its parsed ``run.json``.

    ``period`` is the simulated window and ``completed_at`` when the result was written, so a
    reader can tell a 30-day run from a 90-day one and an old result from a new one.
    ``package_digest`` is the strategy package the run executed (written beside the record): an
    upgrade keeps the older version's runs in the same directory, and only this tells them apart.
    None for runs recorded before it was written.
    """
    strategy = value.get("strategy") if isinstance(value.get("strategy"), dict) else {}
    period = value.get("period") if isinstance(value.get("period"), dict) else {}
    start, end = period.get("start"), period.get("end")
    return {
        "run_ref": path.name,
        "strategy": strategy.get("name") if isinstance(strategy.get("name"), str) else None,
        "preset": strategy.get("preset") if isinstance(strategy.get("preset"), str) else None,
        "mode": value.get("mode") if isinstance(value.get("mode"), str) else None,
        "metrics": value.get("metrics") if isinstance(value.get("metrics"), dict) else None,
        "period": {"start": start[:64], "end": end[:64]} if isinstance(start, str) and isinstance(end, str) else None,
        "completed_at": _written_at(path / "run.json") if value else None,
        "package_digest": _package_digest(value),
        "venue": _run_venue(value),
    }


def _run_venue(value: dict[str, Any]) -> str | None:
    """The exchange the run simulated (upper case), or None when unrecorded or mixed.

    A backtest may use another exchange than the one the configuration runs on (venue
    decoupling, PRD 4.5), so a reader who compares results needs to know which one this was.
    ``markets[].venue`` is what the backtest engine records; the venue adapters and the
    ``<instrument>.<VENUE>`` suffix cover records written without it.
    """
    markets = [item for item in value.get("markets") or [] if isinstance(item, dict)]
    venues = [item.get("adapter") for item in value.get("venues") or [] if isinstance(item, dict)]
    candidates = [item.get("venue") for item in markets]
    if not any(isinstance(item, str) and item.strip() for item in candidates):
        candidates = venues
    if not any(isinstance(item, str) and item.strip() for item in candidates):
        candidates = [item["instrument_id"].rpartition(".")[2] for item in markets
                      if isinstance(item.get("instrument_id"), str) and "." in item["instrument_id"]]
    names = {item.strip().upper() for item in candidates if isinstance(item, str) and item.strip()}
    return next(iter(names))[:64] if len(names) == 1 else None


def _package_digest(value: dict[str, Any]) -> str | None:
    digest = value.get("package_digest")
    return digest if isinstance(digest, str) and _DIGEST.fullmatch(digest) else None


def _written_at(path: Path) -> str | None:
    try:
        modified = path.stat().st_mtime
    except OSError:
        return None
    return datetime.fromtimestamp(modified, timezone.utc).isoformat().replace("+00:00", "Z")
