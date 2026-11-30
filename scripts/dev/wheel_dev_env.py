#!/usr/bin/env python3
# Keep the wheel build and adapter test directories of Windows, WSL and native Linux separate.
"""Windows + WSL developer layout for Nautilus wheel builds and adapter tests.

This helper does not change product source layout and does not touch user
AlgoRover state (~/.algorover or %APPDATA%\\AlgoRover). Windows and native
Linux keep the repo .venv; a WSL view of a Windows drive checkout keeps Cargo
and test venvs on the Linux filesystem. WSL paths are derived from the Windows
absolute path, not from a hard-coded mount.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from pathlib import PurePosixPath
from pathlib import PureWindowsPath
import re
import subprocess
import sys
import tomllib

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.dev.setup_test_env import ROOT
from scripts.dev.setup_test_env import backtest_core_root
from scripts.dev.setup_test_env import venv_python

ADAPTER_PYTEST = ROOT / "vendor" / "nautilus_trader" / "tests" / "unit_tests" / "adapters" / "longbridge"
ADAPTER_UNITTEST_DIR = ROOT / "python" / "algorover-live" / "tests"
ADAPTER_UNITTEST_PATTERN = "test_longbridge_config.py"
DEV_TEST_PACKAGES = ("pytest>=7.4.4,<8.0.0", "pytest-asyncio==0.23.8")
ALGOROVER_DEPS_WITHOUT_LONGBRIDGE = (
    "tqdm>=4.67.3,<5",
)
_WINDOWS_DRIVE = re.compile(r"^([A-Za-z]):[\\/](.*)$")
_WSL_DRIVE_MOUNT = re.compile(r"^/mnt/([A-Za-z])(?:/(.*))?$")


def _invoke_wslpath(args: list[str]) -> str | None:
    if os.name == "nt":
        command = ["wsl.exe", "wslpath", *args]
    else:
        command = ["wslpath", *args]
    try:
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    text = completed.stdout.strip()
    return text or None


def is_windows_drive_path(path: Path | str) -> bool:
    text = str(path).replace("/", "\\")
    return bool(_WINDOWS_DRIVE.match(text))


def windows_abs_to_wsl(windows_path: Path | str) -> PurePosixPath:
    """Convert a Windows absolute path into the WSL view of that path."""
    converted = _invoke_wslpath(["-a", str(windows_path)])
    if converted:
        return PurePosixPath(converted.replace("\\", "/"))
    text = str(windows_path).replace("/", "\\")
    match = _WINDOWS_DRIVE.match(text)
    if match is None:
        raise ValueError(f"not a Windows drive path: {windows_path}")
    drive = match.group(1).lower()
    rest = match.group(2).replace("\\", "/")
    return PurePosixPath(f"/mnt/{drive}/{rest}") if rest else PurePosixPath(f"/mnt/{drive}")


def wsl_path_to_windows_abs(posix_path: Path | str) -> PureWindowsPath | None:
    """Return the Windows drive path for a WSL mount, or None for a Linux filesystem."""
    converted = _invoke_wslpath(["-w", str(posix_path)])
    if converted and is_windows_drive_path(converted):
        return PureWindowsPath(converted)
    text = str(posix_path).replace("\\", "/")
    if not text.startswith("/"):
        text = "/" + text.lstrip("/")
    match = _WSL_DRIVE_MOUNT.match(text)
    if match is None:
        return None
    drive = match.group(1).upper()
    rest = (match.group(2) or "").replace("/", "\\")
    return PureWindowsPath(f"{drive}:\\{rest}") if rest else PureWindowsPath(f"{drive}:\\")


def shared_windows_worktree(root: Path, *, platform: str | None = None) -> bool:
    plat = platform or sys.platform
    if not plat.startswith("linux"):
        return False
    return wsl_path_to_windows_abs(root) is not None


def linux_cache_root() -> Path:
    """Home-relative developer cache, not a machine-specific checkout path."""
    return Path.home() / ".cache" / "algorover-dev" / "strategy-agent"


def expected_python(platform: str | None = None) -> tuple[int, int]:
    plat = platform or sys.platform
    if plat.startswith("linux"):
        return (3, 14)
    return (3, 12)


def test_venv(root: Path = ROOT, *, platform: str | None = None) -> Path:
    plat = platform or sys.platform
    if plat == "win32" or plat == "darwin":
        return root / ".venv"
    if shared_windows_worktree(root, platform=plat):
        return linux_cache_root() / "test-venv"
    return root / ".venv"


def cargo_target_dir(root: Path = ROOT, *, platform: str | None = None) -> Path | None:
    plat = platform or sys.platform
    if shared_windows_worktree(root, platform=plat):
        return linux_cache_root() / "cargo-target"
    return None


def runtime_test_venv(root: Path = ROOT, *, platform: str | None = None) -> Path | None:
    plat = platform or sys.platform
    if plat == "win32" or plat == "darwin":
        return root / ".runtime-test" / ".venv"
    return None


def isolated_home(root: Path = ROOT, *, platform: str | None = None) -> Path | None:
    plat = platform or sys.platform
    if shared_windows_worktree(root, platform=plat):
        return linux_cache_root() / "algorover-home"
    return None


def layout(root: Path = ROOT, *, platform: str | None = None) -> dict[str, str]:
    plat = platform or sys.platform
    venv = test_venv(root, platform=plat)
    values = {
        "ROOT": str(root),
        "PLATFORM": plat,
        "SHARED_WINDOWS_WORKTREE": "true" if shared_windows_worktree(root, platform=plat) else "false",
        "EXPECTED_PYTHON": f"{expected_python(plat)[0]}.{expected_python(plat)[1]}",
        "TEST_VENV": str(venv),
        "TEST_PYTHON": str(venv_python(venv)),
    }
    if plat == "win32":
        values["WINDOWS_ROOT"] = str(root)
        values["WSL_ROOT"] = windows_abs_to_wsl(root).as_posix()
    else:
        windows = wsl_path_to_windows_abs(root)
        if windows is not None:
            values["WINDOWS_ROOT"] = str(windows)
            values["WSL_ROOT"] = windows_abs_to_wsl(windows).as_posix()
    cargo = cargo_target_dir(root, platform=plat)
    if cargo is not None:
        values["CARGO_TARGET_DIR"] = str(cargo)
        values["WHEEL_TEST_VENV"] = str(linux_cache_root() / "wheel-test")
    runtime = runtime_test_venv(root, platform=plat)
    if runtime is not None:
        values["RUNTIME_TEST_VENV"] = str(runtime)
    home = isolated_home(root, platform=plat)
    if home is not None:
        values["ALGOROVER_HOME"] = str(home)
    return values


def require_interpreter() -> None:
    expected = expected_python()
    if sys.version_info[:2] != expected:
        raise SystemExit(
            f"{sys.platform} wheel/test layout requires Python {expected[0]}.{expected[1]}; "
            f"found {sys.version_info.major}.{sys.version_info.minor} at {sys.executable}"
        )


def print_layout() -> int:
    for key, value in layout().items():
        print(f"{key}={value}")
    return 0


def setup_test() -> int:
    require_interpreter()
    venv = test_venv()
    if shared_windows_worktree(ROOT) and venv == ROOT / ".venv":
        raise SystemExit("refusing to reuse a Windows worktree .venv from WSL")
    command = [sys.executable, str(ROOT / "scripts" / "dev" / "setup_test_env.py"), "--venv", str(venv)]
    completed = subprocess.run(command, cwd=ROOT, check=False)
    if completed.returncode != 0:
        if not sys.platform.startswith("linux"):
            raise SystemExit(completed.returncode)
        python = venv_python(venv)
        probe = subprocess.run(
            [str(python), "-m", "pip", "show", "nautilus-trader"],
            cwd=ROOT,
            check=False,
        )
        if probe.returncode != 0:
            raise SystemExit(completed.returncode)
        _install_linux_env_without_longbridge_sdk(venv)
    python = venv_python(venv)
    subprocess.run(
        [str(python), "-m", "pip", "install", *DEV_TEST_PACKAGES],
        cwd=ROOT,
        check=True,
    )
    print(f"Ready: {python}")
    return 0


def _nautilus_requirement_specs(python: Path) -> list[str]:
    script = (
        "import importlib.metadata as metadata, json; "
        "print(json.dumps(metadata.requires('nautilus_trader') or []))"
    )
    output = subprocess.check_output([str(python), "-c", script], cwd=ROOT, text=True)
    return [item for item in json.loads(output) if item]


def _reporting_requirement_specs(core: Path) -> list[str]:
    pyproject = core / "pyproject.toml"
    try:
        values = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"][
            "optional-dependencies"
        ]["reporting"]
    except (OSError, KeyError, tomllib.TOMLDecodeError) as exc:
        raise SystemExit(f"cannot read backtest core reporting dependencies: {pyproject}") from exc
    if not isinstance(values, list) or not values or not all(isinstance(item, str) for item in values):
        raise SystemExit(f"backtest core reporting dependencies are invalid: {pyproject}")
    return values


def _install_linux_env_without_longbridge_sdk(venv: Path) -> None:
    python = venv_python(venv)
    if not python.is_file():
        raise SystemExit(f"Linux test venv was not created: {python}")
    core = backtest_core_root()
    requirements = _nautilus_requirement_specs(python)
    if requirements:
        subprocess.run(
            [str(python), "-m", "pip", "install", *requirements],
            cwd=ROOT,
            check=True,
        )
    subprocess.run(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--no-build-isolation",
            "--no-deps",
            "-e",
            str(core),
            "-e",
            "python/algorover-core",
        ],
        cwd=ROOT,
        check=True,
    )
    subprocess.run(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--no-build-isolation",
            "--no-deps",
            "-e",
            "python/algorover-live",
        ],
        cwd=ROOT,
        check=True,
    )
    subprocess.run(
        [
            str(python),
            "-m",
            "pip",
            "install",
            *_reporting_requirement_specs(core),
            *ALGOROVER_DEPS_WITHOUT_LONGBRIDGE,
        ],
        cwd=ROOT,
        check=True,
    )
    subprocess.run([str(python), "-m", "pip", "check"], cwd=ROOT, check=True)
    print(
        "Linux test env is ready without the official longbridge SDK: "
        "longbridge 4.5.0 Linux wheels require manylinux_2_39, which this glibc cannot load. "
        "Offline adapter tests still run against the Nautilus wheel and fakes.",
        flush=True,
    )


def adapter_pytest_command(python: Path) -> list[str]:
    # importlib mode keeps vendor/nautilus_trader off sys.path so tests load the
    # installed wheel, not the unbuilt source tree beside the tests.
    return [
        str(python),
        "-m",
        "pytest",
        str(ADAPTER_PYTEST),
        "-q",
        "--import-mode=importlib",
        "-o",
        "addopts=",
        "-o",
        "asyncio_mode=strict",
    ]


def adapter_unittest_command(python: Path) -> list[str]:
    return [
        str(python),
        "-m",
        "unittest",
        "discover",
        "-s",
        str(ADAPTER_UNITTEST_DIR),
        "-p",
        ADAPTER_UNITTEST_PATTERN,
        "-v",
    ]


def test_adapter() -> int:
    venv = test_venv()
    python = venv_python(venv)
    if not python.is_file():
        raise SystemExit(f"test venv is missing; run setup-test first: {python}")
    pytest = subprocess.run(adapter_pytest_command(python), cwd=ROOT, check=False)
    unittest_result = subprocess.run(adapter_unittest_command(python), cwd=ROOT, check=False)
    if pytest.returncode != 0 or unittest_result.returncode != 0:
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=("print", "setup-test", "test-adapter"),
        help="print layout, create/update the platform test venv, or run Longbridge adapter tests",
    )
    args = parser.parse_args(argv)
    if args.command == "print":
        return print_layout()
    if args.command == "setup-test":
        return setup_test()
    return test_adapter()


if __name__ == "__main__":
    raise SystemExit(main())
