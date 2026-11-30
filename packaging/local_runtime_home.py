"""Single owner of the Local Runtime home used by build, install, verify, GC and launch."""

from __future__ import annotations

import os
from pathlib import Path

PRODUCTS = frozenset(("live",))


def local_runtime_home(product: str, delivery_root: Path) -> Path:
    """Return the Runtime home for a Local product delivery.

    macOS and Linux keep the Runtime inside the repository delivery tree exactly as
    before; nothing else is consulted there. Windows uses a short per-user root
    because native ``.pyd``/``.dll`` loading is bounded by MAX_PATH even with long
    paths enabled, and ``ALGOROVER_<PRODUCT>_RUNTIME_HOME`` may override that root so
    every Windows consumer agrees on the same explicit location.
    """
    if product not in PRODUCTS:
        raise ValueError(f"unknown product: {product}")
    if os.name != "nt":
        return delivery_root / ".installed-runtime"
    override = os.environ.get(f"ALGOROVER_{product.upper()}_RUNTIME_HOME")
    if override:
        return Path(override).expanduser().resolve()
    # One character longer than `.ar-local-live` and still inside the Windows
    # extension-module budget.
    return Path.home() / ".algorover-live"
