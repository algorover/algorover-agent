"""The local package repository: the strategy packages installed in the account's strategies directory."""

from __future__ import annotations

import io
import hashlib
import json
import re
import shutil
import stat
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any
from algorover.packages import lock
from algorover.packages import root as package_root


# Refuses replacing or removing a package that is in use: called with the strategy name and the action
# ("update" or "remove"), it raises when trading instances still need the package. The repository knows
# nothing of the trading service; the caller passes the check (``algorover.trading_usage``).
UsageCheck = Callable[[str, str], None]


MAX_ARCHIVE_BYTES = 20 * 1024 * 1024


MAX_EXPANDED_BYTES = 50 * 1024 * 1024


class PackageRejected(ValueError):
    """The downloaded archive is not an installable strategy package (not a ZIP, outside the size
    limits, an unsafe path, or no strategy inside). Nothing was installed."""


def _safe_directory(root: Path, name: str) -> Path:
    path = (root / name).resolve()
    if root.resolve() not in path.parents:
        raise ValueError("invalid marketplace path")
    return path


def preflight_install(name: str, version: str, *, require_unused: UsageCheck) -> None:
    """Reject deterministic local conflicts before login or network access."""
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,79}", name) or not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z.+-]{0,63}", version):
        raise ValueError("invalid marketplace strategy name or version")
    if name.startswith(("custom-", "custom_")):
        # Reserved for the user's own custom strategies (custom_<id>_r<N> directories).
        raise ValueError("marketplace strategy names cannot start with custom-")
    destination = _safe_directory(package_root.strategies_root(), name.replace("-", "_"))
    if not destination.exists():
        return
    try:
        previous = json.loads((destination / ".marketplace.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("a local strategy already uses this name; rename or remove it before installing") from exc
    if previous.get("slug") != name:
        raise ValueError("a different local strategy already uses this name")
    require_unused(name, "update")


def install_package(name: str, version: str, archive: bytes, *, require_unused: UsageCheck,
                    content_sha256: str | None = None, access_mode: str | None = None) -> dict[str, str]:
    with lock.strategy_operation_lock(name):
        return _install_package_unlocked(name, version, archive, require_unused=require_unused,
                                         content_sha256=content_sha256, access_mode=access_mode)


def _install_package_unlocked(name: str, version: str, archive: bytes, *, require_unused: UsageCheck,
                              content_sha256: str | None = None, access_mode: str | None = None) -> dict[str, str]:
    """Safely install or update one marketplace package in persistent local state."""
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,79}", name):
        raise ValueError("invalid marketplace strategy name")
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z.+-]{0,63}", version):
        raise ValueError("invalid marketplace strategy version")
    if not archive or len(archive) > MAX_ARCHIVE_BYTES:
        raise PackageRejected("marketplace package must be between 1 byte and 20 MiB")
    local_name = name.replace("-", "_")
    root = package_root.strategies_root()
    destination = _safe_directory(root, local_name)
    previous: dict[str, Any] | None = None
    if destination.exists():
        previous_path = destination / ".marketplace.json"
        try:
            previous = json.loads(previous_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise ValueError("a local strategy already uses this name; rename or remove it before installing")
        if previous.get("slug") != name:
            raise ValueError("a different local strategy already uses this name")
        if previous.get("version") == version and (
            (content_sha256 is not None and previous.get("content_sha256") == content_sha256)
            or previous.get("package_sha256") == hashlib.sha256(archive).hexdigest()
        ):
            return {"installed": local_name, "version": version, "action": "unchanged"}
        require_unused(name, "update")
    try:
        package = zipfile.ZipFile(io.BytesIO(archive))
    except zipfile.BadZipFile as exc:
        raise PackageRejected("marketplace package is not a valid ZIP file") from exc
    with package:
        entries = [entry for entry in package.infolist() if not entry.is_dir()]
        if not entries or len(entries) > 500 or sum(entry.file_size for entry in entries) > MAX_EXPANDED_BYTES:
            raise PackageRejected("marketplace package is outside supported size limits")
        paths: list[Path] = []
        for entry in entries:
            path = Path(entry.filename)
            if path.is_absolute() or ".." in path.parts or not path.parts or stat.S_ISLNK(entry.external_attr >> 16):
                raise PackageRejected("marketplace package contains an unsafe path")
            paths.append(path)
        roots = {path.parts[0] for path in paths}
        prefix = next(iter(roots)) if len(roots) == 1 and Path(next(iter(roots)), "strategy.py") in paths else None
        relative_paths = [path.relative_to(prefix) if prefix else path for path in paths]
        if Path("strategy.py") not in relative_paths or Path("__init__.py") not in relative_paths:
            raise PackageRejected("marketplace package must contain one native strategy package")
        temporary = _safe_directory(root, f".{local_name}.installing")
        if temporary.exists():
            shutil.rmtree(temporary)
        temporary.mkdir(parents=True)
        try:
            # The lightweight localhost MCP process can run on macOS' bundled
            # Python 3.9 before the managed runtime is installed. ``strict``
            # was only added to zip() in Python 3.10.
            for entry, relative in zip(entries, relative_paths):
                target = (temporary / relative).resolve()
                if temporary.resolve() not in target.parents:
                    raise PackageRejected("marketplace package contains an unsafe path")
                target.parent.mkdir(parents=True, exist_ok=True)
                with package.open(entry) as source, target.open("wb") as output:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        output.write(chunk)
            (temporary / ".marketplace.json").write_text(
                json.dumps(
                    {
                        "source": "algorover-marketplace",
                        "slug": name,
                        "version": version,
                        "package_sha256": hashlib.sha256(archive).hexdigest(),
                        **({"content_sha256": content_sha256} if content_sha256 else {}),
                        # Open strategies run without asking the Server (services/strategy_access.py).
                        **({"access_mode": access_mode} if access_mode else {}),
                    },
                    indent=2,
                ) + "\n",
                encoding="utf-8",
            )
            if previous is None:
                temporary.replace(destination)
            else:
                # The package default is owned by its published version. Preserve
                # user-created named configurations and all local runs, but never
                # let an older ``configs/default.json`` mask new package defaults.
                configs = destination / "configs"
                if configs.exists():
                    for source in configs.iterdir():
                        if source.name == "default.json":
                            continue
                        target = temporary / "configs" / source.name
                        if source.is_dir():
                            shutil.copytree(source, target, dirs_exist_ok=True)
                        else:
                            target.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(source, target)
                runs = destination / "runs"
                if runs.exists():
                    shutil.copytree(runs, temporary / "runs", dirs_exist_ok=True)
                replaced = _safe_directory(root, f".{local_name}.replaced")
                if replaced.exists():
                    shutil.rmtree(replaced)
                destination.replace(replaced)
                try:
                    temporary.replace(destination)
                except Exception:
                    replaced.replace(destination)
                    raise
                shutil.rmtree(replaced)
        except Exception:
            shutil.rmtree(temporary, ignore_errors=True)
            raise
    return {"installed": local_name, "version": version, "action": "updated" if previous else "installed"}
