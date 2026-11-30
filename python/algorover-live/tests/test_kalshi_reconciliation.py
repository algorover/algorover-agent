"""Kalshi read failures propagate through the real adapter and the snapshot; no credentials are read and no network is accessed."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from dataclasses import replace
import unittest
from unittest.mock import MagicMock

from nautilus_trader.adapters.kalshi.config import KalshiExecClientConfig
from nautilus_trader.adapters.kalshi.execution import KalshiExecutionClient
from nautilus_trader.adapters.kalshi.http import KalshiTransportError
from nautilus_trader.adapters.kalshi.providers import KalshiInstrumentProvider
from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.test_kit.stubs.component import TestComponentStubs
from nautilus_trader.test_kit.stubs.identifiers import TestIdStubs

from algorover.trading_engine.rules.reconcile import resolve_absence
from test_trading_engine import BTC, EngineFixture
from test_trading_node_diagnostics import _session


class ReadFixture:
    """Success returns the matching empty list; a failure on the given path reuses the original exception so its identity can be checked after propagation."""
    def __init__(self, failed: str) -> None:
        self.failed = failed
        self.error = KalshiTransportError("injected timeout")

    async def request(self, method, path, **kwargs):
        if path == self.failed:
            raise self.error
        return {path.rsplit("/", 1)[-1]: []}


def make_client(http):
    """Wire the real Kalshi execution client to in-memory HTTP only; external requests are forbidden."""
    clock = LiveClock()
    return KalshiExecutionClient(
        loop=asyncio.get_running_loop(), client=http,
        msgbus=MessageBus(TestIdStubs.trader_id(), clock), cache=TestComponentStubs.cache(),
        clock=clock, instrument_provider=KalshiInstrumentProvider(http),
        config=KalshiExecClientConfig(api_key="unused", api_secret="unused"),
        websocket_client=MagicMock(),
    )


class KalshiSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_report_failure_is_unhealthy_then_recovers(self):
        for kind in ("orders", "positions", "fills"):
            with self.subTest(report=kind):
                http = ReadFixture("/margin/" + kind)
                client = make_client(http)

                async def account(_):
                    return [{"currency": "USD", "total": "100"}]

                session = _session(account, venue="KALSHI", client=client)
                with self.assertLogs("algorover.trading_engine.node", "WARNING"):
                    snapshot = await session.snapshots._snapshot()
                self.assertFalse(snapshot.healthy)
                self.assertIsNot(snapshot.account_clear, True)
                self.assertEqual(snapshot.problem["step"], "report_query")
                self.assertEqual(snapshot.problem["report_kind"], kind)
                self.assertTrue(snapshot.problem["diagnostic_ref"])
                # Consecutive absence evidence must reset on a failed cycle; it cannot count as the order having disappeared.
                verdict, evidence = resolve_absence(
                    {"client_order_id": "O-1", "absent_cycles": 2}, snapshot, found=False,
                    now=datetime.now(timezone.utc), visibility_delay_seconds=0)
                self.assertEqual((verdict, evidence["absent_cycles"]), ("unresolved", 0))
                http.failed = ""
                recovered = await session.snapshots._snapshot()
                self.assertTrue(recovered.healthy)
                self.assertTrue(recovered.account_clear)
                self.assertIsNone(recovered.problem)


class KalshiPreservationTests(EngineFixture):
    def test_failed_snapshot_preserves_old_threshold_and_reservations_in_both_modes(self):
        instance = self.deploy()
        self.settle()
        self.own(instance, "2")
        self.entry_order(instance)
        # Replace only venue/mode in the config and reuse the isolated journal to verify the Kalshi state
        # rules; the instrument is a synthetic fixture.
        for mode in ("demo", "live"):
            self.engine.config = replace(self.engine.config, venue="KALSHI", mode=mode)
            with self.engine.journal.transaction() as tx:
                tx.execute("UPDATE exposures SET unconfirmed_cycles = 2 WHERE instrument_id = ?", (BTC,))
            before = self.engine.journal.query_all("SELECT * FROM exposures")
            intents = self.engine.journal.query_all("SELECT * FROM intents")
            self.engine._venue_open_ids = frozenset({"O-ENTRY"})
            self.engine._venue_fill_ids = frozenset({"T-OLD"})
            async def failed_snapshot():
                async def account(_):
                    return [{"currency": "USD", "total": "100"}]
                session = _session(account, venue="KALSHI", client=make_client(ReadFixture("/margin/positions")))
                session.blueprint.instruments = (BTC,)
                return await session.snapshots._snapshot()

            # Real adapter -> NodeSession -> Engine -> temporary SQLite journal; repeated failures do not lose the reservation.
            with self.assertLogs("algorover.trading_engine.node", "WARNING"):
                failed = asyncio.run(failed_snapshot())
            for _ in range(3):
                self.engine.reconciler.apply_snapshot(failed)
            self.assertEqual(self.engine.journal.query_all("SELECT * FROM exposures"), before)
            self.assertEqual(self.engine.journal.query_all("SELECT * FROM intents"), intents)
            self.assertEqual(self.engine._venue_open_ids, frozenset({"O-ENTRY"}))
            self.assertEqual(self.engine._venue_fill_ids, frozenset({"T-OLD"}))
            self.assertFalse(self.engine._reconciled["healthy"])
