from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
import uuid
from typing import Iterator
from urllib.parse import urlsplit, urlunsplit

SOURCE_DIRECTORIES = ("apps", "python", "packaging", "plugins", "contracts", "scripts/runtime", "vendor/nautilus_trader")
EXCLUDED = {".git", ".venv", "node_modules", "__pycache__", ".local", ".algorover", ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "build", "runs", "catalog", "logs", ".DS_Store"}


def uses_docker(target_id: str) -> bool:
    return platform.system() == "Darwin" and target_id.startswith("linux-")


def snapshot_sources(root: Path, destination: Path) -> None:
    def ignored(directory: str, names: list[str]) -> set[str]:
        paths = {name for name in names if name in EXCLUDED or name.startswith((".env", ".venv")) or name.endswith((".pyc", ".whl", ".egg-info", ".log"))}
        if Path(directory).name == "ui_assets":
            paths.add("app")
        for name in set(names) - paths:
            if (Path(directory) / name).is_symlink():
                raise SystemExit(f"Docker build source must not contain symbolic links: {Path(directory) / name}")
        return paths

    destination.mkdir(parents=True)
    for relative in SOURCE_DIRECTORIES:
        source = root / relative
        if source.is_symlink() or not source.is_dir():
            raise SystemExit(f"Docker Runtime source directory is missing or unsafe: {relative}")
        shutil.copytree(source, destination / relative, ignore=ignored)
    shutil.copyfile(root / "build.sh", destination / "build.sh")


def container_environment(environment: dict[str, str]) -> dict[str, str]:
    forwarded: dict[str, str] = {}
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "no_proxy", "NPM_CONFIG_REGISTRY", "npm_config_registry", "ALGOROVER_BUILD_TOOLS_LOCKED"):
        value = environment.get(name)
        if value:
            if "proxy" in name.lower() and name.lower() != "no_proxy":
                parsed = urlsplit(value)
                if parsed.hostname in {"127.0.0.1", "localhost", "::1"}:
                    credentials = parsed.netloc[:parsed.netloc.rfind("@") + 1]
                    port = f":{parsed.port}" if parsed.port else ""
                    value = urlunsplit(parsed._replace(netloc=f"{credentials}host.docker.internal{port}"))
            if name.lower() == "no_proxy":
                value += ",127.0.0.1,localhost"
            forwarded[name] = value
    if not any(environment.get(name) for name in ("NO_PROXY", "no_proxy")):
        forwarded["NO_PROXY"] = "127.0.0.1,localhost"
    return forwarded


@contextmanager
def docker_candidate(root: Path, product: str, target_id: str, version: str, core_wheel: Path, core_sha256: str, core_identity: str, *, uv_cache: Path | None = None) -> Iterator[Path]:
    docker = shutil.which("docker")
    if docker is None:
        raise SystemExit("Linux Runtime builds on macOS require Docker Desktop and docker on PATH")
    architecture = target_id.split("-")[1]
    wheel_arch = {"amd64": "x86_64", "arm64": "aarch64"}[architecture]
    python_tag = target_id.rsplit("-", 1)[1]
    nautilus_version = (root / "vendor/nautilus_trader/VERSION").read_text().strip()
    filename = f"nautilus_trader-{nautilus_version}-{python_tag}-{python_tag}-manylinux_2_35_{wheel_arch}.whl"
    nautilus = root / "vendor/wheels/nautilus_trader" / nautilus_version / filename
    if nautilus.is_symlink() or not nautilus.is_file():
        raise SystemExit(f"Build and validate the Linux Nautilus wheel first: {filename}")
    image = f"algorover-runtime-build:ubuntu2204-node24-{architecture}"
    dockerfile = root / "packaging/runtime/docker_build/Dockerfile"
    subprocess.run([docker, "build", "--platform", f"linux/{architecture}", "-f", str(dockerfile), "-t", image, str(dockerfile.parent)], check=True)
    if uv_cache is not None:
        raise SystemExit("Docker Runtime builds keep caches in Linux volumes; omit --uv-cache")
    temporary_root = root / ".local/runtime-docker"
    temporary_root.mkdir(parents=True, exist_ok=True)
    workspace_key = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:12]
    cache_volume = f"algorover-runtime-cache-{workspace_key}-{target_id}"
    subprocess.run([docker, "volume", "create", cache_volume], check=True, stdout=subprocess.DEVNULL)
    with tempfile.TemporaryDirectory(prefix=f"{product}-{architecture}-", dir=temporary_root) as temporary:
        source = Path(temporary) / "source"
        snapshot_sources(root, source)
        wheelhouse = source / "vendor/wheels/nautilus_trader" / nautilus_version
        wheelhouse.mkdir(parents=True)
        shutil.copyfile(nautilus, wheelhouse / filename)
        inputs = source / ".build-inputs"
        inputs.mkdir()
        shutil.copyfile(core_wheel, inputs / core_wheel.name)
        result = Path(temporary) / "artifacts"
        result.mkdir()
        reports = root / ".local/runtime-acceptance" / product
        reports.mkdir(parents=True, exist_ok=True)
        workspace_volume = f"algorover-runtime-work-{workspace_key}-{uuid.uuid4().hex[:12]}"
        subprocess.run([docker, "volume", "create", workspace_volume], check=True, stdout=subprocess.DEVNULL)
        cid_file = Path(temporary) / "container-id"
        forwarded_environment = container_environment(dict(os.environ))
        environment_arguments = [argument for name in forwarded_environment for argument in ("-e", name)]
        command = [
            docker, "run", "--rm", "--init", "--name", f"algorover-runtime-{workspace_key}-{product}-{architecture}",
            "--cidfile", str(cid_file), "--platform", f"linux/{architecture}",
            "--add-host=host.docker.internal:host-gateway", "-e", "HOME=/cache/home", "-e", "TMPDIR=/cache/tmp",
            "-e", "UV_LINK_MODE=copy", "-e", "PYTHONDONTWRITEBYTECODE=1", *environment_arguments,
            "-v", f"{source}:/source:ro", "-v", f"{workspace_volume}:/workspace", "-v", f"{cache_volume}:/cache",
            "-v", f"{result}:/artifacts", "-v", f"{reports}:/reports", "-w", "/workspace", image,
            "/usr/local/bin/python3.12", "/source/packaging/runtime/docker_build/container_entry.py",
            product, target_id, version, core_wheel.name, core_sha256, core_identity,
        ]
        print(f"Building {product}/{target_id} in Docker; Linux cache volume: {cache_volume}", flush=True)
        try:
            subprocess.run(command, check=True, env={**os.environ, **forwarded_environment})
            receipt = json.loads((result / "build-receipt.json").read_text())
            if receipt.get("product") != product or receipt.get("target_id") != target_id or receipt.get("version") != version:
                raise SystemExit("Docker Runtime receipt differs from requested product, target or version")
            yield result
        finally:
            if cid_file.is_file():
                container_id = cid_file.read_text().strip()
                remaining = subprocess.run([docker, "ps", "-aq", "--filter", f"id={container_id}"], check=True, text=True, capture_output=True).stdout.strip()
                if remaining:
                    subprocess.run([docker, "rm", "-f", container_id], check=True, stdout=subprocess.DEVNULL)
            subprocess.run([docker, "volume", "rm", workspace_volume], check=True, stdout=subprocess.DEVNULL)
