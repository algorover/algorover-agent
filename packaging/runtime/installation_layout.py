from __future__ import annotations

import hashlib
import io
from pathlib import Path
from typing import Any
import zipfile


ROOT = Path(__file__).resolve().parents[2]
RESOLVER_MODULE = "algorover_runtime_host/release/resolver.py"
RESOLVER_SOURCE = ROOT / "apps" / "algorover-host" / "src" / RESOLVER_MODULE
MAX_RESOLVER_BYTES = 128 * 1024


def validate_runtime_layout_owner(manifest: dict[str, Any], archive: Path) -> None:
    # The layout consumer must come from the current source; a plain version number and the archive digest cannot prove Bootstrap compatibility.
    entries = [
        entry for entry in manifest["payload"].get("files", [])
        if entry.get("path", "").endswith("/" + RESOLVER_MODULE)
    ]
    if len(entries) != 1 or entries[0].get("kind") != "file":
        raise SystemExit("Runtime layout resolver inventory is missing or ambiguous; rebuild the platform Runtime")
    entry = entries[0]
    with zipfile.ZipFile(archive) as bundle:
        members = [item for item in bundle.infolist() if item.filename == entry["path"]]
        if len(members) != 1 or members[0].is_dir() or members[0].file_size > MAX_RESOLVER_BYTES:
            raise SystemExit("Runtime layout resolver archive member is invalid")
        contents = bundle.read(members[0])
    if len(contents) != entry.get("size") or "sha256:" + hashlib.sha256(contents).hexdigest() != entry.get("sha256"):
        raise SystemExit("Runtime layout resolver differs from its manifest inventory")
    # The raw bytes first pass the digest check, then only cross-platform newline differences are allowed; code inside the archive is not executed.
    with io.TextIOWrapper(io.BytesIO(contents), encoding="utf-8", newline=None) as source:
        packaged_source = source.read()
    if packaged_source != RESOLVER_SOURCE.read_text(encoding="utf-8"):
        raise SystemExit("Runtime layout resolver is incompatible with the current Bootstrap; rebuild the platform Runtime from current sources")
