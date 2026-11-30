"""The places that list exchanges agree: the catalog, the venue packages and the engine's venue hooks."""

from __future__ import annotations

from pathlib import Path
import unittest

import algorover.trading_engine.venue_specific as hooks
import algorover.venues as venues
from algorover.trading_engine.venue_specific import _module
from algorover.trading_engine.venue_specific.base import EngineVenue, GatewayVenue, NodeVenue
from algorover_core.venue_catalog import CATALOG, WITHHELD

# Packages of ``algorover.venues`` that are shared code, not an exchange.
SHARED_PACKAGES = {"bar_history"}
KINDS = {"engine": EngineVenue, "node": NodeVenue, "gateway": GatewayVenue}


def _packages(module: object) -> set[str]:
    root = Path(module.__file__).parent
    return {path.name.upper() for path in root.iterdir() if (path / "__init__.py").is_file()}


class VenueInventoryTests(unittest.TestCase):
    def test_every_catalog_venue_has_its_package_and_every_other_package_is_withheld(self) -> None:
        packages = _packages(venues) - {name.upper() for name in SHARED_PACKAGES}
        self.assertEqual(set(CATALOG) - packages, set())
        # A package outside the catalog is one whose support was withdrawn or never offered.
        self.assertEqual(packages - set(CATALOG) - set(WITHHELD), set())

    def test_engine_hooks_belong_to_known_venues_and_declare_their_class(self) -> None:
        known = _packages(venues)
        root = Path(hooks.__file__).parent
        for venue in sorted(_packages(hooks)):
            self.assertIn(venue, known)
            found = [kind for kind in KINDS if (root / venue.lower() / f"{kind}.py").is_file()]
            self.assertTrue(found, f"{venue} has a hook package without engine.py, node.py or gateway.py")
            for kind in found:
                with self.subTest(venue=venue, kind=kind):
                    module = _module(venue, kind)
                    declared = [getattr(module, "VENUE", None), *getattr(module, "VENUE_BY_MODE", {}).values()]
                    declared = [item for item in declared if item is not None]
                    self.assertTrue(declared, "the module names no hook class (VENUE or VENUE_BY_MODE)")
                    for item in declared:
                        self.assertTrue(issubclass(item, KINDS[kind]))
        # No venue hook module is left beside the packages.
        self.assertEqual({path.name for path in root.glob("*.py")}, {"__init__.py", "base.py"})


if __name__ == "__main__":
    unittest.main()
