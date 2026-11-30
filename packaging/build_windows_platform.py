#!/usr/bin/env python3
"""Build the Windows Live platform artifact with automatic VERSION and backtest-core identity.

``platform`` remains fail-closed. This helper builds the locked
``vendor/algorover-backtest-core`` wheel when needed, then forwards explicit
``--backtest-core-*`` arguments to ``packaging/build_delivery.py``. The product
version is one ASCII SemVer line in ``packaging/live/VERSION``, not JSON;
the helper never passes a version flag so ``platform`` reads that file itself.
Optional ``--output`` is the parent of the existing
``live/<target>`` artifact layout. Windows staging still uses the short
``.build`` home.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
BUILD_DELIVERY = ROOT / "packaging" / "build_delivery.py"
PRODUCT = "live"


def _load_build_delivery():
    spec = importlib.util.spec_from_file_location("algorover_build_delivery", BUILD_DELIVERY)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {BUILD_DELIVERY}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def default_managed_python() -> Path | None:
    """Prefer a pristine CPython prefix, not a venv, matching the previous Windows build."""
    candidate = Path(sys.base_prefix) / "python.exe"
    if candidate.is_file():
        return candidate.resolve()
    return None


def dashboard_node_modules() -> Path:
    return ROOT / "apps" / "live-dashboard" / "node_modules"


def platform_artifact_output(parent: Path, target_id: str) -> Path:
    """Return the canonical ``<parent>/live/<target>`` artifact directory."""
    return parent / PRODUCT / target_id


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build the AlgoRover Live Windows platform artifact.",
    )
    parser.add_argument("--target-id")
    parser.add_argument("--managed-python", type=Path)
    parser.add_argument("--reuse-dashboard-deps", action="store_true")
    parser.add_argument("--no-reuse-dashboard-deps", action="store_true")
    parser.add_argument("--uv-cache", type=Path)
    parser.add_argument(
        "--output",
        type=Path,
        help="parent of the existing live/<target> artifact directory",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    if os.name != "nt":
        raise SystemExit("build_windows_platform.py only builds native Windows platform artifacts")
    args = parse_args(argv)
    if args.reuse_dashboard_deps and args.no_reuse_dashboard_deps:
        raise SystemExit("use only one of --reuse-dashboard-deps or --no-reuse-dashboard-deps")
    delivery = _load_build_delivery()
    target_id = args.target_id or delivery.current_target_id()
    if not str(target_id).startswith("windows-"):
        raise SystemExit(f"refusing non-Windows target {target_id}")
    managed = args.managed_python or default_managed_python()
    versions = {PRODUCT: delivery.product_version(PRODUCT)}
    wheel, digest, source_identity = delivery.resolve_local_backtest_core_wheel()
    print(
        json.dumps(
            {
                "target_id": target_id,
                "versions": versions,
                "backtest_core_wheel": str(wheel),
                "backtest_core_sha256": digest,
                "backtest_core_source_identity": source_identity,
                "managed_python": str(managed) if managed is not None else None,
            },
            sort_keys=True,
        ),
        flush=True,
    )
    command = [
        sys.executable,
        str(BUILD_DELIVERY),
        "platform",
        PRODUCT,
        str(target_id),
        "--backtest-core-wheel",
        str(wheel),
        "--backtest-core-sha256",
        digest,
        "--backtest-core-source-identity",
        source_identity,
    ]
    reuse = args.reuse_dashboard_deps or (
        not args.no_reuse_dashboard_deps and dashboard_node_modules().is_dir()
    )
    if reuse:
        command.append("--reuse-dashboard-deps")
    if managed is not None:
        command += ["--managed-python", str(managed)]
    if args.uv_cache is not None:
        command += ["--uv-cache", str(args.uv_cache)]
    if args.output is not None:
        command += ["--output", str(platform_artifact_output(args.output, str(target_id)))]
    print(json.dumps({"product": PRODUCT, "command": command}, sort_keys=True), flush=True)
    subprocess.run(command, cwd=ROOT, check=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
