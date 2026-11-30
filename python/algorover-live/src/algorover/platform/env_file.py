"""Lightweight loading for the user-state environment file."""

from __future__ import annotations

from pathlib import Path

from algorover.platform.sealed_values import is_sealed, unseal


def read_env(path: Path) -> dict[str, str]:
    """Read a simple user-state environment file without mutating the process.

    Sealed values (the credentials file, ``sealed_values``) come back opened; one that does not
    open is left out, like a variable that was never saved.
    """
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        if value.startswith("export "):
            value = value[7:].lstrip()
        if "=" not in value:
            continue
        key, raw = value.split("=", 1)
        key = key.strip()
        raw = raw.strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {"'", '"'}:
            raw = raw[1:-1]
        if key and is_sealed(raw):
            opened = unseal(key, raw)
            if opened is not None:
                values[key] = opened
        elif key:
            values[key] = raw
    return values
