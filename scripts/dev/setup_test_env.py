# Create or update the persistent Python 3.12 test environment used by source development and CI.
"""Create or update the repository's persistent Python 3.12 test environment.

This developer/CI command is deliberately separate from both user runtime
installers. The repository Nautilus wheel for local tests is cp312, so the
environment is always CPython 3.12. uv installs that interpreter when it is
not already available. The command does not follow the Python that invoked it.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.runtime.nautilus_version import checked_version


ROOT = Path(__file__).resolve().parents[2]
WHEEL_ROOT = ROOT / "vendor" / "wheels" / "nautilus_trader" / checked_version(ROOT)
TEST_PYTHON = (3, 12)
TEST_PYTHON_TAG = f"cp{TEST_PYTHON[0]}{TEST_PYTHON[1]}"


def backtest_core_root() -> Path:
    configured = os.environ.get("ALGOROVER_BACKTEST_CORE_ROOT")
    # The pinned source of truth for local development lives inside this
    # repository.  Keep the environment override for alternate checkouts.
    root = (
        Path(configured).expanduser()
        if configured
        else ROOT / "vendor" / "algorover-backtest-core"
    )
    if not root.is_absolute():
        root = ROOT / root
    root = root.resolve()
    pyproject = root / "pyproject.toml"
    namespace = root / "src" / "algorover_backtest_core"
    if not pyproject.is_file():
        raise SystemExit(f"backtest core pyproject.toml is missing: {pyproject}")
    try:
        distribution = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["name"]
    except (KeyError, tomllib.TOMLDecodeError) as exc:
        raise SystemExit(f"invalid backtest core pyproject.toml: {pyproject}") from exc
    if distribution != "algorover-backtest-core":
        raise SystemExit(
            f"expected algorover-backtest-core distribution, found {distribution!r}: {pyproject}",
        )
    if not namespace.is_dir():
        raise SystemExit(f"backtest core namespace is missing: {namespace}")
    return root


def platform_wheel_marker() -> str:
    machine = platform.machine().lower()
    if sys.platform == "win32" and machine in {"amd64", "x86_64"}:
        return "win_amd64"
    if sys.platform == "darwin" and machine in {"arm64", "aarch64"}:
        return "macosx_15_0_arm64"
    if sys.platform == "darwin" and machine in {"x86_64", "amd64"}:
        return "macosx_15_0_x86_64"
    if sys.platform.startswith("linux") and machine in {"amd64", "x86_64"}:
        return "manylinux_2_35_x86_64"
    if sys.platform.startswith("linux") and machine in {"arm64", "aarch64"}:
        return "manylinux_2_35_aarch64"
    raise SystemExit(f"unsupported test platform: {sys.platform}/{machine}")


def uv_executable() -> str:
    found = shutil.which("uv")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / ("uv.exe" if os.name == "nt" else "uv")
    if candidate.is_file():
        return str(candidate)
    raise SystemExit("uv>=0.11.18 is required to provide CPython 3.12 for the test environment")


def interpreter_release(python: Path) -> tuple[int, int]:
    completed = subprocess.run(
        [str(python), "-c", "import sys; print(sys.version_info[0], sys.version_info[1])"],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or f"exit {completed.returncode}"
        raise SystemExit(f"cannot read Python version from {python}: {detail}")
    parts = completed.stdout.split()
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        raise SystemExit(f"cannot read Python version from {python}: {completed.stdout.strip()}")
    return int(parts[0]), int(parts[1])


def cpython_312() -> Path:
    """Return a CPython 3.12 base interpreter, installing it with uv when absent."""
    uv = uv_executable()
    find_command = [uv, "python", "find", "3.12", "--no-project", "--no-python-downloads"]

    def find() -> subprocess.CompletedProcess[str]:
        return subprocess.run(find_command, cwd=ROOT, check=False, capture_output=True, text=True)

    found = find()
    if found.returncode != 0:
        run([uv, "python", "install", "3.12"])
        found = find()
        if found.returncode != 0:
            detail = found.stderr.strip() or found.stdout.strip() or f"exit {found.returncode}"
            raise SystemExit(f"uv could not provide CPython 3.12: {detail}")
    python = Path(found.stdout.strip())
    release = interpreter_release(python)
    if release != TEST_PYTHON:
        raise SystemExit(f"uv provided CPython {release[0]}.{release[1]}, expected 3.12: {python}")
    return python


def select_repository_wheel() -> Path:
    return select_platform_wheel(WHEEL_ROOT, platform_wheel_marker())


def select_platform_wheel(wheel_root: Path, marker: str) -> Path:
    python_tag = TEST_PYTHON_TAG
    pattern = f"nautilus_trader-*-{python_tag}-{python_tag}-{marker}.whl"
    matches = [path for path in wheel_root.glob(pattern) if path.is_file()]
    if len(matches) != 1:
        available = ", ".join(path.name for path in sorted(wheel_root.glob("*.whl"))) or "none"
        raise SystemExit(
            f"expected one repository Nautilus wheel for {python_tag}/{marker}; "
            f"found {len(matches)}. Available: {available}"
        )
    return matches[0]


def venv_python(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def run(command: list[str]) -> None:
    print("+ " + " ".join(command), flush=True)
    subprocess.run(command, cwd=ROOT, check=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--venv", type=Path, default=ROOT / ".venv")
    args = parser.parse_args(argv)
    backtest_core = backtest_core_root()
    wheel = select_repository_wheel()
    venv = args.venv.expanduser().resolve()
    python = venv_python(venv)
    if not python.is_file():
        run([str(cpython_312()), "-m", "venv", str(venv)])
    else:
        release = interpreter_release(python)
        if release != TEST_PYTHON:
            raise SystemExit(
                f"{python} is CPython {release[0]}.{release[1]}; "
                "the repository Nautilus wheel is cp312, so this environment must be CPython 3.12",
            )
    run([str(python), "-m", "pip", "install", "--force-reinstall", "--no-deps", str(wheel)])
    replay = os.environ.get("ALGOROVER_BUILD_TOOLS_LOCKED") == "1"
    run([
        str(python), "-m", "pip", "install", *(["--require-hashes"] if replay else []), "-r",
        "packaging/runtime/build-requirements.txt" if replay else "packaging/runtime/build-requirements.in",
    ])
    run([
        str(python), "-m", "pip", "install", "--no-build-isolation",
        "-e", str(backtest_core), "-e", "python/algorover-core", "-e", "python/algorover-live",
    ])
    run([str(python), "-m", "pip", "check"])
    print(f"Ready: {python}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
