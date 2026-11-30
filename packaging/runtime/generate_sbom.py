#!/usr/bin/env python3
"""Generate a deterministic SPDX 2.3 package inventory from a staged Runtime Python."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import uuid
from urllib.parse import quote


SCRIPT = r'''
import hashlib, importlib.metadata as metadata, json, pathlib, sys
root=pathlib.Path(sys.prefix).resolve()
rows=[]
for dist in metadata.distributions():
    name=dist.metadata.get("Name")
    if name and dist.version:
        inventory=[]
        for relative in dist.files or ():
            path=pathlib.Path(dist.locate_file(relative)).resolve()
            if not path.is_file() or (path.parent != root and root not in path.parents):
                continue
            inventory.append((path.relative_to(root).as_posix(),hashlib.sha256(path.read_bytes()).hexdigest()))
        digest=hashlib.sha256(b"AlgoRover SPDX Installed Distribution V1\0")
        for path,value in sorted(inventory):
            encoded=path.encode("utf-8")
            digest.update(len(encoded).to_bytes(4,"big")+encoded+bytes.fromhex(value))
        license_value=dist.metadata.get("License-Expression") or "NOASSERTION"
        if "\n" in license_value or len(license_value)>256:
            license_value="NOASSERTION"
        rows.append({"name":name,"version":dist.version,"license":license_value,"inventory_sha256":digest.hexdigest()})
print(json.dumps(sorted(rows,key=lambda row:(row["name"].casefold(),row["version"])),separators=(",",":")))
'''


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--python", type=Path, required=True)
    parser.add_argument("--runtime-name", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    completed = subprocess.run([str(args.python), "-I", "-B", "-c", SCRIPT], check=True, text=True, stdout=subprocess.PIPE, timeout=60)
    packages = json.loads(completed.stdout)
    namespace = f"https://www.algorover.ai/sbom/runtime/{uuid.uuid5(uuid.NAMESPACE_URL, args.runtime_name)}"
    document = {
        "spdxVersion": "SPDX-2.3",
        "dataLicense": "CC0-1.0",
        "SPDXID": "SPDXRef-DOCUMENT",
        "name": args.runtime_name,
        "documentNamespace": namespace,
        "creationInfo": {"creators": ["Organization: AlgoRover"], "created": "1970-01-01T00:00:00Z"},
        "packages": [
            {
                "name": row["name"],
                "SPDXID": f"SPDXRef-Package-{index}",
                "versionInfo": row["version"],
                "downloadLocation": "NOASSERTION",
                "filesAnalyzed": False,
                "licenseConcluded": "NOASSERTION",
                "licenseDeclared": row["license"],
                "checksums": [
                    {"algorithm": "SHA256", "checksumValue": row["inventory_sha256"]}
                ],
                "externalRefs": [
                    {
                        "referenceCategory": "PACKAGE-MANAGER",
                        "referenceType": "purl",
                        "referenceLocator": f"pkg:pypi/{quote(row['name'].replace('_', '-').lower(), safe='.-')}@{quote(row['version'], safe='.-')}",
                    }
                ],
                "comment": "SHA256 covers the deterministic installed distribution file inventory in this Runtime prefix.",
            }
            for index, row in enumerate(packages, 1)
        ],
        "relationships": [
            {
                "spdxElementId": "SPDXRef-DOCUMENT",
                "relationshipType": "DESCRIBES",
                "relatedSpdxElement": f"SPDXRef-Package-{index}",
            }
            for index in range(1, len(packages) + 1)
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
