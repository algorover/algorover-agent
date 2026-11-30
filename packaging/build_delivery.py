#!/usr/bin/env python3
"""Build and serve the functional AlgoRover plugin/Bootstrap/Runtime delivery tree."""

from __future__ import annotations

import argparse
import hashlib
from datetime import datetime, timezone
import errno
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from threading import Thread
import tomllib
from urllib.parse import urlsplit
from urllib.request import urlopen
import zipfile


ROOT = Path(__file__).resolve().parents[1]
BACKTEST_CORE_SUBMODULE = ROOT / "vendor" / "algorover-backtest-core"
BACKTEST_CORE_WHEEL_NAME = "algorover_backtest_core-0.1.0-py3-none-any.whl"


class LocalDeliveryRequestHandler(SimpleHTTPRequestHandler):
    """HTTP/1.1 handler for Node fetch during local delivery prewarm."""

    protocol_version = "HTTP/1.1"
BOOTSTRAP = ROOT / "apps" / "algorover-bootstrap" / "bootstrap.mjs"
DELIVERY_CONFIG = ROOT / "packaging" / "delivery-config.json"
# Import roots of the Host contracts and plugin staging (the contracts import algorover_core).
HOST_SOURCES = [str(ROOT / "apps" / "algorover-host" / "src"), str(ROOT / "python" / "algorover-core" / "src")]
# A cold start includes the lifecycle, diagnostics, search, onboarding, Dashboard and redeem code tools.
# Once the Runtime is ready, six model-visible Host tools are added.
COLD_RESOLVER_TOOLS = {"live": 12}
READY_RESOLVER_TOOLS = {"live": 18}
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "packaging" / "runtime"))
from runtime_targets import target_platform
from docker_build import docker_candidate, uses_docker
from installation_layout import validate_runtime_layout_owner
try:  # Works both as ``python packaging/build_delivery.py`` and as a module in tests.
    from delivery_io import atomic_copy, atomic_json, canonical, digest_bytes, digest_file, load_json
except ModuleNotFoundError:  # pragma: no cover - exercised by package imports
    from packaging.delivery_io import atomic_copy, atomic_json, canonical, digest_bytes, digest_file, load_json
try:
    from publication_git import commit_publication, require_publication_branches
except ModuleNotFoundError:
    from packaging.publication_git import commit_publication, require_publication_branches
try:
    import release_carry_over
except ModuleNotFoundError:
    from packaging import release_carry_over
try:
    from local_runtime_home import local_runtime_home
    from local_runtime_metadata import remove_local_runtime_metadata
    from platform_build_home import platform_build_root
except ModuleNotFoundError:  # pragma: no cover - exercised by package imports
    from packaging.local_runtime_home import local_runtime_home
    from packaging.local_runtime_metadata import remove_local_runtime_metadata
    from packaging.platform_build_home import platform_build_root
_VERSIONING_SPEC = importlib.util.spec_from_file_location(
    "algorover_packaging_versioning", ROOT / "packaging" / "versioning.py"
)
assert _VERSIONING_SPEC is not None and _VERSIONING_SPEC.loader is not None
_versioning = importlib.util.module_from_spec(_VERSIONING_SPEC)
_VERSIONING_SPEC.loader.exec_module(_versioning)
PRODUCTS = _versioning.PRODUCTS
TEMPLATE_VERSION = _versioning.TEMPLATE_VERSION
product_version = _versioning.product_version
render_bootstrap = _versioning.render_bootstrap
require_product = _versioning.require_product
stage_plugin = _versioning.stage_plugin
TARGET_IDS = {
    "macos-arm64-cp312": "macos-arm64",
    "macos-x86_64-cp312": "macos-amd64",
    "windows-amd64-cp312": "windows-amd64",
    "linux-amd64-glibc235-cp312": "linux-amd64",
    "linux-arm64-glibc235-cp312": "linux-arm64",
}
# Local marketplaces this repository registered with Codex before the product was removed.
# A registration whose delivery directory is gone is unregistered like a current one.
RETIRED_LOCAL_PRODUCTS = ("research",)
GITHUB_PLUGIN_REPOSITORIES = {
    "live": {
        "openai": "git@github.com:algorover/algorover-openai-live.git",
        "claude": "git@github.com:algorover/algorover-claude-live.git",
    },
}


def validate_version_authorities(product: str) -> str:
    require_product(product)
    try:
        version = product_version(product)
    except ValueError as error:
        raise SystemExit(str(error)) from error
    plugin = "algorover-live"
    root = ROOT / "plugins" / plugin
    for manifest in (".codex-plugin/plugin.json", ".claude-plugin/plugin.json"):
        if load_json(root / manifest).get("version") != TEMPLATE_VERSION:
            raise SystemExit(f"plugin template version must be {TEMPLATE_VERSION}: {plugin}/{manifest}")
    delivery = load_json(root / "delivery.json")
    if delivery.get("product_version") != TEMPLATE_VERSION or delivery.get("runtime_bindings") != [] or delivery.get("product") != product:
        raise SystemExit(f"plugin delivery must use the {product} template identity and version {TEMPLATE_VERSION}: {plugin}")
    bootstrap_source = BOOTSTRAP.read_text(encoding="utf-8")
    if bootstrap_source.count("__ALGOROVER_PRODUCT_VERSION__") != 1:
        raise SystemExit("Bootstrap product-version marker is invalid")
    return version


def local_plugin_version(base_version: str, cachebuster: str | None = None) -> str:
    """Return one Codex cache identity while preserving the semantic version prefix."""
    base = base_version.split("+", 1)[0]
    token = cachebuster or datetime.now(timezone.utc).strftime("local-%Y%m%d-%H%M%S")
    if not token or any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-" for character in token):
        raise SystemExit("--plugin-cachebuster contains unsupported characters")
    return f"{base}+codex.{token}"


def release_plugin_version(product: str, base_version: str) -> str:
    require_product(product)
    if "+" in base_version or _versioning.SEMVER.fullmatch(base_version) is None:
        raise SystemExit("release plugin version must be a stable SemVer")
    return base_version


def delivery_environment(name: str) -> dict[str, object]:
    config = load_json(DELIVERY_CONFIG)
    environments = config.get("environments")
    value = environments.get(name) if isinstance(environments, dict) else None
    if config.get("schema") != "algorover-delivery-config-v1" or not isinstance(value, dict):
        raise SystemExit(f"delivery environment is invalid: {name}")
    if name == "local" and (value.get("kind") != "local" or value.get("channel") != "local" or value.get("base_url") is not None or value.get("marketplace_origin") != "http://127.0.0.1:18080" or value.get("live_dashboard_port") != 19797 or value.get("r2") is not None or value.get("supported_runtime_targets") is not None):
        raise SystemExit("local delivery environment is invalid")
    if name == "local" and (value.get("strategy_source") != "repository" or value.get("strategy_selection") != "repository_incremental" or value.get("strategy_slugs") is not None or value.get("strategy_dataset_catalog") != ".local/catalog"):
        raise SystemExit("local strategy catalog configuration is invalid")
    if name == "production" and (value.get("kind") != "remote" or value.get("channel") != "production" or not str(value.get("base_url", "")).startswith("https://") or value.get("marketplace_origin") != "https://api.algorover.ai" or value.get("live_dashboard_port") != 9797 or not isinstance(value.get("r2"), dict) or not isinstance(value.get("supported_runtime_targets"), list) or not value["supported_runtime_targets"]):
        raise SystemExit("production delivery environment is invalid")
    if name == "production" and (value.get("strategy_source") != "remote_marketplace" or value.get("strategy_slugs") is not None or value.get("strategy_dataset_catalog") is not None):
        raise SystemExit("production strategy catalog configuration is invalid")
    return value


def delivery_product(product: str) -> dict[str, object]:
    require_product(product)
    config = load_json(DELIVERY_CONFIG)
    products = config.get("products")
    value = products.get(product) if isinstance(products, dict) else None
    if config.get("schema") != "algorover-delivery-config-v1" or not isinstance(value, dict):
        raise SystemExit(f"delivery product is invalid: {product}")
    if value.get("repository_prefix") != product or not isinstance(value.get("channel_port"), int):
        raise SystemExit(f"delivery product identity differs: {product}")
    return value


def local_input_fingerprint(product: str) -> str | None:
    """Hash local delivery inputs so an unchanged local build can be reused."""
    roots = [
        ROOT / "apps" / "algorover-host", ROOT / "apps" / "algorover-bootstrap",
        ROOT / "apps" / "mcp-app", ROOT / "apps" / "live-dashboard",
        ROOT / "apps" / "ui-kit", ROOT / "contracts",
        ROOT / "python" / "algorover-core", ROOT / "python" / "algorover-live",
        ROOT / "plugins" / "algorover-live",
        # packaging/ includes the third-party licence bundle (packaging/licenses).
        ROOT / "packaging", ROOT / "scripts" / "runtime", ROOT / "vendor" / "nautilus_trader",
    ]
    digest = hashlib.sha256()
    # Local plugin environment values contain checkout/runtime-home paths.
    digest.update(canonical([str(ROOT), str(local_runtime_home(product, ROOT / ".local" / "algorover-delivery" / product))]))
    for root in roots:
        if root.is_file():
            paths = [root]
        elif root.is_dir():
            paths = []
            for directory, directories, filenames in os.walk(root):
                directories[:] = sorted(set(directories) - {
                    ".local", "node_modules", "dist", "__pycache__", ".venv", "build", ".git", "ui_assets",
                })
                paths.extend(Path(directory) / name for name in sorted(filenames) if not name.endswith((".pyc", ".tsbuildinfo")))
        else:
            continue
        for path in paths:
            relative = path.relative_to(ROOT).as_posix()
            digest.update(canonical([relative, digest_file(path)]))
    core = ROOT / "vendor" / "algorover-backtest-core"
    status = subprocess.run(["git", "status", "--porcelain"], cwd=core, check=True, capture_output=True, text=True).stdout
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=core, check=True, capture_output=True, text=True).stdout.strip()
    if status.strip():
        return None
    digest.update(f"backtest-core:{head}:{status}".encode())
    digest.update(canonical({key: value for key, value in os.environ.items() if (
        key.startswith(("ALGOROVER_BACKTEST_CORE_", "VITE_")) or key in {"ALGOROVER_BUILD_TOOLS_LOCKED"}
    )}))
    for name in ("ALGOROVER_BACKTEST_CORE_WHEEL",):
        configured = os.environ.get(name)
        if configured:
            digest.update(canonical([name, digest_file(Path(configured).expanduser())]))
    for wheel in sorted((ROOT / "vendor" / "wheels").rglob("*.whl")):
        digest.update(canonical([wheel.relative_to(ROOT).as_posix(), digest_file(wheel)]))
    from ci_stage_runtime import npm_executable, uv_executable
    for command in (["node", "--version"], [npm_executable(), "--version"], [uv_executable(), "--version"]):
        result = subprocess.run(command, cwd=ROOT, check=True, capture_output=True, text=True)
        digest.update(canonical([command, result.stdout.strip()]))
    return digest.hexdigest()


def functional_manifest(source: dict[str, object], release_version: str) -> dict[str, object]:
    payload = source.get("payload")
    if not isinstance(payload, dict):
        raise SystemExit("Runtime manifest has no payload")
    payload = dict(payload)
    payload["release_version"] = release_version
    return {
        "runtime_id": digest_bytes(canonical(payload)),
        "payload": payload,
    }


def backtest_core_wheel_build_command(out_dir: Path) -> list[str]:
    """Prefer uv when present; otherwise use the current interpreter's build module."""
    uv = shutil.which("uv")
    if uv is not None:
        return [uv, "build", "--wheel", "--out-dir", str(out_dir)]
    return [sys.executable, "-m", "build", "--wheel", "--outdir", str(out_dir)]


def resolve_local_backtest_core_wheel() -> tuple[Path, str, str]:
    """Build the local backtest-core wheel from the pinned vendor submodule.

    Official platform/release builds must not call this function; only local falls back to it when
    no explicit reviewed input is given.
    A dirty submodule must fail: otherwise the git:<commit> identity cannot reproduce the current bytes.
    """
    source = BACKTEST_CORE_SUBMODULE
    if not (source / "pyproject.toml").is_file():
        raise SystemExit(
            "Local Runtime staging requires vendor/algorover-backtest-core "
            "(run: git submodule update --init --recursive)"
        )
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=source,
        check=True,
        capture_output=True,
        text=True,
    )
    if status.stdout.strip():
        raise SystemExit(
            "vendor/algorover-backtest-core has uncommitted changes; "
            "commit or discard them before ./build.sh local"
        )
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=source,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise SystemExit(f"invalid backtest-core submodule HEAD: {commit!r}")
    source_identity = f"git:{commit}"

    wheels_dir = ROOT / ".local" / "wheels"
    wheels_dir.mkdir(parents=True, exist_ok=True)
    wheel = wheels_dir / BACKTEST_CORE_WHEEL_NAME
    identity_path = wheels_dir / "algorover_backtest_core.source-identity"
    # The same submodule commit can reuse the wheel already built, avoiding a rebuild.
    if wheel.is_file() and identity_path.is_file() and identity_path.read_text(encoding="utf-8").strip() == source_identity:
        return wheel, digest_file(wheel), source_identity

    with tempfile.TemporaryDirectory(prefix="algorover-backtest-core-wheel-") as temporary:
        out_dir = Path(temporary)
        environment = os.environ.copy()
        environment.setdefault("UV_CACHE_DIR", str(ROOT / ".local" / "cache" / "algorover-runtime" / "uv"))
        subprocess.run(backtest_core_wheel_build_command(out_dir), cwd=source, env=environment, check=True)
        built = sorted(out_dir.glob("algorover_backtest_core-*.whl"))
        if len(built) != 1:
            raise SystemExit(f"expected one backtest-core wheel under {out_dir}, found {len(built)}")
        atomic_copy(built[0], wheel)
    identity_path.write_text(source_identity + "\n", encoding="utf-8")
    return wheel, digest_file(wheel), source_identity


def resolve_platform_backtest_core_wheel() -> tuple[Path, str, str]:
    """Prepare the wheel from the exact core commit pinned by this product checkout."""
    gitlink = subprocess.run(
        ["git", "ls-tree", "HEAD", "--", "vendor/algorover-backtest-core"],
        cwd=ROOT, check=True, capture_output=True, text=True,
    ).stdout.strip()
    match = re.fullmatch(
        r"160000 commit ([0-9a-f]{40})\tvendor/algorover-backtest-core", gitlink,
    )
    if match is None:
        raise SystemExit("product checkout has no pinned backtest-core gitlink")
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=BACKTEST_CORE_SUBMODULE,
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    if head != match.group(1):
        raise SystemExit(
            "backtest-core submodule HEAD differs from product gitlink "
            f"{match.group(1)} (run: git submodule update --init --checkout)"
        )
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=BACKTEST_CORE_SUBMODULE,
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    if status:
        raise SystemExit("backtest-core submodule has uncommitted changes")
    cached = ROOT / ".local" / "wheels" / head / BACKTEST_CORE_WHEEL_NAME
    cached_identity = cached.parent / "source-identity"
    source_identity = f"git:{head}"
    if (
        cached.is_file() and not cached.is_symlink()
        and cached_identity.is_file() and not cached_identity.is_symlink()
        and cached_identity.read_text(encoding="utf-8").strip() == source_identity
    ):
        return cached, digest_file(cached), source_identity
    return resolve_local_backtest_core_wheel()


def candidate_from_build(args: argparse.Namespace, build_root: Path) -> tuple[dict[str, object], Path]:
    if build_root.is_symlink():
        raise SystemExit(f"Runtime build directory must not be a symlink: {build_root}")
    build_root.mkdir(parents=True, exist_ok=True)
    attempt = Path(tempfile.mkdtemp(prefix=f"{args.target_id}-{args.version}-", dir=build_root))
    candidate = attempt / "candidate"
    # Reuse pristine build inputs, never a same-version Runtime whose source may
    # have changed. A new candidate must contain the current product sources.
    command = [
        sys.executable,
        str(ROOT / "packaging" / "runtime" / "ci_stage_runtime.py"),
        "--product", args.product,
        "--target-id", args.target_id,
        "--release-version", args.version,
        "--output", str(candidate),
    ]
    wheel = getattr(args, "backtest_core_wheel", None)
    digest = getattr(args, "backtest_core_sha256", None)
    source_identity = getattr(args, "backtest_core_source_identity", None)
    if wheel is None and getattr(args, "plugin_mode", None) == "local":
        configured = os.environ.get("ALGOROVER_BACKTEST_CORE_WHEEL", "").strip()
        if configured:
            wheel = Path(configured)
            digest = digest or os.environ.get("ALGOROVER_BACKTEST_CORE_SHA256")
            source_identity = source_identity or os.environ.get("ALGOROVER_BACKTEST_CORE_SOURCE_IDENTITY")
        else:
            # local builds from the submodule automatically by default; an explicit env/argument still takes precedence, for CI and reviewed reuse.
            wheel, digest, source_identity = resolve_local_backtest_core_wheel()
    if wheel is None or not source_identity:
        raise SystemExit("Runtime staging requires explicit backtest core wheel and source identity")
    command += ["--backtest-core-wheel", str(Path(wheel).expanduser()), "--backtest-core-source-identity", str(source_identity)]
    if digest:
        command += ["--backtest-core-sha256", str(digest)]
    if args.managed_python is not None:
        command += ["--managed-python", str(args.managed_python.resolve())]
    if args.reuse_dashboard_deps:
        command.append("--reuse-dashboard-deps")
    environment = dict(os.environ)
    cache_root = ROOT / ".local" / "cache" / "algorover-runtime"
    environment["ALGOROVER_RUNTIME_CACHE"] = str(cache_root)
    environment["UV_CACHE_DIR"] = str((args.uv_cache or cache_root / "uv").resolve())
    environment.setdefault("NPM_CONFIG_CACHE", str((cache_root / "npm").resolve()))
    try:
        subprocess.run(command, cwd=ROOT, env=environment, check=True)
        request = load_json(candidate / "manifest-request.json")
        payload = request.get("payload")
        archive_path = Path(str(request.get("archive_path")))
        if not isinstance(payload, dict) or not archive_path.is_file():
            raise SystemExit("Runtime candidate did not produce payload/archive")
        return functional_manifest({"payload": payload}, args.version), archive_path
    except BaseException:
        shutil.rmtree(attempt, ignore_errors=True)
        raise


def candidate_from_files(args: argparse.Namespace) -> tuple[dict[str, object], Path]:
    if args.manifest is None or args.archive is None:
        raise SystemExit("--manifest and --archive must be provided together")
    archive = args.archive.resolve(strict=True)
    return functional_manifest(load_json(args.manifest.resolve(strict=True)), args.version), archive


def write_marketplace(
    output: Path,
    channel_url: str,
    cachebuster: str | None,
    marketplace_name: str,
    expected_version: str,
    product: str,
    marketplace_origin: str | None,
    plugin_mode: str = "local",
    runtime_bindings: list[dict[str, str]] | None = None,
) -> list[dict[str, object]]:
    marketplace = output / "marketplace"
    plugins_root = marketplace / "plugins"
    artifacts = output / "plugin-artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    sys.path[:0] = HOST_SOURCES
    from algorover_core.contracts.runtime_manifest import RuntimeProfile
    from algorover_runtime_host.plugin_staging import PluginArchiveBuilder

    environment_name = "local" if plugin_mode == "local" else "production"
    environment = delivery_environment(environment_name)
    product_config = delivery_product(product)
    plugin_name = str(product_config[f"{environment_name}_plugin"])
    mcp_server = str(product_config[f"{environment_name}_mcp_server"])
    mcp_environment: dict[str, str] = {"ALGOROVER_ENV": environment_name}
    if environment_name == "local":
        runtime_home = local_runtime_home(product, output)
        state_home = ROOT / ".local" / "algorover" / "local" / "state"
        mcp_environment.update({
            "ALGOROVER_PLUGIN_STATE_ROOT": str(runtime_home / "plugins"),
            "ALGOROVER_LIVE_STATE_ROOT": str(state_home / "live"),
            "ALGOROVER_LIVE_DASHBOARD_PORT": str(environment["live_dashboard_port"]),
            "ALGOROVER_MARKETPLACE_ORIGIN": str(environment["marketplace_origin"]),
        })
    profile = RuntimeProfile(product)
    directory = str(product_config["template"])
    for stale_archive in artifacts.glob(f"{directory}-*.zip"):
        stale_archive.unlink()
    source = ROOT / "plugins" / directory
    plugin_version = local_plugin_version(expected_version, cachebuster) if plugin_mode == "local" else release_plugin_version(product, expected_version)
    target = plugins_root / directory
    if target.exists():
        shutil.rmtree(target)
    stage_plugin(
        source, target, product=product, version=plugin_version, channel_url=channel_url,
        marketplace_origin=marketplace_origin, environment=environment_name,
        plugin_name=plugin_name, mcp_server=mcp_server, mcp_environment=mcp_environment,
        display_suffix=str(environment["display_suffix"]),
        runtime_bindings=runtime_bindings,
    )
    archive = artifacts / f"{directory}-{plugin_version}.zip"
    result = PluginArchiveBuilder().build(target, archive, profile, version=plugin_version)
    reports: list[dict[str, object]] = [{"profile": profile.value, "version": plugin_version, "archive": str(archive), "sha256": result.archive_sha256, "size": result.archive_size}]
    atomic_json(
        marketplace / ".agents" / "plugins" / "marketplace.json",
        {
            "name": marketplace_name,
            "interface": {"displayName": "AlgoRover Development"},
            "plugins": [{"name": plugin_name, "source": {"source": "local", "path": f"./plugins/{directory}"}, "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"}, "category": "Productivity"}],
        },
    )
    return reports


def build(args: argparse.Namespace) -> int:
    packaged_version = validate_version_authorities(args.product)
    if getattr(args, "plugin_mode", "local") == "release":
        if not isinstance(args.version, str) or _versioning.SEMVER.fullmatch(args.version) is None:
            raise SystemExit("release version must be a stable SemVer")
        expected_version = args.version
    else:
        expected_version = packaged_version
        if args.version != expected_version:
            raise SystemExit(f"--version must match packaging/{args.product}/VERSION {expected_version}")
    if getattr(args, "plugin_mode", "local") == "release" and args.plugin_cachebuster is not None:
        raise SystemExit("release plugin mode does not accept a cachebuster")
    output = args.output.resolve()
    if (args.manifest is None) != (args.archive is None):
        raise SystemExit("--manifest and --archive must be provided together")
    if args.manifest:
        manifest, source_archive = candidate_from_files(args)
    else:
        manifest, source_archive = candidate_from_build(args, platform_build_root(args.product, output, ROOT))
    payload = manifest["payload"]
    assert isinstance(payload, dict)
    if payload.get("profiles") != [args.product]:
        raise SystemExit(f"Runtime manifest must contain only the {args.product} profile")
    target = payload.get("target")
    if not isinstance(target, dict):
        raise SystemExit("Runtime target is missing")
    expected_archive_size = payload.get("archive_size")
    expected_archive_digest = payload.get("archive_sha256")
    archive_bytes_digest = digest_bytes(source_archive.read_bytes())
    if source_archive.stat().st_size != expected_archive_size or archive_bytes_digest != expected_archive_digest:
        raise SystemExit("Runtime archive differs from manifest payload")
    validate_runtime_layout_owner(manifest, source_archive)
    target_name = f"{target['os']}-{target['arch']}"
    if target_platform(args.target_id) != target_name or payload["python"]["abi"] != args.target_id.rsplit("-", 1)[1]:
        raise SystemExit("--target-id differs from Runtime manifest")
    repository = output / "repository" / args.product
    release = repository / "releases" / args.version / target_name
    release.mkdir(parents=True, exist_ok=True)
    archive = release / "runtime.zip"
    manifest_path = release / "RUNTIME.json"
    manifest_bytes = canonical(manifest) + b"\n"
    if archive.exists() or manifest_path.exists():
        identical = (
            archive.is_file()
            and manifest_path.is_file()
            and digest_bytes(archive.read_bytes()) == archive_bytes_digest
            and manifest_path.read_bytes() == manifest_bytes
        )
        if not identical:
            if getattr(args, "plugin_mode", "local") != "local":
                raise SystemExit(f"immutable release already exists with different bytes: {release}")
            atomic_copy(source_archive, archive)
            atomic_json(manifest_path, manifest)
    else:
        if source_archive.resolve() != archive.resolve():
            atomic_copy(source_archive, archive)
        atomic_json(manifest_path, manifest)
    bootstrap_path = repository / "bootstrap" / args.version / "bootstrap.mjs"
    bootstrap_path.parent.mkdir(parents=True, exist_ok=True)
    render_bootstrap(BOOTSTRAP, bootstrap_path, expected_version)
    bootstrap_bytes = bootstrap_path.read_bytes()
    base_url = args.base_url.rstrip("/")
    channel_url = f"{base_url}/{args.product}/channels/{args.channel}.json"
    target_entry = {
        "os": target["os"], "arch": target["arch"],
        "runtime_id": manifest["runtime_id"], "release_version": args.version,
        "manifest_url": f"{base_url}/{args.product}/releases/{args.version}/{target_name}/RUNTIME.json",
        "archive_url": f"{base_url}/{args.product}/releases/{args.version}/{target_name}/runtime.zip",
        "archive_size": archive.stat().st_size, "archive_sha256": archive_bytes_digest,
    }
    channel_path = repository / "channels" / f"{args.channel}.json"
    carried_targets = [dict(item) for item in getattr(args, "carried_targets", [])]
    replaced = {(target["os"], target["arch"]), *((item["os"], item["arch"]) for item in carried_targets)}
    existing_targets: list[dict[str, object]] = []
    if channel_path.is_file():
        old = load_json(channel_path)
        if isinstance(old.get("targets"), list):
            existing_targets = [item for item in old["targets"] if isinstance(item, dict) and item.get("release_version") == args.version and (item.get("os"), item.get("arch")) not in replaced]
    channel = {
        "schema": "algorover-channel-v1",
        "product": args.product,
        "channel": args.channel,
        "bootstrap": {"version": expected_version, "url": f"{base_url}/{args.product}/bootstrap/{args.version}/bootstrap.mjs", "size": len(bootstrap_bytes), "sha256": digest_bytes(bootstrap_bytes)},
        "targets": sorted([*existing_targets, *carried_targets, target_entry], key=lambda item: (str(item["os"]), str(item["arch"]))),
    }
    atomic_json(channel_path, channel)
    plugins = write_marketplace(output, channel_url, args.plugin_cachebuster, args.marketplace_name, expected_version, args.product, args.marketplace_origin, getattr(args, "plugin_mode", "local"), runtime_bindings=runtime_bindings(channel))
    environment_name = "local" if getattr(args, "plugin_mode", "local") == "local" else "production"
    report = {"schema": "algorover-functional-delivery-report-v1", "environment": environment_name, "product": args.product, "output": str(output), "channel_url": channel_url, "runtime_id": manifest["runtime_id"], "release_version": args.version, "marketplace_name": args.marketplace_name, "target": target_name, "plugins": plugins}
    atomic_json(output / "build-report.json", report)
    atomic_json(output / "deployment.json", {
        "schema": "algorover-static-deployment-v1",
        "environment": environment_name,
        "product": args.product,
        "base_url": base_url,
        "channel": args.channel,
        "channel_path": f"{args.product}/channels/{args.channel}.json",
        "marketplace_name": args.marketplace_name,
        "plugin_mode": getattr(args, "plugin_mode", "local"),
        "upload_order": [f"{args.product}/bootstrap/{args.version}/", f"{args.product}/releases/{args.version}/", f"{args.product}/channels/{args.channel}.json"],
        "install_requires_prewarm": True,
        "release_cache_control": "public,max-age=31536000,immutable",
        "channel_cache_control": "no-cache",
    })
    print(json.dumps(report, sort_keys=True, separators=(",", ":")))
    return 0


def runtime_bindings(channel: dict[str, object]) -> list[dict[str, str]]:
    targets = channel.get("targets")
    assert isinstance(targets, list)
    return [{"os": str(item["os"]), "arch": str(item["arch"]), "release_version": str(item["release_version"]), "runtime_id": str(item["runtime_id"])} for item in targets]


def supported_runtime_platforms(environment: dict[str, object]) -> dict[str, str]:
    configured = [str(item) for item in environment["supported_runtime_targets"] or []]  # type: ignore[union-attr]
    platforms = {target_platform(item): item for item in configured}
    if len(platforms) != len(configured):
        raise SystemExit("supported_runtime_targets repeats a platform")
    return platforms


def serve(args: argparse.Namespace) -> int:
    root = args.root.resolve(strict=True)
    handler = lambda *values, **kwargs: LocalDeliveryRequestHandler(*values, directory=str(root), **kwargs)
    server = ThreadingHTTPServer((args.host, args.port), handler)
    print(json.dumps({"schema": "algorover-delivery-server-v1", "url": f"http://{args.host}:{server.server_port}", "root": str(root)}, sort_keys=True), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def _windows_createprocess_image(path: str) -> bool:
    """CreateProcess can only start a PE. Shell scripts and WindowsApps app execution aliases return WinError 193."""
    candidate = Path(path)
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        alias_root = os.path.normcase(str(Path(local_app_data) / "Microsoft" / "WindowsApps"))
        try:
            if os.path.commonpath((alias_root, os.path.normcase(str(candidate)))) == alias_root:
                return False
        except ValueError:
            pass
    try:
        with candidate.open("rb") as handle:
            return handle.read(2) == b"MZ"
    except OSError:
        return False


def codex_executable() -> str:
    configured = os.environ.get("ALGOROVER_CODEX_BIN", "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            raise SystemExit(f"ALGOROVER_CODEX_BIN is not an executable file: {candidate}")
        return str(candidate)
    found = shutil.which("codex")
    # Git Bash may put an extensionless shell script first on PATH. shutil.which picks it and
    # CreateProcess then fails with WinError 193, so Windows accepts only a real PE.
    if found is not None and (os.name != "nt" or _windows_createprocess_image(found)):
        return found
    # Codex Desktop registers an App Execution Alias, but a process launched
    # from a stale cmd.exe may not receive the refreshed PATH. Its CLI is kept
    # in a versioned per-user directory; discover the newest real CLI there.
    if os.name == "nt":
        cli_root = Path(os.environ.get("LOCALAPPDATA", "")) / "OpenAI" / "Codex" / "bin"
        candidates = sorted(
            (path for directory in cli_root.glob("*") for path in directory.glob("codex.exe") if path.is_file()),
            key=lambda path: path.stat().st_mtime_ns,
            reverse=True,
        )
        if candidates:
            return str(candidates[0])
    managed_root = os.environ.get("CODEX_MANAGED_PACKAGE_ROOT", "").strip()
    if managed_root:
        candidate = Path(managed_root).expanduser().parent / ".bin" / "codex"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    if sys.platform == "darwin":
        # After a ChatGPT update, the PATH of an already open terminal may still lack the CLI entry inside the app.
        for applications in (Path("/Applications"), Path.home() / "Applications"):
            candidate = applications / "ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    raise SystemExit(
        "Codex CLI was not found. Put `codex` on PATH or set "
        "ALGOROVER_CODEX_BIN to its executable path before running `./build.sh local`."
    )


def run_codex(arguments: list[str], *, allow_failure: bool = False) -> dict[str, object] | None:
    completed = subprocess.run(
        [codex_executable(), "plugin", *arguments, "--json"],
        cwd=ROOT,
        text=True,
        encoding="utf-8",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if completed.returncode != 0:
        if allow_failure:
            return None
        raise SystemExit(completed.stderr.strip() or completed.stdout.strip() or f"codex plugin {' '.join(arguments)} failed")
    try:
        value = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise SystemExit(f"codex plugin {' '.join(arguments)} returned invalid JSON") from error
    if not isinstance(value, dict):
        raise SystemExit(f"codex plugin {' '.join(arguments)} returned an invalid result")
    return value


def repair_stale_local_marketplaces() -> None:
    """Remove only missing repository-local sources before Codex loads all markets."""
    config = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "config.toml"
    if config.is_symlink():
        raise SystemExit("Codex configuration must not be a symbolic link")
    if not config.exists():
        return
    original = config.read_bytes()
    marketplaces = tomllib.loads(original.decode("utf-8")).get("marketplaces", {})
    if not isinstance(marketplaces, dict):
        raise SystemExit("Codex marketplace configuration is invalid")
    stale: list[str] = []
    for product in (*PRODUCTS, *RETIRED_LOCAL_PRODUCTS):
        name = f"algorover-local-{product}"
        entry = marketplaces.get(name)
        if not isinstance(entry, dict) or entry.get("source_type") != "local":
            continue
        source = entry.get("source")
        if not isinstance(source, str):
            continue
        root = Path(source).expanduser()
        if not root.is_absolute() or root.parts[-4:] != (".local", "algorover-delivery", product, "marketplace") or root.is_symlink():
            continue
        try:
            root.stat()
        except FileNotFoundError:
            stale.append(name)
    if not stale:
        return
    with tempfile.NamedTemporaryFile(prefix="config.algorover-backup-", suffix=".toml", dir=config.parent, delete=False) as saved:
        saved.write(original)
        backup = saved.name
    if config.read_bytes() != original:
        raise SystemExit(f"Codex configuration changed during migration; retry. Backup: {backup}")
    print(f"Removing missing AlgoRover Local marketplace registrations: {', '.join(stale)}; config backup: {backup}", file=sys.stderr, flush=True)
    for name in stale:
        run_codex(["marketplace", "remove", name])


def ensure_marketplace_registration(name: str, marketplace: Path) -> dict[str, object]:
    marketplace = (marketplace if marketplace.is_absolute() else ROOT / marketplace).resolve()
    if name in {f"algorover-local-{product}" for product in PRODUCTS}:
        repair_stale_local_marketplaces()
    listed = run_codex(["marketplace", "list"])
    configured = listed.get("marketplaces") if isinstance(listed, dict) else None
    if not isinstance(configured, list):
        raise SystemExit("Codex returned an invalid Marketplace list")
    for item in configured:
        if not isinstance(item, dict) or item.get("name") != name:
            continue
        registered_root = item.get("root")
        if not isinstance(registered_root, str) or Path(registered_root).resolve() != marketplace.resolve():
            raise SystemExit(f"Marketplace {name} is already registered from another root")
        return {"alreadyConfigured": True, "name": name, "root": str(marketplace.resolve())}
    # Make the local source unambiguous to Codex (bare .local/... is rejected).
    # run_codex fixes cwd=ROOT; Codex itself still persists an absolute source.
    source = "./" + Path(os.path.relpath(marketplace, ROOT)).as_posix()
    added = run_codex(["marketplace", "add", source])
    if added is None:
        raise SystemExit(f"Codex did not register Marketplace {name}")
    return added


def check_codex_plugins(*, migrate: bool = False, config: Path | None = None) -> dict[str, object]:
    """Retire known dev entries without removing caches used by existing tasks."""
    config = config if config is not None else Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "config.toml"
    if config.is_symlink():
        raise SystemExit("Codex configuration must not be a symbolic link")
    original = config.read_bytes() if config.exists() else b""
    value = tomllib.loads(original.decode("utf-8"))
    plugins = value.get("plugins", {})
    if not isinstance(plugins, dict) or any(not isinstance(item, dict) for item in plugins.values()):
        raise SystemExit("Codex plugin configuration is invalid")
    # Exact keys only. The hosted Research plugin from another repository is also named
    # `algorover-research`; nothing is retired by that bare name.
    retired = {
        "algorover@algorover-live-dev", "algorover-research@algorover-research-dev",
        "algorover@algorover-dev", "algorover-research@algorover-dev",
        "algorover-research-local@algorover-local-research",
    }
    names = {"algorover", "algorover-local"}
    enabled = [key for key, item in plugins.items() if item.get("enabled", True) is not False]
    legacy = sorted(retired.intersection(enabled))
    for name in sorted(names):
        sources = sorted(key for key in enabled if key.split("@", 1)[0] == name and key not in retired)
        if len(sources) > 1:
            raise SystemExit(f"Conflicting enabled AlgoRover plugins: {', '.join(sources)}; choose one source")
    if legacy and not migrate:
        raise SystemExit(f"Retired AlgoRover plugins remain enabled: {', '.join(legacy)}; run check-plugins --migrate")
    backup: str | None = None
    if legacy:
        updated = original.decode("utf-8")
        for key in legacy:
            # Only edit explicit plugin tables; refuse unfamiliar TOML layouts instead of
            # rewriting unrelated settings or guessing where a nested enabled key belongs.
            section = re.compile(r'(?m)^\[plugins\.(?:"' + re.escape(key) + r'"|\x27' + re.escape(key) + r'\x27)\][ \t]*(?:#[^\r\n]*)?\r?\n(?P<body>(?:(?!^\[)[\s\S])*)')
            match = section.search(updated)
            if match is None:
                raise SystemExit(f"Unsupported Codex configuration layout for {key}; disable this exact plugin in settings")
            body = match.group("body")
            replacement, count = re.subn(r'(?m)^(enabled[ \t]*=[ \t]*)true\b', r'\g<1>false', body)
            if count == 0:
                newline = "\r\n" if "\r\n" in updated else "\n"
                replacement = "enabled = false" + newline + body
            updated = updated[:match.start("body")] + replacement + updated[match.end("body"):]
            plugins[key]["enabled"] = False
        if tomllib.loads(updated) != value:
            raise SystemExit("Codex migration changed unrelated configuration; refusing write")
        with tempfile.NamedTemporaryFile(prefix="config.algorover-backup-", suffix=".toml", dir=config.parent, delete=False) as saved:
            saved.write(original)
            backup = saved.name
        temporary: str | None = None
        try:
            with tempfile.NamedTemporaryFile(prefix=".config.algorover-", dir=config.parent, delete=False) as staged:
                temporary = staged.name
                staged.write(updated.encode("utf-8"))
            if config.read_bytes() != original:
                raise SystemExit("Codex configuration changed during migration; retry")
            os.replace(temporary, config)
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)
        check_codex_plugins(config=config)
    return {"valid": True, "disabled_plugins": legacy, "backup": backup, "session_action": "reload_or_new_task" if legacy else None}


def validate_installed_plugin(installed: Path, staged: Path, version: str) -> None:
    manifest = load_json(staged / ".codex-plugin" / "plugin.json")
    if version != manifest.get("version"):
        raise SystemExit("Installed plugin version differs from staged plugin")
    for source in staged.rglob("*"):
        if not source.is_file():
            continue
        relative = source.relative_to(staged)
        target = installed / relative
        if target.is_symlink() or not target.is_file() or target.read_bytes() != source.read_bytes():
            raise SystemExit(f"Installed plugin differs from staged plugin: {relative}")


def prewarm_plugin(
    installed_path: Path,
    profile: str,
    *,
    plugin_state_root: Path | None = None,
    environment_overrides: dict[str, str] | None = None,
    expected_tools: int | None = None,
) -> dict[str, object]:
    if expected_tools is None:
        expected_tools = READY_RESOLVER_TOOLS[profile]
    resolver = installed_path / "resolver.mjs"
    if not resolver.is_file():
        raise SystemExit(f"installed resolver is missing: {resolver}")
    requests = "\n".join((
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}, separators=(",", ":")),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, separators=(",", ":")),
        "",
    ))
    environment = dict(os.environ)
    environment.update(environment_overrides or {})
    if plugin_state_root is not None:
        environment["ALGOROVER_PLUGIN_STATE_ROOT"] = str(plugin_state_root)
    completed = subprocess.run(
        [shutil.which("node") or "node", str(resolver), profile],
        input=requests,
        text=True,
        encoding="utf-8",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=240,
        env=environment,
        check=False,
    )
    if completed.returncode != 0:
        raise SystemExit(completed.stderr.strip() or f"{profile} resolver prewarm failed")
    try:
        responses = [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]
    except json.JSONDecodeError as error:
        raise SystemExit(f"{profile} resolver returned invalid MCP JSON") from error
    runtime_id = responses[0].get("result", {}).get("serverInfo", {}).get("runtimeId") if responses else None
    if len(responses) != 2 or (expected_tools != COLD_RESOLVER_TOOLS[profile] and runtime_id is None):
        raise SystemExit(f"{profile} resolver did not initialize")
    tools = responses[1].get("result", {}).get("tools")
    if not isinstance(tools, list) or len(tools) != expected_tools:
        raise SystemExit(f"{profile} resolver exposed {len(tools) if isinstance(tools, list) else 'invalid'} tools instead of {expected_tools}")
    return {"profile": profile, "runtime_id": runtime_id, "tools": len(tools)}


def channel_port_unavailable(error: OSError) -> bool:
    """Return whether binding failed because another listener owns the port.

    A Windows process that listens with exclusive address use rejects the second
    bind with WSAEACCES (WinError 10013). That is the same conflict as EADDRINUSE.
    """
    if error.errno == errno.EADDRINUSE:
        return True
    return getattr(error, "winerror", None) in {10013, 10048}


def stop_local_runtime(*, force: bool) -> None:
    """Ask the previous local runtime to exit before a blocked switch is retried."""
    command = [sys.executable, str(ROOT / "scripts" / "dev" / "stop_local_runtime.py")]
    if force:
        command.append("--force")
    print("Local runtime switch is waiting on the previous process; stopping it.", flush=True)
    completed = subprocess.run(command, check=False)
    if completed.returncode != 0:
        raise SystemExit("Could not stop the previous local runtime")


def install_local(args: argparse.Namespace) -> int:
    root = args.root.resolve(strict=True)
    repository = root / "repository"
    marketplace = root / "marketplace"
    marketplace_file = marketplace / ".agents" / "plugins" / "marketplace.json"
    build_report = load_json(root / "build-report.json")
    product = str(build_report.get("product"))
    product_config = delivery_product(product)
    profile = product
    plugin = str(product_config["local_plugin"])
    marketplace_value = load_json(marketplace_file)
    marketplace_name = marketplace_value.get("name")
    if not isinstance(marketplace_name, str) or marketplace_name != build_report.get("marketplace_name"):
        raise SystemExit("Marketplace identity differs from build report")
    channel_url = build_report.get("channel_url")
    if not isinstance(channel_url, str):
        raise SystemExit("build report has no channel URL")
    parsed = urlsplit(channel_url)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.port is None:
        raise SystemExit("install-local requires a 127.0.0.1 HTTP channel")
    handler = lambda *values, **kwargs: LocalDeliveryRequestHandler(*values, directory=str(repository), **kwargs)
    server: ThreadingHTTPServer | None = None
    thread: Thread | None = None
    try:
        server = ThreadingHTTPServer(("127.0.0.1", parsed.port), handler)
    except OSError as error:
        if not channel_port_unavailable(error):
            raise
        local_channel = repository / parsed.path.removeprefix("/")
        try:
            remote_channel = json.loads(urlopen(channel_url, timeout=3).read())
        except (OSError, json.JSONDecodeError) as fetch_error:
            raise SystemExit(f"port {parsed.port} is occupied by another service") from fetch_error
        if remote_channel != load_json(local_channel):
            raise SystemExit(f"port {parsed.port} serves a different AlgoRover channel")
    if server is not None:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
    try:
        # Preserve caches and registrations used by open tasks. After validating the new
        # installation, disable only retired dev identities; Codex owns cache collection.
        registration = ensure_marketplace_registration(marketplace_name, marketplace)
        result = run_codex(["add", f"{plugin}@{marketplace_name}"])
        assert result is not None
        installed_path = result.get("installedPath")
        installed_version = result.get("version")
        if not isinstance(installed_path, str) or not isinstance(installed_version, str):
            raise SystemExit(f"Codex did not return installed identity for {plugin}")
        installed = Path(installed_path).resolve(strict=True)
        validate_installed_plugin(installed, marketplace / "plugins" / str(product_config["template"]), installed_version)
        plugin_check = check_codex_plugins(migrate=True)
        runtime_home = local_runtime_home(product, root)
        state_home = ROOT / ".local" / "algorover" / "local" / "state"
        live_state_root = state_home / "live"
        marketplace_origin = str(delivery_environment("local")["marketplace_origin"])
        local_environment = {
            "ALGOROVER_ENV": "local",
            "ALGOROVER_LIVE_DASHBOARD_PORT": "19797",
            "ALGOROVER_MARKETPLACE_ORIGIN": marketplace_origin,
        }
        bootstrap = installed / "bootstrap.mjs"
        cold_root = root / ".cold-bridge-check"
        if cold_root.exists():
            shutil.rmtree(cold_root)
        try:
            cold = prewarm_plugin(
                installed,
                profile,
                plugin_state_root=cold_root / "plugins",
                environment_overrides=local_environment,
                expected_tools=COLD_RESOLVER_TOOLS[profile],
            )
        finally:
            if cold_root.exists():
                shutil.rmtree(cold_root)
        update_command = [shutil.which("node") or "node", str(bootstrap), "update", "--runtime-home", str(runtime_home), "--channel-url", channel_url, "--product", product, "--environment", "local", "--expected-product-version", str(build_report["release_version"]), "--live-state-root", str(live_state_root)]
        update_command += ["--expected-runtime-id", str(build_report["runtime_id"])]
        update_command += ["--marketplace-origin", marketplace_origin]
        updated = subprocess.run(
            update_command,
            text=True,
            encoding="utf-8",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            # Runtime ZIP extraction and first-run probing can exceed five
            # minutes on Windows; this is an upper bound, not a fixed wait.
            timeout=600,
            env={**os.environ, **local_environment},
            check=False,
        )
        if updated.returncode != 0:
            raise SystemExit(updated.stderr.strip() or "Runtime update failed")
        try:
            update_result = json.loads(updated.stdout)
        except json.JSONDecodeError as error:
            raise SystemExit("Runtime update returned invalid JSON") from error
        if update_result.get("state") in {"awaiting_confirmation", "deferred"} and not getattr(args, "stop_attempted", False):
            # The previous Host is still doing trading work. Ask it to exit, then switch once.
            stop_local_runtime(force=getattr(args, "force", False))
            args.stop_attempted = True
            updated = subprocess.run(
                update_command,
                text=True,
                encoding="utf-8",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=600,
                env={**os.environ, **local_environment},
                check=False,
            )
            if updated.returncode != 0:
                raise SystemExit(updated.stderr.strip() or "Runtime update failed")
            try:
                update_result = json.loads(updated.stdout)
            except json.JSONDecodeError as error:
                raise SystemExit("Runtime update returned invalid JSON") from error
        if update_result.get("state") in {"awaiting_confirmation", "deferred"}:
            # The switch pauses open trading work (or stops v1 trading tasks) only after an
            # explicit choice (design/11 section 3), so report it instead of an identity mismatch.
            selection = update_result.get("switch") or {}
            jobs = selection.get("jobs") or []
            trading = any(job.get("kind") == "trading" for job in jobs)
            legacy = ", ".join(str(job.get("job_ref")) for job in jobs if job.get("kind") != "trading") or "none"
            raise SystemExit(
                f"Runtime switch {update_result['state']} from {selection.get('runtime_id')}: "
                f"open trading work: {'yes' if trading else 'no'}; v1 trading tasks: [{legacy}]. "
                "Stop the strategy instances on the Live trading page (or confirm the update through the plugin's "
                "algorover_runtime_update), then rerun"
            )
        if update_result.get("runtime_id") != build_report.get("runtime_id") or update_result.get("host", {}).get("runtimeId") != build_report.get("runtime_id"):
            raise SystemExit(
                f"installed Runtime identity differs from build report: expected {build_report.get('runtime_id')}, "
                f"update returned {update_result.get('runtime_id')} with Host {update_result.get('host', {}).get('runtimeId')}"
            )
        ready = prewarm_plugin(
            installed,
            profile,
            plugin_state_root=runtime_home / "plugins",
            environment_overrides=local_environment,
        )
        report = {
            "schema": "algorover-local-install-result-v1",
            "product": product,
            "marketplace": marketplace_name,
            "marketplace_added": not bool(registration.get("alreadyConfigured")),
            "version": installed_version,
            "runtime_id": ready["runtime_id"],
            "profile": ready,
            "cold_ready_bridge": cold,
            "ready_for_new_task": True,
            "plugin_configuration": plugin_check,
        }
        atomic_json(root / "local-install.json", {
            "runtime_id": build_report["runtime_id"], "installed_path": str(installed),
            "version": installed_version,
        })
        print(json.dumps(report, sort_keys=True, separators=(",", ":")))
        return 0
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)


def verify_delivery(args: argparse.Namespace, *, quiet: bool = False, native_candidate_target: str | None = None) -> int:
    root = args.root.resolve(strict=True)
    report = load_json(root / "build-report.json")
    deployment = load_json(root / "deployment.json")
    product = str(report.get("product"))
    if product not in PRODUCTS or deployment.get("product") != product:
        raise SystemExit("delivery product identity is invalid")
    channel = load_json(root / "repository" / str(deployment["channel_path"]))
    expected_runtime_ids = report.get("runtime_ids", [report.get("runtime_id")])
    channel_runtime_ids = {item.get("runtime_id") for item in channel.get("targets", []) if isinstance(item, dict)}
    if channel.get("schema") != "algorover-channel-v1" or channel.get("product") != product or not isinstance(expected_runtime_ids, list) or not set(expected_runtime_ids).issubset(channel_runtime_ids):
        raise SystemExit("delivery channel does not contain the build Runtime")
    release_version = str(report["release_version"])
    bootstrap = root / "repository" / product / "bootstrap" / release_version / "bootstrap.mjs"
    bootstrap_entry = channel.get("bootstrap")
    if (not isinstance(bootstrap_entry, dict) or bootstrap.stat().st_size != bootstrap_entry.get("size") or digest_file(bootstrap) != bootstrap_entry.get("sha256")
            or bootstrap_entry.get("version") != release_version
            or bootstrap_entry.get("url") != f"{deployment['base_url']}/{product}/bootstrap/{release_version}/bootstrap.mjs"):
        raise SystemExit("delivery Bootstrap differs from channel")
    carried = report.get("carried_targets", [])
    if not isinstance(carried, list) or len(set(map(str, carried))) != len(carried):
        raise SystemExit("delivery carried platforms are invalid")
    for target in channel["targets"]:
        platform = f"{target['os']}-{target['arch']}"
        target_version = str(target["release_version"])
        is_carried = platform in carried
        if is_carried == (target_version == release_version) or (is_carried and _versioning.semver_key(target_version) >= _versioning.semver_key(release_version)):
            raise SystemExit(f"delivery {platform} Runtime version differs from its release")
        release = root / "repository" / product / "releases" / target_version / platform
        archive = release / "runtime.zip"
        manifest = load_json(release / "RUNTIME.json")
        payload = manifest.get("payload", {})
        expected_url = f"{deployment['base_url']}/{product}/releases/{target_version}/{platform}"
        if target.get("manifest_url") != expected_url + "/RUNTIME.json" or target.get("archive_url") != expected_url + "/runtime.zip":
            raise SystemExit("delivery channel Runtime URL differs from release")
        if ((not is_carried and (archive.stat().st_size != target["archive_size"] or digest_file(archive) != target["archive_sha256"]))
                or manifest.get("runtime_id") != target["runtime_id"] or digest_bytes(canonical(payload)) != target["runtime_id"]
                or payload.get("profiles") != [product] or payload.get("release_version") != target["release_version"]
                or payload.get("archive_size") != target["archive_size"] or payload.get("archive_sha256") != target["archive_sha256"]
                or payload.get("target", {}).get("os") != target["os"] or payload.get("target", {}).get("arch") != target["arch"]):
            raise SystemExit("delivery Runtime differs from channel")
        if not is_carried:
            validate_runtime_layout_owner(manifest, archive)
    channel_platforms = {f"{item['os']}-{item['arch']}" for item in channel["targets"]}
    if not set(map(str, carried)).issubset(channel_platforms):
        raise SystemExit("delivery carried platform is missing from the channel")
    dropped = report.get("dropped_targets", [])
    accepted = report.get("accepted_skill_changes", {})
    if not isinstance(dropped, list) or channel_platforms & set(map(str, dropped)):
        raise SystemExit("delivery dropped platform is still in the channel")
    if not isinstance(accepted, dict) or not set(accepted).issubset(set(map(str, carried))):
        raise SystemExit("delivery accepted Skill changes name a platform that is not carried")
    plugin_versions = {item["profile"]: item["version"] for item in report.get("plugins", []) if isinstance(item, dict)}
    if set(plugin_versions) != {product} or str(plugin_versions[product]).split("+", 1)[0] != report["release_version"]:
        raise SystemExit("delivery plugin product is incomplete")
    product_config = delivery_product(product)
    plugin_root = root / "marketplace" / "plugins" / str(product_config["template"])
    delivery = load_json(plugin_root / "delivery.json")
    if delivery.get("compatibility") != "release" or delivery.get("runtime_bindings") != runtime_bindings(channel):
        raise SystemExit("delivery plugin Runtime binding differs from channel")
    environment_name = "local" if channel.get("channel") == "local" else "production"
    if environment_name == "production":
        actual_targets = [f"{item['os']}-{item['arch']}" for item in channel["targets"]]
        if native_candidate_target is not None:
            if target_platform(native_candidate_target) != target_platform(current_target_id()):
                raise SystemExit("native candidate verification requires the current platform")
            if actual_targets != [target_platform(native_candidate_target)] or carried:
                raise SystemExit("native candidate delivery must contain only the current platform")
        elif not set(actual_targets).issubset(supported_runtime_platforms(delivery_environment("production"))):
            raise SystemExit("production delivery contains a platform outside supported_runtime_targets")
    expected_channel_url = f"{deployment['base_url']}/{product}/channels/{channel['channel']}.json"
    if delivery.get("product") != product or delivery.get("product_version") != release_version or delivery.get("channel_url") != expected_channel_url or report["channel_url"] != expected_channel_url:
        raise SystemExit("delivery plugin release/channel differs from report")
    mcp = load_json(plugin_root / ".mcp.json")
    expected_mcp = str(product_config[f"{environment_name}_mcp_server"])
    if delivery.get("environment") != environment_name or set(mcp.get("mcpServers", {})) != {expected_mcp}:
        raise SystemExit("delivery plugin environment identity is invalid")
    serialized = json.dumps({"delivery": delivery, "mcp": mcp}, sort_keys=True)
    if environment_name == "production" and any(marker in serialized for marker in ("127.0.0.1", ".local/", "18080", "19797")):
        raise SystemExit("production plugin contains Local environment configuration")
    if environment_name == "local":
        server = mcp["mcpServers"][expected_mcp]
        if server.get("env", {}).get("ALGOROVER_PLUGIN_STATE_ROOT") != str(local_runtime_home(product, root) / "plugins"):
            raise SystemExit("Local plugin does not persist its isolated Runtime root")
    result = {"schema": "algorover-delivery-verification-v1", "product": product, "runtime_ids": expected_runtime_ids, "version": release_version, "marketplace": report["marketplace_name"], "base_url": deployment["base_url"], "plugins": plugin_versions, "targets": len(channel["targets"]), "carried_targets": sorted(map(str, carried)), "dropped_targets": sorted(map(str, dropped)), "accepted_skill_changes": accepted, "valid": True}
    if not quiet:
        print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0


def validate_plugin_release(archive: Path, product: str, *, native_candidate_target: str | None = None) -> None:
    """Bind a publication ZIP to its reviewed sibling delivery, before remote writes."""
    root = archive.resolve(strict=True).parent.parent
    if archive.parent.name != "plugin-artifacts" or not (root / "build-report.json").is_file():
        raise ValueError("publish the ZIP from its reviewed delivery root's plugin-artifacts directory")
    sys.path[:0] = HOST_SOURCES
    from algorover_core.contracts.runtime_manifest import RuntimeProfile
    from algorover_runtime_host.plugin_staging import PluginArchiveAuditor
    PluginArchiveAuditor().audit_zip(archive, RuntimeProfile(product))
    try:
        verify_delivery(argparse.Namespace(root=root), quiet=True, native_candidate_target=native_candidate_target)
    except SystemExit as error:
        raise ValueError(str(error)) from error
    report = load_json(root / "build-report.json")
    entries = [entry for entry in report.get("plugins", []) if entry.get("profile") == product]
    released = report.get("release_version")
    if (report.get("environment") != "production" or report.get("product") != product
            or not isinstance(released, str) or len(entries) != 1
            or str(entries[0].get("version", "")).split("+", 1)[0] != released
            or archive.stat().st_size != entries[0].get("size") or digest_file(archive) != entries[0].get("sha256")):
        raise ValueError("plugin ZIP differs from the reviewed production release")
    with zipfile.ZipFile(archive) as package:
        delivery = json.loads(package.read("delivery.json"))
    staged = load_json(root / "marketplace/plugins" / str(delivery_product(product)["template"]) / "delivery.json")
    if delivery != staged:
        raise ValueError("plugin ZIP Runtime binding differs from reviewed channel")


def current_target_id() -> str:
    import platform
    os_name = {"Darwin": "macos", "Windows": "windows", "Linux": "linux"}.get(platform.system())
    arch = {"arm64": "arm64", "aarch64": "arm64", "AMD64": "amd64", "x86_64": "amd64"}.get(platform.machine())
    candidates = [key for key, value in TARGET_IDS.items() if value == f"{os_name}-{arch}"]
    if len(candidates) != 1:
        raise SystemExit("current native platform is unsupported")
    return candidates[0]


def selected_target_id(requested: str | None, managed_python: Path | None) -> str:
    if requested is not None:
        target_platform(requested)
        return requested
    native = current_target_id()
    if managed_python is None:
        return native
    abi = subprocess.check_output([
        str(managed_python), "-I", "-B", "-c",
        "import sys;print(f'cp{sys.version_info.major}{sys.version_info.minor}')",
    ], text=True).strip()
    selected = native.rsplit("-cp", 1)[0] + "-" + abi
    target_platform(selected)
    return selected


def platform_artifact(args: argparse.Namespace) -> int:
    version = args.version or validate_version_authorities(args.product)
    if version != product_version(args.product):
        raise SystemExit(f"platform version must match packaging/{args.product}/VERSION {product_version(args.product)}")
    target_id = selected_target_id(args.target_id, args.managed_python)
    if args.manifest is None and args.archive is None and uses_docker(target_id):
        if args.managed_python is not None or args.reuse_dashboard_deps or args.uv_cache is not None:
            raise SystemExit("Docker Runtime builds use isolated Linux volumes; omit --managed-python, --reuse-dashboard-deps and --uv-cache")
        if args.backtest_core_wheel is None:
            if args.backtest_core_sha256 is not None or args.backtest_core_source_identity is not None:
                raise SystemExit("Explicit backtest core identity requires --backtest-core-wheel")
            core_wheel, core_sha256, core_identity = resolve_platform_backtest_core_wheel()
        else:
            core_wheel = args.backtest_core_wheel.expanduser().resolve(strict=True)
            core_sha256 = args.backtest_core_sha256 or digest_file(core_wheel)
            core_identity = args.backtest_core_source_identity
            if not core_identity:
                raise SystemExit("Docker Runtime builds require --backtest-core-source-identity with an explicit wheel")
        with docker_candidate(ROOT, args.product, target_id, version, core_wheel, core_sha256, core_identity, uv_cache=args.uv_cache) as artifact:
            validate_artifact(artifact, args.product, version)
            forwarded = dict(vars(args), target_id=target_id, manifest=artifact / "RUNTIME.json", archive=artifact / "runtime.zip")
            return platform_artifact(argparse.Namespace(**forwarded))
    if args.manifest is None and target_platform(target_id) != target_platform(current_target_id()):
        raise SystemExit("platform artifacts must be built on their matching native platform")
    output = (args.output or ROOT / "dist" / "runtime-artifacts" / args.product / target_id).resolve()
    output.mkdir(parents=True, exist_ok=True)
    candidate_args = argparse.Namespace(
        product=args.product, target_id=target_id, version=version, managed_python=args.managed_python,
        reuse_dashboard_deps=args.reuse_dashboard_deps, uv_cache=args.uv_cache,
        backtest_core_wheel=getattr(args, "backtest_core_wheel", None),
        backtest_core_sha256=getattr(args, "backtest_core_sha256", None),
        backtest_core_source_identity=getattr(args, "backtest_core_source_identity", None),
    )
    build_root = None
    if args.manifest is not None or args.archive is not None:
        candidate_args.manifest, candidate_args.archive = args.manifest, args.archive
        manifest, archive = candidate_from_files(candidate_args)
    else:
        if (
            candidate_args.backtest_core_wheel is None
            and candidate_args.backtest_core_sha256 is None
            and candidate_args.backtest_core_source_identity is None
        ):
            (
                candidate_args.backtest_core_wheel,
                candidate_args.backtest_core_sha256,
                candidate_args.backtest_core_source_identity,
            ) = resolve_platform_backtest_core_wheel()
        build_root = platform_build_root(args.product, output, ROOT)
        manifest, archive = candidate_from_build(candidate_args, build_root)
    payload = manifest["payload"]
    assert isinstance(payload, dict)
    platform_name = target_platform(target_id)
    if f"{payload['target']['os']}-{payload['target']['arch']}" != platform_name or payload["python"]["abi"] != target_id.rsplit("-", 1)[1]:
        raise SystemExit("artifact target differs from requested native target")
    validate_runtime_layout_owner(manifest, archive)
    destination_archive = output / "runtime.zip"
    destination_manifest = output / "RUNTIME.json"
    receipt_path = output / "build-receipt.json"
    archive_digest = digest_bytes(archive.read_bytes())
    manifest_bytes = canonical(manifest) + b"\n"
    archive_changed = (
        not destination_archive.exists()
        or destination_archive.stat().st_size != archive.stat().st_size
        or digest_bytes(destination_archive.read_bytes()) != archive_digest
    )
    if archive_changed:
        atomic_copy(archive, destination_archive)
    if not destination_manifest.exists() or destination_manifest.read_bytes() != manifest_bytes:
        atomic_json(destination_manifest, manifest)
    receipt = {
        "schema": "algorover-platform-artifact-v1",
        "product": args.product, "version": version,
        "target_id": target_id, "platform": platform_name, "runtime_id": manifest["runtime_id"],
        "files": {
            "RUNTIME.json": {"size": destination_manifest.stat().st_size, "sha256": digest_bytes(destination_manifest.read_bytes())},
            "runtime.zip": {"size": destination_archive.stat().st_size, "sha256": archive_digest},
        },
    }
    atomic_json(receipt_path, receipt)
    if build_root is not None:
        shutil.rmtree(build_root, ignore_errors=True)
    print(json.dumps({**receipt, "output": str(output)}, sort_keys=True, separators=(",", ":")))
    return 0


def validate_artifact(root: Path, product: str, version: str) -> dict[str, object]:
    receipt = load_json(root / "build-receipt.json")
    expected_fields = {"schema", "product", "version", "target_id", "platform", "runtime_id", "files"}
    if set(receipt) != expected_fields or receipt.get("schema") != "algorover-platform-artifact-v1" or receipt.get("product") != product or receipt.get("version") != version or not isinstance(receipt.get("target_id"), str):
        raise SystemExit(f"platform artifact receipt is invalid: {root}")
    if receipt.get("platform") != target_platform(str(receipt["target_id"])):
        raise SystemExit(f"platform artifact target mapping is invalid: {root}")
    manifest = root / "RUNTIME.json"; archive = root / "runtime.zip"
    files = receipt.get("files")
    if not isinstance(files, dict):
        raise SystemExit(f"platform artifact inventory is invalid: {root}")
    for name, path in (("RUNTIME.json", manifest), ("runtime.zip", archive)):
        entry = files.get(name)
        if not isinstance(entry, dict) or not path.is_file() or path.stat().st_size != entry.get("size") or digest_bytes(path.read_bytes()) != entry.get("sha256"):
            raise SystemExit(f"platform artifact bytes differ: {root}/{name}")
    envelope = load_json(manifest)
    if envelope.get("runtime_id") != receipt.get("runtime_id") or envelope["payload"]["python"]["abi"] != str(receipt["target_id"]).rsplit("-", 1)[1]:
        raise SystemExit(f"platform artifact Runtime ID differs: {root}")
    validate_runtime_layout_owner(envelope, archive)
    return receipt


def split_release_selectors(selectors: list[str]) -> tuple[str | None, list[Path]]:
    if selectors and _versioning.SEMVER.fullmatch(selectors[0]):
        return selectors[0], [Path(item) for item in selectors[1:]]
    return None, [Path(item) for item in selectors]


def _is_platform_artifact(path: Path) -> bool:
    return (path / "build-receipt.json").is_file() and (path / "RUNTIME.json").is_file() and (path / "runtime.zip").is_file()


def resolve_release_artifacts(product: str, specified: list[Path], *, search_root: Path | None = None) -> list[Path]:
    require_product(product)
    if not specified:
        base = search_root or (ROOT / "dist" / "runtime-artifacts" / product)
        if not base.is_dir():
            raise SystemExit(f"release artifact directory does not exist: {base}")
        found = [path.resolve() for path in sorted(base.iterdir(), key=lambda item: item.name) if path.is_dir() and not path.name.startswith(".") and _is_platform_artifact(path)]
    else:
        found = []
        for raw in specified:
            path = raw.resolve(strict=True)
            if _is_platform_artifact(path):
                found.append(path)
                continue
            if path.is_dir():
                children = [child.resolve() for child in sorted(path.iterdir(), key=lambda item: item.name) if child.is_dir() and not child.name.startswith(".") and _is_platform_artifact(child)]
                if children:
                    found.extend(children)
                    continue
            raise SystemExit(f"release artifact directory is invalid: {path}")
    if not found:
        raise SystemExit("release requires at least one platform artifact")
    return found


def resolve_release_version(roots: list[Path], specified: str | None) -> str:
    found: list[str] = []
    for root in roots:
        version = load_json(root / "build-receipt.json").get("version")
        if not isinstance(version, str) or _versioning.SEMVER.fullmatch(version) is None:
            raise SystemExit(f"platform artifact version is invalid: {root}")
        found.append(version)
    if len(set(found)) != 1:
        raise SystemExit(f"release artifacts declare different versions: {sorted(set(found))}")
    if specified is None:
        return found[0]
    if _versioning.SEMVER.fullmatch(specified) is None:
        raise SystemExit(f"release version must be a stable SemVer: {specified}")
    if specified != found[0]:
        raise SystemExit(f"release version {specified} differs from artifact receipt {found[0]}")
    return specified


def release_delivery(args: argparse.Namespace) -> int:
    roots = resolve_release_artifacts(args.product, list(args.artifacts or []))
    version = resolve_release_version(roots, args.version or None)
    environment = delivery_environment(args.environment)
    platforms = supported_runtime_platforms(environment)
    receipts = [validate_artifact(path, args.product, version) for path in roots]
    actual = {str(item["target_id"]) for item in receipts}
    rebuilt = {target_platform(item) for item in actual}
    if len(rebuilt) != len(receipts) or not actual.issubset(platforms.values()):
        raise SystemExit(f"release accepts one native artifact per supported platform: {sorted(platforms.values())}")
    output = (args.output or ROOT / "dist" / f"algorover-{args.product}-{args.environment}").resolve()
    base_url = str(environment["base_url"]).rstrip("/")
    published, published_digest = release_carry_over.published_channel(base_url, args.product, str(environment["channel"]))
    if published is not None:
        release_carry_over.require_newer_publication(args.product, version, published)
    (output / "repository" / args.product / "channels" / f"{environment['channel']}.json").unlink(missing_ok=True)
    dropped = frozenset(getattr(args, "drop_platform", None) or [])
    carried, accepted_skill_changes = release_carry_over.carry_over(
        product=args.product, version=version, channel=published, base_url=base_url,
        platforms=platforms, rebuilt=rebuilt, repository=output / "repository",
        dropped=dropped, accept_skill_changes=getattr(args, "accept_skill_changes", False),
    )
    for root, receipt in sorted(zip(roots, receipts), key=lambda item: str(item[1]["target_id"])):
        build_args = argparse.Namespace(
            product=args.product, output=output, manifest=root / "RUNTIME.json", archive=root / "runtime.zip",
            version=version, target_id=receipt["target_id"], base_url=environment["base_url"],
            channel=environment["channel"], plugin_cachebuster=None,
            marketplace_name="algorover", managed_python=None, uv_cache=None,
            marketplace_origin=environment["marketplace_origin"],
            reuse_dashboard_deps=False, plugin_mode="release", carried_targets=carried,
        )
        build(build_args)
    channel = load_json(output / "repository" / args.product / "channels" / f"{environment['channel']}.json")
    carried_platforms = sorted(f"{item['os']}-{item['arch']}" for item in carried)
    if sorted(f"{item['os']}-{item['arch']}" for item in channel["targets"]) != sorted([*rebuilt, *carried_platforms]):
        raise SystemExit("production channel differs from the rebuilt and carried platforms")
    final_report = load_json(output / "build-report.json")
    final_report["schema"] = "algorover-release-delivery-report-v1"
    final_report["runtime_ids"] = sorted(str(item["runtime_id"]) for item in channel["targets"])
    final_report["targets"] = sorted(actual)
    final_report["carried_targets"] = carried_platforms
    # Operator decisions stay on record: who was withdrawn, whose Skill text no longer matches.
    final_report["dropped_targets"] = sorted(dropped)
    final_report["accepted_skill_changes"] = accepted_skill_changes
    final_report["published_channel_sha256"] = published_digest
    atomic_json(output / "build-report.json", final_report)
    write_upload_plan(output, args.environment)
    return verify_delivery(argparse.Namespace(root=output))


def write_upload_plan(root: Path, environment_name: str) -> dict[str, object]:
    environment = delivery_environment(environment_name)
    r2 = environment.get("r2")
    if not isinstance(r2, dict):
        remote_root = None
    else:
        prefix = str(r2["prefix"]).strip("/")
        remote_root = f"{r2['remote']}:{r2['bucket']}/{prefix}" if prefix else f"{r2['remote']}:{r2['bucket']}"
    deployment = load_json(root / "deployment.json")
    report = load_json(root / "build-report.json")
    version = str(report["release_version"])
    product = str(report["product"])
    phases = [
        {"phase": 1, "source": f"repository/{product}/bootstrap/{version}", "destination": f"{product}/bootstrap/{version}", "cache_control": "public,max-age=31536000,immutable"},
        {"phase": 2, "source": f"repository/{product}/releases/{version}", "destination": f"{product}/releases/{version}", "cache_control": "public,max-age=31536000,immutable"},
        {"phase": 3, "action": "remote-verify", "source": f"repository/{product}", "destination": product},
        {"phase": 4, "source": f"repository/{deployment['channel_path']}", "destination": deployment["channel_path"], "cache_control": "no-cache"},
    ]
    objects = []
    uploaded = (f"{product}/bootstrap/{version}/", f"{product}/releases/{version}/", deployment["channel_path"])
    for path in sorted((root / "repository").rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root / "repository").as_posix()
        if not relative.startswith(uploaded):
            continue
        channel_object = relative.startswith(f"{product}/channels/")
        objects.append({
            "path": relative, "size": path.stat().st_size,
            "sha256": digest_bytes(path.read_bytes()), "phase": 4 if channel_object else (1 if relative.startswith(f"{product}/bootstrap/") else 2),
            "cache_control": "no-cache" if channel_object else "public,max-age=31536000,immutable",
        })
    plan = {"schema": "algorover-r2-upload-plan-v1", "product": product, "environment": environment_name, "base_url": environment["base_url"], "remote_root": remote_root, "version": version, "phases": phases, "objects": objects, "credentials_included": False, "upload_performed": False}
    atomic_json(root / "upload-plan.json", plan)
    deployment["environment"] = environment_name
    deployment["r2"] = r2
    deployment["supported_targets"] = sorted(environment["supported_runtime_targets"] or [])
    deployment["upload_plan"] = "upload-plan.json"
    atomic_json(root / "deployment.json", deployment)
    return plan


def validate_remote_delivery_policy(root: Path) -> None:
    report = load_json(root / "build-report.json")
    deployment = load_json(root / "deployment.json")
    channel = load_json(root / "repository" / str(deployment["channel_path"]))
    targets = channel.get("targets")
    if not isinstance(targets, list):
        raise SystemExit("remote delivery channel targets are invalid")
    supported = set(supported_runtime_platforms(delivery_environment("production")).values())
    built = report.get("targets", [])
    if (channel.get("channel") != "production" or report.get("schema") != "algorover-release-delivery-report-v1"
            or not isinstance(built, list) or not built or not set(map(str, built)).issubset(supported)):
        raise SystemExit("production R2 delivery requires native receipts of supported targets")


def require_published_channel(root: Path, *, uploaded: bool) -> None:
    report = load_json(root / "build-report.json")
    deployment = load_json(root / "deployment.json")
    _, live_digest = release_carry_over.published_channel(str(deployment["base_url"]), str(report["product"]), "production")
    own = digest_file(root / "repository" / str(deployment["channel_path"]))
    if live_digest != own and (uploaded or live_digest != report.get("published_channel_sha256")):
        if uploaded:
            raise SystemExit("the production channel does not serve this delivery: run r2-upload for it first, or rebuild the release if another one was published since")
        raise SystemExit("the production channel changed after this release was prepared; run release again so it carries the current platforms")


# The branch whose plugins are public. Its plugins and the production channel move together:
# r2-upload replaces the channel, then github-upload/marketplace-sync publish to this branch.
# Every other branch is an internal trial: r2-upload --files-only leaves the channel alone and
# the trial plugin reaches its immutable release through its own digest binding.
PUBLIC_PLUGIN_BRANCH = "main"


def require_published_release(root: Path) -> None:
    """A trial plugin installs only what R2 already serves: check each Runtime it binds."""
    report = load_json(root / "build-report.json")
    deployment = load_json(root / "deployment.json")
    product = str(report["product"])
    own = load_json(root / "repository" / str(deployment["channel_path"]))
    live, _ = release_carry_over.published_channel(str(deployment["base_url"]), product, "production")
    if live is None:
        raise SystemExit(f"{product} has no production channel yet: its first release must be published with a full r2-upload")
    for target in own["targets"]:
        platform = f"{target['os']}-{target['arch']}"
        data = release_carry_over.read_published(str(target["manifest_url"]), release_carry_over.MAX_MANIFEST_BYTES)
        try:
            served = None if data is None else json.loads(data).get("runtime_id")
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            served = None
        if served != target["runtime_id"] or release_carry_over.published_archive_size(str(target["archive_url"])) != target["archive_size"]:
            raise SystemExit(f"R2 does not serve the {platform} Runtime of this delivery: run r2-upload --files-only for it first")
    listed = {(item["os"], item["arch"]) for item in live["targets"]}
    for target in own["targets"]:
        if (target["os"], target["arch"]) not in listed:
            # Bootstrap selects its platform in the channel before it follows the plugin binding.
            print(f"warning: {target['os']}-{target['arch']} is not in the production channel yet; this plugin cannot install there until the release is promoted with a full r2-upload", file=sys.stderr)


def require_plugin_publication(root: Path, branch: str) -> None:
    if branch == PUBLIC_PLUGIN_BRANCH:
        require_published_channel(root, uploaded=True)
    else:
        require_published_release(root)


def r2_upload(root: Path, environment_name: str, *, files_only: bool = False) -> int:
    verify_delivery(argparse.Namespace(root=root))
    validate_remote_delivery_policy(root)
    require_published_channel(root, uploaded=False)
    plan = write_upload_plan(root, environment_name)
    remote = plan.get("remote_root")
    if not isinstance(remote, str):
        raise SystemExit("selected delivery environment has no R2 destination")
    if shutil.which("rclone") is None:
        raise SystemExit("rclone is required")
    for phase in plan["phases"]:
        if phase.get("phase") == 3:
            product = str(plan["product"])
            subprocess.run(["rclone", "check", str(root / "repository" / product / "bootstrap" / str(plan["version"])), f"{remote}/{product}/bootstrap/{plan['version']}", "--one-way"], check=True)
            subprocess.run(["rclone", "check", str(root / "repository" / product / "releases" / str(plan["version"])), f"{remote}/{product}/releases/{plan['version']}", "--one-way"], check=True)
            continue
        if phase.get("phase") == 4:
            if files_only:
                continue
            require_published_channel(root, uploaded=False)
        source = root / str(phase["source"])
        destination = f"{remote}/{phase['destination']}"
        command = ["rclone", "copyto" if source.is_file() else "copy", str(source), destination]
        if phase.get("phase") != 4:
            command += ["--immutable", "--checksum"]
        command += ["--header-upload", f"Cache-Control: {phase['cache_control']}"]
        subprocess.run(command, check=True)
    if files_only:
        print("已上传 Runtime 文件，production channel 未改动：插件只能发布到内测分支；上线时不带 --files-only 再执行一次 r2-upload。", file=sys.stderr)
        return 0
    subprocess.run(["rclone", "check", str(root / "repository"), remote, "--one-way"], check=True)
    return 0


def _replace_plugin_worktree(source: Path, destination: Path) -> None:
    for child in destination.iterdir():
        if child.name == ".git":
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    for child in source.iterdir():
        target = destination / child.name
        if child.is_dir():
            shutil.copytree(child, target)
        else:
            shutil.copy2(child, target)


def _plugin_worktree_digest(root: Path) -> str:
    files = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if relative.parts[0] == ".git" or path.is_dir():
            continue
        if path.is_symlink() or not path.is_file():
            raise SystemExit("plugin worktree contains an unsupported file")
        data = path.read_bytes()
        files.append({"path": relative.as_posix(), "size": len(data), "sha256": digest_bytes(data)})
    return digest_bytes(canonical(files))


def _git_output(command: list[str], *, cwd: Path | None = None) -> str:
    completed = subprocess.run(command, cwd=cwd, check=True, text=True, stdout=subprocess.PIPE)
    return completed.stdout.strip()


def selected_plugin_archives(paths: list[Path]) -> dict[str, Path]:
    if len(paths) != 1:
        raise ValueError("provide one reviewed product ZIP")
    archives: dict[str, Path] = {}
    for path in paths:
        if path.is_symlink():
            raise ValueError("plugin ZIP must not be a symlink")
        archive = path.resolve(strict=True)
        report_path = archive.parent.parent / "build-report.json"
        if archive.parent.name != "plugin-artifacts" or not report_path.is_file():
            raise ValueError("publish the ZIP from its reviewed delivery root's plugin-artifacts directory")
        product = load_json(report_path).get("product")
        if not isinstance(product, str) or product not in PRODUCTS:
            raise ValueError("delivery report has an invalid product")
        if product in archives:
            raise ValueError(f"duplicate product ZIP: {product}")
        archives[product] = archive
    return {product: archives[product] for product in PRODUCTS if product in archives}


def _resolve_publication_archives(tokens: list[Path], branch: str, destination: str) -> list[Path]:
    """Use an explicit ZIP list, or confirm the highest ZIP of exactly one named product."""
    try:
        from marketplace_sync import confirm_publication, resolve_publication_request
    except ModuleNotFoundError:
        from packaging.marketplace_sync import confirm_publication, resolve_publication_request
    archives, chosen = resolve_publication_request(tokens)
    if chosen is not None:
        confirm_publication(chosen, branch, destination=destination)
    return archives


def github_upload(args: argparse.Namespace) -> int:
    args.plugin_zips = _resolve_publication_archives(list(args.plugin_zips), args.branch, "公开插件仓库")
    archives = selected_plugin_archives(args.plugin_zips)
    sys.path[:0] = HOST_SOURCES
    from algorover_core.contracts.runtime_manifest import RuntimeProfile
    from algorover_runtime_host.plugin_staging import PluginArchiveAuditor

    auditor = PluginArchiveAuditor()
    archive_digests = {product: auditor.audit_zip(path, RuntimeProfile(product)) for product, path in archives.items()}
    for product, archive in archives.items():
        validate_plugin_release(archive, product)
        require_plugin_publication(archive.parent.parent, args.branch)
    versions: dict[str, str] = {}
    results: list[dict[str, object]] = []
    with tempfile.TemporaryDirectory(prefix="algorover-github-upload-") as temporary:
        staging = Path(temporary)
        sources: dict[str, Path] = {}
        for product, archive in archives.items():
            source = staging / f"source-{product}"
            source.mkdir()
            with zipfile.ZipFile(archive) as package:
                package.extractall(source)
            if auditor.audit_directory(source, RuntimeProfile(product)) != archive_digests[product]:
                raise SystemExit(f"extracted plugin differs from archive: {product}")
            delivery = load_json(source / "delivery.json")
            version = str(delivery.get("product_version", ""))
            if delivery.get("product") != product or version != product_version(product):
                raise SystemExit(f"plugin ZIP version differs from packaging/{product}/VERSION")
            sources[product] = source
            versions[product] = version
        require_publication_branches(
            {f"{product}/{target}": url for product in sources for target, url in GITHUB_PLUGIN_REPOSITORIES[product].items()},
            args.branch,
        )
        for product in sources:
            repositories = GITHUB_PLUGIN_REPOSITORIES[product]
            for target, url in repositories.items():
                clone = staging / f"{product}-{target}"
                subprocess.run(["git", "clone", "--quiet", "--single-branch", "--branch", args.branch, url, str(clone)], check=True)
                _replace_plugin_worktree(sources[product], clone)
                if _plugin_worktree_digest(clone) != _plugin_worktree_digest(sources[product]):
                    raise SystemExit(f"plugin bytes differ after worktree replacement: {product}/{target}")
                subprocess.run(["git", "add", "-A"], cwd=clone, check=True)
                changed = bool(_git_output(["git", "status", "--porcelain"], cwd=clone))
                if changed:
                    subprocess.run(["git", "diff", "--cached", "--check"], cwd=clone, check=True)
                    commit_publication(clone, f"deploy(plugin): upload {product} {versions[product]}")
                    subprocess.run(["git", "push", "--quiet", "origin", f"HEAD:{args.branch}"], cwd=clone, check=True)
                local_head = _git_output(["git", "rev-parse", "HEAD"], cwd=clone)
                remote_line = _git_output(["git", "ls-remote", "--heads", url, f"refs/heads/{args.branch}"])
                remote_head = remote_line.split(maxsplit=1)[0] if remote_line else ""
                if remote_head != local_head:
                    raise SystemExit(f"remote plugin head verification failed: {product}/{target}")
                results.append({"product": product, "target": target, "url": url, "branch": args.branch, "commit": local_head, "changed": changed, "plugin_content_digest": archive_digests[product]})
    print(json.dumps({"schema": "algorover-github-plugin-upload-result-v1", "repositories": results}, sort_keys=True, separators=(",", ":")))
    return 0


_RUNTIME_POINTER_SCHEMA = "algorover-runtime-pointer-v1"
_LEGACY_RUNTIME_POINTER_SCHEMA = "edgepilot-runtime-pointer-v1"
_RUNTIME_ID_TEXT = re.compile(r"sha256:[0-9a-f]{64}\Z")


def _runtime_id_text(value: object) -> bool:
    return isinstance(value, str) and _RUNTIME_ID_TEXT.fullmatch(value) is not None


def migrate_legacy_runtime_pointer(pointer: Path) -> None:
    """Rewrite a pre-rename Runtime pointer so local GC can protect its release."""
    if pointer.is_symlink() or not pointer.is_file():
        return
    try:
        value = json.loads(pointer.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return
    if (
        not isinstance(value, dict)
        or set(value) != {"schema", "current_runtime_id", "previous_runtime_id"}
        or value.get("schema") != _LEGACY_RUNTIME_POINTER_SCHEMA
        or not _runtime_id_text(value.get("current_runtime_id"))
    ):
        return
    previous = value.get("previous_runtime_id")
    if previous is not None and not _runtime_id_text(previous):
        return
    atomic_json(pointer, {
        "schema": _RUNTIME_POINTER_SCHEMA,
        "current_runtime_id": value["current_runtime_id"],
        "previous_runtime_id": previous,
    })


def garbage_collect_local_runtime(output: Path, product: str, environment: dict[str, object]) -> None:
    bootstrap = output / "marketplace" / "plugins" / f"algorover-{product}" / "bootstrap.mjs"
    if not bootstrap.is_file():
        return
    # A failed first install can leave an extracted Runtime release and a
    # lifecycle journal before activation commits runtime/current.json.  GC is
    # deliberately fail-closed for an existing pointer, but there is nothing
    # to protect yet when the pointer has not been committed; let the normal
    # build/install recovery path establish it.
    runtime_home = local_runtime_home(product, output)
    pointer = runtime_home / "runtime" / "current.json"
    if not os.path.lexists(pointer):
        return
    migrate_legacy_runtime_pointer(pointer)
    remove_local_runtime_metadata(runtime_home)
    state_home = ROOT / ".local" / "algorover" / "local" / "state"
    # The installed plugin still carries the previous bootstrap. A local rebuild has to
    # use the workspace copy, and an old release whose manifest no longer matches its id
    # cannot be identified, so this build deletes those directories.
    command = [
        shutil.which("node") or "node", str(BOOTSTRAP), "gc", "--force", "yes", "--product", product,
        "--environment", "local", "--runtime-home", str(runtime_home),
        "--live-state-root", str(state_home / "live"),
        "--maximum-releases", "2", "--maximum-bytes", str(2 * 1024 ** 3),
        "--marketplace-origin", str(environment["marketplace_origin"]),
    ]
    subprocess.run(command, cwd=ROOT, env={
        **os.environ, "ALGOROVER_ENV": "local",
        "ALGOROVER_LIVE_DASHBOARD_PORT": str(environment["live_dashboard_port"]),
    }, check=True)


def local_product_delivery(args: argparse.Namespace) -> int:
    environment = dict(delivery_environment("local"))
    product_config = delivery_product(args.product)
    environment["base_url"] = f"http://127.0.0.1:{product_config['channel_port']}"
    if args.base_url is not None:
        parsed = urlsplit(args.base_url)
        if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.port is None:
            raise SystemExit("local --base-url must be loopback HTTP with an explicit port")
        environment["base_url"] = args.base_url.rstrip("/")
    output = (args.output or ROOT / ".local" / "algorover-delivery" / args.product).resolve()
    dashboard_dependencies_present = (ROOT / "apps" / "live-dashboard" / "node_modules").is_dir()
    build_args = argparse.Namespace(
        product=args.product, output=output, manifest=args.manifest, archive=args.archive,
        version=product_version(args.product), target_id=selected_target_id(args.target_id, args.managed_python),
        base_url=environment["base_url"], channel=environment["channel"],
        plugin_cachebuster=args.plugin_cachebuster, marketplace_name=product_config["local_marketplace"],
        marketplace_origin=environment["marketplace_origin"],
        managed_python=args.managed_python, uv_cache=args.uv_cache,
        reuse_dashboard_deps=args.reuse_dashboard_deps or dashboard_dependencies_present,
        plugin_mode="local",
    )
    staging_root = None if args.manifest is not None else platform_build_root(args.product, output, ROOT)
    try:
        fingerprint = local_input_fingerprint(args.product) if args.manifest is None else None
        existing_report = output / "build-report.json"
        if args.manifest is None and existing_report.is_file():
            try:
                report = load_json(existing_report)
                reusable = (
                    report.get("schema") == "algorover-functional-delivery-report-v1"
                    and fingerprint is not None
                    and args.managed_python is None
                    and report.get("product") == args.product
                    and report.get("local_input_fingerprint") == fingerprint
                    and report.get("local_target_id") == build_args.target_id
                    and report.get("channel_url") == f"{environment['base_url']}/{args.product}/channels/local.json"
                    and not args.plugin_cachebuster
                )
            except (OSError, ValueError, TypeError):
                reusable = False
            if reusable:
                try:
                    verify_delivery(argparse.Namespace(root=output), quiet=True)
                except (OSError, ValueError, KeyError, TypeError, SystemExit):
                    reusable = False
            if reusable:
                print(f"Reusing unchanged local delivery: {args.product}", flush=True)
                try:
                    installed = load_json(output / "local-install.json")
                    runtime_home = local_runtime_home(args.product, output)
                    pointer = load_json(runtime_home / "runtime" / "current.json")
                    if installed["runtime_id"] != report["runtime_id"] or pointer["current_runtime_id"] != report["runtime_id"]:
                        raise ValueError("local installation differs")
                    validate_installed_plugin(
                        Path(installed["installed_path"]),
                        output / "marketplace" / "plugins" / str(product_config["template"]),
                        installed["version"],
                    )
                    check_codex_plugins(migrate=True)
                except (OSError, ValueError, KeyError, TypeError, SystemExit):
                    return install_local(argparse.Namespace(root=output, force=getattr(args, "force", False)))
                # The launcher still runs Bootstrap update and waits for the
                # Dashboard health endpoint, including installed-file checks.
                return 0
        garbage_collect_local_runtime(output, args.product, environment)
        build(build_args)
        if fingerprint is not None and (output / "build-report.json").is_file() and local_input_fingerprint(args.product) == fingerprint:
            report = load_json(output / "build-report.json")
            report["local_input_fingerprint"] = fingerprint
            report["local_target_id"] = build_args.target_id
            atomic_json(output / "build-report.json", report)
        # The immutable Local repository is complete; release assembly bytes before install.
        if staging_root is not None:
            shutil.rmtree(staging_root, ignore_errors=True)
        return install_local(argparse.Namespace(root=output, force=getattr(args, "force", False)))
    finally:
        if staging_root is not None:
            shutil.rmtree(staging_root, ignore_errors=True)
        shutil.rmtree(output / ".build", ignore_errors=True)


def stop_orphan_local_session() -> None:
    """Stop a previous Windows local session before this build binds its channel ports."""
    if os.name != "nt":
        return
    launcher = ROOT / "scripts" / "dev" / "local_debug_windows.py"
    subprocess.run([sys.executable, str(launcher), "--stop-previous"], cwd=ROOT, check=False)


def local_delivery(args: argparse.Namespace) -> int:
    stop_orphan_local_session()
    started = time.monotonic()
    local_product_delivery(argparse.Namespace(
        product="live", output=None, base_url=None, target_id=None,
        plugin_cachebuster=args.plugin_cachebuster, managed_python=args.managed_python,
        uv_cache=args.uv_cache, reuse_dashboard_deps=args.reuse_dashboard_deps,
        manifest=None, archive=None, force=getattr(args, "force", False),
    ))
    print(f"Local live delivery ready in {time.monotonic() - started:.3f}s", flush=True)
    launcher = ROOT / "scripts" / "dev" / "local_debug.sh"
    if os.name == "nt":
        # Use the native Windows lifecycle implementation. The old PowerShell
        # wrapper translated the shared Bash script through Git Bash, which
        # corrupted Windows paths such as ``D:\\work`` before execution.
        windows_launcher = ROOT / "scripts" / "dev" / "local_debug_windows.py"
        return subprocess.call([sys.executable, str(windows_launcher)], cwd=ROOT)
    else:
        os.execv(str(launcher), ["local_debug.sh"])
    raise AssertionError("local environment launcher returned unexpectedly")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="build.py",
        description="AlgoRover 本地开发、Runtime 构建、交付校验与发布工具。",
        epilog="Windows 使用 build.cmd；local 会构建并启动，dev 只启动已有的本地服务。",
    )
    commands = parser.add_subparsers(dest="command", required=True, title="子命令")
    plugin_parser = commands.add_parser("check-plugins", help="检查或迁移 Codex 插件配置")
    plugin_parser.add_argument("--migrate", action="store_true")
    verify_parser = commands.add_parser("verify", help="校验一个交付目录的清单、摘要和插件")
    verify_parser.add_argument("root", type=Path)
    local_parser = commands.add_parser("local", help="构建并启动完整隔离的本地开发环境")
    local_parser.add_argument("--plugin-cachebuster")
    local_parser.add_argument("--managed-python", type=Path)
    local_parser.add_argument("--uv-cache", type=Path)
    local_parser.add_argument("--reuse-dashboard-deps", action="store_true")
    local_parser.add_argument("--force", action="store_true", help="切换被旧进程挡住且安全退出失败时，强行结束后再继续")
    platform_parser = commands.add_parser("platform", help="在当前机器构建单产品 Runtime 候选")
    platform_parser.add_argument("product", choices=PRODUCTS)
    platform_parser.add_argument("target_id", nargs="?", help="native platform recipe with CPython ABI, e.g. macos-arm64-cp314")
    platform_parser.add_argument("version", nargs="?")
    platform_parser.add_argument("--output", type=Path)
    platform_parser.add_argument("--managed-python", type=Path)
    platform_parser.add_argument("--uv-cache", type=Path)
    platform_parser.add_argument("--reuse-dashboard-deps", action="store_true")
    platform_parser.add_argument("--manifest", type=Path)
    platform_parser.add_argument("--archive", type=Path)
    platform_parser.add_argument("--backtest-core-wheel", type=Path)
    platform_parser.add_argument("--backtest-core-sha256")
    platform_parser.add_argument("--backtest-core-source-identity")
    release_parser = commands.add_parser("release", help="将已验收的 Runtime 产物打包为交付目录")
    release_parser.add_argument("product", choices=PRODUCTS)
    release_parser.add_argument("selectors", nargs="*", help="可选版本号和产物目录；省略的版本与平台从产物清单读取")
    release_parser.add_argument("--environment", choices=("production",), default="production")
    release_parser.add_argument("--output", type=Path)
    release_parser.add_argument("--drop-platform", action="append", metavar="OS-ARCH", help="从本次发布中撤下一个已发布平台（如 linux-amd64）；该平台用户更新插件后会收到平台暂不支持，可重复")
    release_parser.add_argument("--accept-skill-changes", action="store_true", help="允许沿用内嵌 Skill 文字不同的已发布 Runtime；可执行代码不同仍须重建，已接受的差异写入报告")
    upload_parser = commands.add_parser("r2-upload", help="校验并上传单个产品到 R2（需要 --execute）")
    upload_parser.add_argument("root", type=Path)
    upload_parser.add_argument("--environment", choices=("production",), default="production")
    upload_parser.add_argument("--execute", action="store_true", required=True)
    upload_parser.add_argument("--files-only", action="store_true", help="内测：只上传 bootstrap/ 与 releases/，不改 production channel；上线时不带此参数再执行一次")
    github_parser = commands.add_parser("github-upload", help="校验并同步选定产品的公开插件仓库")
    github_parser.add_argument(
        "plugin_zips", nargs="*", type=Path,
        help="live，或一个 Live 插件 ZIP。写 live 时取最高版本；发布前需在终端输入 yes",
    )
    github_parser.add_argument("--branch", default="feat/refactoring")
    github_parser.add_argument("--execute", action="store_true", required=True)
    marketplace_parser = commands.add_parser("marketplace-sync", help="生成或发布官方 Git marketplace（需要明确分支）")
    marketplace_parser.add_argument(
        "plugin_zips", nargs="*", type=Path,
        help="live，或一个 Live 插件 ZIP。写 live 时取最高版本；--execute 前需在终端输入 yes",
    )
    spec = importlib.util.spec_from_file_location(
        "algorover_marketplace_sync", ROOT / "packaging" / "marketplace_sync.py"
    )
    assert spec is not None and spec.loader is not None
    marketplace = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(marketplace)
    marketplace_parser.add_argument("--branch", choices=marketplace.BRANCHES, required=True)
    marketplace_parser.add_argument("--output", type=Path, default=ROOT / "dist/algorover-marketplace")
    marketplace_parser.add_argument("--execute", action="store_true")
    clean_parser = commands.add_parser("clean-old-versions", help="删除当前 channel 和本机指针不再引用的旧版本；默认只打印")
    clean_parser.add_argument("--execute", action="store_true", help="真正删除。不带此参数时只列出将删除的路径")
    args = parser.parse_args(argv)
    if args.command == "marketplace-sync":
        return marketplace.synchronize(args)
    if args.command == "check-plugins":
        print(json.dumps(check_codex_plugins(migrate=args.migrate), sort_keys=True))
        return 0
    if args.command == "verify":
        return verify_delivery(args)
    if args.command == "local":
        return local_delivery(args)
    if args.command == "platform":
        return platform_artifact(args)
    if args.command == "release":
        args.version, args.artifacts = split_release_selectors(args.selectors)
        return release_delivery(args)
    if args.command == "r2-upload":
        return r2_upload(args.root.resolve(strict=True), args.environment, files_only=args.files_only)
    if args.command == "clean-old-versions":
        try:
            from clean_old_versions import clean
        except ModuleNotFoundError:
            from packaging.clean_old_versions import clean
        return clean(execute=args.execute)
    return github_upload(args)


if __name__ == "__main__":
    raise SystemExit(main())
