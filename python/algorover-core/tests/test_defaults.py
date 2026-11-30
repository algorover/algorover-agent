"""The copies of the environment addresses that cannot import ``algorover_core.defaults`` equal it."""
from __future__ import annotations

import json
from pathlib import Path
import re
import unittest

from algorover_core import defaults

ROOT = Path(__file__).resolve().parents[3]


def text(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def ports_object(source: str) -> dict[str, int]:
    match = re.search(r"const ENVIRONMENT_PORTS = Object\.freeze\(\{([^}]*)\}\);", source)
    assert match, "ENVIRONMENT_PORTS is missing"
    return {name: int(value) for name, value in re.findall(r"(\w+):\s*(\d+)", match.group(1))}


class DefaultsTests(unittest.TestCase):
    expected_ports = {name: item.live_dashboard_port for name, item in defaults.ENVIRONMENTS.items()}

    def test_environment_lookup(self) -> None:
        self.assertIs(defaults.environment("local"), defaults.LOCAL)
        self.assertIs(defaults.environment("production"), defaults.PRODUCTION)
        self.assertIs(defaults.environment(None), defaults.PRODUCTION)
        self.assertEqual(defaults.environment_of_origin(defaults.LOCAL.marketplace_origin), "local")
        self.assertEqual(defaults.environment_of_origin(defaults.PRODUCTION.marketplace_origin), "production")
        self.assertEqual(defaults.environment_of_origin("https://elsewhere.test"), "unknown")

    def test_delivery_config(self) -> None:
        environments = json.loads(text("packaging/delivery-config.json"))["environments"]
        self.assertEqual(set(environments), set(defaults.ENVIRONMENTS))
        for name, item in defaults.ENVIRONMENTS.items():
            self.assertEqual(environments[name]["marketplace_origin"], item.marketplace_origin)
            self.assertEqual(environments[name]["live_dashboard_port"], item.live_dashboard_port)

    def test_bootstrap(self) -> None:
        source = text("apps/algorover-bootstrap/bootstrap.mjs")
        self.assertIn(f'const PRODUCTION_MARKETPLACE_ORIGIN = "{defaults.PRODUCTION.marketplace_origin}";', source)
        self.assertIn(f'const LOCAL_MARKETPLACE_ORIGIN = "{defaults.LOCAL.marketplace_origin}";', source)
        self.assertEqual(ports_object(source), self.expected_ports)

    def test_resolver(self) -> None:
        self.assertEqual(ports_object(text("plugins/algorover-live/resolver.mjs")), self.expected_ports)

    def test_dashboard_development_proxy(self) -> None:
        self.assertIn(f'"http://127.0.0.1:{defaults.LOCAL.live_dashboard_port}"', text("apps/live-dashboard/vite.config.ts"))

    def test_node_files_write_each_port_once(self) -> None:
        for relative in ("apps/algorover-bootstrap/bootstrap.mjs", "plugins/algorover-live/resolver.mjs"):
            source = text(relative)
            for port in self.expected_ports.values():
                self.assertEqual(len(re.findall(rf"\b{port}\b", source)), 1, f"{relative} writes {port} more than once")

    def test_python_reads_the_addresses_from_one_module(self) -> None:
        literals = [defaults.PRODUCTION.marketplace_origin, defaults.LOCAL.marketplace_origin,
                    defaults.PRODUCTION.submissions_origin, defaults.LOCAL.submissions_origin]
        own = (ROOT / "python/algorover-core/src/algorover_core/defaults.py").resolve()
        found = []
        for root in ("python/algorover-live/src", "python/algorover-core/src", "apps/algorover-host/src"):
            for path in (ROOT / root).rglob("*.py"):
                if "__pycache__" in path.parts or path.resolve() == own:
                    continue
                source = path.read_text(encoding="utf-8")
                found += [f"{path.relative_to(ROOT)}: {literal}" for literal in literals if f'"{literal}"' in source]
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
