#!/usr/bin/env python3
"""Fail closed unless a staged Runtime uses isolated CPython and the declared modules."""

from __future__ import annotations

import argparse
from pathlib import Path
import subprocess


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--python", type=Path, required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--module", action="append", default=[])
    parser.add_argument("--forbidden-module", action="append", default=[])
    args = parser.parse_args(argv)
    modules = tuple(args.module)
    forbidden = tuple(args.forbidden_module)
    script = f"""\
import importlib
import importlib.util
import site
import sys
import time

missing = lambda name: importlib.util.find_spec(name) is None if '.' not in name or importlib.util.find_spec(name.rsplit('.', 1)[0]) is not None else True

def begin(label):
    print("validate_prefix: " + label, flush=True)
    return time.perf_counter()

def finish(label, started):
    elapsed = time.perf_counter() - started
    print("validate_prefix: " + label + " done in " + format(elapsed, ".1f") + "s", flush=True)

started = begin({f"check isolated CPython {args.version}"!r})
assert sys.version.split()[0] == {args.version!r}
assert sys.flags.isolated and not site.ENABLE_USER_SITE
finish({f"check isolated CPython {args.version}"!r}, started)
for name in {modules!r}:
    label = "import " + name
    started = begin(label)
    importlib.import_module(name)
    finish(label, started)
label = "import algorover_backtest_core.runner"
started = begin(label)
importlib.import_module('algorover_backtest_core.runner').execute_local_backtest
finish(label, started)
for name in {forbidden!r}:
    label = "confirm absent " + name
    started = begin(label)
    assert missing(name)
    finish(label, started)
print("validate_prefix: ok", flush=True)
"""
    try:
        subprocess.run([str(args.python), "-I", "-B", "-u", "-c", script], check=True, timeout=300)
    except subprocess.TimeoutExpired:
        print("validate_prefix: timed out; the progress line with no following done line is still running", flush=True)
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
