#!/usr/bin/env python3
"""Cross-platform command entry point for AlgoRover delivery operations.

The command surface lives in :mod:`packaging.build_delivery`; this file only
locates the repository and the preferred Python interpreter, then forwards all
arguments unchanged.  It is intentionally usable from any working directory.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parent


def preferred_python() -> Path:
    """Return the repository test interpreter when it exists, else this one."""
    candidates = (
        ROOT / ".venv" / "Scripts" / "python.exe",
        ROOT / ".venv" / "bin" / "python",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return Path(sys.executable)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "dev":
        if len(args) > 1 and args[1] in {"-h", "--help"}:
            print("用法: build.cmd dev\n\n只启动已经构建的本地 Runtime、Server 和 Dashboard，不重新构建。")
            return 0
        # Select the platform adapter; the lifecycle logic remains shared.
        if os.name == "nt":
            return subprocess.call([str(preferred_python()), str(ROOT / "scripts/dev/local_debug_windows.py")], cwd=ROOT)
        bash = shutil.which("bash")
        if bash is None:
            raise SystemExit("build dev requires bash; use build local or run it in WSL/Git Bash")
        env = os.environ.copy()
        return subprocess.call([bash, str(ROOT / "scripts" / "dev" / "local_debug.sh"), *args[1:]], cwd=ROOT, env=env)

    interpreter = preferred_python()
    command = [str(interpreter), str(ROOT / "packaging" / "build_delivery.py"), *args]
    # Windows execv starts a replacement process without keeping the invoking
    # shell attached to its completion. Wait and preserve the delivery status.
    return subprocess.call(command, cwd=ROOT)


if __name__ == "__main__":
    raise SystemExit(main())
