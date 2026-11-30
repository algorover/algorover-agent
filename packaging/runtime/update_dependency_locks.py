#!/usr/bin/env python3
"""Explicit maintainer command for reviewed per-target Runtime dependency locks."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import subprocess

from runtime_targets import python_minor, target_recipe


ROOT = Path(__file__).resolve().parents[2]
INPUTS = {"live": ROOT / "packaging" / "runtime" / "runtime-requirements-live.in"}
TARGETS = {
    "macos-arm64-cp312": "aarch64-apple-darwin",
    "macos-x86_64-cp312": "x86_64-apple-darwin",
    "windows-amd64-cp312": "x86_64-pc-windows-msvc",
    "linux-amd64-glibc235-cp312": "x86_64-manylinux_2_35",
    "linux-arm64-glibc235-cp312": "aarch64-manylinux_2_35",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--target-id", action="append")
    parser.add_argument("--python-version", help="optional exact patch version matching the selected target ABI")
    parser.add_argument("--product", choices=sorted(INPUTS), action="append")
    parser.add_argument("--uv", default="uv")
    parser.add_argument("--exclude-newer", required=True)
    args = parser.parse_args(argv)
    selected = args.target_id or sorted(TARGETS)
    products = args.product or sorted(INPUTS)
    for target_id in selected:
        target_recipe(target_id)
        if args.python_version and args.python_version.split(".")[:2] != python_minor(target_id).split("."):
            raise SystemExit("--python-version differs from target ABI")
    lock_root = ROOT / "packaging" / "runtime" / "locks"
    lock_root.mkdir(parents=True, exist_ok=True)
    authority_path = lock_root / "LOCKS.json"
    authority = json.loads(authority_path.read_text(encoding="utf-8")) if authority_path.is_file() else {
        "schema": "algorover-runtime-dependency-locks-v1", "products": {},
    }
    uv_version = subprocess.check_output([args.uv, "--version"], text=True).split()[1]
    for product in products:
        product_authority = authority["products"].setdefault(product, {"targets": {}})
        input_digest = _digest(INPUTS[product])
        if product_authority.get("input_sha256", input_digest) != input_digest:
            if not set(product_authority["targets"]).issubset(selected):
                raise SystemExit("changed dependency input requires regenerating every existing product target")
        product_authority.update(input_path=INPUTS[product].relative_to(ROOT).as_posix(), input_sha256=input_digest)
        (lock_root / product).mkdir(parents=True, exist_ok=True)
        for target_id in selected:
            version = args.python_version or python_minor(target_id)
            native_base = target_id.rsplit("-cp", 1)[0]
            python_platform = TARGETS[native_base + "-cp312"]
            output = lock_root / product / f"{target_id}.txt"
            subprocess.run(
                [
                    args.uv,
                    "pip",
                    "compile",
                    str(INPUTS[product]),
                    "--python-version",
                    version,
                    "--python-platform",
                    python_platform,
                    "--generate-hashes",
                    "--only-binary",
                    ":all:",
                    "--exclude-newer",
                    args.exclude_newer,
                    "--no-annotate",
                    "--custom-compile-command",
                    "python packaging/runtime/update_dependency_locks.py --product " + product + " --exclude-newer <reviewed-cutoff>",
                    "--output-file",
                    str(output),
                ],
                cwd=ROOT,
                check=True,
            )
            product_authority["targets"][target_id] = {
                "path": f"{product}/{target_id}.txt", "sha256": _digest(output),
                "python_version": version, "uv_version": uv_version, "exclude_newer": args.exclude_newer,
            }
    authority_path.write_text(
        json.dumps(authority, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    return 0


def _digest(path: Path) -> str:
    data = path.read_bytes().replace(b"\r\n", b"\n")
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


if __name__ == "__main__":
    raise SystemExit(main())
