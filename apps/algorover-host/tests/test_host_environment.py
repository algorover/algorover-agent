from __future__ import annotations

import argparse
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from algorover_runtime_host import host_main
from algorover_runtime_host.host_main import validate_environment_isolation


class HostEnvironmentIsolationTests(unittest.TestCase):
    def test_entrypoint_passes_local_environment_to_composition(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, patch.object(host_main, "RuntimeHostComposition") as composition, patch.object(host_main, "Event"), patch.object(host_main.signal, "signal"):
            root = Path(temporary)
            running = composition.return_value.start.return_value.__enter__.return_value
            running.manifest.runtime_id = "fixture"
            running.stages = {}
            arguments = ["--environment", "local", "--live-dashboard-port", "19797"]
            for name in ("runtime-state-root", "plugin-state-root", "live-state-root", "live-plugin-template"):
                arguments.extend([f"--{name}", str(root / name)])
            self.assertEqual(host_main.main(arguments), 0)
            self.assertEqual(composition.call_args.args[0].environment, "local")

    def args(self, root: Path, **overrides: object) -> argparse.Namespace:
        values = {
            "environment": "local",
            "marketplace_origin": "http://127.0.0.1:18080",
            "live_dashboard_port": 19797,
            "runtime_state_root": root / "runtime-live" / "runtime",
            "live_state_root": root / "profiles" / "live",
        }
        values.update(overrides)
        return argparse.Namespace(**values)

    def test_accepts_isolated_local_and_fixed_production_tuples(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            parser = argparse.ArgumentParser()
            validate_environment_isolation(self.args(root), parser)
            validate_environment_isolation(
                self.args(
                    root,
                    environment="production",
                    marketplace_origin="https://api.algorover.ai",
                    live_dashboard_port=9797,
                ),
                parser,
            )

    def test_rejects_crossed_origin_ports_and_production_state(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, patch.object(Path, "home", return_value=Path(temporary)):
            root = Path(temporary) / "isolated"
            parser = argparse.ArgumentParser()
            cases = (
                {"live_dashboard_port": 9797},
                {"marketplace_origin": "https://api.algorover.ai"},
                {"runtime_state_root": Path(temporary) / ".algorover-runtime-live" / "runtime"},
                {"live_state_root": Path(temporary) / ".algorover"},
                {"live_state_root": Path(temporary) / ".algorover" / "local-test"},
            )
            for values in cases:
                with self.subTest(values=values), self.assertRaises(SystemExit):
                    validate_environment_isolation(self.args(root, **values), parser)


if __name__ == "__main__":
    unittest.main()
