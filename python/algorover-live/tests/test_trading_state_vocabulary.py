"""A state written as text in the engine must be a word of its vocabulary.

States are compared and stored as strings; a misspelt one would never match and nothing would say so.
This test reads the engine's source: wherever a known state field is compared with, or set to, a literal,
the literal must belong to that field's vocabulary (``algorover_core.trading.states``).
"""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

from algorover_core.trading import states
from algorover.trading_engine.store.operations import OPERATION_STATES

ENGINE = Path(__file__).resolve().parents[1] / "src" / "algorover" / "trading_engine"
EVERY_STATE = (set(states.INTENT_STATES) | set(states.EXPOSURE_STATES) | set(states.COMMAND_STATES)
               | set(states.ENGINE_STATES) | set(states.SERVICE_STATES) | set(states.INSTANCE_ACTUAL) | set(OPERATION_STATES))
# Field name -> the words it may hold. ``state`` is the column name of several tables, so it is checked
# against every vocabulary: that still catches a word that is no state at all.
FIELDS = {
    "actual": set(states.INSTANCE_ACTUAL), "desired": set(states.INSTANCE_DESIRED), "risk_mode": set(states.RISK_MODES),
    "stop_policy": set(states.STOP_POLICIES), "state": EVERY_STATE,
}
# Call -> (index of the state argument, its vocabulary).
CALLS = {"_set_actual": (2, set(states.INSTANCE_ACTUAL)), "node_phase": (0, set(states.ENGINE_STATES)),
         "_set_phase": (0, set(states.ENGINE_STATES))}


def _field(node: ast.AST) -> str | None:
    """The state field ``node`` reads: ``row["actual"]`` or ``row.get("actual")``."""
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value in FIELDS:
        return node.slice.value
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args
            and isinstance(node.args[0], ast.Constant) and node.args[0].value in FIELDS):
        return node.args[0].value
    return None


def _words(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, (ast.Set, ast.Tuple, ast.List)):
        return [item.value for item in node.elts if isinstance(item, ast.Constant) and isinstance(item.value, str)]
    return []


class StateVocabularyTests(unittest.TestCase):
    def test_state_literals_belong_to_their_vocabulary(self) -> None:
        unknown = []
        checked = 0
        for path in sorted(ENGINE.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            where = path.relative_to(ENGINE)
            for node in ast.walk(tree):
                found: list[tuple[str, set[str], list[str]]] = []
                if isinstance(node, ast.Compare):
                    sides = [node.left, *node.comparators]
                    for index, side in enumerate(sides):
                        field = _field(side)
                        if field is not None:
                            others = [word for other in sides[:index] + sides[index + 1:] for word in _words(other)]
                            found.append((field, FIELDS[field], others))
                elif isinstance(node, ast.Dict):
                    for key, value in zip(node.keys, node.values):
                        if isinstance(key, ast.Constant) and key.value in FIELDS and key.value != "state":
                            found.append((key.value, FIELDS[key.value], _words(value) if isinstance(value, ast.Constant) else []))
                elif isinstance(node, ast.Call):
                    name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
                    if name in CALLS and len(node.args) > CALLS[name][0]:
                        position, words = CALLS[name]
                        found.append((name, words, _words(node.args[position]) if isinstance(node.args[position], ast.Constant) else []))
                for field, allowed, words in found:
                    checked += len(words)
                    unknown += [f"{where}:{node.lineno} {field} = {word!r}" for word in words if word not in allowed]
        self.assertEqual(unknown, [], "not a word of the field's vocabulary (algorover_core.trading.states)")
        self.assertGreater(checked, 100, "the scan no longer finds the engine's state literals")


if __name__ == "__main__":
    unittest.main()
