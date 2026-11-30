"""The engine process owns one Nautilus logging guard; every node it builds logs through it."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class TradingLoggingTests(unittest.TestCase):
    def test_demo_and_live_nodes_share_the_process_guard_with_working_console_and_file_logs(self) -> None:
        fixture = Path(__file__).parent / "fixtures" / "trading_logging_probe.py"
        for mode in ("demo", "live"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                result = subprocess.run(
                    [sys.executable, "-B", str(fixture), directory, mode],
                    capture_output=True, text=True, check=True, timeout=15,
                )
                reports = [line for line in result.stdout.splitlines() if line.startswith('{"node_count":')]
                self.assertEqual(len(reports), 1, result.stdout)
                facts = json.loads(reports[0])
                # Two builds in one process: the guard is initialised once, by the first session,
                # and neither node takes logging over (D11).
                self.assertEqual(facts["node_count"], 2, facts)
                self.assertEqual(facts["guard_count"], 1, facts)
                self.assertFalse(facts["node_owns_logging"], facts)
                self.assertFalse(facts["logging_before_first_session"], facts)
                # The console carries warnings and errors only (Nautilus writes errors to stderr); the
                # file keeps INFO as well.
                self.assertIn("FORMAL_TRADING_ERROR_SENTINEL", result.stderr)
                self.assertNotIn("FORMAL_TRADING_INFO_SENTINEL", result.stdout + result.stderr)
                logs = list((Path(directory) / "logs").glob("nautilus*.log"))
                self.assertEqual(len(logs), 1, logs)
                content = logs[0].read_text()
                self.assertEqual(content.count("FORMAL_TRADING_INFO_SENTINEL"), 2)
                self.assertEqual(content.count("FORMAL_TRADING_ERROR_SENTINEL"), 2)
                self.assertNotIn("Task was destroyed", result.stderr)


if __name__ == "__main__":
    unittest.main()
