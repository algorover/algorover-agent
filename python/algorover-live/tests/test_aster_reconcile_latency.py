"""Rate-limited reconciliation after an Aster fill: a real temporary journal, a controllable clock and a read-only node; never connects to the venue."""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from algorover.trading_engine.app import engine as engine_module
from algorover.trading_engine.store.journal import JournalUnavailable
from algorover.trading_engine.rules.reconcile import Snapshot
from test_trading_engine import EngineFixture
from test_trading_node_diagnostics import _session
from algorover.trading_engine.venue_specific.aster import engine as aster_engine

ETH = "ETHUSDT-PERP.ASTER"


class AsterReconcileLatencyTests(EngineFixture):
    def closing_engine(self):
        engine = self.make_engine(venue="ASTER", mode="live", key="ta_" + "9" * 32)
        engine.ledger.register_intent({"client_order_id": "close-once", "instance_id": None,
            "instrument_id": ETH, "side": "SELL", "order_type": "MARKET", "quantity": "0.003",
            "price": None, "reduce_only": True, "origin": "platform"})
        engine.ledger.intent_event("close-once", "submitting")
        with engine.journal.transaction() as tx:
            tx.insert("instances", {"instance_id": "si_latency", "short_code": "latenc", "mode": "live",
                "strategy_slug": "latency", "strategy_version": "1.0.0", "package_digest": "sha256:test",
                "spec": {"instruments": [ETH]}, "desired": "running", "stop_policy": None, "actual": "running",
                "actual_reason": None, "actual_parameters": {}, "risk_mode": "normal", "risk_reasons": [],
                "failure_count": 0, "last_failure_at": None, "created_at": "2026-11-15T00:00:00Z",
                "updated_at": "2026-11-15T00:00:00Z", "deleted_at": None})
            tx.insert("exposures", {"instrument_id": ETH, "state": "owned", "instance_id": "si_latency",
                "position_qty": "0.003", "open_orders": 0, "unconfirmed_cycles": 0,
                "detail": {}, "updated_at": "2026-11-15T00:00:00Z"})
        fill = {"venue": "ASTER", "trade_id": "ETHUSDT:1", "venue_order_id": "ETHUSDT:2",
            "client_order_id": "close-once", "instrument_id": ETH, "instance_id": None,
            "side": "SELL", "quantity": "0.003", "price": "1804.75", "commission": "0.002 USDT",
            "order_type": "MARKET", "liquidity_side": "TAKER", "ts_event": datetime.now(timezone.utc).isoformat()}
        snapshot = Snapshot((), {ETH: "0"}, frozenset({"close-once"}), True, (ETH,), account_clear=True)
        node = SimpleNamespace(running=True, instance_ids=frozenset({"si_latency"}),
            reconcile_snapshot=Mock(return_value=snapshot), stop=Mock())
        engine.node, engine.phase, engine.first_ready = node, "ready", True
        engine._last_reconcile = engine._last_work_at = 100.0
        return engine, fill, node, snapshot

    def test_committed_close_reconciles_in_ten_seconds_with_two_healthy_reads(self):
        engine, fill, node, _ = self.closing_engine()
        with patch.object(engine_module.time, "monotonic", return_value=100.0):
            self.assertTrue(engine.ledger.fill_recorded(fill))
        for moment in (100.5, 101, 104.9, 105, 105.5, 109.9, 110, 111, 120):
            with patch.object(engine_module.time, "monotonic", return_value=moment):
                engine.tick()
            row = engine.journal.query_one("SELECT * FROM exposures")
            self.assertEqual(row["state"], "flat" if moment >= 110 else "owned")
        self.assertEqual(node.reconcile_snapshot.call_count, 2)
        self.assertEqual(engine.journal.query_one("SELECT reconciled_filled FROM intents")["reconciled_filled"], "0.003")
        self.assertEqual(engine.journal.query_one("SELECT COUNT(*) AS n FROM intents")["n"], 1)
        self.assertEqual(engine.journal.query_one("SELECT COUNT(*) AS n FROM fills")["n"], 1)

    def test_duplicate_fill_and_backfill_do_not_extend_the_fast_window(self):
        engine, fill, _, _ = self.closing_engine()
        with patch.object(engine_module.time, "monotonic", return_value=100.0):
            engine.ledger.fill_recorded(fill)
        deadline = engine._aster_reconcile_until
        with patch.object(engine_module.time, "monotonic", return_value=120.0):
            self.assertFalse(engine.ledger.fill_recorded(fill))
            self.assertEqual(engine.ledger.backfill_venue_fills([fill]), 0)
        self.assertEqual(engine._aster_reconcile_until, deadline)

    def test_failed_commit_does_not_schedule_a_refresh(self):
        engine, fill, _, _ = self.closing_engine()
        with patch.object(engine.ledger, "_apply_intent_state", side_effect=JournalUnavailable("offline commit failure")):
            with self.assertRaises(JournalUnavailable):
                engine.ledger.fill_recorded(fill)
        self.assertEqual(engine._aster_reconcile_until, 0)
        self.assertEqual(engine.journal.query_all("SELECT * FROM fills"), [])

    def test_new_backfilled_fill_also_schedules_the_read_only_refresh(self):
        engine, fill, _, _ = self.closing_engine()
        with patch.object(engine_module.time, "monotonic", return_value=100.0):
            self.assertEqual(engine.ledger.backfill_venue_fills([fill]), 1)
        self.assertEqual(engine._aster_reconcile_until, 130)

    def test_stale_position_never_becomes_flat_and_fast_reads_are_bounded(self):
        engine, fill, node, _ = self.closing_engine()
        node.reconcile_snapshot.return_value = Snapshot((), {ETH: "0.003"}, frozenset(), True, (ETH,), account_clear=False)
        with patch.object(engine_module.time, "monotonic", return_value=100.0):
            engine.ledger.fill_recorded(fill)
        for moment in range(101, 151):
            with patch.object(engine_module.time, "monotonic", return_value=float(moment)):
                engine.tick()
        self.assertEqual(node.reconcile_snapshot.call_count, 6)
        self.assertEqual(engine.journal.query_one("SELECT position_qty FROM exposures")["position_qty"], "0.003")
        self.assertEqual(engine.journal.query_one("SELECT reconciled_filled FROM intents")["reconciled_filled"], "0")

    def test_unhealthy_report_does_not_confirm_or_account_a_close(self):
        engine, fill, _, snapshot = self.closing_engine()
        engine.ledger.fill_recorded(fill)
        engine.reconciler.apply_snapshot(snapshot)
        before = engine.journal.query_one("SELECT * FROM exposures")
        evidence = (engine._venue_open_ids, engine._venue_fill_ids)
        engine.reconciler.apply_snapshot(Snapshot((), {ETH: "0"}, frozenset(), False, (ETH,), account_clear=False))
        after = engine.journal.query_one("SELECT * FROM exposures")
        self.assertEqual({key: after[key] for key in before if key != "updated_at"},
                         {key: before[key] for key in before if key != "updated_at"})
        self.assertEqual(engine.journal.query_one("SELECT reconciled_filled FROM intents")["reconciled_filled"], "0")
        self.assertEqual((engine._venue_open_ids, engine._venue_fill_ids), evidence)

    def test_non_aster_account_keeps_its_normal_reconcile_interval(self):
        from dataclasses import replace
        engine, _, node, _ = self.closing_engine()
        engine.config = replace(engine.config, venue="BINANCE")
        with patch.object(engine_module.time, "monotonic", return_value=100.0):
            aster_engine.request_reconcile(engine)
        with patch.object(engine_module.time, "monotonic", return_value=105.0):
            engine.tick()
        node.reconcile_snapshot.assert_not_called()

    def test_new_fill_request_during_reconciliation_is_not_cleared(self):
        engine, fill, _, _ = self.closing_engine()
        with patch.object(engine_module.time, "monotonic", return_value=100.0):
            engine.ledger.fill_recorded(fill)
        with engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET reconciled_filled = filled_quantity")
        with patch.object(engine_module.time, "monotonic", return_value=105.0), patch.object(
                engine.reconciler, "reconcile_cycle", side_effect=lambda: aster_engine.request_reconcile(engine)):
            engine.tick()
        self.assertEqual(engine._aster_reconcile_until, 135)


class AsterSnapshotProofTests(EngineFixture):
    def session(self):
        engine = self.make_engine(venue="ASTER", mode="live", key="ta_" + "8" * 32)
        async def account_reader(client):
            return [{"currency": "USDT", "total": "4.54", "free": "4.542", "margin_used": "0"}]
        session = _session(account_reader, venue="ASTER", engine=engine)
        session.blueprint.instruments = (ETH,)
        position = SimpleNamespace(instrument_id=ETH, quantity=SimpleNamespace(as_decimal=lambda: Decimal(0)))
        from nautilus_trader.model.enums import PositionSide
        position.position_side = PositionSide.FLAT
        session._exec_client().generate_position_status_reports = AsyncMock(return_value=[position])
        return session

    def test_missing_position_coverage_cannot_prove_empty_account(self):
        session = self.session()
        session._exec_client().generate_position_status_reports.return_value = []
        snapshot = asyncio.run(session.snapshots._snapshot())
        self.assertFalse(snapshot.healthy)
        self.assertIs(snapshot.account_clear, False)
        self.assertEqual(snapshot.problem["code"], "position_snapshot_incomplete")

    def test_old_cancelled_order_does_not_extend_the_pending_fill_window(self):
        from datetime import timedelta
        session = self.session()
        engine = session.engine
        engine.ledger.register_intent({"client_order_id": "old-cancelled", "instance_id": None,
            "instrument_id": ETH, "side": "SELL", "order_type": "LIMIT", "quantity": "0.003",
            "price": "1800", "reduce_only": False, "origin": "platform"})
        engine.ledger.intent_event("old-cancelled", "submitting")
        engine.ledger.intent_event("old-cancelled", "accepted")
        engine.ledger.intent_event("old-cancelled", "cancelled")
        now = datetime.now(timezone.utc)
        with engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET created_at=?", ((now - timedelta(days=8)).isoformat(),))
        asyncio.run(session.snapshots._snapshot())
        start = session._exec_client().generate_fill_reports.await_args.args[0].start
        self.assertGreater(start, now - timedelta(hours=3))
        # A truly unresolved old order still widens the query window; truncating history must not hide unknown orders.
        engine.ledger.register_intent({"client_order_id": "old-unresolved", "instance_id": None,
            "instrument_id": ETH, "side": "SELL", "order_type": "LIMIT", "quantity": "0.003",
            "price": "1800", "reduce_only": False, "origin": "platform"})
        engine.ledger.intent_event("old-unresolved", "unresolved")
        with engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET created_at=? WHERE client_order_id=?",
                       ((now - timedelta(days=8)).isoformat(), "old-unresolved"))
        asyncio.run(session.snapshots._snapshot())
        start = session._exec_client().generate_fill_reports.await_args.args[0].start
        self.assertLessEqual(start, now - timedelta(days=8))

    def test_backfill_or_fee_failure_cannot_return_healthy_snapshot(self):
        for name in ("_backfill_fills", "_correct_fill_commissions"):
            with self.subTest(step=name):
                session = self.session()
                replacement = AsyncMock(side_effect=JournalUnavailable("offline fee failure")) if name.startswith("_correct") else Mock(
                    side_effect=JournalUnavailable("offline fill failure"))
                with patch.object(session.snapshots, name, replacement):
                    snapshot = asyncio.run(session.snapshots._snapshot())
                self.assertFalse(snapshot.healthy)
                self.assertIs(snapshot.account_clear, False)

    def test_real_backfill_and_fee_boundaries_propagate_journal_failure(self):
        from nautilus_trader.model.enums import LiquiditySide, OrderSide
        from nautilus_trader.model.identifiers import InstrumentId
        for name in ("backfill_venue_fills", "_apply_venue_fill_commissions"):
            with self.subTest(owner=name):
                session = self.session()
                report = SimpleNamespace(trade_id="ETHUSDT:1", instrument_id=InstrumentId.from_str(ETH),
                    client_order_id="closing", venue_order_id="ETHUSDT:2", order_side=OrderSide.SELL,
                    last_qty="0.003", last_px="1804.75", commission="0.002 USDT",
                    liquidity_side=LiquiditySide.TAKER, ts_event=1_800_000_000_000_000_000)
                session._exec_client().generate_fill_reports.return_value = [report]
                with patch.object(session.engine.ledger, name, side_effect=JournalUnavailable("offline journal failure")), self.assertLogs(
                        "algorover", level="ERROR"):
                    snapshot = asyncio.run(session.snapshots._snapshot())
                self.assertFalse(snapshot.healthy)
                self.assertIs(snapshot.account_clear, False)
                self.assertTrue(session.engine._journal_broken)
