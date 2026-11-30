#!/usr/bin/env python3
"""Validate docs/architecture: code references, relative links, problem IDs, ADRs and indexes.

Rules are described in docs/architecture/README.md. Run from any directory:

    python3 scripts/dev/check_architecture_docs.py
"""

from __future__ import annotations

import ast
import os
import re
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs" / "architecture"

# Short prefixes allowed in architecture documents. Keep in sync with
# docs/architecture/README.md section 6.
ALIASES = {
    "host/": "apps/algorover-host/src/algorover_runtime_host/",
    "core/": "python/algorover-core/src/algorover_core/",
    "btcore/": "vendor/algorover-backtest-core/src/algorover_backtest_core/",
    "live/": "python/algorover-live/src/algorover/",
    "fe/": "apps/live-dashboard/src/",
    "resolver.mjs": "plugins/algorover-live/resolver.mjs",
    "bootstrap.mjs": "apps/algorover-bootstrap/bootstrap.mjs",
    "lifecycle.mjs": "apps/algorover-bootstrap/lifecycle.mjs",
}
# Git submodules may be absent in a shallow CI checkout; references into them
# are skipped when the submodule is not checked out.
SUBMODULES = ("vendor/algorover-backtest-core/",)
REPO_ROOTS = ("apps/", "python/", "plugins/", "packaging/", "scripts/", "vendor/", "docs/", "contracts/", ".github/", ".agents/")
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "dist", "__pycache__", ".local", "ui_assets", "build", ".mypy_cache", ".pytest_cache"}
CODE_SUFFIXES = {".py", ".mjs", ".js", ".ts", ".tsx", ".sh"}

SPAN = re.compile(r"`([^`\n]+)`")
# `path::symbol`, `::symbol`, `path:12`, `path:12-30`, `:12`
REF = re.compile(r"^(?P<path>[A-Za-z0-9_./-]*?)(?:::(?P<symbol>[A-Za-z_][\w.]*)|:(?P<start>\d+)(?:-(?P<end>\d+))?)$")
PROBLEM_ID = re.compile(r"\bP[0-3]-\d+\b")
ADR_SECTIONS = ("## 背景", "## 决定", "## 备选方案", "## 后果")
LINK = re.compile(r"\]\(([^)\s]+)\)")
ADR_STATUS = re.compile(r"^- 状态：(提议|已采纳|已完成|被 \d{4} 取代)")


@dataclass(frozen=True)
class Ref:
    doc: Path
    line: int
    text: str
    path: str | None  # resolved repository-relative path
    symbol: str | None
    start: int | None
    end: int | None


@lru_cache(maxsize=1)
def repo_files() -> tuple[str, ...]:
    files: list[str] = []
    for current, dirs, names in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        rel = os.path.relpath(current, ROOT)
        for name in names:
            files.append(name if rel == "." else f"{rel}/{name}".replace(os.sep, "/"))
    return tuple(files)


def expand_alias(token: str) -> str:
    for short, full in ALIASES.items():
        if token == short or (short.endswith("/") and token.startswith(short)):
            return full + token[len(short):]
    return token


def missing_submodule(expanded: str) -> bool:
    for submodule in SUBMODULES:
        directory = ROOT / submodule
        if expanded.startswith(submodule) and not (directory.is_dir() and any(directory.iterdir())):
            return True
    return False


def resolve_path(token: str) -> tuple[str | None, str | None]:
    """Return (path, error). Accepts full paths, aliases and unique suffixes.

    Returns (None, None) for paths inside a submodule that is not checked out."""
    expanded = expand_alias(token)
    if missing_submodule(expanded):
        return None, None
    if (ROOT / expanded).exists():
        return expanded.rstrip("/"), None
    matches = [f for f in repo_files() if f.endswith("/" + expanded) or f == expanded]
    if len(matches) == 1:
        return matches[0], None
    if not matches:
        return None, f"path not found: {token}"
    return None, f"ambiguous path {token}: {', '.join(sorted(matches)[:4])}"


@lru_cache(maxsize=None)
def python_symbols(path: str) -> dict[str, tuple[int, int]]:
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    symbols: dict[str, tuple[int, int]] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = prefix + child.name
                start = min([child.lineno, *(decorator.lineno for decorator in child.decorator_list)])
                symbols.setdefault(name, (start, child.end_lineno or child.lineno))
                visit(child, name + ".")
            elif not prefix and isinstance(child, (ast.Assign, ast.AnnAssign)):
                targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        symbols.setdefault(target.id, (child.lineno, child.end_lineno or child.lineno))

    visit(tree, "")
    return symbols


JS_DECL = re.compile(r"^(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function\*?\s+(\w+)|(?:const|let|var|class|type|interface|enum)\s+(\w+))")
# Member definitions only: `name(args) {`, `async name(args) {` or `name: (args) =>` / `name: async (args) =>`.
JS_MEMBER = re.compile(r"^\s{2,}(?:(?:async\s+)?(?:static\s+)?(\w+)\s*\([^()]*\)\s*\{\s*$|(\w+)\s*:\s*(?:async\s*)?(?:\([^()]*\)|\w+)\s*=>)")
SH_FUNC = re.compile(r"^(?:function\s+)?([A-Za-z_][\w-]*)\s*\(\)\s*\{?")


@lru_cache(maxsize=None)
def text_symbols(path: str) -> dict[str, tuple[int, int]]:
    lines = (ROOT / path).read_text(encoding="utf-8").splitlines()
    starts: list[tuple[int, str]] = []
    pattern = SH_FUNC if path.endswith(".sh") else JS_DECL
    for number, raw in enumerate(lines, 1):
        match = pattern.match(raw)
        if match:
            name = next(group for group in match.groups() if group)
            starts.append((number, name))
    symbols: dict[str, tuple[int, int]] = {}
    for index, (number, name) in enumerate(starts):
        end = starts[index + 1][0] - 1 if index + 1 < len(starts) else len(lines)
        symbols.setdefault(name, (number, end))
    if not path.endswith(".sh"):
        owner = None
        for number, raw in enumerate(lines, 1):
            top = JS_DECL.match(raw)
            if top:
                owner = next(group for group in top.groups() if group)
                continue
            member = JS_MEMBER.match(raw)
            name = member and (member.group(1) or member.group(2))
            if name and owner and name not in {"if", "for", "while", "switch", "catch", "return", "function"}:
                symbols.setdefault(f"{owner}.{name}", (number, number))
    return symbols


def symbols_for(path: str) -> dict[str, tuple[int, int]]:
    suffix = Path(path).suffix
    if suffix == ".py":
        return python_symbols(path)
    if suffix in CODE_SUFFIXES:
        return text_symbols(path)
    return {}


def enclosing_symbol(path: str, line: int, end: int | None = None) -> str | None:
    """Symbol for a legacy line reference: innermost symbol containing the line,
    otherwise the first symbol that starts inside the referenced range."""
    symbols = symbols_for(path)
    best: tuple[int, str] | None = None
    for name, (start, stop) in symbols.items():
        if start <= line <= stop and (best is None or stop - start < best[0]):
            best = (stop - start, name)
    if best:
        return best[1]
    last = max(end or line, line + 2)
    inside = sorted((start, name) for name, (start, _) in symbols.items() if line <= start <= last and "." not in name)
    return inside[0][1] if inside else None


def display(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def looks_like_path(token: str) -> bool:
    """Exclude host:port values such as 127.0.0.1:18080 from references."""
    return "/" in token or re.search(r"\.[A-Za-z][A-Za-z0-9]*$", token) is not None or token in ALIASES


def describes_future(doc: Path) -> bool:
    return doc.parent.name == "adr"


def iter_docs() -> list[Path]:
    return sorted(DOCS.rglob("*.md"))


def parse_refs(doc: Path) -> tuple[list[Ref], list[str]]:
    refs: list[Ref] = []
    errors: list[str] = []
    last_path: str | None = None
    for number, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
        # A bare `::symbol` or `:12` refers to the last path on the same line.
        last_path = None
        for span in SPAN.finditer(line):
            text = span.group(1).strip()
            match = REF.match(text)
            if match is None:
                if "/" in text and not re.search(r"[<>{}*…\s]", text) and text.startswith(REPO_ROOTS + tuple(ALIASES)):
                    path, error = resolve_path(text)
                    # ADRs may name paths that do not exist yet.
                    if error and not text.endswith("/") and not describes_future(doc):
                        errors.append(f"{display(doc)}:{number}: {error}")
                    elif path:
                        last_path = path
                continue
            token = match.group("path")
            if token and not looks_like_path(token):
                continue
            if token:
                path, error = resolve_path(token)
                if error:
                    errors.append(f"{display(doc)}:{number}: {error}")
                    continue
                if path is None:  # submodule not checked out
                    last_path = ""
                    continue
                last_path = path
            elif last_path is None:
                errors.append(f"{display(doc)}:{number}: `{text}` has no preceding path on the same line")
                continue
            if not last_path:  # continuation of a skipped submodule path
                continue
            path = last_path
            start = int(match.group("start")) if match.group("start") else None
            end = int(match.group("end")) if match.group("end") else start
            refs.append(Ref(doc, number, text, path, match.group("symbol"), start, end))
    return refs, errors


def check_refs() -> list[str]:
    errors: list[str] = []
    for doc in iter_docs():
        refs, parse_errors = parse_refs(doc)
        errors.extend(parse_errors)
        for ref in refs:
            location = f"{display(doc)}:{ref.line}"
            target = ROOT / ref.path
            if ref.symbol:
                if ref.symbol not in symbols_for(ref.path):
                    errors.append(f"{location}: symbol `{ref.symbol}` not found in {ref.path}")
            elif ref.start is not None:
                if Path(ref.path).suffix in CODE_SUFFIXES:
                    errors.append(f"{location}: `{ref.text}` uses a line number; reference code by `path::symbol`")
                elif target.is_file():
                    total = len(target.read_text(encoding="utf-8", errors="replace").splitlines())
                    if (ref.end or ref.start) > total:
                        errors.append(f"{location}: `{ref.text}` is beyond the end of {ref.path} ({total} lines)")
    return errors


def problem_ids() -> tuple[set[str], list[str]]:
    """Problem IDs defined in 05-problems.md: one `### P<level>-<n> title` heading each."""
    errors: list[str] = []
    problems: set[str] = set()
    for number, line in enumerate((DOCS / "05-problems.md").read_text(encoding="utf-8").splitlines(), 1):
        match = re.match(r"^#{2,4} (P[0-3]-\d+)\b", line)
        if not match:
            continue
        if match.group(1) in problems:
            errors.append(f"05-problems.md:{number}: duplicate {match.group(1)}")
        problems.add(match.group(1))
    if not problems:
        errors.append("05-problems.md: no `### P<level>-<n>` problem headings found")
    return problems, errors


def linked_docs() -> list[Path]:
    """Documents an agent is told to read: every relative link in them must resolve."""
    docs = [ROOT / "AGENTS.md", ROOT / "ARCHITECTURE.md", *sorted((ROOT / "docs").rglob("*.md")), *sorted((ROOT / ".agents").rglob("*.md"))]
    for current, dirs, names in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and d not in {"vendor", "docs", ".agents"}]
        if "MODULE.md" in names:
            docs.append(Path(current) / "MODULE.md")
    return [doc for doc in docs if doc.is_file()]


def check_links() -> list[str]:
    errors: list[str] = []
    for doc in linked_docs():
        fenced = False
        for number, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("```"):
                fenced = not fenced
            if fenced:
                continue
            for target in LINK.findall(re.sub(r"`[^`]*`", "", line)):
                target = target.split("#", 1)[0]
                if not target or re.match(r"^[a-z][a-z0-9+.-]*:", target):
                    continue
                resolved = (doc.parent / target).resolve()
                # Sibling repositories (algorover-server, strategies) are not checked out here.
                if ROOT.resolve() not in resolved.parents and resolved != ROOT.resolve():
                    continue
                if not resolved.exists():
                    errors.append(f"{display(doc)}:{number}: link target does not exist: {target}")
    return errors


def check_adrs() -> list[str]:
    problems, errors = problem_ids()
    adr_dir = DOCS / "adr"
    numbers: set[str] = set()
    for path in sorted(adr_dir.glob("*.md")):
        if path.name == "README.md":
            continue
        match = re.fullmatch(r"(\d{4})-[a-z0-9-]+\.md", path.name)
        if not match:
            errors.append(f"{display(path)}: ADR file name must be NNNN-<topic>.md")
            continue
        numbers.add(match.group(1))
        text = path.read_text(encoding="utf-8")
        if not text.startswith(f"# ADR {match.group(1)} "):
            errors.append(f"{display(path)}: title must start with '# ADR {match.group(1)} '")
        status = next((line for line in text.splitlines() if line.startswith("- 状态：")), "")
        if not ADR_STATUS.match(status):
            errors.append(f"{display(path)}: status must be 提议, 已采纳, 已完成 or 被 NNNN 取代")
        for section in ADR_SECTIONS:
            if section not in text:
                errors.append(f"{display(path)}: missing section {section}")
        solves = next((line for line in text.splitlines() if line.startswith("- 解决：")), "")
        if not solves:
            errors.append(f"{display(path)}: missing '- 解决：' line")
        elif "已完成" not in status and "取代" not in status:
            for problem in PROBLEM_ID.findall(solves):
                if problem not in problems:
                    errors.append(f"{display(path)}: solves {problem}, which is not in 05-problems.md")
    index = (adr_dir / "README.md").read_text(encoding="utf-8") if (adr_dir / "README.md").is_file() else ""
    for number in sorted(numbers):
        if f"({number}-" not in index:
            errors.append(f"adr/README.md: ADR {number} is not listed")
    return errors


def check_indexes() -> list[str]:
    errors: list[str] = []
    flows = DOCS / "02-flows"
    index = (flows / "README.md").read_text(encoding="utf-8")
    for path in sorted(flows.glob("*.md")):
        if path.name != "README.md" and f"({path.name})" not in index:
            errors.append(f"02-flows/README.md: {path.name} is not listed")
    for linked in re.findall(r"\]\(([^)#]+\.md)\)", index):
        if not (flows / linked).exists():
            errors.append(f"02-flows/README.md: link {linked} does not exist")
    readme = (DOCS / "README.md").read_text(encoding="utf-8")
    for path in sorted(DOCS.glob("*.md")):
        if path.name != "README.md" and f"({path.name})" not in readme:
            errors.append(f"docs/architecture/README.md: {path.name} is not listed")
    return errors


def main() -> int:
    errors = check_refs() + check_links() + check_adrs() + check_indexes()
    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        print(f"architecture docs: {len(errors)} error(s)", file=sys.stderr)
        return 1
    print("Architecture docs OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
