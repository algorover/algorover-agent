"""The environment-variable table matches the names shipped code uses."""
from __future__ import annotations

from pathlib import Path
import re
import unittest

from algorover_core.environment import NOT_VARIABLES, RUNTIME_VARIABLES

ROOT = Path(__file__).resolve().parents[3]
NAME = re.compile(r"ALGOROVER_[A-Z0-9_]+")
PYTHON_ROOTS = ("python/algorover-live/src", "python/algorover-core/src", "apps/algorover-host/src")
NODE_ROOTS = ("apps/algorover-bootstrap", "plugins/algorover-live")
SKIPPED_DIRECTORIES = {"__pycache__", "ui_assets", "node_modules"}


def shipped_files() -> list[Path]:
    files: list[Path] = []
    for root in PYTHON_ROOTS:
        files += [path for path in (ROOT / root).rglob("*.py") if not SKIPPED_DIRECTORIES & set(path.parts)]
    for root in NODE_ROOTS:
        files += [path for path in (ROOT / root).glob("*.mjs") if not path.name.endswith(".test.mjs")]
    return files


def used_names() -> dict[str, str]:
    """Each name found in shipped code with one file that uses it."""
    found: dict[str, str] = {}
    registry = (ROOT / "python/algorover-core/src/algorover_core/environment.py").resolve()
    for path in shipped_files():
        if path.resolve() == registry:
            continue
        for name in NAME.findall(path.read_text(encoding="utf-8")):
            found.setdefault(name, str(path.relative_to(ROOT)))
    return found


class EnvironmentRegistryTests(unittest.TestCase):
    def test_every_used_name_is_registered(self) -> None:
        missing = {name: where for name, where in used_names().items()
                   if name not in RUNTIME_VARIABLES and name not in NOT_VARIABLES}
        self.assertEqual(missing, {}, "add these to algorover_core/environment.py")

    def test_every_registered_name_is_used(self) -> None:
        unused = sorted(set(RUNTIME_VARIABLES) - set(used_names()))
        self.assertEqual(unused, [], "remove these from algorover_core/environment.py")

    def test_every_name_has_a_meaning(self) -> None:
        self.assertEqual([name for name, meaning in RUNTIME_VARIABLES.items() if not meaning.strip()], [])


if __name__ == "__main__":
    unittest.main()
