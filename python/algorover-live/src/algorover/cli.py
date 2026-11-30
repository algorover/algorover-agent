"""Public import and ``python -m algorover.cli`` entry point for the Live CLI.

Used for development and publishing commands. The backtest and data task subprocesses
(``algorover.task``) reuse its argument parser and use cases. Trading is not a CLI
command (trading engine).
"""

import sys

from algorover.application import cli as _implementation

if __name__ == "__main__":
    raise SystemExit(_implementation.main())
else:
    sys.modules[__name__] = _implementation
