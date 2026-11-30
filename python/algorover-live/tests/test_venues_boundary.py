"""The shared ``venues`` modules name no venue: each venue's facts and steps are in ``venues/<venue>/``."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

VENUES_ROOT = Path(__file__).resolve().parents[1] / "src" / "algorover" / "venues"
VENUES = {path.parent.name.upper() for path in VENUES_ROOT.glob("*/__init__.py")} - {"BAR_HISTORY"}
# Kept in one place on purpose.
#   broker_tags.py: the broker IDs are business configuration changed together (its module docstring).
#   derivation.py: one correction of an old dYdX preset; it runs inside the Host, where the dYdX profile
#   module (which loads the adapter registry) must not be imported.
EXEMPT = {"broker_tags.py", "derivation.py"}


class VenuesBoundaryTests(unittest.TestCase):
    def test_shared_modules_name_no_venue(self) -> None:
        offenders = []
        for path in sorted([*VENUES_ROOT.glob("*.py"), *(VENUES_ROOT / "bar_history").glob("*.py")]):
            if path.name in EXEMPT:
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Constant) and node.value in VENUES:
                    offenders.append(f"{path.relative_to(VENUES_ROOT)}:{node.lineno} {node.value}")
        self.assertEqual(offenders, [], "put the venue's fact or step in venues/<venue>/ and look it up through the registry")

    def test_shared_modules_import_no_venue_package_at_module_level(self) -> None:
        offenders = []
        for path in sorted(VENUES_ROOT.glob("*.py")):
            for node in ast.parse(path.read_text(encoding="utf-8")).body:
                if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("algorover.venues."):
                    package = node.module.split(".")[2]
                    if package.upper() in VENUES:
                        offenders.append(f"{path.name}:{node.lineno} {node.module}")
        self.assertEqual(offenders, [], "a shared module finds a venue's code through venues/registry.py when it is called")


if __name__ == "__main__":
    unittest.main()
