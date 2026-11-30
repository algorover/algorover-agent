"""Every module must import on its own, whichever module the process happens to load first.

A venue module and the module that dispatches to it once imported each other at module level: the
pair loaded in one order and failed in the other, and the test process always used the working order.
"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src"

# Runs in a child process: forget every ``algorover`` module, then import one module first.
_PROBE = """
import importlib, sys
failures = []
for name in sys.argv[1:]:
    for loaded in [key for key in sys.modules if key == "algorover" or key.startswith("algorover.")]:
        del sys.modules[loaded]
    try:
        importlib.import_module(name)
    except Exception as error:
        failures.append(f"{name}: {type(error).__name__}: {error}")
print("\\n".join(failures))
"""


def _modules() -> list[str]:
    names = []
    for path in sorted((SOURCE / "algorover").rglob("*.py")):
        parts = path.relative_to(SOURCE).with_suffix("").parts
        if parts[-1] == "__main__":
            continue
        names.append(".".join(parts[:-1] if parts[-1] == "__init__" else parts))
    return names


class ImportOrderTests(unittest.TestCase):
    def test_every_module_imports_first(self) -> None:
        done = subprocess.run([sys.executable, "-c", _PROBE, *_modules()], capture_output=True, text=True,
                              timeout=600, check=False)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        self.assertEqual(done.stdout.split("\n")[:5] if done.stdout.strip() else [], [],
                         "these modules fail when they are the first one imported")


if __name__ == "__main__":
    unittest.main()
