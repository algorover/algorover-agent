#!/usr/bin/env python3
"""Remove build/development-only files from a verified Runtime Python prefix."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil


TEST_PACKAGE_ROOTS = {
    "PIL",
    "contourpy",
    "fontTools",
    "kiwisolver",
    "matplotlib",
    "msgspec",
    "numpy",
    "pandas",
    "pyarrow",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--prefix", required=True, type=Path)
    parser.add_argument("--product", choices=("live",), required=True)
    args = parser.parse_args(argv)
    prefix = args.prefix.resolve(strict=True)
    if prefix.is_symlink() or not prefix.is_dir():
        raise SystemExit("Runtime Python prefix must be a regular directory")
    before = _tree_size(prefix)
    removed: list[str] = []
    site_packages = _site_packages(prefix)
    stdlib = site_packages.parent
    candidates = [
        prefix / "include",
        prefix / "share" / "man",
        prefix / "lib" / "pkgconfig",
        *(stdlib / name for name in ("idlelib", "turtledemo", "ensurepip", "test", "venv")),
        prefix / "Lib" / "idlelib",
        prefix / "Lib" / "turtledemo",
        prefix / "Lib" / "ensurepip",
        prefix / "Lib" / "test",
        prefix / "Lib" / "venv",
    ]
    candidates.extend(path for path in site_packages.glob("pip*") if path.name == "pip" or path.name.startswith("pip-"))
    for package_name in sorted(TEST_PACKAGE_ROOTS):
        package = site_packages / package_name
        if not package.is_dir() or package.is_symlink():
            continue
        candidates.extend(
            path
            for path in package.rglob("*")
            if path.is_dir() and not path.is_symlink() and path.name.casefold() in {"test", "tests"}
        )
    candidates.extend(path for path in prefix.rglob("__pycache__") if path.is_dir() and not path.is_symlink())
    candidates.extend(path for path in prefix.rglob("*.pyc") if path.is_file() and not path.is_symlink())
    for path in sorted(set(candidates), key=lambda item: len(item.parts), reverse=True):
        if not path.exists():
            continue
        if path.is_symlink():
            raise SystemExit(f"refusing to slim symlink: {path}")
        removed.append(path.relative_to(prefix).as_posix())
        shutil.rmtree(path) if path.is_dir() else path.unlink()
    executable = prefix / ("python.exe" if os.name == "nt" else "bin/python3")
    if not executable.is_file():
        raise SystemExit("Runtime Python executable disappeared during slimming")
    command_roots = [prefix / "Scripts"] if os.name == "nt" else [prefix / "bin"]
    keep = {executable.resolve()}
    for command_root in command_roots:
        if not command_root.is_dir():
            continue
        for path in command_root.iterdir():
            if path.is_symlink():
                raise SystemExit(f"Runtime command directory contains a symlink: {path}")
            if path.is_file() and path.resolve() not in keep:
                removed.append(path.relative_to(prefix).as_posix())
                path.unlink()
    _write_product_launchers(prefix, args.product)
    after = _tree_size(prefix)
    print(
        json.dumps(
            {
                "schema": "algorover-runtime-slim-report-v1",
                "before_bytes": before,
                "after_bytes": after,
                "removed_bytes": before - after,
                "removed_paths": sorted(set(removed)),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return 0


def _site_packages(prefix: Path) -> Path:
    candidates = [
        prefix / "Lib" / "site-packages",
        *(prefix / "lib").glob("python*/site-packages"),
    ]
    matches = [path for path in candidates if path.is_dir() and not path.is_symlink()]
    if len(matches) != 1:
        raise SystemExit("Runtime Python prefix must contain one site-packages directory")
    return matches[0]


def _tree_size(root: Path) -> int:
    return sum(
        path.stat().st_size
        for path in root.rglob("*")
        if path.is_file() and not path.is_symlink()
    )


def _write_product_launchers(prefix: Path, product: str) -> None:
    modules = {
        "algorover": ("algorover.cli", product),
        "algorover-runtime-host": ("algorover_runtime_host.host_main", None),
    }
    if os.name == "nt":
        root = prefix / "Scripts"
        root.mkdir(parents=True, exist_ok=True)
        for name, (module, profile) in modules.items():
            identity = "" if profile is None else f'set "ALGOROVER_RUNTIME_PROFILE={profile}"\r\nset "ALGOROVER_RUNTIME_ROOT=%~dp0..\\..\\.."\r\n'
            (root / f"{name}.cmd").write_text(
                "@echo off\r\n"
                + identity
                + f'"%~dp0..\\python.exe" -I -B -m {module} %*\r\n',
                encoding="ascii",
                newline="",
            )
        return
    root = prefix / "bin"
    for name, (module, profile) in modules.items():
        path = root / name
        path.write_text(
            "#!/bin/sh\n"
            'runtime_launcher=$0\n'
            'case "$runtime_launcher" in */*) ;; *) runtime_launcher=$(command -v -- "$runtime_launcher") || exit 126 ;; esac\n'
            'runtime_bin=${runtime_launcher%/*}\n'
            + ("" if profile is None else f"runtime_python=${{runtime_bin%/*}}\nruntime_dir=${{runtime_python%/*}}\nexport ALGOROVER_RUNTIME_PROFILE={profile}\nexport ALGOROVER_RUNTIME_ROOT=${{runtime_dir%/*}}\n")
            + f'exec "$runtime_bin/python3" -I -B -m {module} "$@"\n',
            encoding="utf-8",
        )
        path.chmod(0o755)


if __name__ == "__main__":
    raise SystemExit(main())
