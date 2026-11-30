"""Single owner of the candidate ``.build`` root used to stage a Runtime."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path, PureWindowsPath
import tempfile

PRODUCTS = frozenset(("live",))
DRIVE_BUILD_DIRECTORY = "strategy-agent-build"

# LoadLibrary rejects a .pyd at 251 characters when the DLL contains manifest
# resource 2: the loader also checks "<path>.2.Config", and that must fit in
# MAX_PATH (260 including NUL, so 259 usable). 250 + len(".2.Config") == 259.
WINDOWS_MAX_PATH_CHARS = 250
# Characters from ``.build`` through the deepest Nautilus extension module.
# ``tiered.cp312-win_amd64.pyd`` is one character longer than ``fixed``.
# Measured from ``\.build\<attempt>\candidate\stage\runtime\python\Lib\
# site-packages\nautilus_trader\model\tick_scheme\implementations\
# tiered.cp312-win_amd64.pyd``.
WINDOWS_STAGING_FROM_OUTPUT_CHARS = 168


def _output_token(output: Path) -> str:
    return hashlib.sha256(str(output.resolve()).encode("utf-8")).hexdigest()[:8]


def _drive_build_directory(workspace: Path) -> Path | None:
    """Return ``<workspace drive>:\\strategy-agent-build``, or None for a path with no drive."""
    anchor = PureWindowsPath(workspace).anchor
    if len(anchor) < 3 or anchor[1] != ":":
        return None
    return Path(anchor) / DRIVE_BUILD_DIRECTORY


def _directory_writable(path: Path) -> bool:
    """Create ``path`` when needed and report whether this process can write a file there."""
    try:
        if os.path.islink(path):
            return False
        path.mkdir(parents=True, exist_ok=True)
        if os.path.islink(path):
            return False
        descriptor, name = tempfile.mkstemp(prefix=".write-probe-", dir=path)
        os.close(descriptor)
        os.unlink(name)
    except OSError:
        return False
    return True


def deepest_windows_pyd_chars(build_root: Path) -> int:
    """Return the character length of the deepest Nautilus ``.pyd`` under ``build_root``."""
    return len(str(Path(build_root))) + WINDOWS_STAGING_FROM_OUTPUT_CHARS - len(r"\.build")


def platform_build_root(product: str, output: Path, workspace: Path | None = None) -> Path:
    """Return the ``.build`` directory used to stage a Runtime candidate.

    macOS and Linux keep ``.build`` beside the artifact output. Windows prefers
    ``<workspace drive>:\\strategy-agent-build\\<product>\\<8hex>\\.build`` so
    Nautilus ``.pyd`` paths stay within the loader limit. An explicit
    ``ALGOROVER_<PRODUCT>_BUILD_HOME`` wins. When the drive directory cannot be
    created or is not writable, staging falls back to ``.build`` beside ``output``.
    """
    if product not in PRODUCTS:
        raise ValueError(f"unknown product: {product}")
    adjacent = output / ".build"
    if os.name != "nt":
        return adjacent
    override = os.environ.get(f"ALGOROVER_{product.upper()}_BUILD_HOME")
    if override:
        return Path(override).expanduser().resolve() / ".build"
    drive_home = _drive_build_directory(workspace if workspace is not None else output)
    if drive_home is not None and _directory_writable(drive_home):
        return drive_home / product / _output_token(output) / ".build"
    return adjacent
