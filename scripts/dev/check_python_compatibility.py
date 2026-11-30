"""Probe source compatibility, without installing native dependencies or building Runtime."""

from __future__ import annotations

import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.dev.setup_test_env import backtest_core_root


PRODUCT_PROJECTS = (
    "python/algorover-core",
    "python/algorover-live",
    "apps/algorover-host",
)
TESTS = (
    "test_host_environment",
    "test_state_schema",
    "test_lifecycle",
    "test_maintenance_admission",
)


def project_roots() -> tuple[Path, ...]:
    roots = tuple(ROOT / project for project in PRODUCT_PROJECTS)
    core = backtest_core_root()
    return (*roots, *((core,) if core not in roots else ()))


def main() -> int:
    if sys.version_info < (3, 12):
        raise SystemExit("Source compatibility probe requires Python >=3.12")
    print(f"Source probe: {platform.python_implementation()} {platform.python_version()}", flush=True)
    count = 0
    projects = project_roots()
    for project in projects:
        metadata = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
        requirement = metadata["project"]["requires-python"]
        if requirement != ">=3.12":
            raise SystemExit(f"{project}: expected the source minimum >=3.12, found {requirement}")
        for path in sorted((project / "src").rglob("*.py")):
            if "ui_assets" in path.parts:
                continue
            # Compile in memory: no generated pyc or imports of native dependencies.
            compile(path.read_bytes(), str(path), "exec")
            count += 1
    print(f"Compiled {count} source files; {len(projects)} package minimums checked", flush=True)
    with tempfile.TemporaryDirectory(prefix="algorover-source-compatibility-") as temporary:
        environment = {
            key: value for key, value in os.environ.items()
            if not key.upper().startswith(("ALGOROVER", "PYTHON"))
        }
        environment.update({
            "PYTHONPATH": os.pathsep.join([
                *(str(project / "src") for project in projects),
                str(ROOT / "apps/algorover-host/tests"),
            ]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "ALGOROVER_HOME": str(Path(temporary) / "live"),
        })
        result = subprocess.run(
            [sys.executable, "-S", "-B", "-m", "unittest", "--buffer", *TESTS],
            cwd=ROOT, env=environment, check=False,
        )
    print("Scope: source syntax and lightweight tests only; native Runtime not validated", flush=True)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
