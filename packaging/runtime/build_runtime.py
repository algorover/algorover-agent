#!/usr/bin/env python3
"""Prepare a Runtime archive and the manifest payload that identifies it."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "apps" / "algorover-host" / "src"),
    str(ROOT / "python" / "algorover-core" / "src"),  # imported by the Host contracts
]

from algorover_core.contracts.runtime_manifest import (
    CapabilityAvailability,
    PythonRuntime,
    RuntimeComponent,
    RuntimeProfile,
    RuntimeTarget,
    to_dict,
)
from algorover_runtime_host.release import RuntimeArchiveBuilder


def _json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"), parse_constant=lambda item: (_ for _ in ()).throw(ValueError(item)))


def _build_input(value: object):
    if not isinstance(value, dict) or set(value) != {
        "release_version", "target", "python", "profiles", "components", "capabilities",
        "sbom_path", "operation_registry_digest", "executable_paths", "build_input_identity",
    }:
        raise ValueError("Runtime build spec fields differ")
    identity = value["build_input_identity"]
    if not isinstance(identity, dict) or set(identity) != {"backtest_core", "nautilus_vendor"}:
        raise ValueError("Runtime build input identity differs")
    capabilities = value["capabilities"]
    if not isinstance(capabilities, dict):
        raise ValueError("Runtime capabilities must be an object")
    from algorover_runtime_host.release import RuntimeBuildInput
    return RuntimeBuildInput(
        str(value["release_version"]),
        RuntimeTarget.from_dict(value["target"]),
        PythonRuntime.from_dict(value["python"]),
        tuple(RuntimeProfile(item) for item in value["profiles"]),
        tuple(RuntimeComponent.from_dict(item) for item in value["components"]),
        {name: CapabilityAvailability.from_dict(item) for name, item in capabilities.items()},
        str(value["sbom_path"]),
        str(value["operation_registry_digest"]),
        tuple(str(item) for item in value["executable_paths"]),
    )


def prepare(args) -> dict[str, object]:
    build = _build_input(_json(args.spec))
    prepared = RuntimeArchiveBuilder().prepare(args.source, args.archive, build)
    request = {
        "schema": "algorover-runtime-manifest-request-v1",
        "archive_path": str(prepared.archive_path),
        "payload": to_dict(prepared.payload),
    }
    args.request.parent.mkdir(parents=True, exist_ok=True)
    args.request.write_text(json.dumps(request, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    return request


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser("prepare")
    prepare_parser.add_argument("--source", type=Path, required=True)
    prepare_parser.add_argument("--spec", type=Path, required=True)
    prepare_parser.add_argument("--archive", type=Path, required=True)
    prepare_parser.add_argument("--request", type=Path, required=True)
    args = parser.parse_args(argv)
    request = prepare(args)
    from algorover_core.contracts.canonical import sha256_digest

    result = {
        "archive_path": request["archive_path"],
        "request_path": str(args.request),
        "runtime_id": sha256_digest(request["payload"]),
    }
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
