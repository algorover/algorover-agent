"""Task subprocess used by test_runtime_jobs: ``python -m job_tasks <task> --job <dir>``."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import time

from algorover_core.runtime_jobs import TaskFailure, run_task


def echo(arguments, context):
    context.progress(1, 2, stage="downloading_package", message_parameters={"done": 1, "total": 2},
                     downloaded_bytes=5, total_bytes=10)
    return {"echo": arguments, "account": os.environ.get("JOB_TEST_ACCOUNT")}


def fail(arguments, context):
    try:
        raise ValueError("the classified cause")
    except ValueError as error:
        raise TaskFailure("demo_failed", retry_safe=True, parameters={"used": 20, "limit": 20}) from error


def crash(arguments, context):
    raise ValueError("secret-token must stay in the local log")


def wait(arguments, context):
    """Run until ``release`` appears next to the job directory, or forever."""
    release = Path(arguments["release"])
    while not release.exists():
        time.sleep(0.02)
    return {"released": True}


def ignore_term(arguments, context):
    import signal

    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while True:
        time.sleep(0.05)


def die(arguments, context):
    os._exit(9)


if __name__ == "__main__":
    sys.exit(run_task(sys.argv[1:], {"echo": echo, "fail": fail, "crash": crash, "wait": wait,
                                     "ignore_term": ignore_term, "die": die}))
