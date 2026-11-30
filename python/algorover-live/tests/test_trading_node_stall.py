"""EP-448: a Lighter account stayed "syncing" for good after its only strategy was stopped.

Zero rows for every Lighter market pulled 242 markets into the node, its first snapshot took
10 minutes, every later one ran past the call timeout and the controller retried forever.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from nautilus_trader.live.data_client import LiveMarketDataClient

from algorover.trading_engine.app import engine as engine_module
from algorover.trading_engine.errors import NodeUnavailable
from algorover.trading_engine.node.node_host import NodeSession
from test_trading_engine import BTC, EngineFixture, FakeNode

ETH = "ETHUSDT-PERP.BINANCE"
SOL = "SOLUSDT-PERP.BINANCE"
XRP = "XRPUSDT-PERP.BINANCE"
ADA = "ADAUSDT-PERP.BINANCE"
DOGE = "DOGEUSDT-PERP.BINANCE"


class StuckNode(FakeNode):
    """Connects, then stays in its first reconciliation like the Lighter node did."""

    def start(self, instances):
        self.instance_ids = frozenset(row["instance_id"] for row in instances)
        self.running = True
        self.engine.node_phase("syncing")


def unavailable():
    raise NodeUnavailable("node call timed out")


class ExposureScopeTests(EngineFixture):
    def put(self, instrument, state, *, quantity="0", owner=None, orders=0, cycles=0) -> None:
        with self.engine.journal.transaction() as tx:
            tx.execute("INSERT OR REPLACE INTO exposures (instrument_id, state, instance_id, position_qty, open_orders, "
                       "unconfirmed_cycles, detail, updated_at) VALUES (?, ?, ?, ?, ?, ?, '{}', 't')",
                       (instrument, state, owner, quantity, orders, cycles))

    def states(self) -> dict[str, str]:
        return {row["instrument_id"]: row["state"] for row in self.engine.journal.query_all("SELECT * FROM exposures")}

    def test_a_restart_resyncs_only_rows_that_hold_something(self) -> None:
        instance_id = self.deploy()
        self.settle()
        self.own(instance_id)                              # a position: resynced
        self.put(ETH, "syncing")                           # left by an older restart, nothing in it
        self.put(SOL, "flat")                              # a market the venue merely lists
        self.put(XRP, "unattributed", orders=1)            # someone else's open order
        self.put(ADA, "syncing", cycles=1)                 # a check still in progress
        self.put(DOGE, "owned", owner=instance_id)         # an owner, even at zero
        self.engine = self.make_engine()
        self.assertEqual(self.states(), {BTC: "syncing", ETH: "flat", SOL: "flat", XRP: "syncing",
                                         ADA: "syncing", DOGE: "syncing"})
        loaded = set(self.engine.node_instruments())
        self.assertTrue({BTC, XRP, ADA, DOGE} <= loaded)
        self.assertFalse({ETH, SOL} & loaded)

    def test_zero_rows_still_marked_syncing_are_not_loaded_into_the_node(self) -> None:
        self.put(ETH, "syncing")
        self.put(XRP, "syncing", quantity="-0.3")
        loaded = self.engine.node_instruments()
        self.assertIn(XRP, loaded)
        self.assertNotIn(ETH, loaded)


class StartupStopTests(EngineFixture):
    def stuck(self) -> StuckNode:
        def factory(engine):
            node = StuckNode(engine, self.venue)
            self.nodes.append(node)
            return node

        self.engine._node_host_factory = factory
        instance_id = self.deploy()
        self.settle(2)
        node = self.nodes[-1]
        self.assertIsInstance(node, StuckNode)
        self.assertEqual(self.engine.phase, "syncing")
        self.instance_id = instance_id
        return node

    def test_a_node_still_starting_is_stopped_once_its_work_is_gone(self) -> None:
        node = self.stuck()
        self.stop(self.instance_id, "keep", "keep")
        with patch.object(engine_module, "IDLE_NODE_SECONDS", 0.0):
            self.settle(3)
        self.assertFalse(node.running)
        self.assertIsNone(self.engine.node)
        self.assertEqual((self.engine.phase, self.engine.phase_reason), ("standby", None))
        self.assertEqual(self.instance(self.instance_id)["actual"], "stopped")

    def test_a_node_still_starting_is_kept_while_its_strategy_should_run(self) -> None:
        node = self.stuck()
        with patch.object(engine_module, "IDLE_NODE_SECONDS", 0.0):
            self.settle(3)
        self.assertTrue(node.running)
        self.assertIs(self.engine.node, node)


class UnresponsiveNodeTests(EngineFixture):
    def fail_reconciliation(self, ticks: int) -> None:
        self.nodes[-1].reconcile_snapshot = unavailable
        with patch.object(engine_module, "RECONCILE_INTERVAL_SECONDS", 0.0):
            for _ in range(ticks):
                self.engine.tick()

    def test_a_ready_node_that_keeps_timing_out_is_rebuilt_with_a_visible_reason(self) -> None:
        instance_id = self.deploy()
        self.settle()
        first = self.nodes[-1]
        with patch.object(engine_module, "NODE_RESTART_BACKOFF", (60.0,)):
            self.fail_reconciliation(engine_module.NODE_CALL_FAILURE_LIMIT - 1)
            self.assertTrue(first.running)
            self.fail_reconciliation(1)
        self.assertFalse(first.running)
        self.assertIsNone(self.engine.node)
        self.assertEqual((self.engine.phase, self.engine.phase_reason), ("connecting", "node_unresponsive"))
        with patch.object(engine_module, "NODE_RESTART_BACKOFF", (0.0,)):
            self.engine._next_node_start = 0.0
            self.settle()
        self.assertIsNot(self.nodes[-1], first)
        self.assertEqual((self.engine.phase, self.engine.phase_reason), ("ready", None))
        self.assertEqual(self.instance(instance_id)["actual"], "running")

    def test_with_no_work_left_the_account_goes_idle_and_keeps_its_exposure(self) -> None:
        instance_id = self.deploy()
        self.settle()
        self.own(instance_id)
        self.stop(instance_id, "keep", "keep")
        self.settle()
        self.assertEqual(self.instance(instance_id)["actual"], "stopped")
        node = self.nodes[-1]
        self.assertTrue(node.running)
        self.fail_reconciliation(engine_module.NODE_CALL_FAILURE_LIMIT)
        self.assertFalse(node.running)
        self.assertEqual((self.engine.phase, self.engine.phase_reason), ("standby", None))
        exposure = self.engine.journal.query_one("SELECT * FROM exposures WHERE instrument_id = ?", (BTC,))
        self.assertEqual((exposure["state"], exposure["instance_id"], exposure["position_qty"]),
                         ("owned", instance_id, "0.5"))

    def test_a_successful_cycle_clears_the_count(self) -> None:
        self.deploy()
        self.settle()
        node = self.nodes[-1]
        healthy = node.reconcile_snapshot
        for _ in range(3):
            self.fail_reconciliation(engine_module.NODE_CALL_FAILURE_LIMIT - 1)
            node.reconcile_snapshot = healthy
            with patch.object(engine_module, "RECONCILE_INTERVAL_SECONDS", 0.0):
                self.engine.tick()
        self.assertTrue(node.running)
        self.assertIs(self.engine.node, node)

    def test_failures_while_the_node_is_not_ready_are_not_counted(self) -> None:
        self.deploy()
        self.settle()
        node = self.nodes[-1]
        for _ in range(engine_module.NODE_CALL_FAILURE_LIMIT + 2):
            self.engine._node_call_failed(0.0, counted=False)
        self.assertTrue(node.running)
        self.assertIs(self.engine.node, node)


class StartupSnapshotStopTests(unittest.TestCase):
    def test_a_stop_during_the_first_snapshot_ends_the_session_before_any_strategy_starts(self) -> None:
        async def scenario():
            session = object.__new__(NodeSession)
            session._stop_event = asyncio.Event()
            session._trader_start_requested = True
            cancelled = asyncio.Event()

            async def nothing():
                return None

            async def slow_snapshot(instruments=None):
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

            session._ownership_refusal = nothing
            session.snapshots._snapshot = slow_snapshot
            session.node = NS(kernel=NS(start_async=nothing))
            session.engine = Mock()
            main = asyncio.ensure_future(session._main())
            await asyncio.sleep(0.01)
            session._stop_event.set()
            return await asyncio.wait_for(main, 1), cancelled.is_set(), session.engine

        result, cancelled, engine = asyncio.run(scenario())
        self.assertIsNone(result)
        self.assertTrue(cancelled)
        engine.node_admission.assert_not_called()
        engine.node_phase.assert_not_called()


class _WithMarks:
    async def _subscribe_mark_prices(self, command) -> None:
        return None


class _WithoutMarks:
    _subscribe_mark_prices = LiveMarketDataClient._subscribe_mark_prices


class _Platform:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def subscribe_quote_ticks(self, instrument_id) -> None:
        self.calls.append(("quote", str(instrument_id)))

    def subscribe_mark_prices(self, instrument_id) -> None:
        self.calls.append(("mark", str(instrument_id)))

    def subscribe_instrument_status(self, instrument_id) -> None:
        self.calls.append(("status", str(instrument_id)))


class PlatformSubscriptionTests(unittest.TestCase):
    def subscribe(self, client) -> list[tuple[str, str]]:
        session = object.__new__(NodeSession)
        session._bar_intervals, session._last_bar = {}, {}
        session.blueprint = NS(venue="LIGHTER", data_clients={"LIGHTER": object()}, instruments=("HYPE-PERP.LIGHTER",))
        session.node = NS(kernel=NS(data_engine=NS(_clients={"LIGHTER": client})))
        platform = _Platform()
        session.monitoring.on_platform_start(platform)
        return platform.calls

    def test_mark_prices_are_not_asked_of_a_venue_without_a_mark_stream(self) -> None:
        self.assertEqual(self.subscribe(_WithoutMarks()),
                         [("quote", "HYPE-PERP.LIGHTER"), ("status", "HYPE-PERP.LIGHTER")])

    def test_mark_prices_are_subscribed_where_the_adapter_implements_them(self) -> None:
        self.assertEqual(self.subscribe(_WithMarks()), [("quote", "HYPE-PERP.LIGHTER"), ("mark", "HYPE-PERP.LIGHTER"),
                                                        ("status", "HYPE-PERP.LIGHTER")])

    def test_the_installed_lighter_adapter_has_no_mark_stream(self) -> None:
        try:
            from nautilus_trader.adapters.lighter.data import LighterDataClient
        except ImportError:
            self.skipTest("the installed NautilusTrader has no Lighter adapter")
        self.assertIs(LighterDataClient._subscribe_mark_prices, LiveMarketDataClient._subscribe_mark_prices)


if __name__ == "__main__":
    unittest.main()
