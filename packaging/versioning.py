"""Live product version staging."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil


ROOT = Path(__file__).resolve().parents[1]
SEMVER = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
TEMPLATE_VERSION = "0.0.0"
BOOTSTRAP_MARKER = "__ALGOROVER_PRODUCT_VERSION__"
PRODUCTS = ("live",)


def require_product(product: str) -> str:
    if product not in PRODUCTS:
        raise ValueError(f"unknown AlgoRover product: {product}")
    return product


def product_version(product: str) -> str:
    product = require_product(product)
    path = ROOT / "packaging" / product / "VERSION"
    value = path.read_text(encoding="ascii").strip()
    if not SEMVER.fullmatch(value):
        raise ValueError(f"packaging/{product}/VERSION must contain one stable SemVer")
    return value


def semver_key(value: str) -> tuple[int, int, int]:
    """Order stable SemVer values; anything else is rejected."""
    if not SEMVER.fullmatch(value):
        raise ValueError(f"version must be one stable SemVer: {value}")
    major, minor, patch = (int(part) for part in value.split("."))
    return major, minor, patch


def stage_python_project(source: Path, destination: Path, version: str) -> Path:
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "dist", "build"))
    if source.name == "algorover-live":
        (destination / "src/algorover/VERSION").write_text(version + "\n", encoding="ascii")
    return destination


def stage_plugin(
    source: Path,
    destination: Path,
    *,
    product: str,
    version: str,
    channel_url: str,
    marketplace_origin: str | None,
    environment: str = "production",
    plugin_name: str | None = None,
    mcp_server: str | None = None,
    mcp_environment: dict[str, str] | None = None,
    display_suffix: str = "",
    runtime_bindings: list[dict[str, str]] | None = None,
) -> Path:
    require_product(product)
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    render_bootstrap(ROOT / "apps/algorover-bootstrap/bootstrap.mjs", destination / "bootstrap.mjs", version.split("+", 1)[0])
    # Each platform binds its own Runtime release; the plugin version only orders publications.
    bindings = sorted(
        ({key: str(binding[key]) for key in ("os", "arch", "release_version", "runtime_id")} for binding in runtime_bindings or []),
        key=lambda binding: (binding["os"], binding["arch"]),
    )
    _write_json(destination / "delivery.json", {
        "schema": "algorover-delivery-v1", "product": product, "environment": environment, "channel_url": channel_url,
        "product_version": version.split("+", 1)[0], "compatibility": "release",
        "runtime_bindings": bindings,
        "marketplace_origin": marketplace_origin,
    })
    for name in (".codex-plugin/plugin.json", ".claude-plugin/plugin.json"):
        path = destination / name
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["version"] = version
        if plugin_name is not None:
            manifest["name"] = plugin_name
        if path.name == "plugin.json" and path.parent.name == ".codex-plugin" and display_suffix:
            manifest["interface"]["displayName"] += display_suffix
        _write_json(path, manifest)
    if mcp_server is not None:
        mcp_path = destination / ".mcp.json"
        mcp = json.loads(mcp_path.read_text(encoding="utf-8"))
        current = next(iter(mcp["mcpServers"].values()))
        current["env"] = dict(sorted((mcp_environment or {}).items()))
        mcp["mcpServers"] = {mcp_server: current}
        _write_json(mcp_path, mcp)
    return destination


def stage_runtime_plugin(destination: Path, product: str, version: str) -> Path:
    """Render the plugin template a Runtime embeds; release carry-over compares against it."""
    production = json.loads((ROOT / "packaging" / "delivery-config.json").read_text(encoding="utf-8"))["environments"]["production"]
    return stage_plugin(
        ROOT / "plugins" / f"algorover-{product}",
        destination,
        product=product,
        version=version,
        channel_url=f"{production['base_url'].rstrip('/')}/{product}/channels/production.json",
        marketplace_origin=production["marketplace_origin"],
        environment="production",
        plugin_name="algorover",
        mcp_server=f"algorover-{product}",
        mcp_environment={"ALGOROVER_ENV": "production"},
    )


def render_bootstrap(source: Path, destination: Path, version: str) -> Path:
    text = source.read_text(encoding="utf-8")
    if text.count(BOOTSTRAP_MARKER) != 1:
        raise ValueError("Bootstrap product-version marker is missing or duplicated")
    destination.parent.mkdir(parents=True, exist_ok=True)
    # The public installer is one dependency-free file, including for old cached
    # launchers which know only its immutable URL. Source ownership stays modular.
    # Submodules are inlined in dependency order. Bindings that services uses must also be returned from the processes closure.
    sibling_imports = {"services": {"processes": "launcherKeepers"}}
    for module, names in (
        ("lifecycle", "LifecycleTransaction, readLifecycleState, writeLifecycleState, runLiveMaintenance, switchSelection, selectionCovers"),
        ("processes", "runtimeProcessesByRole, stopAuthorizedProcesses, runtimeExecutablesInUse, managedTradingProcesses"),
        ("services", "ServiceManager, capturedEnvironment, launcherPath, readServicesRecord, resolvedPlacement, writeLauncher, writeServicesRecord"),
    ):
        import_line = f'import {{ {names} }} from "./{module}.mjs";'
        if text.count(import_line) != 1:
            raise ValueError(f"Bootstrap {module} module binding differs")
        module_source = source.with_name(f"{module}.mjs").read_text(encoding="utf-8")
        for sibling, imported in sibling_imports.get(module, {}).items():
            sibling_line = f'import {{ {imported} }} from "./{sibling}.mjs";'
            if module_source.count(sibling_line) != 1:
                raise ValueError(f"Bootstrap {module} dependency binding differs: {sibling}")
            module_source = module_source.replace(sibling_line, "")
        # Keep each module's Node dependencies local to its closure. Depending on
        # coincidentally matching outer imports breaks after unused-import cleanup.
        dependencies: list[str] = []
        body: list[str] = []
        for line in module_source.splitlines():
            if line.startswith("import "):
                match = re.fullmatch(r'import \{ ([\w, ]+) \} from "(node:[\w/]+)";', line)
                if match is None:
                    raise ValueError(f"Bootstrap {module} dependency binding differs")
                binding = f"__algorover_{module}_dependency_{len(dependencies)}"
                dependencies.append(f'import * as {binding} from "{match[2]}";')
                body.append(f"const {{ {match[1]} }} = {binding};")
            else:
                body.append(line)
        # Only declarations lose ``export``; the launcher template writes shell ``export`` lines.
        module_source = re.sub(r"^export ", "", "\n".join(body), flags=re.MULTILINE)
        shared_names = [imports[module] for imports in sibling_imports.values() if module in imports]
        bindings = ", ".join([names, *shared_names])
        bundled = "\n".join(dependencies) + f"\nconst {{ {bindings} }} = (() => {{\n" + module_source + f"\nreturn {{ {bindings} }};\n}})();"
        text = text.replace(import_line, bundled)
    text = text.replace(BOOTSTRAP_MARKER, version)
    destination.write_text(text, encoding="utf-8")
    destination.chmod(0o755)
    return destination


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
