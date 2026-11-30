"""Exercise the real node build up to native node creation without exchange I/O.

The engine process owns the single Nautilus logging guard (``NodeRunner``, D11); the node is built
with the production logging configuration and must write through that guard instead of its own.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import msgspec

from nautilus_trader.common.component import is_logging_initialized
from nautilus_trader.config import TradingNodeConfig
from nautilus_trader.live.node import TradingNode

from algorover.trading_engine.node import build as node_build
from algorover.trading_engine.node.runner import NodeRunner
from algorover.trading_engine.server import init_nautilus_logging


def main() -> None:
    directory = Path(sys.argv[1])
    mode = sys.argv[2]
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    nodes: list[TradingNode] = []
    guards: list[object] = []
    logging_before_first_session = is_logging_initialized()

    def init_logging() -> object:
        guards.append(init_nautilus_logging(directory / "logs"))
        return guards[-1]

    blueprint = SimpleNamespace(venue="BINANCE", instruments=(), data_clients={}, exec_clients={},
                                data_factories={}, exec_factories={}, client_order_id_prefix=None)
    runner = NodeRunner(lambda _instances, _extra: blueprint, init_logging=init_logging,
                        log_directory=directory / "logs")
    engine = SimpleNamespace(
        config=SimpleNamespace(venue="BINANCE", mode=mode), phase_reason=None, phase_parameters=None,
        node_phase=lambda *_args: None, node_instruments=lambda: [],
        reconciliation_skipped_orders=lambda _claims: [],
        reconciliation_lookback_mins=lambda _instances, _claims: None,
    )

    def capture_formal_node(config: TradingNodeConfig, loop: asyncio.AbstractEventLoop) -> TradingNode:
        # Keep the exact production logging config. Client and strategy construction is outside
        # this test.
        node = TradingNode(config=msgspec.structs.replace(config, data_clients={}, exec_clients={}), loop=loop)
        nodes.append(node)
        node.kernel.logger.info("FORMAL_TRADING_INFO_SENTINEL")
        node.kernel.logger.error("FORMAL_TRADING_ERROR_SENTINEL")
        raise RuntimeError("fixture reached formal node")

    for _ in range(2):  # a rebuilt node reuses the process guard
        session = runner.new_session(engine)
        with patch.object(node_build, "TradingNode", side_effect=capture_formal_node):
            try:
                session.build._build(loop)
            except RuntimeError as error:
                if str(error) != "fixture reached formal node":
                    raise
    node_owns_logging = any(node.kernel.get_log_guard() is not None for node in nodes)
    for node in nodes:
        node.dispose()
    if not loop.is_closed():
        loop.close()
    print(json.dumps({"node_count": len(nodes), "guard_count": len(guards),
                      "node_owns_logging": node_owns_logging,
                      "logging_before_first_session": logging_before_first_session}))


if __name__ == "__main__":
    main()
