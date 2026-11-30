"""Trading service supervisor whose engines run against the simulated venue.

    python sim_tradingd.py --venue-state <path> [--real-preparer]

The real ``TradingService`` with two seams: engines are started as ``sim_engine.py``
and the sleep inhibitor records its state in ``<state root>/power.json``.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))


class RecordingInhibitor:
    def __init__(self, path: Path) -> None:
        from algorover.tradingd.power.inhibitor import INACTIVE

        self.path = path
        self._state = INACTIVE

    def _write(self):
        # The test reads this file from another process: replace it whole, never truncate it
        # in place, or a read between truncation and write sees an empty file.
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self._state.to_dict()))
        for attempt in range(20):
            try:
                os.replace(temporary, self.path)
                break
            except PermissionError:  # Windows: the reader holds the file open for a moment
                if attempt == 19:
                    raise
                time.sleep(0.01)
        return self._state

    def acquire(self, reason):
        from algorover.tradingd.power.inhibitor import PowerState

        self._state = PowerState("active", None, {"mechanism": "test"})
        return self._write()

    def release(self):
        from algorover.tradingd.power.inhibitor import INACTIVE

        self._state = INACTIVE
        return self._write()

    def state(self):
        return self._state


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--venue-state", required=True)
    parser.add_argument("--real-preparer", action="store_true", help="engines use the real EnginePreparer")
    args = parser.parse_args()
    from algorover.tradingd import supervisor as supervisor_module

    supervisor_module.UNRESPONSIVE_SECONDS = 3.0  # keep the unresponsive-engine scenario short
    from algorover.platform.paths import state_root
    from algorover.tradingd.server import TradingService
    from algorover.tradingd.supervisor import EngineManager

    root = state_root()

    def spawn(state_root: Path, key: str, runtime_id: str, first_node_delay: float = 0.0) -> subprocess.Popen:
        output = open(state_root / f"engine-{key[:10]}.log", "ab")
        # Trading accounts are separate exchange accounts: one with its own venue file (venue-<key>.json
        # beside the default one) trades there, so two accounts can run at once without seeing each other.
        own_venue = Path(args.venue_state).with_name(f"venue-{key}.json")
        try:
            return subprocess.Popen([sys.executable, "-B", str(HERE / "sim_engine.py"), "--key", key,
                                     "--venue-state", str(own_venue if own_venue.exists() else args.venue_state), "--fast",
                                     *(["--real-preparer"] if args.real_preparer else [])],
                                    stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        finally:
            output.close()

    runtime_id = "sha256:" + "0" * 64
    service = TradingService(root, "local", runtime_id, manager=EngineManager(root, "local", runtime_id, spawn=spawn),
                             inhibitor=RecordingInhibitor(root / "power.json"))
    return service.run()


if __name__ == "__main__":
    sys.exit(main())
