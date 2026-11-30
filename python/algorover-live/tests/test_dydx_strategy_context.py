"""The dYdX strategy snapshot identity is context only; it does not mean the position has been verified."""

import asyncio
from contextlib import contextmanager
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from algorover.trading_engine.node.strategy_state import set_context
from algorover.trading_engine.node.node_host import NodeSession


class DydxStrategyContextTests(unittest.TestCase):
    def test_identity_is_read_only_and_does_not_create_position_proof(self):
        strategy = SimpleNamespace()
        set_context(strategy, resumed=False, segment_id="segment", adopted_instruments=[],
                    instance_id="instance", package_digest="sha256:package")
        self.assertEqual(strategy.algorover_context["instance_id"], "instance")
        self.assertEqual(strategy.algorover_context["package_digest"], "sha256:package")
        self.assertNotIn("verified_positions", strategy.algorover_context)
        with self.assertRaises(TypeError):
            strategy.algorover_context["instance_id"] = "other"

    def test_existing_context_is_unchanged_without_identity(self):
        strategy = SimpleNamespace()
        set_context(strategy, resumed=True, segment_id="segment", adopted_instruments=["BTC"])
        self.assertEqual(dict(strategy.algorover_context), {
            "resumed": True, "segment_id": "segment", "adopted_instruments": ("BTC",),
        })

    def test_actual_start_trader_injects_identity_only_for_dydx_demo(self):
        # Call the real start path to make sure the identity exists before on_start and produces no position proof.
        for dydx_demo in (False, True):
            with self.subTest(dydx_demo=dydx_demo):
                strategy = SimpleNamespace(id="S-1", is_running=False)
                seen = []
                def start_strategy(_strategy_id):
                    if dydx_demo:
                        self.assertEqual(writes, [("dydx_checkpoint_quiescent_id", "")])
                    seen.append(dict(strategy.algorover_context))
                    strategy.is_running = True
                trader = SimpleNamespace(_strategies={}, start_strategy=start_strategy)
                writes = []
                @contextmanager
                def transaction():
                    yield SimpleNamespace(set_meta=lambda key, value: writes.append((key, value)))
                engine = SimpleNamespace(load_strategy_state=lambda *_: None, journal=SimpleNamespace(transaction=transaction),
                    instances=SimpleNamespace(instance_actual=lambda _id: "starting", resume_context=lambda _id: {"resumed": False, "segment_id": "segment", "adopted_instruments": []}, instance_started=Mock()))
                session = object.__new__(NodeSession)
                session.node = SimpleNamespace(kernel=SimpleNamespace(trader=trader))
                session.engine = engine
                session._declared = {"instance": SimpleNamespace(strategy=strategy, resume="stateful",
                    instance={"package_digest": "sha256:package"})}
                session._starting_capital = {}
                session._started = set()
                session._monitor_log_mark = None
                session._original_trader_start = lambda: None
                session._dydx_demo_session = object() if dydx_demo else None
                if dydx_demo:
                    engine.config = SimpleNamespace(venue="DYDX", mode="demo")
                    session.blueprint = SimpleNamespace(venue="DYDX")
                asyncio.run(session.startup._start_trader({"instance"}, None))
                self.assertEqual(len(seen), 1)
                self.assertNotIn("verified_positions", seen[0])
                self.assertEqual(seen[0].get("instance_id"), "instance" if dydx_demo else None)
                self.assertEqual(seen[0].get("package_digest"), "sha256:package" if dydx_demo else None)
                self.assertEqual(writes, [("dydx_checkpoint_quiescent_id", "")] if dydx_demo else [])
                engine.instances.instance_started.assert_called_once()

    def test_marker_write_failure_prevents_strategy_start(self):
        @contextmanager
        def failed_transaction():
            raise RuntimeError("injected journal failure")
            yield  # pragma: no cover
        strategy = SimpleNamespace(id="S-1", is_running=False)
        trader = SimpleNamespace(_strategies={}, start_strategy=Mock())
        engine = SimpleNamespace(load_strategy_state=lambda *_: None, journal=SimpleNamespace(transaction=failed_transaction),
            instances=SimpleNamespace(instance_actual=lambda _id: "starting", resume_context=lambda _id: {"resumed": True, "segment_id": "segment", "adopted_instruments": []}, instance_failed=Mock()))
        session = object.__new__(NodeSession)
        session.node = SimpleNamespace(kernel=SimpleNamespace(trader=trader))
        session.engine = engine
        session._declared = {"instance": SimpleNamespace(strategy=strategy, resume="stateful",
            instance={"package_digest": "sha256:package"})}
        session._starting_capital = {}
        session._original_trader_start = lambda: None
        session._dydx_demo_session = object()
        engine.config = SimpleNamespace(venue="DYDX", mode="demo")
        session.blueprint = SimpleNamespace(venue="DYDX")
        asyncio.run(session.startup._start_trader({"instance"}, None))
        trader.start_strategy.assert_not_called()
        engine.instances.instance_failed.assert_called_once()


if __name__ == "__main__":
    unittest.main()
