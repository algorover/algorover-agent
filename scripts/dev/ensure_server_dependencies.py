"""Install Marketplace Server dependencies when node_modules does not match the lockfile."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


def dependencies_match_lock(server_root: Path) -> bool:
    """Whether node_modules is an install of the current package-lock.json.

    Same rule as the Runtime packager: optional packages for other platforms may
    be absent, and any other missing, extra, or version-different package is not.
    """
    try:
        locked = json.loads((server_root / "package-lock.json").read_text(encoding="utf-8"))["packages"]
        installed = json.loads((server_root / "node_modules" / ".package-lock.json").read_text(encoding="utf-8"))["packages"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if not isinstance(locked, dict) or not isinstance(installed, dict):
        return False
    for path, entry in locked.items():
        if not path.startswith("node_modules/") or not isinstance(entry, dict):
            continue
        present = installed.get(path)
        if present is None and entry.get("optional"):
            continue
        if not isinstance(present, dict) or present.get("version") != entry.get("version"):
            return False
    return all(path in locked for path in installed)


def npm_executable() -> str:
    found = shutil.which("npm")
    if found:
        return found
    candidate = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "nodejs" / "npm.cmd"
    if candidate.is_file():
        return str(candidate)
    raise SystemExit("npm is required to install Marketplace Server dependencies")


def ensure(server_root: Path) -> None:
    server_root = server_root.resolve()
    lock = server_root / "package-lock.json"
    if not lock.is_file():
        raise SystemExit(f"Marketplace Server package-lock.json is missing: {lock}")
    if dependencies_match_lock(server_root):
        return
    print("Marketplace Server node_modules does not match package-lock.json; running npm ci", flush=True)
    environment = os.environ.copy()
    if not any(key.lower() == "npm_config_replace_registry_host" for key in environment):
        environment["npm_config_replace_registry_host"] = "always"
    completed = subprocess.run([npm_executable(), "ci"], cwd=server_root, env=environment)
    if completed.returncode != 0:
        raise SystemExit(completed.returncode)


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: ensure_server_dependencies.py SERVER_ROOT")
    ensure(Path(sys.argv[1]))


if __name__ == "__main__":
    main()
