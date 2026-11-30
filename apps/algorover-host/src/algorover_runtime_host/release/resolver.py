"""Resolve the active content-addressed Runtime installed by Bootstrap."""

from __future__ import annotations

import json
from pathlib import Path

from algorover_core.contracts.errors import ContractError, require_exact_keys, require_string
from algorover_core.contracts.runtime_manifest import RuntimeManifestEnvelope


_POINTER_SCHEMA = "algorover-runtime-pointer-v1"
# A release directory is named by the first 16 hex digits of the Runtime ID (Bootstrap
# runtimeDirectory); the installed manifest's runtime_id stays the identity.
_RELEASE_DIRECTORY_CHARS = 16


class RuntimeResolver:
    def __init__(self, state_root: Path) -> None:
        self.state_root = state_root

    def resolve_active(self, runtime_id: str | None = None) -> tuple[Path, RuntimeManifestEnvelope]:
        if runtime_id is None:
            pointer = _read_pointer(self.state_root / "current.json")
            runtime_id = pointer["current_runtime_id"]
        root = self.state_root / "releases" / _runtime_directory(runtime_id)
        manifest = _read_installed_manifest(root)
        if manifest.runtime_id != runtime_id:
            raise ContractError("runtime_mismatch", "active pointer and Runtime manifest differ")
        return root.resolve(strict=True), manifest


def _runtime_directory(runtime_id: str) -> str:
    if not runtime_id.startswith("sha256:") or len(runtime_id) != 71:
        raise ContractError("runtime_mismatch", "Runtime ID is invalid")
    return runtime_id.removeprefix("sha256:")[:_RELEASE_DIRECTORY_CHARS]


def _read_installed_manifest(root: Path) -> RuntimeManifestEnvelope:
    if root.is_symlink() or not root.is_dir():
        raise ContractError("runtime_manifest_missing", "installed Runtime root is invalid")
    path = root / "RUNTIME.json"
    if path.is_symlink() or not path.is_file():
        raise ContractError("runtime_manifest_missing", "installed Runtime manifest is missing")
    try:
        value = json.loads(path.read_text(encoding="utf-8"), parse_constant=lambda item: (_ for _ in ()).throw(ValueError(item)))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise ContractError("runtime_manifest_invalid", "installed Runtime manifest is not strict JSON") from error
    return RuntimeManifestEnvelope.from_dict(value)


def _read_pointer(path: Path) -> dict[str, str | None]:
    if path.is_symlink() or not path.is_file():
        raise ContractError("runtime_pointer_missing", "active Runtime pointer is missing")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"), parse_constant=lambda item: (_ for _ in ()).throw(ValueError(item)))
        mapping = require_exact_keys(raw, required={"schema", "current_runtime_id", "previous_runtime_id"}, context="Runtime pointer")
        if mapping["schema"] != _POINTER_SCHEMA:
            raise ContractError("runtime_pointer_invalid", "active Runtime pointer schema differs")
        current = require_string(mapping["current_runtime_id"], "current_runtime_id")
        previous_raw = mapping["previous_runtime_id"]
        previous = None if previous_raw is None else require_string(previous_raw, "previous_runtime_id")
        _runtime_directory(current)
        if previous is not None:
            _runtime_directory(previous)
        return {"schema": _POINTER_SCHEMA, "current_runtime_id": current, "previous_runtime_id": previous}
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise ContractError("runtime_pointer_invalid", "active Runtime pointer is not strict JSON") from error
