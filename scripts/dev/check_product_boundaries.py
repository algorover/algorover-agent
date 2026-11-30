#!/usr/bin/env python3
"""Check that product services are safe to run inside the multi-threaded Host.

Product services are the code the Host executes per request: Live's
``algorover.runtime_operations`` and ``algorover.services``. Starting from them, this script follows
every first-party import -- including imports inside functions -- and reports:

* process-global writes: ``os.environ`` mutation, ``os.putenv``/``os.unsetenv``,
  ``os.chdir``, ``sys.path`` mutation (docs/architecture/design/02-product-services.md s5);
* modules that must only run in subprocesses: NautilusTrader, strategy discovery and
  loading, the trading engine, the CLI and the inspection entry (design/02 s4).

It also reports any import of the Host package from the product or the shared core: the dependency
goes Host -> Live -> algorover_core, never back (ARCHITECTURE.md).

Usage: python3 scripts/dev/check_product_boundaries.py
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path
import sys


REPO_ROOT = Path(__file__).resolve().parents[2]
SOURCE_ROOTS = (
    "python/algorover-live/src",
    "python/algorover-core/src",
    "apps/algorover-host/src",
    "vendor/algorover-backtest-core/src",
)
ENTRY_MODULES = ("algorover.runtime_operations",)
ENTRY_PACKAGES = ("algorover.services",)
# Subprocess-only code. Importing any of these from a product service would run
# NautilusTrader or installed strategy code inside the Host.
FORBIDDEN_MODULES = (
    "nautilus_trader",
    "algorover.strategies.discovery",
    "algorover.strategies.presets",
    "algorover.venues.adapters",
    "algorover.venues.environment",
    "algorover.venues.live_instruments",
    "algorover.backtesting",
    "algorover.trading_engine",
    "algorover.application.cli",
    "algorover.inspect",
    "algorover.task",
    "algorover_backtest_core.discovery",
    "algorover_backtest_core.presets",
)
_ENVIRON_MUTATORS = {"update", "setdefault", "pop", "popitem", "clear", "__setitem__", "__delitem__"}
_PATH_MUTATORS = {"insert", "append", "extend", "remove", "pop", "clear", "__setitem__", "__delitem__"}


@dataclass
class Report:
    closure: dict[str, Path] = field(default_factory=dict)
    violations: list[str] = field(default_factory=list)


def _module_file(roots: list[Path], name: str) -> Path | None:
    parts = name.split(".")
    for root in roots:
        candidate = root.joinpath(*parts)
        if (candidate / "__init__.py").is_file():
            return candidate / "__init__.py"
        if candidate.with_suffix(".py").is_file():
            return candidate.with_suffix(".py")
    return None


def _is_package(path: Path) -> bool:
    return path.name == "__init__.py"


def _forbidden(name: str) -> str | None:
    for forbidden in FORBIDDEN_MODULES:
        if name == forbidden or name.startswith(forbidden + "."):
            return forbidden
    return None


def _type_checking_block(node: ast.AST) -> bool:
    if not isinstance(node, ast.If):
        return False
    test = node.test
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def _walk(tree: ast.AST):
    """``ast.walk`` that skips ``if TYPE_CHECKING:`` bodies (never executed)."""
    stack = [tree]
    while stack:
        node = stack.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if _type_checking_block(child):
                stack.extend(child.orelse)
                continue
            stack.append(child)


def _imports(tree: ast.AST, module: str, is_package: bool) -> list[tuple[str, int, tuple[str, ...]]]:
    """``(module, line, imported names)`` for every import statement."""
    found = []
    package = module if is_package else module.rpartition(".")[0]
    for node in _walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((alias.name, node.lineno, ()))
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split(".")
                base = base[: len(base) - (node.level - 1)] if node.level > 1 else base
                target = ".".join([*base, node.module] if node.module else base)
            else:
                target = node.module or ""
            found.append((target, node.lineno, tuple(alias.name for alias in node.names)))
    return found


def _dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted(node.value)
        return f"{prefix}.{node.attr}" if prefix else None
    return None


def _global_writes(tree: ast.AST) -> list[tuple[int, str]]:
    environ_names = {"os.environ"}
    path_names = {"sys.path"}
    for node in _walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "os":
            environ_names.update(alias.asname or alias.name for alias in node.names if alias.name == "environ")
        if isinstance(node, ast.ImportFrom) and node.module == "sys":
            path_names.update(alias.asname or alias.name for alias in node.names if alias.name == "path")
    writes = []

    def target_is(target: ast.AST, names: set[str]) -> bool:
        if isinstance(target, ast.Subscript):
            return _dotted(target.value) in names
        return _dotted(target) in names

    for node in _walk(tree):
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)):
            targets = node.targets if isinstance(node, (ast.Assign, ast.Delete)) else [node.target]
            for target in targets:
                if target_is(target, environ_names):
                    writes.append((node.lineno, "writes os.environ"))
                elif target_is(target, path_names):
                    writes.append((node.lineno, "modifies sys.path"))
        elif isinstance(node, ast.Call):
            name = _dotted(node.func)
            if name is None:
                continue
            owner, _, attribute = name.rpartition(".")
            if owner in environ_names and attribute in _ENVIRON_MUTATORS:
                writes.append((node.lineno, "writes os.environ"))
            elif owner in path_names and attribute in _PATH_MUTATORS:
                writes.append((node.lineno, "modifies sys.path"))
            elif name in {"os.putenv", "os.unsetenv"}:
                writes.append((node.lineno, "writes the process environment"))
            elif name == "os.chdir":
                writes.append((node.lineno, "changes the working directory"))
    return writes


def check(repo_root: Path = REPO_ROOT, *, source_roots=SOURCE_ROOTS, entry_modules=ENTRY_MODULES,
          entry_packages=ENTRY_PACKAGES) -> Report:
    roots = [repo_root / root for root in source_roots if (repo_root / root).is_dir()]
    report = Report()
    queue: list[tuple[str, str]] = [(name, "entry") for name in entry_modules]
    for package in entry_packages:
        path = _module_file(roots, package)
        if path is None:
            continue
        queue.append((package, "entry"))
        for child in sorted(path.parent.rglob("*.py")):
            relative = child.relative_to(path.parent).with_suffix("")
            parts = [part for part in relative.parts if part != "__init__"]
            if parts:
                queue.append((".".join([package, *parts]), "entry"))
    reported: set[tuple[str, str]] = set()
    while queue:
        module, via = queue.pop()
        forbidden = _forbidden(module)
        if forbidden is not None:
            if (via, forbidden) not in reported:
                reported.add((via, forbidden))
                report.violations.append(f"{via}: imports subprocess-only module {module}")
            continue
        if module in report.closure:
            continue
        path = _module_file(roots, module)
        if path is None:
            continue  # standard library or third-party (not NautilusTrader)
        report.closure[module] = path
        parent = module.rpartition(".")[0]
        if parent:
            queue.append((parent, module))
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        relative = path.relative_to(repo_root).as_posix()
        for line, message in _global_writes(tree):
            report.violations.append(f"{relative}:{line}: {message}")
        for target, line, names in _imports(tree, module, _is_package(path)):
            if not target:
                continue
            location = f"{relative}:{line}"
            queue.append((target, location))
            if _forbidden(target):
                continue
            for name in names:
                submodule = f"{target}.{name}"
                if _forbidden(submodule) or _module_file(roots, submodule) is not None:
                    queue.append((submodule, location))
    report.violations.sort()
    return report


HOST_PACKAGE = "algorover_runtime_host"
BELOW_HOST = ("python/algorover-live/src", "python/algorover-core/src")


def host_imports(repo_root: Path = REPO_ROOT) -> list[str]:
    """Imports of the Host package from Live or algorover_core, at any depth (function bodies included)."""
    found: list[str] = []
    for root in BELOW_HOST:
        for path in sorted((repo_root / root).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names = ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                         else [node.module or ""] if isinstance(node, ast.ImportFrom) and not node.level else [])
                if any(name == HOST_PACKAGE or name.startswith(HOST_PACKAGE + ".") for name in names):
                    found.append(f"{path.relative_to(repo_root)}:{node.lineno}: imports the Host package")
    return found


def main() -> int:
    report = check()
    report.violations.extend(host_imports())
    if report.violations:
        print("product services boundary violations (docs/architecture/design/02-product-services.md s4-s5):")
        for violation in report.violations:
            print(f"  {violation}")
        return 1
    print(f"product services boundary OK ({len(report.closure)} modules)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
