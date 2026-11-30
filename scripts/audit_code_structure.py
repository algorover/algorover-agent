"""Audit repository code-file size and direct-directory density.

Purpose:
    Produce a read-only review queue for repository-maintained source, tests,
    build/release/operations scripts, SQL, and styles. The
    default thresholds identify files and directories that need a domain and
    coupling review; they are not maximum sizes and findings never make the
    command fail.

Inputs and scope:
    The CLI reads Git tracked plus untracked/non-ignored files below ``--root``.
    It recognizes common code suffixes and extensionless shebang scripts.
    External vendor code and runtime/generated/data locations such as runs,
    catalogs, tmp, dist, UI bundles, wheels, caches, virtual environments, and
    installed dependencies are excluded.

Output and side effects:
    Text is printed by default; ``--format json`` provides the same complete
    result in deterministic machine-readable form. The script does not edit,
    move, format, stage, or commit files and does not write an audit report.
    Findings exit with status zero; invalid arguments, an unreadable repository,
    or Git failure still return an error.
"""

from __future__ import annotations

import argparse
import json
import subprocess
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable, Sequence


DEFAULT_LINE_THRESHOLD = 1_000
DEFAULT_DIRECTORY_FILE_THRESHOLD = 20

CODE_SUFFIXES = frozenset(
    {
        ".bash",
        ".bat",
        ".c",
        ".capnp",
        ".cc",
        ".cpp",
        ".css",
        ".fish",
        ".h",
        ".hpp",
        ".html",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".ps1",
        ".pxd",
        ".py",
        ".pyi",
        ".pyx",
        ".rs",
        ".sbe",
        ".scss",
        ".sh",
        ".sql",
        ".toml",
        ".ts",
        ".tsx",
        ".yaml",
        ".yml",
        ".zsh",
        ".dockerfile",
    }
)

CODE_BASENAMES = frozenset({"Dockerfile", "Justfile", "Makefile"})

EXCLUDED_DIRECTORY_NAMES = frozenset(
    {
        ".git",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        "__pycache__",
        "build",
        "dist",
        "generated",
        "htmlcov",
        "node_modules",
        "target",
        "tmp",
        "vendor",
    }
)

EXCLUDED_PREFIXES = (
    PurePosixPath("catalog"),
    PurePosixPath("algorover/src/algorover/ui_assets/app"),
)


@dataclass(frozen=True)
class LargeFile:
    path: str
    lines: int


@dataclass(frozen=True)
class DenseDirectory:
    path: str
    direct_code_files: int


@dataclass(frozen=True)
class AuditResult:
    code_files: int
    line_threshold: int
    directory_file_threshold: int
    large_files: tuple[LargeFile, ...]
    dense_directories: tuple[DenseDirectory, ...]


def _is_below(path: PurePosixPath, prefix: PurePosixPath) -> bool:
    return path == prefix or prefix in path.parents


def _is_excluded(path: PurePosixPath) -> bool:
    if any(part in EXCLUDED_DIRECTORY_NAMES for part in path.parts[:-1]):
        return True
    if len(path.parts) >= 3 and path.parts[0] == "strategies" and "runs" in path.parts[2:-1]:
        return True
    return any(_is_below(path, prefix) for prefix in EXCLUDED_PREFIXES)


def _has_shebang(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(2) == b"#!"
    except OSError:
        return False


def _is_code_file(root: Path, relative: PurePosixPath) -> bool:
    if _is_excluded(relative):
        return False
    path = root.joinpath(*relative.parts)
    if not path.is_file() or path.is_symlink():
        return False
    return (
        relative.name in CODE_BASENAMES
        or relative.suffix.lower() in CODE_SUFFIXES
        or (not relative.suffix and _has_shebang(path))
    )


def repository_paths(root: Path) -> tuple[PurePosixPath, ...]:
    completed = subprocess.run(
        ["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        check=True,
        capture_output=True,
    )
    return tuple(PurePosixPath(value) for value in completed.stdout.decode("utf-8").split("\0") if value)


def _line_count(path: Path) -> int:
    count = 0
    last = b""
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            count += chunk.count(b"\n")
            last = chunk[-1:]
    return count + int(bool(last) and last != b"\n")


def audit_paths(
    root: Path,
    paths: Iterable[PurePosixPath],
    *,
    line_threshold: int = DEFAULT_LINE_THRESHOLD,
    directory_file_threshold: int = DEFAULT_DIRECTORY_FILE_THRESHOLD,
) -> AuditResult:
    if line_threshold < 1 or directory_file_threshold < 1:
        raise ValueError("audit thresholds must be positive integers")

    code_paths = tuple(sorted(path for path in paths if _is_code_file(root, path)))
    line_counts = {path: _line_count(root.joinpath(*path.parts)) for path in code_paths}
    large_files = tuple(
        LargeFile(str(path), lines)
        for path, lines in sorted(line_counts.items(), key=lambda item: (-item[1], str(item[0])))
        if lines > line_threshold
    )

    directory_counts = Counter(path.parent for path in code_paths)
    dense_directories = tuple(
        DenseDirectory(str(path), count)
        for path, count in sorted(directory_counts.items(), key=lambda item: (-item[1], str(item[0])))
        if count > directory_file_threshold
    )
    return AuditResult(
        code_files=len(code_paths),
        line_threshold=line_threshold,
        directory_file_threshold=directory_file_threshold,
        large_files=large_files,
        dense_directories=dense_directories,
    )


def _as_json(result: AuditResult) -> str:
    return json.dumps(asdict(result), ensure_ascii=False, indent=2) + "\n"


def _as_text(result: AuditResult) -> str:
    lines = [
        "Code structure audit (review signals only; findings do not fail):",
        (
            f"code_files={result.code_files} line_threshold={result.line_threshold} "
            f"directory_file_threshold={result.directory_file_threshold} "
            f"large_files={len(result.large_files)} "
            f"dense_directories={len(result.dense_directories)}"
        ),
        "Large code files requiring domain/coupling review:",
    ]
    lines.extend(f"  {item.lines:>6}  {item.path}" for item in result.large_files)
    if not result.large_files:
        lines.append("  none")
    lines.append("Dense directories requiring domain-structure review:")
    lines.extend(
        f"  {item.direct_code_files:>6}  {item.path}" for item in result.dense_directories
    )
    if not result.dense_directories:
        lines.append("  none")
    return "\n".join(lines) + "\n"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="Git repository root (default: cwd)")
    parser.add_argument("--line-threshold", type=int, default=DEFAULT_LINE_THRESHOLD)
    parser.add_argument(
        "--directory-file-threshold",
        type=int,
        default=DEFAULT_DIRECTORY_FILE_THRESHOLD,
    )
    parser.add_argument("--format", choices=("text", "json"), default="text")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    root = args.root.resolve()
    result = audit_paths(
        root,
        repository_paths(root),
        line_threshold=args.line_threshold,
        directory_file_threshold=args.directory_file_threshold,
    )
    print(
        _as_json(result)
        if args.format == "json"
        else _as_text(result),
        end="",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
