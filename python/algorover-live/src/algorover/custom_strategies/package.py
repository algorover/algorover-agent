"""The files of a custom strategy package: which ones belong to it, copying, import rewriting.

A package holds the files Marketplace packages ship: Python modules, ``configs/*.json``,
``marketplace.json`` and ``LICENSE``. Local runs, caches, descriptors, tests and markers are
never part of it.
"""

from __future__ import annotations

import ast
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
from typing import Any, Iterable


MAX_FILE_BYTES = 200 * 1024
MAX_FILES = 200
MAX_TOTAL_BYTES = 10 * 1024 * 1024
# Relative to the package; with the account and draft directories a file stays under the
# 259-character Windows limit for user names up to ~30 characters, even without long paths.
MAX_PATH_LENGTH = 100
REQUIRED_FILES = ("__init__.py", "strategy.py", "marketplace.json", "configs/default.json")
REVISION_RECORD = "revision.json"
_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}")
# Directories that are never part of a package (local state, caches, tests).
_SKIPPED_DIRECTORIES = frozenset({"__pycache__", "runs", "tests", "catalog", ".descriptor", ".venv"})
_FROM_STRATEGIES = re.compile(rb"from([ \t]+)strategies[ \t]*\.[ \t]*([A-Za-z_][A-Za-z0-9_]*)((?:[ \t]*\.[ \t]*[A-Za-z_][A-Za-z0-9_]*)*)([ \t]+)import\b")


class PackageFileError(ValueError):
    """A package file breaks the local rules; ``code`` is the product failure code."""

    def __init__(self, code: str, path: str = "") -> None:
        super().__init__(f"{code}: {path}" if path else code)
        self.code = code
        self.path = path


# -- which files belong to a package ----------------------------------------------------

def package_path(value: object) -> PurePosixPath:
    """A checked relative package path; ``custom_draft_path_invalid`` otherwise."""
    if not isinstance(value, str) or not value or len(value) > MAX_PATH_LENGTH or "\\" in value:
        raise PackageFileError("custom_draft_path_invalid", str(value)[:MAX_PATH_LENGTH])
    path = PurePosixPath(value)
    if path.is_absolute() or path.as_posix() != value or not package_file_allowed(path):
        raise PackageFileError("custom_draft_path_invalid", value)
    return path


def package_file_allowed(path: PurePosixPath) -> bool:
    parts = path.parts
    if not parts or any(not _SEGMENT.fullmatch(part) or part in {".", ".."} for part in parts):
        return False
    if any(part in _SKIPPED_DIRECTORIES for part in parts[:-1]):
        return False
    name = path.as_posix()
    if name in {"marketplace.json", "LICENSE"}:
        return True
    if parts[0] == "configs":
        return len(parts) == 2 and path.suffix == ".json"
    return path.suffix == ".py" and not path.name.startswith("test_")


def package_files(directory: Path) -> dict[str, Path]:
    """The package files under ``directory`` by relative path; links are refused."""
    files: dict[str, Path] = {}
    if not directory.is_dir():
        return files
    for current, directories, names in os.walk(directory):
        base = Path(current)
        relative_base = base.relative_to(directory)
        directories[:] = sorted(name for name in directories
                                if name not in _SKIPPED_DIRECTORIES and not name.startswith("."))
        for name in [*directories, *names]:
            if (base / name).is_symlink():
                raise PackageFileError("custom_draft_path_invalid", (relative_base / name).as_posix())
        for name in sorted(names):
            relative = PurePosixPath((relative_base / name).as_posix())
            if package_file_allowed(relative):
                files[relative.as_posix()] = base / name
    return files


def ignored_files(directory: Path) -> list[str]:
    """Files a user left in a draft that are not package files (shown, never committed)."""
    found = []
    if not directory.is_dir():
        return found
    for current, directories, names in os.walk(directory):
        base = Path(current)
        directories[:] = sorted(name for name in directories if name not in {"__pycache__", ".descriptor"})
        for name in sorted(names):
            relative = PurePosixPath((base / name).relative_to(directory).as_posix())
            if not package_file_allowed(relative) and not any(part.startswith(".") for part in relative.parts):
                found.append(relative.as_posix())
            if len(found) >= 50:
                return found
    return found


def check_limits(files: dict[str, Path]) -> None:
    if len(files) > MAX_FILES:
        raise PackageFileError("custom_draft_too_large", f"{len(files)} files")
    total = 0
    for relative, path in files.items():
        size = path.stat().st_size
        if size > MAX_FILE_BYTES:
            raise PackageFileError("custom_draft_too_large", relative)
        total += size
    if total > MAX_TOTAL_BYTES:
        raise PackageFileError("custom_draft_too_large", f"{total} bytes")


def copy_package(source: Path, target: Path) -> list[str]:
    """Copy the package files of ``source`` into the new directory ``target``."""
    files = package_files(source)
    check_limits(files)
    target.mkdir(parents=True)
    for relative, path in files.items():
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)
    return sorted(files)


def replace_package_files(source: Path, target: Path) -> None:
    """Make the package files of ``target`` equal those of ``source``; other files stay."""
    wanted = package_files(source)
    for relative, path in package_files(target).items():
        if relative not in wanted:
            path.unlink()
    for relative, path in wanted.items():
        write_file_atomic(target / relative, path.read_bytes())


def write_file_atomic(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def write_json_atomic(path: Path, value: Any) -> None:
    write_file_atomic(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


# -- digests ------------------------------------------------------------------------------

def file_digests(directory: Path) -> dict[str, str]:
    return {relative: hashlib.sha256(path.read_bytes()).hexdigest()
            for relative, path in package_files(directory).items()}


def content_digests(directory: Path) -> dict[str, str]:
    """``code_digest`` (Python files), ``config_digest`` (presets and manifest) and
    ``content_digest`` (every package file): what a revision records and a draft compares."""
    digests = file_digests(directory)

    def combined(names: Iterable[str]) -> str:
        value = hashlib.sha256()
        for name in sorted(names):
            value.update(f"{name}\0{digests[name]}\n".encode())
        return f"sha256:{value.hexdigest()}"

    return {
        "code_digest": combined(name for name in digests if name.endswith(".py")),
        "config_digest": combined(name for name in digests if not name.endswith(".py")),
        "content_digest": combined(digests),
    }


# -- self imports -------------------------------------------------------------------------

def rewrite_self_imports(source: bytes, relative: PurePosixPath) -> tuple[bytes, list[dict[str, Any]]]:
    """Turn ``from strategies.<package>[.module] import ...`` into relative imports.

    Published packages import their own modules through their installed directory name.
    A copy lives in another directory, so those imports must become relative. Other forms
    (``import strategies.x``) cannot be rewritten and are reported with their line.
    """
    try:
        tree = ast.parse(source, filename=relative.as_posix())
    except SyntaxError as error:
        return source, [{"kind": "syntax_error", "file": relative.as_posix(), "line": error.lineno,
                         "message": str(error.msg)[:300]}]
    lines = source.splitlines(keepends=True)
    problems: list[dict[str, Any]] = []
    depth = len(relative.parts) - 1
    changed = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "strategies" or alias.name.startswith("strategies."):
                    problems.append({"kind": "import_rewrite", "file": relative.as_posix(), "line": node.lineno,
                                     "message": f"use a relative import instead of 'import {alias.name}'"})
            continue
        if not isinstance(node, ast.ImportFrom) or node.level or not node.module:
            continue
        if node.module != "strategies" and not node.module.startswith("strategies."):
            continue
        index = node.lineno - 1
        line = lines[index]
        match = _FROM_STRATEGIES.match(line, node.col_offset)
        if match is None or node.module == "strategies":
            problems.append({"kind": "import_rewrite", "file": relative.as_posix(), "line": node.lineno,
                             "message": f"use a relative import instead of 'from {node.module} import ...'"})
            continue
        rest = re.sub(rb"[ \t]", b"", match.group(3)).lstrip(b".")
        module = b"." * (depth + 1) + rest
        lines[index] = line[:match.start()] + b"from" + match.group(1) + module + match.group(4) + b"import" + line[match.end():]
        changed = True
    return (b"".join(lines) if changed else source), problems


def rewrite_package_imports(directory: Path) -> list[dict[str, Any]]:
    problems: list[dict[str, Any]] = []
    for relative, path in package_files(directory).items():
        if not relative.endswith(".py"):
            continue
        source = path.read_bytes()
        rewritten, found = rewrite_self_imports(source, PurePosixPath(relative))
        problems.extend(found)
        if rewritten != source:
            write_file_atomic(path, rewritten)
    return problems


# -- manifest -------------------------------------------------------------------------------

# Publisher evidence describes the published package, never a user's copy of it.
_PUBLISHER_FIELDS = ("benchmark", "backtest", "v2_admission", "v3_admission", "distribution", "capacity")


def custom_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """The manifest of a custom copy: names and descriptions stay; publisher evidence,
    parameter bounds, non-editable marks and the declared leverage ceiling go."""
    value = deepcopy(manifest)
    for field in _PUBLISHER_FIELDS:
        value.pop(field, None)
    execution = value.get("execution_profile")
    if isinstance(execution, dict):
        execution.pop("maximum_supported_leverage", None)
    definitions = value.get("parameter_definitions")
    if isinstance(definitions, list):
        for item in definitions:
            if isinstance(item, dict):
                item.pop("constraints", None)
                if "editable" in item:
                    item["editable"] = True
    return value


def read_json_object(path: Path, *, maximum: int = MAX_FILE_BYTES) -> dict[str, Any]:
    if path.is_symlink():
        raise ValueError(f"{path.name} must not be a symbolic link")
    if not path.is_file():
        raise FileNotFoundError(path.name)
    if path.stat().st_size > maximum:
        raise ValueError(f"{path.name} exceeds {maximum} bytes")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return value


def manifest_names(manifest: dict[str, Any], fallback: str) -> dict[str, str]:
    """The strategy's name per language (``en`` always present)."""
    names = {"en": manifest["name"].strip() if isinstance(manifest.get("name"), str) and manifest["name"].strip() else fallback}
    translations = manifest.get("translations")
    if isinstance(translations, dict):
        for locale in ("zh-CN", "zh-TW", "ko"):
            entry = translations.get(locale)
            name = entry.get("name") if isinstance(entry, dict) else None
            if isinstance(name, str) and name.strip():
                names[locale] = name.strip()[:255]
    return names
