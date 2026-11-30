"""Packages of ``algorover`` import only packages below them.

A package may import another only when that one has a lower rank; imports inside functions count too.
With every edge pointing down there is no cycle, and a module can be read without the layers above it.
"""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

SOURCE = Path(__file__).resolve().parents[1] / "src" / "algorover"

# Lowest first. Names on one line do not import each other.
LAYERS: tuple[tuple[str, ...], ...] = (
    ("platform", "__version__"),
    ("identity", "packages", "venues"),          # sign-in; installed packages; venue adapters and reads
    ("marketplace_client", "custom_strategies", "inspection"),
    ("strategies",),                               # presets, workspace, run records
    ("backtesting", "trading_engine"),            # the two execution engines
    ("trading_usage", "tradingd"),                # clients and supervisor of the trading engine
    ("services",),                                 # product use cases (run inside the Host)
    ("runtime_operations", "runtime_peer_cli"),  # the Host's operation table; the CLI's peer dispatch
    ("application",),                              # the direct CLI
    ("cli", "task", "inspect"),                   # process entry points
)
RANK = {name: rank for rank, names in enumerate(LAYERS) for name in names}


def _package(path: Path) -> str:
    parts = path.relative_to(SOURCE).parts
    return parts[0] if len(parts) > 1 else path.stem


def _imported_packages(tree: ast.AST) -> set[tuple[str, int]]:
    found: set[tuple[str, int]] = set()
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            names = [f"{node.module}.{alias.name}" for alias in node.names] if node.module == "algorover" else [node.module]
        for name in names:
            parts = name.split(".")
            if parts[0] == "algorover" and len(parts) > 1:
                found.add((parts[1], node.lineno))
    return found


class PackageLayerTests(unittest.TestCase):
    def test_every_package_has_a_layer(self) -> None:
        packages = {_package(path) for path in SOURCE.rglob("*.py") if path.name != "__init__.py" or path.parent != SOURCE}
        self.assertEqual(packages - set(RANK), set(), "name the layer of a new package in LAYERS")

    def test_imports_point_down(self) -> None:
        upward = []
        for path in sorted(SOURCE.rglob("*.py")):
            if path.parent == SOURCE and path.name == "__init__.py":
                continue
            source = _package(path)
            for target, line in sorted(_imported_packages(ast.parse(path.read_text(encoding="utf-8")))):
                if target != source and target in RANK and RANK[target] >= RANK[source]:
                    upward.append(f"{path.relative_to(SOURCE)}:{line} {source} -> {target}")
        self.assertEqual(upward, [], "a package may import only packages of a lower layer")


if __name__ == "__main__":
    unittest.main()
