"""``python -m algorover.tradingd --environment <production|local> [control]``

Without a control flag: run the trading service (started by the user-level service
manager, docs/architecture/design/11 section 1). Control flags, each printing one JSON
object (``algorover.tradingd.control``):

* ``--status`` -- whether the service runs and whether any account has unfinished work;
* ``--drain [--hold-upgrade]`` -- drain the running service and wait until it exited
  (the service definition's stop command; bootstrap before an upgrade);
* ``--resume-after-upgrade [--wait SECONDS]`` -- the upgrade's readiness gate.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys


def apply_system_proxy() -> None:
    """Follow the operating system's proxy, like the Host does; set here once, every
    engine the service starts inherits it and reaches the exchange through it
    (explicit proxy variables and ``ALGOROVER_PROXY_MODE=direct`` still win)."""
    from algorover_core.proxy import system_proxy_environment

    os.environ.update(system_proxy_environment(auto=True))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="algorover.tradingd")
    parser.add_argument("--environment", choices=("production", "local"), required=True)
    control = parser.add_mutually_exclusive_group()
    control.add_argument("--status", action="store_true")
    control.add_argument("--drain", action="store_true")
    control.add_argument("--resume-after-upgrade", action="store_true")
    parser.add_argument("--hold-upgrade", action="store_true")
    parser.add_argument("--wait", type=float, default=300.0)
    args = parser.parse_args(argv)
    if args.hold_upgrade and not args.drain:
        parser.error("--hold-upgrade requires --drain")

    from algorover.platform.paths import state_root

    root = state_root()
    runtime_id = os.environ.get("ALGOROVER_RUNTIME_ID", "unknown")
    if args.status or args.drain or args.resume_after_upgrade:
        from algorover.tradingd import control as commands

        if args.status:
            result = commands.status(root, args.environment, runtime_id)
        elif args.drain:
            result = commands.drain(root, args.environment, runtime_id, hold_upgrade=args.hold_upgrade)
        else:
            result = commands.resume_after_upgrade(root, args.environment, runtime_id, wait=args.wait)
        print(json.dumps(result, sort_keys=True, separators=(",", ":")), flush=True)
        return 1 if result.get("result") == "failed" else 0

    from algorover_core.process_limits import raise_open_file_limit
    from algorover.platform.logging import configure_logging
    from algorover.tradingd.server import TradingService

    raise_open_file_limit()
    apply_system_proxy()
    configure_logging(directory=root / "tradingd" / "logs")
    service = TradingService(root, args.environment, runtime_id)

    def stop(_signum: int, _frame: object) -> None:
        import threading

        threading.Thread(target=service.drain, name="tradingd-signal-drain", daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    return service.run()


if __name__ == "__main__":
    sys.exit(main())
