"""The candidate and start handshake are verified with isolated objects only; no account is connected and no trade is sent."""

import asyncio
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from algorover.trading_engine.node.node_host import NodeSession
from algorover.trading_engine.venue_specific.dydx import node as dydx_node


class RecoveryHandoffTests(unittest.TestCase):
    def session(self, *, venue="DYDX", mode="demo"):
        engine = SimpleNamespace(config=SimpleNamespace(venue=venue, mode=mode),
                                 _dydx_order_gate=threading.RLock(), _stopping=threading.Event(),
                                 phase="syncing", journal=SimpleNamespace(query_one=lambda _: {"value": "test-fingerprint"},
                                    query_all=lambda _: [{"intent_id": "intent", "updated_at": "version"}]))
        session = NodeSession(SimpleNamespace(), engine)
        engine.node = session
        session._state = "building"
        session.blueprint = SimpleNamespace(venue=venue, venue_account_id="test-fingerprint")
        trader = SimpleNamespace(is_running=False, start=Mock())
        session.node = SimpleNamespace(kernel=SimpleNamespace(trader=trader))
        return session, trader

    def test_syncing_handoff_cancels_startup_without_starting_trader(self):
        async def scenario():
            session, trader = self.session()
            session._loop, session._stop_event = asyncio.get_running_loop(), asyncio.Event()
            cancelled = asyncio.Event()
            async def startup():
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            session.node.kernel.start_async = startup
            task = asyncio.create_task(session._main())
            await asyncio.sleep(0)
            self.assertTrue(dydx_node.request_pretrader_recovery_stop(session, "test-fingerprint", "intent", "version"))
            self.assertIsNone(await task)
            self.assertTrue(cancelled.is_set())
            self.assertFalse(dydx_node.begin_trader_start(session))
            trader.start.assert_not_called()
            self.assertFalse(dydx_node.request_pretrader_recovery_stop(session, "test-fingerprint", "intent", "version"))
        asyncio.run(scenario())

    def test_request_and_trader_start_are_mutually_exclusive(self):
        for _ in range(50):
            session, _ = self.session()
            loop = Mock()
            loop.is_closed.return_value = False
            session._loop, session._stop_event = loop, SimpleNamespace(set=Mock())
            barrier, results = threading.Barrier(2), []
            def request():
                barrier.wait()
                results.append(("stop", dydx_node.request_pretrader_recovery_stop(session, "test-fingerprint", "intent", "version")))
            def start():
                barrier.wait()
                results.append(("start", dydx_node.begin_trader_start(session)))
            first, second = threading.Thread(target=request), threading.Thread(target=start)
            first.start(); second.start()
            first.join(2); second.join(2)
            self.assertFalse(first.is_alive() or second.is_alive())
            self.assertEqual(sum(value for _, value in results), 1)

    def test_unresponsive_startup_keeps_session_until_real_exit(self):
        async def scenario():
            session, trader = self.session()
            session._loop, session._stop_event = asyncio.get_running_loop(), asyncio.Event()
            started, release = asyncio.Event(), asyncio.Event()
            async def startup():
                started.set()
                while not release.is_set():
                    try:
                        await asyncio.sleep(0.001)
                    except asyncio.CancelledError:
                        pass
            session.node.kernel.start_async = startup
            task = asyncio.create_task(session._main())
            await started.wait()
            self.assertTrue(dydx_node.request_pretrader_recovery_stop(session, "test-fingerprint", "intent", "version"))
            await asyncio.sleep(0.01)
            self.assertFalse(task.done())
            self.assertIs(session.engine.node, session)
            self.assertFalse(session._ended.is_set())
            trader.start.assert_not_called()
            release.set()
            self.assertIsNone(await task)
        asyncio.run(scenario())

    def test_running_or_unverified_node_is_not_stopped(self):
        for case in ("running", "trader_running", "starting", "wrong_account", "wrong_binding", "changed_intent", "closed_loop", "other_venue", "live"):
            with self.subTest(case=case):
                session, trader = self.session(venue="BINANCE" if case == "other_venue" else "DYDX",
                                               mode="live" if case == "live" else "demo")
                loop = Mock()
                loop.is_closed.return_value = case == "closed_loop"
                session._loop, session._stop_event = loop, SimpleNamespace(set=Mock())
                if case == "running": session._state = "running"
                if case == "trader_running": trader.is_running = True
                if case == "starting": session._recovery_trader_start_begun = True
                if case == "wrong_binding": session.engine.journal.query_one = lambda _: {"value": "other"}
                if case == "changed_intent": session.engine.journal.query_all = lambda _: [{"intent_id": "intent", "updated_at": "new"}]
                self.assertFalse(dydx_node.request_pretrader_recovery_stop(session, "other" if case == "wrong_account" else "test-fingerprint", "intent", "version"))
                loop.call_soon_threadsafe.assert_not_called()


if __name__ == "__main__":
    unittest.main()
