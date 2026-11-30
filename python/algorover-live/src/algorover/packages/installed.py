"""Identity of installed strategy packages.

One implementation for everything that needs to know *which* package is installed:
product services (catalog, prepare) and the trading engine (admission checks that the
installed package is still the one an instance was deployed with).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any


class PackageError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def strategy_directory(strategies: Path, slug: str) -> Path:
    return strategies / slug.replace("-", "_")


def installed_package_digest(strategies: Path, slug: str, version: str) -> str:
    """Digest of the installed package; raises ``PackageError`` when it is not ``slug@version``."""
    directory = strategy_directory(strategies, slug)
    marker = directory / ".marketplace.json"
    if marker.is_symlink() or not marker.is_file():
        raise PackageError("strategy_not_installed")
    value = json.loads(marker.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("slug") != slug or value.get("version") != version:
        raise PackageError("strategy_identity_changed")
    return package_identity(directory)


def package_identity(directory: Path) -> str:
    """Digest of the code in ``directory``: the Marketplace-recorded one, else a content digest."""
    marker = directory / ".marketplace.json"
    if marker.is_file() and not marker.is_symlink():
        value = json.loads(marker.read_text(encoding="utf-8"))
        digest = value.get("package_sha256") if isinstance(value, dict) else None
        if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest):
            return f"sha256:{digest}"
    return legacy_package_digest(directory)


# A custom copy (algorover.custom_strategies) is installed as ``custom-<id>-r<N>`` with this marker
# source; its revision record names the Marketplace strategy it was copied from.
_CUSTOM_MARKER_SOURCE = "custom"
_CUSTOM_REVISION_RECORD = "revision.json"
_CUSTOM_SLUG = re.compile(r"^custom-[a-z0-9]{6}-r[1-9][0-9]*$")
_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def access_slug(strategies: Path, slug: str) -> str:
    """The Marketplace strategy whose access governs running ``slug``: the strategy itself, or the
    one a custom copy was made from (a copy of a redeem-code strategy needs that strategy's code).
    Raises ``PackageError("entitlement_required")`` when a custom copy does not name its source."""
    directory = strategy_directory(strategies, slug)
    marker = _json_file(directory / ".marketplace.json")
    if marker.get("source") != _CUSTOM_MARKER_SOURCE and not _CUSTOM_SLUG.fullmatch(slug):
        return slug
    root = _json_file(directory / _CUSTOM_REVISION_RECORD).get("root")
    value = root.get("slug") if isinstance(root, dict) else None
    if not isinstance(value, str) or not _SLUG.fullmatch(value) or _CUSTOM_SLUG.fullmatch(value):
        raise PackageError("entitlement_required")
    return value


def recorded_access_mode(strategies: Path, slug: str) -> str | None:
    """The access mode the Marketplace reported when ``slug`` was installed (``open`` or
    ``redeem_code``); None when the package was installed without one."""
    value = _json_file(strategy_directory(strategies, slug) / ".marketplace.json").get("access_mode")
    return value if value in {"open", "redeem_code"} else None


def _json_file(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def installed_manifest(strategies: Path, slug: str) -> dict[str, Any]:
    path = strategy_directory(strategies, slug) / "marketplace.json"
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    return value if isinstance(value, dict) else {}


def legacy_package_digest(root: Path) -> str:
    """Content digest for packages installed before the marketplace recorded one."""
    digest = hashlib.sha256(b"AlgoRover Installed Strategy V1\x00")
    files = []
    for path in root.rglob("*"):
        if path.is_symlink():
            raise PackageError("strategy_install_unsafe")
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if relative == ".marketplace.json" or relative.startswith("runs/") or (
                relative.startswith("configs/") and relative != "configs/default.json"):
            continue
        if "__pycache__/" in relative or relative.startswith("__pycache__") or relative.startswith(".descriptor/"):
            continue
        files.append((relative, path))
    for relative, path in sorted(files):
        data = path.read_bytes()
        name = relative.encode()
        digest.update(len(name).to_bytes(4, "big") + name + len(data).to_bytes(8, "big") + data)
    return f"sha256:{digest.hexdigest()}"
