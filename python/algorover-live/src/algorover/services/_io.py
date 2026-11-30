"""Bounded reads of local JSON state."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def read_small_json(path: Path, *, maximum: int = 1024 * 1024) -> dict[str, Any]:
    """A JSON object from ``path``; ``{}`` when missing, a link, too large, or not an object."""
    if path.is_symlink() or not path.is_file() or path.stat().st_size > maximum:
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    return value if isinstance(value, dict) else {}


def read_json(path: Path, default: Any) -> Any:
    """Any JSON value from ``path``; ``default`` when unreadable."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default
