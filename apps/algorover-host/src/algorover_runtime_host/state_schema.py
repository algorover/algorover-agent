"""Runtime-owned state-format admission; product business data stays in place."""
import json
import os
from pathlib import Path
import tempfile

from algorover_core.contracts.errors import ContractError


def admit_state(root: Path, product: str) -> None:
    if product != "live" or root.is_symlink():
        raise ContractError("product_state_invalid", "Product state identity is invalid")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker = root / "runtime-state-format.json"
    expected = {"schema": "algorover-product-state-format-v1", "product": product, "version": 1}
    if marker.exists():
        if marker.is_symlink() or not marker.is_file() or marker.stat().st_size > 4096:
            raise ContractError("product_state_invalid", "Product state format marker is invalid")
        try:
            value = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ContractError("product_state_invalid", "Product state format marker is unreadable") from error
        if value != expected:
            raise ContractError("product_state_incompatible", "Product state requires a different Runtime format")
        return
    # Existing roots without a marker are the supported baseline; no account data moves.
    fd, name = tempfile.mkstemp(prefix=".state-format-", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(expected, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, marker)
    finally:
        Path(name).unlink(missing_ok=True)
