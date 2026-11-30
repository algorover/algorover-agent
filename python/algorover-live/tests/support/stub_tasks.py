"""Stand-in for ``algorover.task`` in product service tests: records what the job received.

``python -m support.stub_tasks <backtest|data|install> --job <dir>`` (tests directory on
``PYTHONPATH``). Output echoes the task arguments and the account the child was given.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys
import time
from dataclasses import replace

from algorover_core.runtime_jobs import JobExecutor, TaskFailure, run_task


TESTS = Path(__file__).resolve().parents[1]


class StubJobs(JobExecutor):
    """The real executor, running this module instead of ``algorover.task``."""

    def _spawn(self, spec, directory):
        path = os.pathsep.join([str(TESTS), *filter(None, os.environ.get("PYTHONPATH", "").split(os.pathsep))])
        return super()._spawn(replace(spec, module="support.stub_tasks",
                                      environment={**spec.environment, "PYTHONPATH": path}), directory)


def _echo(arguments, context):
    release = arguments.get("strategy_slug") == "slow" or arguments.get("strategy") == "slow"
    while release and not (Path(os.environ["ALGOROVER_HOME"]) / "release").exists():
        time.sleep(0.02)
    if arguments.get("strategy_slug") == "quota":
        raise TaskFailure("download_quota_unavailable", retry_safe=True)
    return {"arguments": arguments, "account": os.environ.get("ALGOROVER_ACCOUNT_KEY"),
            "home": os.environ.get("ALGOROVER_HOME")}


if __name__ == "__main__":
    sys.exit(run_task(sys.argv[1:], {"backtest": _echo, "data": _echo, "install": _echo}))
