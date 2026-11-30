"""Freeze one loopback Server environment shared by the launcher and repository sync."""
from __future__ import annotations

import argparse
from pathlib import Path
import re


def _absolute_storage(source: Path, value: str) -> str:
    storage = Path(value).expanduser()
    if not storage.is_absolute():
        storage = source.parent / storage
    return str(storage.resolve())


def prepare(source: Path, target: Path) -> None:
    overrides = {
        "NODE_ENV": "development", "HOST": "127.0.0.1", "PORT": "18080",
        "MYSQL_HOST": "127.0.0.1",
        "PUBLIC_ORIGIN": "http://127.0.0.1:18080",
        "MCP_RESOURCE": "http://127.0.0.1:18080/mcp",
        # Required by the Marketplace Server configuration (algorover-server); it must be an
        # origin other than PUBLIC_ORIGIN. Nothing in this repository listens on it.
        "RESEARCH_UI_ORIGIN": "http://127.0.0.1:19696",
        "GOOGLE_REDIRECT_URI": "http://127.0.0.1:18080/api/auth/google/callback",
    }
    if any("\n" in value or "\r" in value or '"' in value for value in overrides.values()):
        raise ValueError("local environment paths contain unsupported characters")
    lines = []
    configured_storage: str | None = None
    for line in source.read_text(encoding="utf-8").splitlines():
        match = re.match(r"\s*(?:export\s+)?([A-Z_][A-Z_0-9]*)\s*=", line)
        if match and (match.group(1) in overrides or match.group(1) == "PUBLISHER_EMAILS"):
            continue
        if match and match.group(1) == "PACKAGE_STORAGE_ROOT":
            configured_storage = line.split("=", 1)[1].strip().strip('"\'')
            lines.append(f'PACKAGE_STORAGE_ROOT="{_absolute_storage(source, configured_storage)}"')
            continue
        lines.append(line)
    if configured_storage is None:
        raise ValueError("server env is missing PACKAGE_STORAGE_ROOT")
    target.write_text(
        "\n".join(lines) + "\n" + "\n".join(f'{key}="{value}"' for key, value in overrides.items()) + "\n",
        encoding="utf-8",
    )
    target.chmod(0o600)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    prepare(args.source, args.target)
