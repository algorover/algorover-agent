"""One lock per strategy package: install, update, remove and configuration writes take turns."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from contextlib import contextmanager
from algorover.platform.file_lock import FileLock
from algorover.packages import root as package_root


@contextmanager
def strategy_operation_lock(name: str, root: Path | None = None):
    """``root`` is the account's strategies directory; the bound account's by default (a
    background pass over every account names it)."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", name):
        raise ValueError("invalid strategy lock name")
    root = package_root.strategies_root() if root is None else root
    locks = root / ".locks"
    locks.mkdir(parents=True, exist_ok=True)
    # Marketplace slugs use hyphens while local discovery exposes the same
    # strategy with underscores. Canonicalize first so install/update/remove
    # and trading startup serialize on one opaque lock file.
    canonical = name.replace("-", "_").lower()
    lock_id = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    with FileLock(str(locks / f"strategy-{lock_id}.lock")):
        yield
