"""Generate or verify committed JSON Schema and fixtures from Python contract owners."""

from __future__ import annotations

import argparse
import json
import pprint
from pathlib import Path
import sys

from algorover_core.contracts.canonical import pretty_json_bytes
from .meta_tools import meta_tool_schemas
from .operation import business_owner_parity_fixture, first_operation_registry, operation_registry_schema, to_dict as operation_dict
from algorover_core.contracts.runtime_manifest import runtime_manifest_schema, to_dict as runtime_dict
from .runtime_manifest_example import linux_example_manifest


def contract_artifacts() -> dict[str, bytes]:
    from algorover_runtime_host.plugin_staging.staging import plugin_delivery_schema
    server_export = json.loads((contracts_root() / "generated/server-mcp-owner-export-v1.json").read_text(encoding="utf-8"))
    server_discover_export = json.loads((contracts_root() / "generated/server-mcp-owner-export-v2.json").read_text(encoding="utf-8"))
    from algorover_core.contracts.canonical import sha256_digest
    from algorover_core.trading.export import protocol_description
    return {
        "trading/v1/trading-protocol.json": pretty_json_bytes(protocol_description()),
        "runtime/delivery-v1.schema.json": pretty_json_bytes(plugin_delivery_schema()),
        "runtime/v1/runtime-manifest-v1.schema.json": pretty_json_bytes(runtime_manifest_schema()),
        "mcp-operation/v1/algorover-mcp-operation-contract-v1.schema.json": pretty_json_bytes(operation_registry_schema()),
        "runtime/v1/examples/linux-example.json": pretty_json_bytes(runtime_dict(linux_example_manifest())),
        "mcp-operation/v1/examples/operation-inventory.json": pretty_json_bytes(operation_dict(first_operation_registry())),
        "mcp-operation/v1/examples/meta-tools.json": pretty_json_bytes(meta_tool_schemas()),
        "mcp-operation/v1/examples/business-owner-parity.json": pretty_json_bytes(
            business_owner_parity_fixture(sha256_digest(server_export), sha256_digest(server_discover_export))
        ),
    }


def contracts_root() -> Path:
    return Path(__file__).resolve().parents[5] / "contracts"


def generate(*, check: bool) -> None:
    root = contracts_root()
    mismatches: list[str] = []
    server_export = json.loads((root / "generated/server-mcp-owner-export-v1.json").read_text(encoding="utf-8"))
    server_discover_export = json.loads((root / "generated/server-mcp-owner-export-v2.json").read_text(encoding="utf-8"))
    modules = {
        "generated_server_owner.py": (
            '"""Generated from the Server-owned MCP V1 Zod schemas; do not edit."""\n\n'
            f"SERVER_MCP_OWNER_EXPORT = {pprint.pformat(server_export, sort_dicts=True, width=100)}\n"
        ).encode("utf-8"),
        "generated_server_discover_owner.py": (
            '"""Generated from the Server-owned discover V2 Zod schemas; do not edit."""\n\n'
            f"SERVER_MCP_DISCOVER_OWNER_EXPORT = {pprint.pformat(server_discover_export, sort_dicts=True, width=100)}\n"
        ).encode("utf-8"),
    }
    for module_name, module_bytes in modules.items():
        module_path = Path(__file__).with_name(module_name)
        if check:
            if not module_path.exists() or module_path.read_bytes() != module_bytes:
                raise RuntimeError(f"generated Server owner module is stale: {module_name}")
        else:
            module_path.write_bytes(module_bytes)
    # Import the just-generated package resource before building dependent registry fixtures.
    from importlib import invalidate_caches
    invalidate_caches()
    for relative, expected in contract_artifacts().items():
        path = root / relative
        if check:
            try:
                actual = path.read_bytes()
            except FileNotFoundError:
                mismatches.append(f"missing: {relative}")
            else:
                if actual != expected:
                    mismatches.append(f"changed: {relative}")
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(expected)
    if mismatches:
        raise RuntimeError("generated contracts are stale:\n" + "\n".join(mismatches))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    try:
        generate(check=args.check)
    except Exception as error:
        print(f"contract generation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
