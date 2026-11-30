"""Remove delivery and local Runtime copies that the current pointers no longer name, and local
Nautilus wheels of versions no checkout here pins."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess

try:
    from local_runtime_home import local_runtime_home
    from platform_build_home import _drive_build_directory, _output_token
    from versioning import PRODUCTS, SEMVER
except ModuleNotFoundError:
    from packaging.local_runtime_home import local_runtime_home
    from packaging.platform_build_home import _drive_build_directory, _output_token
    from packaging.versioning import PRODUCTS, SEMVER


ROOT = Path(__file__).resolve().parents[1]
RELEASE_NAME = re.compile(r"^[0-9a-f]{16}$|^[0-9a-f]{64}$")
BUILD_TOKEN = re.compile(r"^[0-9a-f]{8}$")
CANDIDATE_PREFIXES = (".c-", ".candidate-", ".repair-")


class Plan:
    def __init__(self) -> None:
        self.remove: list[Path] = []
        self.skipped: list[str] = []

    def add(self, path: Path) -> None:
        if path.is_symlink():
            raise ValueError(f"refusing to follow a symlink: {path}")
        self.remove.append(path)


def _read_json(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"expected a JSON file: {path}")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected a JSON object: {path}")
    return value


def _without_nested(paths: list[Path]) -> list[Path]:
    kept: list[Path] = []
    for path in sorted(paths, key=lambda item: len(item.parts)):
        if any(path == parent or path.is_relative_to(parent) for parent in kept):
            continue
        kept.append(path)
    return kept


def _channel_file(root: Path) -> Path | None:
    repository = root / "repository"
    if repository.is_symlink() or not repository.is_dir():
        return None
    found = [path for path in repository.glob("*/channels/*.json") if path.is_file() and not path.is_symlink()]
    if len(found) != 1:
        return None
    return found[0]


def delivery_removals(root: Path, plan: Plan) -> None:
    """Drop release, bootstrap and plugin ZIP copies the delivery channel does not name."""
    channel_path = _channel_file(root)
    if channel_path is None:
        return
    channel = _read_json(channel_path)
    targets = channel.get("targets")
    bootstrap = channel.get("bootstrap")
    if not isinstance(targets, list) or not isinstance(bootstrap, dict) or not isinstance(bootstrap.get("version"), str):
        plan.skipped.append(f"{root}: channel 没有可识别的当前版本")
        return
    current = set()
    for target in targets:
        if not isinstance(target, dict):
            plan.skipped.append(f"{root}: channel target 无法识别，未清理该交付目录")
            return
        version, system, arch = target.get("release_version"), target.get("os"), target.get("arch")
        if not all(isinstance(item, str) for item in (version, system, arch)) or SEMVER.fullmatch(version) is None:
            plan.skipped.append(f"{root}: channel target 无法识别，未清理该交付目录")
            return
        current.add((version, f"{system}-{arch}"))
    product_root = channel_path.parent.parent
    releases = product_root / "releases"
    if releases.is_dir() and not releases.is_symlink():
        for version_dir in releases.iterdir():
            if version_dir.is_symlink() or not version_dir.is_dir() or SEMVER.fullmatch(version_dir.name) is None:
                continue
            stale = [child for child in version_dir.iterdir() if child.is_dir() and not child.is_symlink() and (version_dir.name, child.name) not in current]
            kept = [child for child in version_dir.iterdir() if child.is_dir() and not child.is_symlink() and (version_dir.name, child.name) in current]
            if kept:
                for child in stale:
                    plan.add(child)
            elif stale or not any(version_dir.iterdir()):
                plan.add(version_dir)
    bootstrap_root = product_root / "bootstrap"
    if bootstrap_root.is_dir() and not bootstrap_root.is_symlink():
        for version_dir in bootstrap_root.iterdir():
            if version_dir.is_symlink() or not version_dir.is_dir() or SEMVER.fullmatch(version_dir.name) is None:
                continue
            if version_dir.name != bootstrap["version"]:
                plan.add(version_dir)
    report_path = root / "build-report.json"
    artifacts = root / "plugin-artifacts"
    if report_path.is_file() and artifacts.is_dir() and not report_path.is_symlink() and not artifacts.is_symlink():
        report = _read_json(report_path)
        plugins = report.get("plugins")
        if isinstance(plugins, list):
            names = {Path(str(item.get("archive", ""))).name for item in plugins if isinstance(item, dict)}
            names.discard("")
            for archive in artifacts.glob("*.zip"):
                if archive.is_file() and not archive.is_symlink() and archive.name not in names:
                    plan.add(archive)


def _runtime_names(runtime_id: object) -> set[str] | None:
    if not isinstance(runtime_id, str) or not runtime_id.startswith("sha256:") or not RELEASE_NAME.fullmatch(runtime_id.removeprefix("sha256:")[:64]):
        return None
    digest = runtime_id.removeprefix("sha256:")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None
    return {digest[:16], digest}


def runtime_removals(home: Path, plan: Plan) -> None:
    """Drop installed releases and plugin stages other than the current pointers."""
    if home.is_symlink() or not home.is_dir():
        return
    pointer_path = home / "runtime" / "current.json"
    if pointer_path.is_file():
        names = _runtime_names(_read_json(pointer_path).get("current_runtime_id"))
        releases = home / "runtime" / "releases"
        if names is None:
            plan.skipped.append(f"{home}: current.json 没有当前 Runtime，未清理 releases")
        elif not releases.is_dir() or releases.is_symlink():
            plan.skipped.append(f"{home}: 没有 releases 目录")
        elif not any((releases / name).is_dir() and not (releases / name).is_symlink() for name in names):
            plan.skipped.append(f"{home}: 当前 Runtime 目录不存在，未清理其他 releases")
        else:
            for child in releases.iterdir():
                if child.name in names:
                    continue
                if child.is_symlink():
                    raise ValueError(f"refusing to follow a symlink: {child}")
                if child.name.startswith(CANDIDATE_PREFIXES) or RELEASE_NAME.fullmatch(child.name):
                    plan.add(child)
    prepared = home / "runtime" / "prepared"
    if prepared.is_dir() and not prepared.is_symlink():
        for relative in ("releases", "probes"):
            directory = prepared / relative
            if directory.is_dir() and not directory.is_symlink():
                for child in directory.iterdir():
                    if not child.is_symlink():
                        plan.add(child)
    downloads = home / "downloads"
    if downloads.is_dir() and not downloads.is_symlink():
        for child in downloads.iterdir():
            if not child.is_symlink():
                plan.add(child)
    stages = home / "plugins" / "stages"
    pointers = list((home / "plugins").glob("current-*.json")) if (home / "plugins").is_dir() else []
    current_stages: set[str] = set()
    for pointer in pointers:
        if pointer.is_symlink():
            continue
        stage_id = _read_json(pointer).get("current_stage_id")
        if isinstance(stage_id, str) and stage_id.startswith("sha256:"):
            current_stages.add(stage_id.removeprefix("sha256:"))
    if stages.is_dir() and not stages.is_symlink():
        if not current_stages or not any((stages / name).is_dir() for name in current_stages):
            plan.skipped.append(f"{home}: 当前插件 stage 不存在，未清理其他 stage")
        else:
            for child in stages.iterdir():
                if child.name in current_stages:
                    continue
                if child.is_symlink():
                    raise ValueError(f"refusing to follow a symlink: {child}")
                if child.name.startswith(".candidate-") or re.fullmatch(r"[0-9a-f]{64}", child.name):
                    plan.add(child)


def _current_build_tokens(root: Path, product: str) -> set[str]:
    outputs = [root / "dist" / f"algorover-{product}-production", root / ".local" / "algorover-delivery" / product]
    artifacts = root / "dist" / "runtime-artifacts" / product
    if artifacts.is_dir() and not artifacts.is_symlink():
        outputs.append(artifacts)
        outputs.extend(path for path in artifacts.iterdir() if path.is_dir() and not path.is_symlink())
    return {_output_token(path) for path in outputs if path.exists()}


def build_cache_removals(root: Path, plan: Plan) -> None:
    """Drop empty or superseded Windows build-token directories."""
    cache = _drive_build_directory(root)
    if cache is None or cache.is_symlink() or not cache.is_dir():
        return
    for product in PRODUCTS:
        directory = cache / product
        if directory.is_symlink() or not directory.is_dir():
            continue
        current = _current_build_tokens(root, product)
        for child in directory.iterdir():
            if child.is_symlink() or not child.is_dir() or BUILD_TOKEN.fullmatch(child.name) is None:
                continue
            has_file = any(path.is_file() for path in child.rglob("*"))
            if has_file and child.name in current:
                continue
            plan.add(child)


def _git(root: Path, *arguments: str) -> str | None:
    try:
        done = subprocess.run(["git", *arguments], cwd=root, capture_output=True, text=True, check=False)
    except OSError:
        return None
    return done.stdout if done.returncode == 0 else None


def nautilus_wheel_removals(root: Path, plan: Plan) -> None:
    """Drop untracked wheel files of Nautilus versions no checkout here still pins.

    Kept: the working tree's ``vendor/nautilus_trader/VERSION`` and the version each local branch
    tip and its upstream pin, so switching to or pulling a branch does not need a rebuild. Files Git tracks (the reviewed
    manifest, checksums and receipts of older versions) are never removed."""
    wheels = root / "vendor" / "wheels" / "nautilus_trader"
    if wheels.is_symlink() or not wheels.is_dir():
        return
    version_file = root / "vendor" / "nautilus_trader" / "VERSION"
    branches = _git(root, "for-each-ref", "--format=%(refname) %(upstream)", "refs/heads")
    tracked = _git(root, "ls-files", "-z", "--", "vendor/wheels/nautilus_trader")
    if not version_file.is_file() or branches is None or tracked is None:
        plan.skipped.append(f"{wheels}: 无法确定当前或各分支锁定的 Nautilus 版本，未清理旧 wheel")
        return
    pinned = {version_file.read_text(encoding="utf-8").strip()}
    for ref in branches.split():
        version = _git(root, "show", f"{ref}:vendor/nautilus_trader/VERSION")
        if version:
            pinned.add(version.strip())
    tracked_paths = {root / item for item in tracked.split("\0") if item}
    for version_dir in wheels.iterdir():
        if version_dir.is_symlink() or not version_dir.is_dir() or version_dir.name in pinned:
            continue
        files = [path for path in version_dir.rglob("*") if path.is_file() or path.is_symlink()]
        kept = [path for path in files if path in tracked_paths]
        if not kept:
            plan.add(version_dir)
            continue
        for path in files:
            if path not in tracked_paths:
                plan.add(path)


def collect(root: Path = ROOT) -> Plan:
    plan = Plan()
    for product in PRODUCTS:
        for delivery in (root / "dist" / f"algorover-{product}-production", root / ".local" / "algorover-delivery" / product):
            if delivery.is_dir() and not delivery.is_symlink():
                delivery_removals(delivery, plan)
        runtime_removals(local_runtime_home(product, root / ".local" / "algorover-delivery" / product), plan)
        if os.name == "nt":
            for name in (f".algorover-runtime-{product}", f".algorover-runtime-{product}-production"):
                runtime_removals(Path.home() / name, plan)
    build_cache_removals(root, plan)
    nautilus_wheel_removals(root, plan)
    plan.remove = _without_nested(plan.remove)
    return plan


def apply(paths: list[Path], *, execute: bool) -> None:
    for path in paths:
        if path.is_symlink() or not path.exists():
            continue
        if not execute:
            continue
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()


def clean(*, execute: bool, root: Path = ROOT) -> int:
    plan = collect(root)
    print("将删除当前指针不再引用的旧版本：")
    if plan.remove:
        for path in plan.remove:
            print(f"  {path}")
    else:
        print("  （没有）")
    for message in plan.skipped:
        print(f"跳过: {message}")
    if not execute:
        print("未删除。确认后执行 ./build.sh clean-old-versions --execute")
        return 0
    apply(plan.remove, execute=True)
    print(f"已删除 {len(plan.remove)} 项。")
    return 0
