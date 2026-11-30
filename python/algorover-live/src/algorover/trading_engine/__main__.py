"""``python -m algorover.trading_engine --key <trading_account_key> --runtime-id <id> [--first-node-delay <seconds>]``

Started by the trading service supervisor; not a user command.
"""

from __future__ import annotations

import argparse
import sys

from algorover_core.trading.protocol import is_trading_account_key


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="algorover.trading_engine")
    parser.add_argument("--key", required=True)
    parser.add_argument("--runtime-id", required=True)
    parser.add_argument("--first-node-delay", type=float, default=0.0)
    args = parser.parse_args(argv)
    if not is_trading_account_key(args.key):
        parser.error("invalid trading account key")

    from algorover_core.trading.accounts import account_directory, read_account_identity
    from algorover.platform.paths import state_root
    from algorover.trading_engine.server import EngineProcess, bind_account, init_process_logging

    from algorover_core.process_limits import raise_open_file_limit

    raise_open_file_limit()
    root = state_root()
    identity = read_account_identity(root, args.key)
    bind_account(identity.account_ref)
    init_process_logging(account_directory(root, args.key) / "logs")
    return EngineProcess(state_root=root, key=args.key, runtime_id=args.runtime_id,
                         first_node_delay=max(0.0, args.first_node_delay)).run()


if __name__ == "__main__":
    sys.exit(main())
