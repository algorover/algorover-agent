"""Backtest result retention: which saved runs ``strategies/<name>/runs/<run_id>/`` keeps.

The account chooses two limits in the account center (``backtest.retention.get`` / ``.set``, kept in the
account's ``backtest-retention.json``): the age in days (default 30) and the number of runs per
strategy (default 50); 0 turns that limit off. A run is deleted when it is not protected and it is
older than the age limit or not among the newest runs of its strategy. Age and order come from
the run id (the local time the run started), the ``run.json`` write time only for a run whose id
is not such a time.

Protected, so never deleted:

* a run without ``run.json`` (still running, or stopped before it finished);
* a ``run.json`` that cannot be read or is not a backtest (an older version's trading run);
* the publishing benchmark named by the strategy's ``marketplace.json`` (``benchmark.run_id``);
* any run named in the Host's in-chat card records (``presentation/views`` and
  ``presentation/confirmations``: task timelines, backtest cards, a deployment's evidence). They
  are read as plain JSON strings, without depending on their structure; the Host keeps them for
  at most 30 days, so the protection ends with the card;
* the run that triggered the pass.

A pass runs after each completed backtest (that strategy only, ``after_run``) and once in the
background when the Live product starts (every account, ``start_startup_sweep``). Each pass
deletes at most ``MAX_DELETIONS_PER_PASS`` runs, oldest first, and logs one line. A run is
first renamed into the strategies root's ``.run-trash/`` under the strategy's install lock (so
listings never see a half-deleted run and an install never copies one), then removed outside the
lock; symbolic links are never followed, and leftovers of an interrupted pass are removed by the
next one.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
from typing import Any

from algorover_core.runtime_operations import OwnerFailure

from algorover.platform.paths import account_state_root, state_root, strategies_state_root


LOGGER = logging.getLogger(__name__)

SETTINGS_FILE = "backtest-retention.json"
DEFAULTS = {"max_age_days": 30, "max_runs_per_strategy": 50}
MAXIMUMS = {"max_age_days": 3650, "max_runs_per_strategy": 10000}
MAX_DELETIONS_PER_PASS = 200
STARTUP_DELAY_SECONDS = 60.0
TRASH_DIRECTORY = ".run-trash"
_RUN_ID_TIME = "%Y%m%d-%H%M%S-%f"
_STRATEGY_NAME = re.compile(r"[A-Za-z0-9_-]{1,80}")
_ACCOUNT_KEY = re.compile(r"[0-9a-f]{64}")
_RUN_REFERENCE = re.compile(r"[A-Za-z0-9_-]{8,80}")
_RUN_RECORD_BYTES = 4 * 1024 * 1024
_MANIFEST_BYTES = 1024 * 1024
_CARD_RECORD_BYTES = 1024 * 1024
# The Host keeps at most 200 views and 500 confirmations; more files than this means the
# references cannot be read completely, and the pass then deletes nothing.
_CARD_RECORD_FILES = 4096


# -- settings ---------------------------------------------------------------------------

def settings_path(account_root: Path | None = None) -> Path:
    """In ``account_root``, the bound account's state directory by default."""
    return (account_state_root() if account_root is None else account_root) / SETTINGS_FILE


def validate_settings(values: Mapping[str, Any]) -> dict[str, int]:
    """Both limits as integers; ``None`` is 0 (no limit). ``ValueError`` outside 0..maximum."""
    checked: dict[str, int] = {}
    for key, maximum in MAXIMUMS.items():
        value = values.get(key)
        if value is None:
            value = 0
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= maximum:
            raise ValueError(f"{key} must be an integer from 0 to {maximum}")
        checked[key] = value
    return checked


def read_settings(account_root: Path | None = None) -> dict[str, int]:
    """The account's limits; the default for a missing file or an invalid value."""
    try:
        stored = json.loads(settings_path(account_root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stored = {}
    stored = stored if isinstance(stored, dict) else {}
    settings = dict(DEFAULTS)
    for key in DEFAULTS:
        try:
            settings[key] = validate_settings({**DEFAULTS, key: stored.get(key, DEFAULTS[key])})[key]
        except ValueError:
            pass
    return settings


def write_settings(values: Mapping[str, Any]) -> dict[str, int]:
    settings = validate_settings(values)
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(settings, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return settings


class RunRetentionService:
    """``backtest.retention.get`` / ``backtest.retention.set`` for the signed-in account."""

    def __init__(self, identity: Any, root: Path) -> None:
        self.identity = identity
        self.root = root

    def get(self, arguments: dict[str, Any]) -> dict[str, int]:
        self.identity.require_account()
        return read_settings()

    def set(self, arguments: dict[str, Any]) -> dict[str, int]:
        self.identity.require_account()
        try:
            return write_settings(arguments)
        except ValueError as error:
            raise OwnerFailure("invalid_product_input") from error

    def start_startup_sweep(self, delay: float = STARTUP_DELAY_SECONDS) -> threading.Thread:
        return start_startup_sweep(self.root, delay=delay)


# -- passes -----------------------------------------------------------------------------

@dataclass
class PassResult:
    """What one pass did; ``truncated`` when the deletion budget ran out."""

    strategies: int = 0
    runs: int = 0
    incomplete: int = 0
    protected: int = 0
    deleted: int = 0
    failed: int = 0
    bytes_freed: int = 0
    truncated: bool = False
    references_unavailable: bool = False
    budget: int = MAX_DELETIONS_PER_PASS
    _trash: list[Path] = field(default_factory=list, repr=False)

    def log_params(self) -> dict[str, Any]:
        return {key: getattr(self, key) for key in (
            "strategies", "runs", "incomplete", "protected", "deleted", "failed", "bytes_freed", "truncated",
            "references_unavailable")}


def after_run(strategy_name: str, run_id: str) -> PassResult | None:
    """The pass after a completed backtest: only that strategy, keeping the run just written.
    Never raises: retention must not fail a backtest that succeeded."""
    try:
        settings = read_settings()
        result = PassResult()
        references = presented_run_references(state_root())
        if references is None:
            result.references_unavailable = True
        else:
            prune_strategy(strategies_state_root(), strategy_name, settings, references | {run_id}, result)
        _log("backtest_completed", result, settings)
        return result
    except Exception:  # noqa: BLE001 - logged; the backtest itself already succeeded
        LOGGER.warning("backtest retention failed", exc_info=True,
                       extra={"event": "backtest.retention.failed", "params": {"trigger": "backtest_completed"}})
        return None


def sweep(root: Path | None = None, *, budget: int = MAX_DELETIONS_PER_PASS) -> PassResult:
    """Every account's strategies under ``root`` (and the account-less legacy state), within one budget."""
    root = root or state_root()
    result = PassResult(budget=budget)
    references = presented_run_references(root)
    if references is None:
        result.references_unavailable = True
    else:
        for account_root in _account_roots(root):
            if result.budget <= 0:
                result.truncated = True
                break
            settings = read_settings(account_root)
            strategies = account_root / "strategies"
            for name in _strategy_names(strategies):
                if result.budget <= 0:
                    result.truncated = True
                    break
                prune_strategy(strategies, name, settings, references, result)
    _log("startup", result, None)
    return result


def start_startup_sweep(root: Path, *, delay: float = STARTUP_DELAY_SECONDS) -> threading.Thread:
    """One sweep in a daemon thread after ``delay`` seconds, so Runtime startup never waits for it."""

    def run() -> None:
        if delay > 0:
            time.sleep(delay)
        try:
            sweep(root)
        except Exception:  # noqa: BLE001 - a background pass reports and ends
            LOGGER.warning("backtest retention failed", exc_info=True,
                           extra={"event": "backtest.retention.failed", "params": {"trigger": "startup"}})

    thread = threading.Thread(target=run, name="algorover-backtest-retention", daemon=True)
    thread.start()
    return thread


def prune_strategy(strategies: Path, name: str, settings: Mapping[str, int], references: set[str],
                   result: PassResult, *, now: float | None = None) -> None:
    """Apply ``settings`` to one strategy's runs, adding what happened to ``result``."""
    if not _STRATEGY_NAME.fullmatch(name):
        return
    directory = strategies / name
    runs = directory / "runs"
    if directory.is_symlink() or runs.is_symlink() or not runs.is_dir():
        return
    result.strategies += 1
    _empty_trash(strategies, result)
    complete, incomplete = _complete_runs(runs)
    result.runs += len(complete) + incomplete
    result.incomplete += incomplete
    max_age, max_runs = int(settings.get("max_age_days") or 0), int(settings.get("max_runs_per_strategy") or 0)
    if not max_age and not max_runs:
        return
    cutoff = (time.time() if now is None else now) - max_age * 86_400
    newest_first = sorted(complete, key=lambda item: (item[0], item[1]), reverse=True)
    candidates = [(created, run_id, path) for index, (created, run_id, path) in enumerate(newest_first)
                  if (max_runs and index >= max_runs) or (max_age and created < cutoff)]
    benchmark = _benchmark_run(directory)
    selected: list[Path] = []
    for _, run_id, path in reversed(candidates):  # oldest first, so a short budget removes the oldest
        if run_id in references or run_id == benchmark or not _deletable_record(path / "run.json"):
            result.protected += 1
            continue
        if len(selected) >= result.budget:
            result.truncated = True
            break
        selected.append(path)
    if selected:
        _delete(strategies, name, selected, result)


def presented_run_references(root: Path) -> set[str] | None:
    """Every run-id-shaped string in the Host's card records under ``root/presentation``;
    ``None`` when they cannot all be read (the pass then deletes nothing)."""
    references: set[str] = set()
    base = root / "presentation"
    if base.is_symlink():
        return None
    files = 0
    for kind in ("views", "confirmations"):
        directory = base / kind
        if directory.is_symlink():
            return None
        if not directory.is_dir():
            continue
        try:
            entries = list(os.scandir(directory))
        except OSError:
            return None
        for entry in entries:
            if not entry.name.endswith(".json") or not entry.is_file(follow_symlinks=False):
                continue
            files += 1
            if files > _CARD_RECORD_FILES:
                return None
            try:
                if entry.stat(follow_symlinks=False).st_size > _CARD_RECORD_BYTES:
                    return None
                value = json.loads(Path(entry.path).read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue  # pruned by the Host meanwhile
            except (OSError, ValueError):
                continue  # the Host reads an unreadable record as absent: it shows no run either
            references.update(item for item in _strings(value) if _RUN_REFERENCE.fullmatch(item))
    return references


# -- helpers ----------------------------------------------------------------------------

def _account_roots(root: Path) -> Iterator[Path]:
    """Each account's state directory, then ``root`` itself (the account-less legacy state)."""
    accounts = root / "accounts"
    if accounts.is_dir() and not accounts.is_symlink():
        try:
            names = sorted(entry.name for entry in os.scandir(accounts)
                           if _ACCOUNT_KEY.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False))
        except OSError:
            names = []
        for name in names:
            yield accounts / name
    yield root


def _strategy_names(strategies: Path) -> list[str]:
    if strategies.is_symlink() or not strategies.is_dir():
        return []
    try:
        return sorted(entry.name for entry in os.scandir(strategies)
                      if not entry.name.startswith(".") and _STRATEGY_NAME.fullmatch(entry.name)
                      and entry.is_dir(follow_symlinks=False))
    except OSError:
        return []


def _complete_runs(runs: Path) -> tuple[list[tuple[float, str, Path]], int]:
    """``(created, run_id, path)`` of the runs with a ``run.json`` file, and how many have none.
    Links and hidden entries are not runs and are left alone."""
    complete: list[tuple[float, str, Path]] = []
    incomplete = 0
    try:
        entries = list(os.scandir(runs))
    except OSError:
        return [], 0
    for entry in entries:
        if entry.name.startswith(".") or not entry.is_dir(follow_symlinks=False):
            continue
        path = Path(entry.path)
        record = path / "run.json"
        try:
            record_stat = record.lstat()
        except OSError:
            incomplete += 1
            continue
        if not stat.S_ISREG(record_stat.st_mode):
            incomplete += 1
            continue
        complete.append((_created_at(entry.name, record_stat.st_mtime), entry.name, path))
    return complete, incomplete


def _created_at(run_id: str, written: float) -> float:
    """The run id is the local time the run started; a run named otherwise uses its record's write time."""
    try:
        return datetime.strptime(run_id, _RUN_ID_TIME).timestamp()
    except ValueError:
        return written


def _deletable_record(record: Path) -> bool:
    """A readable backtest record; anything else (an older version's trading run) is kept."""
    try:
        if record.is_symlink() or record.stat().st_size > _RUN_RECORD_BYTES:
            return False
        value = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(value, dict) and value.get("mode") == "backtest"


def _benchmark_run(directory: Path) -> str | None:
    """The publishing benchmark run of a strategy checkout or package (``marketplace.json``)."""
    manifest = directory / "marketplace.json"
    try:
        if manifest.is_symlink() or not manifest.is_file() or manifest.stat().st_size > _MANIFEST_BYTES:
            return None
        value = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    benchmark = value.get("benchmark") if isinstance(value, dict) else None
    run_id = benchmark.get("run_id") if isinstance(benchmark, dict) else None
    return run_id if isinstance(run_id, str) and run_id else None


def _trash_root(strategies: Path) -> Path | None:
    trash = strategies / TRASH_DIRECTORY
    try:
        trash.mkdir(mode=0o700, exist_ok=True)
    except OSError:
        return None
    return trash if trash.is_dir() and not trash.is_symlink() else None


def _delete(strategies: Path, name: str, paths: list[Path], result: PassResult) -> None:
    from algorover.packages.lock import strategy_operation_lock

    trash = _trash_root(strategies)
    if trash is None:
        result.failed += len(paths)
        return
    moved: list[Path] = []
    with strategy_operation_lock(name, strategies):  # an install copies runs/ while it holds this lock
        for path in paths:
            # Checked again under the lock: still a real run directory with its record.
            if path.is_symlink() or not path.is_dir() or not (path / "run.json").is_file():
                continue
            target = trash / f"{name}.{path.name}.{secrets.token_hex(4)}"
            try:
                os.rename(path, target)
            except OSError:
                result.failed += 1
                continue
            moved.append(target)
    result.deleted += len(moved)
    result.budget -= len(moved)
    for target in moved:
        _remove(target, result)


def _empty_trash(strategies: Path, result: PassResult) -> None:
    """Remove what an interrupted pass renamed but did not delete."""
    trash = strategies / TRASH_DIRECTORY
    if trash in result._trash:
        return
    result._trash.append(trash)
    if trash.is_symlink() or not trash.is_dir():
        return
    try:
        leftovers = [Path(entry.path) for entry in os.scandir(trash)]
    except OSError:
        return
    for path in leftovers:
        _remove(path, result)


def _remove(path: Path, result: PassResult) -> None:
    if path.is_symlink() or not path.is_dir():
        try:
            size = path.lstat().st_size
            path.unlink()
            result.bytes_freed += size
        except OSError:
            result.failed += 1
        return
    size = _tree_size(path)
    try:
        shutil.rmtree(path)  # removes links inside without following them
    except OSError:
        result.failed += 1
        return
    result.bytes_freed += size


def _tree_size(path: Path) -> int:
    total = 0
    for directory, directories, files in os.walk(path, followlinks=False):
        for item in (*directories, *files):
            try:
                total += os.lstat(os.path.join(directory, item)).st_size
            except OSError:
                continue
    return total


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _log(trigger: str, result: PassResult, settings: Mapping[str, int] | None) -> None:
    params: dict[str, Any] = {"trigger": trigger, **result.log_params()}
    if settings is not None:
        params.update(settings)
    LOGGER.info("backtest retention pass", extra={"event": "backtest.retention.pass", "params": params})
