"""Venue code reaches the engine, the node session and the gateway only through the declared members.

``trading_engine/ports.py`` lists them. A venue module that touches another member fails here: either the
generic layer gains a hook for it, or the member is added to the list on purpose.
"""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

from algorover.trading_engine import ports

VENUE_CODE = Path(ports.__file__).parent / "venue_specific"
RECEIVERS = ("engine", "session", "gateway")


def _chain(node: ast.AST) -> list[str] | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    return [node.id, *reversed(parts)]


def touched(path: Path) -> dict[str, set[str]]:
    """The members each receiver is asked for in ``path``; ``session.engine.x`` counts as engine ``x``."""
    found: dict[str, set[str]] = {name: set() for name in RECEIVERS}
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        chain = _chain(node) if isinstance(node, ast.Attribute) else None
        if not chain or chain[0] not in RECEIVERS or len(chain) < 2:
            continue
        kind, index = chain[0], 1
        while chain[index] in RECEIVERS and index + 1 < len(chain):
            kind, index = chain[index], index + 1
        found[kind].add(chain[index])
    return found


class VenuePortTests(unittest.TestCase):
    def test_venue_code_touches_only_declared_members(self) -> None:
        declared = {"engine": ports.ENGINE, "session": ports.SESSION, "gateway": ports.GATEWAY}
        dydx_only = {"engine": ports.ENGINE_DYDX_DEMO, "session": ports.SESSION_DYDX_DEMO, "gateway": ports.GATEWAY_DYDX_DEMO}
        undeclared = []
        for path in sorted(VENUE_CODE.rglob("*.py")):
            in_dydx = "dydx" in path.relative_to(VENUE_CODE).parts
            for kind, members in touched(path).items():
                allowed = declared[kind] | (dydx_only[kind] if in_dydx else frozenset())
                undeclared += [f"{path.relative_to(VENUE_CODE)}: {kind}.{name}" for name in sorted(members - allowed)]
        self.assertEqual(undeclared, [], "declare the member in trading_engine/ports.py or give the generic layer a hook")

    def test_every_declared_member_is_used(self) -> None:
        used: dict[str, set[str]] = {name: set() for name in RECEIVERS}
        for path in VENUE_CODE.rglob("*.py"):
            for kind, members in touched(path).items():
                used[kind] |= members
        unused = {"engine": (ports.ENGINE | ports.ENGINE_DYDX_DEMO) - used["engine"],
                  "session": (ports.SESSION | ports.SESSION_DYDX_DEMO) - used["session"],
                  "gateway": (ports.GATEWAY | ports.GATEWAY_DYDX_DEMO) - used["gateway"]}
        self.assertEqual({kind: sorted(names) for kind, names in unused.items() if names}, {},
                         "remove a member no venue code touches any more")


if __name__ == "__main__":
    unittest.main()
