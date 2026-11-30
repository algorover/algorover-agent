"""Environment of task subprocesses started for a product request."""

from __future__ import annotations

from pathlib import Path

from algorover.platform.paths import ACCOUNT_KEY_ENV, active_account_key


def task_environment(root: Path) -> dict[str, str]:
    """This product's state root and the request's account -- empty when signed out, so the
    child never inherits another account (decision D17)."""
    return {"ALGOROVER_HOME": str(root), ACCOUNT_KEY_ENV: active_account_key() or ""}
