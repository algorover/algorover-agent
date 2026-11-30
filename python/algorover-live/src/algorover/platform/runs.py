"""Saved runs (``strategies/<name>/runs/<run_id>/run.json``).

Only backtests write runs: a run directory appears when the backtest completed. Trading
is recorded in the trading engine journal, not here.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def load_run(runs_path: Path, run_id: str) -> dict[str, Any]:
    """Read a saved run without importing the native trading engine."""
    path = runs_path / run_id / "run.json"
    if not path.exists():
        raise FileNotFoundError(f"Unknown run: {run_id}")
    return json.loads(path.read_text(encoding="utf-8"))


def run_status(record: dict[str, Any]) -> str:
    """Saved backtests are complete; anything else is a leftover from an older version."""
    return "COMPLETE" if record.get("mode") == "backtest" else "STOPPED"
