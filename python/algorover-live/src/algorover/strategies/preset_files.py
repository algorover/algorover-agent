"""Strategy presets as files: ``<strategies>/<name>/configs/<preset>.json``.

Reading a preset needs only the strategy's directory name, not its code. The shared
implementation (``algorover_backtest_core.presets``) imports NautilusTrader at module
load, so product services read presets here instead; the semantics are pinned to the
core implementation by ``tests/test_backtest_core_migration.py`` (decision D20).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def preset_names(strategies: Path, name: str) -> list[str]:
    path = strategies / name / "configs"
    return sorted(item.stem for item in path.glob("*.json")) if path.exists() else []


def load_preset(strategies: Path, name: str, preset: str | None) -> tuple[str | None, dict[str, Any]]:
    """``(selected preset, values)``; ``None`` selects ``default`` when it exists."""
    available = preset_names(strategies, name)
    selected = "default" if preset is None and "default" in available else preset
    if selected is None:
        return None, {}
    path = strategies / name / "configs" / f"{selected}.json"
    if not path.exists():
        raise FileNotFoundError(f"Unknown preset {selected!r} for {name}; available: {available}")
    values = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(values, dict):
        raise TypeError(f"Strategy preset must contain a JSON object: {path}")
    return selected, values
