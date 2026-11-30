"""The journal's SQL lives in ``trading_engine/store``; the engine's generic layers name no venue."""

from __future__ import annotations

import ast
from pathlib import Path
import re
import unittest

ENGINE = Path(__file__).resolve().parents[1] / "src" / "algorover" / "trading_engine"
GENERIC = ("app", "node", "rules", "server.py", "logs.py")
SQL = re.compile(r"^\s*(SELECT|INSERT|UPDATE|DELETE|WITH)\s", re.IGNORECASE)
TABLE_WRITES = {"insert", "update", "one_current"}
VENUES = {"ASTER", "BINANCE", "BITGET", "BITHUMB", "BYBIT", "COINBASE_INTL", "DERIBIT", "DYDX", "GATEIO",
          "HYPERLIQUID", "KALSHI", "KRAKEN", "LIGHTER", "OKX", "UPBIT"}


def _files() -> list[Path]:
    found: list[Path] = []
    for name in GENERIC:
        path = ENGINE / name
        found.extend(sorted(path.rglob("*.py")) if path.is_dir() else [path])
    return found


def _strings(tree: ast.AST) -> list[tuple[int, str]]:
    """String literals that are not docstrings."""
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                docstrings.add(id(first.value))
    return [(node.lineno, node.value) for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings]


class StoreBoundaryTests(unittest.TestCase):
    def test_generic_layers_hold_no_sql(self) -> None:
        offenders = []
        for path in _files():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            offenders += [f"{path.relative_to(ENGINE)}:{line}" for line, text in _strings(tree) if SQL.match(text)]
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in TABLE_WRITES
                        and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
                        and isinstance(node.func.value, ast.Name) and node.func.value.id == "tx"):
                    offenders.append(f"{path.relative_to(ENGINE)}:{node.lineno}")
        self.assertEqual(offenders, [], "SQL and table writes belong in trading_engine/store")

    def test_generic_layers_name_no_venue(self) -> None:
        offenders = []
        for path in _files():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            offenders += [f"{path.relative_to(ENGINE)}:{line} {text}" for line, text in _strings(tree) if text in VENUES]
        self.assertEqual(offenders, [], "venue behaviour belongs in trading_engine/venue_specific")


if __name__ == "__main__":
    unittest.main()
