"""``trading.service.start`` / ``restart`` run the command bootstrap recorded (design/11 section 1.3; D43)."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

from algorover_runtime_host.application.service import BindingFailure
from algorover_runtime_host.bindings.service_control import TradingServiceControlBinding
from algorover_runtime_host.contracts.operation import EffectCertainty

FAKE_BOOTSTRAP = """
import json, sys
action = sys.argv[1]
if action == "fail":
    sys.stderr.write("AlgoRover bootstrap: trading_service_drain_timeout\\n")
    sys.exit(1)
print(json.dumps({"schema": "algorover-bootstrap-result-v1", "service": {"tradingd": "running", "action": action}}))
"""


class ServiceControlTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.script = self.root / "bootstrap.py"
        self.script.write_text(FAKE_BOOTSTRAP)
        self.services = self.root / "services.json"

    def record(self, start: list[str], restart: list[str]) -> None:
        self.services.write_text(json.dumps({"schema": "algorover-services-v1", "mode": "systemd",
                                             "control": {"start_tradingd": start, "restart_tradingd": restart}}))

    def test_runs_the_recorded_command_and_returns_the_service_state(self) -> None:
        self.record([sys.executable, str(self.script), "start"], [sys.executable, str(self.script), "restart"])
        for binding, action in (("trading.service.start", "start"), ("trading.service.restart", "restart")):
            result = TradingServiceControlBinding(binding, self.services).invoke({})
            self.assertEqual((result.status, result.effect), ("completed", EffectCertainty.APPLIED))
            self.assertEqual(result.output["service"], {"tradingd": "running", "action": action})

    def test_a_failed_command_leaves_the_outcome_unknown(self) -> None:
        self.record([sys.executable, str(self.script), "fail"], [sys.executable, str(self.script), "fail"])
        with self.assertLogs("algorover_runtime_host.service_control", level="ERROR") as logs, \
                self.assertRaises(BindingFailure) as failed:
            TradingServiceControlBinding("trading.service.restart", self.services).invoke({})
        self.assertEqual((failed.exception.code, failed.exception.effect),
                         ("trading_service_control_failed", EffectCertainty.UNKNOWN))
        self.assertIn("trading_service_drain_timeout", str(logs.records[0].__dict__))

    def test_bootstrap_receives_every_variable_the_launcher_pins(self) -> None:
        # bootstrap rewrites the launcher from its own environment: a pinned name the Host
        # drops (for example ALGOROVER_RUNTIME_PLACEMENT) would be lost after a restart.
        import re
        from algorover_runtime_host.bindings import service_control

        source = (Path(__file__).resolve().parents[2] / "algorover-bootstrap" / "services.mjs").read_text(encoding="utf-8")
        captured = re.search(r"const CAPTURED = \[([^\]]*)\]", source)
        self.assertIsNotNone(captured)
        names = set(re.findall(r'"([A-Z_]+)"', captured.group(1)))
        self.assertIn("ALGOROVER_RUNTIME_PLACEMENT", names)
        self.assertLessEqual(names, set(service_control._ENVIRONMENT))

    def test_missing_or_stale_records_are_unavailable_without_running_anything(self) -> None:
        cases = {
            "missing": None,
            "not json": "{",
            "relative": {"schema": "algorover-services-v1", "control": {"start_tradingd": ["node", "bootstrap.mjs"]}},
            "moved node": {"schema": "algorover-services-v1",
                           "control": {"start_tradingd": [str(self.root / "gone" / "node"), str(self.script)]}},
            "other schema": {"schema": "other", "control": {"start_tradingd": [sys.executable, str(self.script)]}},
        }
        for name, value in cases.items():
            with self.subTest(case=name):
                self.services.unlink(missing_ok=True)
                if value is not None:
                    self.services.write_text(value if isinstance(value, str) else json.dumps(value))
                with self.assertRaises(BindingFailure) as failed:
                    TradingServiceControlBinding("trading.service.start", self.services).invoke({})
                self.assertEqual((failed.exception.code, failed.exception.effect),
                                 ("trading_service_control_unavailable", EffectCertainty.KNOWN_NO_EFFECT))


if __name__ == "__main__":
    unittest.main()
