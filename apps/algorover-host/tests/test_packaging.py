from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile


class InstalledWheelTests(unittest.TestCase):
    def test_wheel_contains_server_owner_contract_and_constructs_registry_under_python_s(self) -> None:
        repository = Path(__file__).resolve().parents[3]
        build_python = repository / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        self.assertTrue(build_python.is_file(), "repository build Python is required")
        with tempfile.TemporaryDirectory(prefix="algorover-runtime-wheel-") as temporary:
            wheel_dir = Path(temporary) / "wheel"
            wheel_dir.mkdir()
            environment = {**os.environ, "PIP_NO_INDEX": "1"}
            subprocess.run(
                [str(build_python), "-m", "pip", "wheel", "--no-build-isolation", "--no-deps", str(repository / "apps" / "algorover-host"), "--wheel-dir", str(wheel_dir)],
                check=True,
                env=environment,
                stdout=subprocess.DEVNULL,
            )
            wheels = list(wheel_dir.glob("*.whl"))
            self.assertEqual(len(wheels), 1)
            unpacked = Path(temporary) / "unpacked"
            for wheel in wheels:
                with zipfile.ZipFile(wheel) as archive:
                    archive.extractall(unpacked)
            self.assertTrue((unpacked / "algorover_runtime_host/lifecycle.py").is_file())
            child_environment = {
                key: value
                for key, value in os.environ.items()
                if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP"}
            }
            child_environment.update({"PYTHONPATH": str(unpacked), "PYTHONNOUSERSITE": "1"})
            subprocess.run(
                [sys.executable, "-S", "-c", "from algorover_runtime_host.contracts.operation import first_operation_registry; from algorover_runtime_host.composition import RuntimeHostComposition; from algorover_runtime_host.host_main import main; from algorover_runtime_host.local_dashboard_handoff import handoff_local_dashboard; first_operation_registry().validate()"],
                check=True,
                env=child_environment,
            )


if __name__ == "__main__":
    unittest.main()
