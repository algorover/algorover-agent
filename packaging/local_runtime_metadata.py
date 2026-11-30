"""Safe cleanup of harmless filesystem metadata in local Runtime homes."""

from __future__ import annotations

from pathlib import Path

LOCAL_RUNTIME_METADATA = frozenset((".DS_Store", "Thumbs.db", "desktop.ini"))


def remove_local_runtime_metadata(runtime_home: Path) -> None:
    """Remove OS metadata without following symlinks or deleting unknown entries."""
    for root in (
        runtime_home / "runtime" / "releases",
        runtime_home / "plugins" / "stages",
    ):
        if not root.is_dir() or root.is_symlink():
            continue
        for path in root.iterdir():
            if path.name in LOCAL_RUNTIME_METADATA and path.is_file() and not path.is_symlink():
                path.unlink()
