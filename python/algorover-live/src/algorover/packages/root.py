"""Where the account's strategy packages are installed."""

from __future__ import annotations

from pathlib import Path

from algorover.platform.paths import strategies_state_root


def strategies_root() -> Path:
    """The user-owned strategy directory (an importable package); creating it installs nothing."""
    root = strategies_state_root()
    root.mkdir(parents=True, exist_ok=True)
    init = root / "__init__.py"
    if not init.exists():
        init.write_text("", encoding="utf-8")
    return root
