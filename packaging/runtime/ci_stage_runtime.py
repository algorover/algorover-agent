#!/usr/bin/env python3
"""Assemble one complete Runtime candidate on the current native build machine."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from email.parser import BytesParser
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import cast
import zipfile

from runtime_targets import target_recipe


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts.runtime.check_build_toolchain import require_version
from scripts.runtime import nautilus_version
_VERSIONING_SPEC = importlib.util.spec_from_file_location(
    "algorover_packaging_versioning", ROOT / "packaging" / "versioning.py"
)
assert _VERSIONING_SPEC is not None and _VERSIONING_SPEC.loader is not None
_versioning = importlib.util.module_from_spec(_VERSIONING_SPEC)
_VERSIONING_SPEC.loader.exec_module(_versioning)
PRODUCTS = _versioning.PRODUCTS
product_version = _versioning.product_version
stage_runtime_plugin = _versioning.stage_runtime_plugin
stage_python_project = _versioning.stage_python_project
PACKAGING_REQUIREMENTS = ROOT / "packaging" / "runtime" / "build-requirements.txt"
BUILD_REQUIREMENTS = PACKAGING_REQUIREMENTS.with_suffix(".in")
COMMON_PROJECTS = (
    ROOT / "python" / "algorover-core",
    ROOT / "apps" / "algorover-host",
)
LIVE_PROJECT = ROOT / "python" / "algorover-live"
GENERATED_FILESYSTEM_METADATA = frozenset((".DS_Store", "Thumbs.db", "desktop.ini"))
BACKTEST_CORE_DISTRIBUTION = "algorover-backtest-core"
BACKTEST_CORE_VERSION = "0.1.0"


def stage_python_prefix(prefix: Path, destination: Path) -> None:
    def ignored(directory: str, names: list[str]) -> set[str]:
        excluded = set(shutil.ignore_patterns("__pycache__", "*.pyc")(directory, names))
        for name in set(names) & GENERATED_FILESYSTEM_METADATA:
            path = Path(directory) / name
            if path.is_symlink() or path.is_junction() or not path.is_file():
                raise SystemExit("Python prefix filesystem metadata must be a regular file")
            excluded.add(name)
        return excluded

    shutil.copytree(prefix, destination, symlinks=False, ignore=ignored)


def run(command: list[str], *, cwd: Path = ROOT, env: dict[str, str] | None = None, capture: bool = False) -> str:
    try:
        completed = subprocess.run(command, cwd=cwd, env=env, check=True, text=True, stdout=subprocess.PIPE if capture else None)
    except FileNotFoundError as exc:
        if command and Path(command[0]).stem == "uv":
            raise SystemExit(
                "Runtime packaging requires uv>=0.11.18 on PATH; install a compatible uv release "
                "and retry the platform build."
            ) from exc
        raise
    return completed.stdout.strip() if capture else ""


def uv_executable() -> str:
    """Resolve uv even when its installer directory was not added to PATH."""
    found = executable_on_path("uv")
    if found:
        return found
    candidates = (
        Path.home() / "AppData" / "Roaming" / "Python" / "Python312" / "Scripts" / "uv.exe",
        Path.home() / ".local" / "bin" / "uv.exe",
        Path.home() / ".local" / "bin" / "uv",
    )
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return "uv"


def build_project_wheel(python: Path, project: Path, wheelhouse: Path, environment: dict[str, str]) -> None:
    # The repository has a build.py command router. Isolate module lookup so
    # Python executes the frontend installed in the build environment.
    run(
        [str(python), "-I", "-m", "build", "--wheel", "--no-isolation",
         "--outdir", str(wheelhouse), str(project)],
        env=environment,
    )


def npm_executable() -> str:
    found = executable_on_path("npm")
    if found:
        return found
    candidate = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "nodejs" / "npm.cmd"
    return str(candidate) if candidate.is_file() else "npm"


def executable_on_path(command: str) -> str | None:
    """Resolve a bare build-tool command from PATH on supported platforms."""
    extensions = ("",)
    if os.name == "nt":
        path_extensions = tuple(
            suffix
            for suffix in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep)
            if suffix
        )
        if not any(command.casefold().endswith(suffix.casefold()) for suffix in path_extensions):
            extensions = path_extensions
    for directory in os.get_exec_path():
        for extension in extensions:
            candidate = Path(directory) / f"{command}{extension}"
            if candidate.is_file() and (os.name == "nt" or os.access(candidate, os.X_OK)):
                return str(candidate)
    return None


def target(target_id: str) -> dict:
    try:
        return target_recipe(target_id)
    except ValueError as error:
        raise SystemExit(str(error)) from error


def staged_python(root: Path) -> Path:
    if os.name == "nt":
        return root / "runtime" / "python" / "python.exe"
    bin_dir = root / "runtime" / "python" / "bin"
    unversioned = bin_dir / "python3"
    if unversioned.is_file():
        return unversioned
    candidates = sorted(bin_dir.glob("python3.*"))
    if candidates:
        return candidates[0]
    return unversioned


def environment_python(root: Path) -> Path:
    return root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def supplied_managed_python(path: Path, expected_version: str) -> tuple[Path, Path]:
    python = path.expanduser().resolve(strict=True)
    if not python.is_file() or python.is_symlink():
        raise SystemExit(f"supplied managed Python is not a regular file: {python}")
    script = (
        "import json,sys,sysconfig;"
        "assert sys.implementation.name=='cpython' and sys.version_info>=(3,12);"
        "assert not sysconfig.get_config_var('Py_GIL_DISABLED');"
        "assert sys.prefix==sys.base_prefix, 'supply a pristine base interpreter, not a venv';"
        "print(json.dumps({'version':sys.version.split()[0],'prefix':sys.prefix}))"
    )
    try:
        identity = json.loads(run([str(python), "-I", "-B", "-c", script], capture=True))
    except (subprocess.CalledProcessError, json.JSONDecodeError, TypeError) as error:
        raise SystemExit(f"cannot inspect supplied managed Python: {python}") from error
    if not isinstance(identity, dict) or set(identity) != {"version", "prefix"} or not isinstance(identity["prefix"], str):
        raise SystemExit(f"supplied managed Python identity is invalid: {python}")
    # Interpreters installed by Homebrew and similar managers commonly expose
    # sys.prefix through a stable alias (for example, /opt/homebrew/opt/...).
    # The alias is a valid interpreter identity; reject neither it nor the
    # installation merely because the spelling contains a symlink. Resolve it
    # once before staging so copying and subsequent manifests use one identity.
    prefix = Path(identity["prefix"]).resolve()
    actual = str(identity["version"])
    expected = expected_version.split(".")
    if (not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", actual)
            or actual.split(".")[:len(expected)] != expected or not prefix.is_dir()):
        raise SystemExit(f"supplied managed Python must be CPython {expected_version}: {python}")
    return python, prefix


def prepare_managed_python(
    uv: str,
    version: str,
    environment: dict[str, str],
    supplied: Path | None = None,
) -> tuple[Path, Path]:
    if supplied is not None:
        return supplied_managed_python(supplied, version)
    managed = Path(environment["UV_PYTHON_INSTALL_DIR"])
    # uv owns version/architecture directories, install locking and atomic activation.
    # An existing exact installation makes this command a local, idempotent check.
    command = [
        uv, "python", "install", version, "--install-dir", str(managed),
        "--managed-python", "--no-bin", "--no-registry",
    ]
    if environment.get("ALGOROVER_RUNTIME_REINSTALL") == "1":
        command.append("--reinstall")
    print(f"Managed Python input directory: {managed}", flush=True)
    run(command, env=environment)
    python = Path(run(
        [uv, "python", "find", version, "--managed-python", "--no-python-downloads"],
        env=environment,
        capture=True,
    ))
    return supplied_managed_python(python, version)


def tree_digest(root: Path) -> str:
    digest = hashlib.sha256(b"AlgoRover Runtime Component V1\x00")
    for path in sorted(item for item in root.rglob("*") if item.is_file() and not item.is_symlink()):
        if path.name in GENERATED_FILESYSTEM_METADATA:
            continue
        name = path.relative_to(root).as_posix().encode()
        try:
            data_digest = hashlib.sha256(path.read_bytes()).digest()
        except FileNotFoundError:
            # Some files can disappear from a copied Python prefix while the
            # slimming pass finishes; digest the complete remaining tree.
            continue
        digest.update(len(name).to_bytes(4, "big") + name + data_digest)
    return f"sha256:{digest.hexdigest()}"


# A wheel built from older source still imports, so the Runtime refuses what Live calls directly.
LIVE_NATIVE_BINDINGS_CHECK = (
    "from nautilus_trader.core import nautilus_pyo3 as native;"
    "assert hasattr(native.bitget.BitgetHttpClient, 'get_account_settings'),"
    "'the Nautilus wheel has no BitgetHttpClient.get_account_settings; rebuild it from the current fork'"
)
ASTER_NATIVE_BINDINGS_CHECK = (
    "from nautilus_trader.adapters.aster.data import AsterDataClient;"
    "from nautilus_trader.adapters.aster.execution import AsterExecutionClient;"
    "from nautilus_trader.adapters.aster.config import AsterExecClientConfig;"
    "assert all(callable(getattr(c, 'opening_health_ok', None)) for c in (AsterDataClient, AsterExecutionClient)),"
    "'the Nautilus wheel has no Aster recovery health contract; rebuild it';"
    "assert {'account_address','private_key'} <= set(AsterExecClientConfig.__struct_fields__),"
    "'the Nautilus wheel has no Aster Agent configuration; rebuild it'"
)


def nautilus_vendor_identity() -> dict[str, str]:
    return {"algorithm": "algorover-runtime-component-v1", "digest": tree_digest(ROOT / "vendor" / "nautilus_trader")}


def file_digest(path: Path) -> str:
    return f"sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}"


def validate_backtest_core_wheel(path: Path, expected_sha256: str | None, source_identity: str) -> dict[str, str]:
    try:
        wheel = path.expanduser().resolve(strict=True)
    except FileNotFoundError as error:
        raise SystemExit(f"backtest core wheel is missing: {path}") from error
    if not wheel.is_file() or wheel.is_symlink() or not wheel.name.startswith("algorover_backtest_core-0.1.0-") or not wheel.name.endswith(".whl"):
        raise SystemExit("backtest core wheel distribution identity differs")
    try:
        with zipfile.ZipFile(wheel) as archive:
            names = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA") and "/" not in name.removesuffix("/METADATA")]
            if len(names) != 1:
                raise SystemExit("backtest core wheel metadata is missing or ambiguous")
            metadata = BytesParser().parsebytes(archive.read(names[0]))
    except (OSError, zipfile.BadZipFile, KeyError) as error:
        raise SystemExit("backtest core wheel is invalid") from error
    if metadata.get("Name") != BACKTEST_CORE_DISTRIBUTION or metadata.get("Version") != BACKTEST_CORE_VERSION:
        raise SystemExit("backtest core wheel distribution identity differs")
    digest = file_digest(wheel)
    if expected_sha256 is not None and digest != expected_sha256:
        raise SystemExit("backtest core wheel SHA-256 differs")
    if not re.fullmatch(r"git:[0-9a-f]{40}", source_identity):
        raise SystemExit("backtest core wheel source identity differs")
    return {"distribution": BACKTEST_CORE_DISTRIBUTION, "version": BACKTEST_CORE_VERSION, "filename": wheel.name, "sha256": digest, "source_identity": source_identity}


def stage_backtest_core_wheel(source: Path, wheelhouse: Path) -> Path:
    wheelhouse.mkdir(parents=True, exist_ok=True)
    destination = wheelhouse / source.name
    shutil.copyfile(source, destination)
    if destination.read_bytes() != source.read_bytes():
        raise SystemExit("staged backtest core wheel bytes differ")
    return destination


def backtest_core_install_command(uv: str, python: Path, wheel: Path) -> list[str]:
    return [uv, "pip", "install", "--python", str(python), "--break-system-packages", "--offline", "--no-deps", str(wheel)]


def text_file_digest(path: Path) -> str:
    """Hash text inputs canonically so Windows CRLF checkouts match LOCKS.json."""
    data = path.read_bytes().replace(b"\r\n", b"\n")
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def reviewed_dependency_lock(product: str, target_id: str) -> Path:
    lock_root = ROOT / "packaging" / "runtime" / "locks"
    authority_path = lock_root / "LOCKS.json"
    try:
        authority = json.loads(authority_path.read_text(encoding="utf-8"))
        product_authority = authority["products"][product]
        expected = product_authority["targets"][target_id]
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as error:
        raise SystemExit(f"reviewed Runtime dependency lock is missing or invalid for {product}/{target_id}; generate and review that target lock explicitly") from error
    if (
        authority.get("schema") != "algorover-runtime-dependency-locks-v1"
        or str(expected.get("python_version", authority.get("python_version", ""))).split(".")[:2] != target(target_id)["python"]["version"].split(".")
        or product_authority.get("input_path") != f"packaging/runtime/runtime-requirements-{product}.in"
        or product_authority.get("input_sha256") != text_file_digest(ROOT / "packaging" / "runtime" / f"runtime-requirements-{product}.in")
        or expected.get("path") != f"{product}/{target_id}.txt"
    ):
        raise SystemExit("reviewed Runtime dependency lock authority differs")
    dependency_lock = lock_root / expected["path"]
    if not dependency_lock.is_file() or text_file_digest(dependency_lock) != expected.get("sha256"):
        raise SystemExit(f"reviewed Runtime dependency lock differs: {dependency_lock}")
    return dependency_lock


def validate_product_launchers(prefix: Path, output: Path) -> None:
    environment = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in {"SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "LANG", "LC_ALL"}
    }
    environment.update(
        {
            "PATH": str(output / "no-system-path"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "ALGOROVER_HOME": str(output / "launcher-live-state"),
        }
    )
    if os.name == "nt":
        commands = [[os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", str(prefix / "Scripts" / "algorover.cmd"), "--help"]]
    else:
        commands = [[str(prefix / "bin" / "algorover"), "--help"]]
    for command in commands:
        run(command, env=environment)


def installed_dependencies_match_lock(web_app: Path) -> bool:
    """Whether ``node_modules`` is an install of the current ``package-lock.json``.

    npm records what it installed in ``node_modules/.package-lock.json``. An install left
    from an older lockfile (a dependency added, removed or upgraded since) does not match.
    Optional packages for other platforms are absent by design and are not required.
    """
    try:
        locked = json.loads((web_app / "package-lock.json").read_text(encoding="utf-8"))["packages"]
        installed = json.loads((web_app / "node_modules" / ".package-lock.json").read_text(encoding="utf-8"))["packages"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if not isinstance(locked, dict) or not isinstance(installed, dict):
        return False
    for path, entry in locked.items():
        if not path.startswith("node_modules/") or not isinstance(entry, dict):
            continue
        present = installed.get(path)
        if present is None and entry.get("optional"):
            continue
        if not isinstance(present, dict) or present.get("version") != entry.get("version"):
            return False
    return all(path in locked for path in installed)


def build_web_app(web_app: Path, *, reuse_dependencies: bool) -> None:
    npm = npm_executable()
    node_dir = str(Path(npm).resolve().parent) if Path(npm).is_file() else None
    environment = os.environ.copy()
    # Lockfiles contain registry hosts from multiple builders. npm's default
    # only replaces npmjs URLs, so use the caller's configured registry for all.
    if not any(key.lower() == "npm_config_replace_registry_host" for key in environment):
        environment["npm_config_replace_registry_host"] = "always"
    if node_dir:
        environment["PATH"] = node_dir + os.pathsep + environment.get("PATH", "")
    # Reuse only an install of the current lockfile; anything else is installed again.
    if not (reuse_dependencies and installed_dependencies_match_lock(web_app)):
        if reuse_dependencies:
            print(f"{web_app.name}: node_modules does not match package-lock.json; running npm ci", file=sys.stderr)
        run([npm, "ci", "--ignore-scripts"], cwd=web_app, env=environment)
    run([npm, "run", "build"], cwd=web_app, env=environment)


def stage_mcp_app(source: Path, destination: Path) -> None:
    resources = ("onboarding.html", "confirmation.html", "search-results.html", "view.html", "activities.html")
    missing = [name for name in resources if not (source / "dist" / name).is_file()]
    if missing:
        raise SystemExit(f"built MCP App resources are missing: {', '.join(missing)}")
    destination.mkdir(parents=True)
    for resource in resources:
        shutil.copyfile(source / "dist" / resource, destination / resource)


def distribution_info(python: Path, name: str) -> tuple[str, Path]:
    script = "import importlib.metadata as m,pathlib,sys;d=m.distribution(sys.argv[1]);print(d.version);print(pathlib.Path(d.locate_file('')).resolve())"
    lines = run([str(python), "-I", "-B", "-c", script, name], capture=True).splitlines()
    if len(lines) != 2:
        raise SystemExit(f"cannot locate installed distribution: {name}")
    package_name = name.replace("-", "_")
    return lines[0], Path(lines[1]) / package_name


def load_operation_registry_digest() -> str:
    """Load the Host contract after its source root is added for packaging."""
    operation = importlib.import_module("algorover_runtime_host.contracts.operation")
    factory_value = getattr(operation, "first_operation_registry", None)
    if not callable(factory_value):
        raise TypeError("Host operation contract must expose first_operation_registry")
    factory = cast(Callable[[], object], factory_value)
    digest = getattr(factory(), "registry_digest", None)
    if not isinstance(digest, str):
        raise TypeError("Host operation registry digest must be a string")
    return digest


def find_nautilus_wheel(target_id: str, build_python: Path | None = None) -> Path:
    version = nautilus_version.checked_version(ROOT)
    abi = target_id.rsplit("-", 1)[1]
    target(target_id)
    tag = {
        "macos-arm64": "macosx_15_0_arm64",
        "macos-x86_64": "macosx_15_0_x86_64",
        "windows-amd64": "win_amd64",
        "linux-amd64-glibc235": "manylinux_2_35_x86_64",
        "linux-arm64-glibc235": "manylinux_2_35_aarch64",
    }[target_id.rsplit("-cp", 1)[0]]
    wheel_root = ROOT / "vendor" / "wheels" / "nautilus_trader" / version
    expected_name = f"nautilus_trader-{version}-{abi}-{abi}-{tag}.whl"
    matches = [path for path in wheel_root.glob(expected_name) if path.is_file()]
    if matches:
        print(f"Reusing Nautilus wheel: {matches[0]}", flush=True)
    if not matches and build_python is not None:
        print(f"Nautilus wheel missing; building {expected_name}", flush=True)
        script = ROOT / "scripts" / "runtime" / "build_nautilus_wheel.sh"
        if os.name == "nt":
            command = ["cmd.exe", "/d", "/c", str(script.with_suffix(".bat"))]
        else:
            command = ["bash", str(script)]
        environment = dict(os.environ)
        environment["NAUTILUS_PYTHON"] = str(build_python)
        uv = uv_executable()
        environment["PATH"] = f"{Path(uv).parent}{os.pathsep}{environment.get('PATH', '')}"
        run(command, env=environment)
        matches = [path for path in wheel_root.glob(expected_name) if path.is_file()]
    if len(matches) != 1:
        raise SystemExit(f"expected one native {abi} Nautilus wheel for {target_id}; found {len(matches)}")
    nautilus_version.validate_wheel(matches[0], version)
    return matches[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--product", choices=PRODUCTS, required=True)
    parser.add_argument("--target-id", required=True)
    parser.add_argument("--release-version", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--backtest-core-wheel", type=Path)
    parser.add_argument("--backtest-core-sha256")
    parser.add_argument("--backtest-core-source-identity")
    parser.add_argument(
        "--managed-python",
        type=Path,
        help="reuse a pristine managed CPython matching the target minor/ABI",
    )
    parser.add_argument(
        "--reuse-dashboard-deps",
        action="store_true",
        help="local-only: reuse existing node_modules after verifying it is present",
    )
    args = parser.parse_args(argv)
    nautilus_version.checked_version(ROOT)
    if args.release_version != product_version(args.product):
        raise SystemExit(f"--release-version must match packaging/{args.product}/VERSION {product_version(args.product)}")
    selected = target(args.target_id)
    output = args.output.resolve()
    if output.exists():
        raise SystemExit(f"Runtime output already exists: {output}")
    output.mkdir(parents=True)
    cache_root = Path(os.environ.get("ALGOROVER_RUNTIME_CACHE", str(ROOT / ".local" / "cache" / "algorover-runtime"))).expanduser().resolve()
    cleanup_roots = [output, *(parent for parent in output.parents if parent.name == ".build")]
    if any(cache_root.is_relative_to(root) for root in cleanup_roots):
        raise SystemExit("ALGOROVER_RUNTIME_CACHE must be outside the temporary Runtime build directory")
    cache_root.mkdir(parents=True, exist_ok=True)
    environment = {
        **os.environ,
        "UV_PYTHON_INSTALL_DIR": str(cache_root / "managed-python"),
        "UV_PYTHON_NO_REGISTRY": "1",
        "UV_CACHE_DIR": os.environ.get("UV_CACHE_DIR", str(cache_root / "uv")),
        "NPM_CONFIG_CACHE": os.environ.get("NPM_CONFIG_CACHE", str(cache_root / "npm")),
    }
    # A caller may have an activated virtualenv (and its interpreter search
    # path) while invoking the delivery command.  Runtime staging must use
    # only the managed interpreter prefix; otherwise `uv pip check` can see
    # unrelated global distributions such as duplicate pip/wheel installs.
    for key in ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH"):
        environment.pop(key, None)
    environment["PYTHONNOUSERSITE"] = "1"
    uv = uv_executable()
    uv_version = require_version("uv", run([uv, "--version"], capture=True), "0.11.18")
    version = selected["python"]["version"]
    managed_python, prefix = prepare_managed_python(uv, version, environment, args.managed_python)
    version = run([str(managed_python), "-I", "-B", "-c", "import sys;print(sys.version.split()[0])"], capture=True)
    stage = output / "stage"
    stage_python_prefix(prefix, stage / "runtime" / "python")
    python = staged_python(stage)
    if not python.is_file():
        raise SystemExit(f"staged Python is missing: {python}")

    dashboard = ROOT / "apps" / "live-dashboard"
    mcp_app = ROOT / "apps" / "mcp-app"
    # Use the persistent local cache passed by the delivery entry; callers can
    # override it with NPM_CONFIG_CACHE when an isolated cache is required.
    os.environ.setdefault("npm_config_cache", environment["NPM_CONFIG_CACHE"])
    build_web_app(dashboard, reuse_dependencies=args.reuse_dashboard_deps)
    build_web_app(mcp_app, reuse_dependencies=args.reuse_dashboard_deps)

    configured_wheel = args.backtest_core_wheel or (Path(os.environ["ALGOROVER_BACKTEST_CORE_WHEEL"]) if os.environ.get("ALGOROVER_BACKTEST_CORE_WHEEL") else None)
    configured_source = args.backtest_core_source_identity or os.environ.get("ALGOROVER_BACKTEST_CORE_SOURCE_IDENTITY")
    if configured_wheel is None or configured_source is None:
        raise SystemExit("backtest core wheel and source identity are required")
    backtest_core_identity = validate_backtest_core_wheel(
        configured_wheel,
        args.backtest_core_sha256 or os.environ.get("ALGOROVER_BACKTEST_CORE_SHA256"),
        configured_source,
    )
    wheelhouse = output / "wheelhouse"; wheelhouse.mkdir()
    backtest_core_wheel = stage_backtest_core_wheel(configured_wheel.resolve(strict=True), wheelhouse)
    build_environment = output / "build-environment"
    run([uv, "venv", "--python", str(managed_python), str(build_environment)], env=environment)
    build_python = environment_python(build_environment)
    replay = environment.get("ALGOROVER_BUILD_TOOLS_LOCKED") == "1"
    run([uv, "pip", "install", "--python", str(build_python),
         *(["--require-hashes", "--no-deps"] if replay else []),
         "--requirement", str(PACKAGING_REQUIREMENTS if replay else BUILD_REQUIREMENTS)], env=environment)
    project_sources = output / "project-sources"
    projects = [
        stage_python_project(project, project_sources / project.name, args.release_version)
        for project in (*COMMON_PROJECTS, LIVE_PROJECT)
    ]
    for project in projects:
        build_project_wheel(build_python, project, wheelhouse, environment)
    nautilus = find_nautilus_wheel(args.target_id, build_python)
    dependency_lock = reviewed_dependency_lock(args.product, args.target_id)
    run(
        [
            uv, "pip", "install", "--python", str(python),
            "--break-system-packages",
            "--require-hashes", "--only-binary", ":all:",
            "--no-deps", "--requirement", str(dependency_lock),
        ],
        env=environment,
    )
    run([uv, "pip", "install", "--python", str(python), "--break-system-packages", "--no-deps", str(nautilus)], env=environment)
    run(backtest_core_install_command(uv, python, backtest_core_wheel), env=environment)
    wheels = [str(path) for path in sorted(wheelhouse.glob("*.whl"))]
    wheels.remove(str(backtest_core_wheel))
    run([uv, "pip", "install", "--python", str(python), "--break-system-packages", "--no-deps", *wheels], env=environment)
    run([uv, "pip", "check", "--python", str(python)], env=environment)
    shutil.copyfile(dependency_lock, stage / "DEPENDENCIES.lock")
    build_tools = json.loads(run([
        str(build_python), "-I", "-B", "-c",
        "import importlib.metadata as m,json;print(json.dumps({d.metadata['Name']:d.version for d in m.distributions()}))",
    ], capture=True))
    (stage / "BUILD-TOOLS.json").write_text(json.dumps({
        "schema": "algorover-runtime-build-tools-v1", "python": version,
        "uv": uv_version, "node": run(["node", "--version"], capture=True),
        "npm": run([npm_executable(), "--version"], capture=True),
        "packaging": build_tools, "locked_build_tools": replay,
        "nautilus_wheel": {"filename": nautilus.name, "sha256": file_digest(nautilus), "vendor": nautilus_vendor_identity()},
        "backtest_core_wheel": backtest_core_identity,
    }, sort_keys=True) + "\n", encoding="utf-8")
    run(
        [
            sys.executable,
            str(ROOT / "packaging" / "runtime" / "slim_prefix.py"),
            "--prefix",
            str(stage / "runtime" / "python"),
            "--product",
            args.product,
        ]
    )
    validate_product_launchers(stage / "runtime" / "python", output)

    shutil.copytree(ROOT / "contracts", stage / "contracts")
    plugins = stage / "plugins"
    stage_runtime_plugin(plugins / "algorover-live", args.product, args.release_version)
    stage_mcp_app(mcp_app, stage / "apps" / "mcp-app")
    shutil.copytree(ROOT / "packaging" / "licenses", stage / "licenses")
    run([sys.executable, str(ROOT / "packaging" / "runtime" / "generate_sbom.py"), "--python", str(python), "--runtime-name", f"algorover-{args.product}-{args.target_id}-{args.release_version}", "--output", str(stage / "SBOM.spdx.json")])
    modules = ["algorover_runtime_host", "algorover_core", "algorover_backtest_core", "algorover", "nautilus_trader", "matplotlib"]
    if selected["capabilities"]["longbridge"]:
        modules.append("longbridge")
    if args.product == "live" and selected["capabilities"]["coinbase_intl_sdk"]:
        modules.extend(["coinbase.deribit", "aiohttp", "nautilus_trader.adapters.coinbase_intl.transport"])
    validation = [sys.executable, str(ROOT / "packaging" / "runtime" / "validate_prefix.py"), "--python", str(python), "--version", version]
    for module in modules: validation += ["--module", module]
    run(validation)
    run([str(python), "-I", "-B", "-c", LIVE_NATIVE_BINDINGS_CHECK])
    run([str(python), "-I", "-B", "-c", ASTER_NATIVE_BINDINGS_CHECK])

    sys.path[:0] = [str(ROOT / "apps" / "algorover-host" / "src"), str(ROOT / "python" / "algorover-core" / "src")]
    operation_registry_digest = load_operation_registry_digest()
    executable = python.relative_to(stage).as_posix()
    distribution_components = []
    for distribution, component_name in (
        ("algorover-runtime-host", "algorover-host"),
        ("algorover-core", "algorover-core"),
        ("algorover-backtest-core", "algorover-backtest-core"),
        ("algorover", "algorover-live"),
    ):
        component_version, component_root = distribution_info(python, distribution)
        component_digest = backtest_core_identity["sha256"] if distribution == "algorover-backtest-core" else tree_digest(component_root)
        distribution_components.append({"name": component_name, "version": component_version, "tree_digest": component_digest})
    distribution_components.append({"name": "python-runtime", "version": version, "tree_digest": tree_digest(stage / "runtime" / "python")})
    distribution_components.sort(key=lambda item: item["name"])
    target_value = {
        "os": selected["os"], "arch": selected["arch"],
        "minimum_os_version": selected.get("minimum_os_version"),
        "libc_family": selected.get("libc_family"),
        "minimum_libc_version": selected.get("minimum_libc_version"),
        "archive_format": selected["archive_format"],
    }
    spec = {
        "release_version": args.release_version,
        "build_input_identity": {"backtest_core": backtest_core_identity, "nautilus_vendor": nautilus_vendor_identity()},
        "target": target_value,
        "python": {"implementation": "cpython", "version": version, "abi": selected["python"]["abi"], "executable": executable, "isolated": True, "user_site_enabled": False},
        "profiles": [args.product],
        "components": distribution_components,
        "capabilities": {
            name: {
                "available": bool(available),
                "reason": None if available else "product_or_target_not_supported",
            }
            for name, available in selected["capabilities"].items()
        },
        "sbom_path": "SBOM.spdx.json",
        "operation_registry_digest": operation_registry_digest,
        "executable_paths": [executable],
    }
    spec_path = output / "runtime-build-spec.json"
    spec_path.write_text(json.dumps(spec, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    run([sys.executable, str(ROOT / "packaging" / "runtime" / "build_runtime.py"), "prepare", "--source", str(stage), "--spec", str(spec_path), "--archive", str(output / f"algorover-{args.product}-runtime-{args.target_id}.zip"), "--request", str(output / "manifest-request.json")])
    # Pristine managed Python is a persistent input reused across builds.
    shutil.rmtree(build_environment, ignore_errors=True)
    shutil.rmtree(wheelhouse, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
