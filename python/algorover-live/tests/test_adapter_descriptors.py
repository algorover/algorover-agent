"""Exchange adapters and their credential fields, as the inspection subprocess describes them."""

from __future__ import annotations

import importlib
import pkgutil
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from algorover.inspect.__main__ import describe_adapters
from algorover.strategies import discovery
from algorover.venues.adapters import AdapterDescriptor, discover_execution_adapters
from algorover.venues import adapters as venues_adapters


class CredentialVenueTests(unittest.TestCase):
    def test_execution_adapters_are_discovered_from_installed_wheel(self) -> None:
        executable = AdapterDescriptor("BITGET", "data", "data_factory", "exec", "exec_factory")
        data_only = AdapterDescriptor("DATABENTO", "data", "data_factory", None, None)

        def resolve(name: str) -> AdapterDescriptor:
            if name == "broken":
                raise ImportError("missing optional dependency")
            return {"bitget": executable, "databento": data_only}[name]

        modules = [SimpleNamespace(name=name) for name in ("databento", "_internal", "broken", "bitget")]
        package = SimpleNamespace(__path__=["wheel/adapters"])
        with patch.object(importlib, "import_module", return_value=package), \
                patch.object(pkgutil, "iter_modules", return_value=modules), \
                patch.object(venues_adapters, "resolve_adapter", side_effect=resolve):
            self.assertEqual(discover_execution_adapters(), [executable])

    def test_venues_come_from_wheel_adapters_with_live_credentials(self) -> None:
        adapters = [
            AdapterDescriptor("BITGET", "data", "data_factory", "exec", "exec_factory"),
            AdapterDescriptor("DATABENTO", "data", "data_factory", "exec", "exec_factory"),
        ]

        def requirements(adapter: AdapterDescriptor, mode: str):
            return [{"field": "api_key"}] if adapter.name == "BITGET" and mode == "live" else []

        with patch("algorover.venues.adapters.discover_execution_adapters", return_value=adapters), \
                patch("algorover.venues.environment.credential_requirements", side_effect=requirements):
            self.assertEqual([item["venue"] for item in describe_adapters()["adapters"]], ["BITGET"])

    def test_credential_venue_discovery_skips_broken_metadata(self) -> None:
        adapter = AdapterDescriptor("BROKEN", "data", "data_factory", "exec", "exec_factory")
        with patch("algorover.venues.adapters.discover_execution_adapters", return_value=[adapter]), \
                patch("algorover.venues.environment.credential_requirements", side_effect=ImportError("missing optional dependency")):
            self.assertEqual(describe_adapters()["adapters"], [])


if __name__ == "__main__":
    unittest.main()
