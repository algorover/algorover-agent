"""Reading an installed strategy package for the workspace: its directory, manifest, presets and saved configuration names."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any
from algorover.platform.paths import strategies_state_root
from algorover.strategies.configuration_store import list_configuration_names
from algorover.strategies.configuration_store import validate_configuration_name
from algorover.strategies.configuration_store import validate_strategy_name


_MAX_JSON_BYTES = 512 * 1024


class WorkspacePathError(ValueError):
    """Unsafe package paths must never trigger an automatic configuration write."""


class StrategyNotInstalledError(FileNotFoundError):
    """The strategy has no installed directory: nothing of a workspace can be read or resolved."""


def _strategy_directory(strategy: str) -> Path:
    root = strategies_state_root().resolve()
    path = (root / validate_strategy_name(strategy)).resolve()
    if path.parent != root or not path.is_dir():
        raise StrategyNotInstalledError(strategy)
    return path


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink() or path.stat().st_size > _MAX_JSON_BYTES:
        raise FileNotFoundError(path.name)
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return value


def _preset_path(directory: Path, name: str) -> Path:
    path = directory / "configs" / f"{validate_configuration_name(name)}.json"
    if path.is_symlink() or path.parent.is_symlink():
        raise WorkspacePathError("invalid preset path")
    path = path.resolve()
    if path.parent != (directory / "configs").resolve():
        raise WorkspacePathError("invalid preset path")
    return path


def _manifest(directory: Path) -> dict[str, Any]:
    try:
        return _read_json(directory / "marketplace.json")
    except (FileNotFoundError, ValueError, OSError, json.JSONDecodeError):
        return {}


def _configuration_names(directory: Path, strategy: str) -> list[dict[str, str]]:
    configs = directory / "configs"
    package = []
    if configs.is_dir():
        for path in configs.glob("*.json"):
            if path.is_file() and re.fullmatch(r"[a-z][a-z0-9_-]{0,79}", path.stem):
                package.append({"name": path.stem, "source": "package" if path.stem == "default" else "legacy"})
    names = {item["name"]: item for item in package}
    for name in list_configuration_names(strategy):
        names[name] = {"name": name, "source": "user_override" if name in names else "user_created"}
    return sorted(names.values(), key=lambda item: (item["name"] != "default", item["name"]))
