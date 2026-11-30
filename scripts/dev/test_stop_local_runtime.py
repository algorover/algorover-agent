from __future__ import annotations

import importlib.util
from pathlib import Path
import unittest


_SPEC = importlib.util.spec_from_file_location("stop_local_runtime", Path(__file__).with_name("stop_local_runtime.py"))
assert _SPEC is not None and _SPEC.loader is not None
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)
matching_pids = _MODULE.matching_pids


class StopLocalRuntimeTests(unittest.TestCase):
    def test_matching_pids_selects_only_this_runtime(self) -> None:
        home = Path("/tmp/algorover-live-runtime")
        other = Path("/tmp/algorover-other-runtime")
        entries = [
            (10, f"{home}/python -I -B -m algorover_runtime_host.host_main --runtime-state-root {home}"),
            (11, f"{home}/python -B -m algorover.trading_engine --key ta_x"),
            (12, f"{other}/python -B -m algorover.tradingd --environment local"),
            (13, "/usr/bin/systemd-inhibit --what=idle:sleep --who=AlgoRover --why=AlgoRover trading is running sleep infinity"),
            (14, f"{home}/python -c print('not a runtime role')"),
        ]

        self.assertEqual(matching_pids(entries, home), [10, 11, 13])
        self.assertEqual(matching_pids(entries[:3] + entries[4:], home), [10, 11])


if __name__ == "__main__":
    unittest.main()
