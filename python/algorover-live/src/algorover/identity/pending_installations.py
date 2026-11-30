"""The queue of installations not yet reported to the Server (kept beside the token files)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from algorover.platform.paths import strategies_state_root
from algorover.identity.errors import AuthError
from algorover.identity import installation_outbox
from algorover.identity import token_files


PENDING_INSTALLATIONS = "pending_installations.json"


def _pending_path() -> Path:
    return token_files._auth_dir() / PENDING_INSTALLATIONS


def _read_pending_unlocked() -> list[dict[str, Any]]:
    path = _pending_path()
    token_files._validate_file(path)
    if not path.exists():
        return []
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AuthError("CREDENTIAL_STORE_ERROR") from exc
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise AuthError("CREDENTIAL_STORE_ERROR")
    return value


def _write_pending_unlocked(items: list[dict[str, Any]]) -> None:
    token_files._atomic_json(_pending_path(), items)


def pending_installation_counts(user_id: str | None = None) -> dict[str, int]:
    return installation_outbox.pending_counts(
        user_id,
        lock=token_files._credential_lock,
        read_items=_read_pending_unlocked,
    )


def pending_installation_issues(user_id: str) -> list[dict[str, Any]]:
    return installation_outbox.pending_issues(
        user_id,
        lock=token_files._credential_lock,
        read_items=_read_pending_unlocked,
    )


def clear_pending_installations(user_id: str, strategy_slug: str) -> None:
    installation_outbox.clear_pending(
        user_id,
        strategy_slug,
        lock=token_files._credential_lock,
        read_items=_read_pending_unlocked,
        write_items=_write_pending_unlocked,
    )


def prepare_installation(user_id: str, slug: str, version: str, installed_at: str) -> str:
    return installation_outbox.prepare(
        user_id,
        slug,
        version,
        installed_at,
        lock=token_files._credential_lock,
        read_items=_read_pending_unlocked,
        write_items=_write_pending_unlocked,
    )


def update_pending_installation(idempotency_key: str, status_value: str) -> None:
    installation_outbox.update(
        idempotency_key,
        status_value,
        lock=token_files._credential_lock,
        read_items=_read_pending_unlocked,
        write_items=_write_pending_unlocked,
    )


def reconcile_prepared_installations(user_id: str | None = None) -> None:
    installation_outbox.reconcile_prepared(
        user_id,
        strategies_state_root(),
        lock=token_files._credential_lock,
        read_items=_read_pending_unlocked,
        write_items=_write_pending_unlocked,
    )
