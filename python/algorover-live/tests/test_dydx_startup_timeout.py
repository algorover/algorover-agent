"""The dYdX demo startup reconciliation budget and the real host timeout boundary."""

import asyncio
from types import SimpleNamespace
import unittest

from algorover.trading_engine.node.node_host import NodeSession
from algorover.trading_engine.node.session_common import _node_timeouts
from algorover.trading_engine.node.build import Build


class DydxStartupTimeoutTests(unittest.TestCase):
    def test_timeout_override_is_scoped_and_does_not_mutate_runner(self):
        original = {"connection": 60.0, "reconciliation": 30.0, "portfolio": 30.0}
        self.assertEqual(_node_timeouts(original, "DYDX", "demo")["reconciliation"], 120.0)
        self.assertEqual(original["reconciliation"], 30.0)
        self.assertEqual(_node_timeouts(original, "DYDX", "live"), original)
        self.assertEqual(_node_timeouts(original, "BINANCE", "demo"), original)
        self.assertEqual(_node_timeouts({**original, "reconciliation": 180.0}, "DYDX", "demo")
                         ["reconciliation"], 180.0)

    def test_reconciliation_timeout_cancels_hanging_request_and_denies_start(self):
        async def scenario():
            cancelled = asyncio.Event()

            async def hanging(*args, **kwargs):
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()

            execution = SimpleNamespace(reconcile_execution_state=hanging)
            trader = SimpleNamespace(start=lambda: None)
            session = SimpleNamespace(node=SimpleNamespace(kernel=SimpleNamespace(exec_engine=execution, trader=trader)),
                                      blueprint=SimpleNamespace(venue="DYDX"),
                                      engine=SimpleNamespace(config=SimpleNamespace(mode="demo"), node_phase=lambda *_: None),
                                      _reconciliation_timeout=0.01, _reconcile_started=False)
            Build(session)._gate_startup()
            self.assertFalse(await execution.reconcile_execution_state(timeout_secs=0.01))
            self.assertTrue(cancelled.is_set())
            self.assertTrue(session._reconcile_started)

        asyncio.run(scenario())
