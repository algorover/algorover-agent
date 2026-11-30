"""Source-level integration tests for Deribit reconciliation and account currencies; uses an isolated journal and does not connect to the venue."""
import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from algorover.trading_engine.store.journal import JournalUnavailable
from algorover.trading_engine.rules.reconcile import Snapshot
from test_trading_engine import EngineFixture
from test_trading_node_diagnostics import _session


class DeribitStateTests(EngineFixture):
    def test_account_card_currency_comes_from_venue_catalog(self):
        engine = self.make_engine(venue="DERIBIT", key="ta_" + "7" * 32)
        self.assertEqual(engine.handle_request("market.view", {}, None)["account"].get("preferred_currency"), "USDC")

    def test_pending_order_extends_recovery_fill_window(self):
        engine = self.make_engine(venue="DERIBIT", key="ta_" + "7" * 32)
        instrument = "BTC_USDC-PERPETUAL.DERIBIT"
        engine.ledger.register_intent({"client_order_id": "old-unresolved", "instance_id": None,
            "instrument_id": instrument, "side": "BUY", "order_type": "LIMIT", "quantity": "0.0001",
            "price": "60000", "reduce_only": False, "origin": "platform"})
        engine.ledger.intent_event("old-unresolved", "unresolved")
        before = datetime.now(UTC) - timedelta(days=3)
        with engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET created_at=?", (before.isoformat(),))
        session = _session(AsyncMock(return_value=[]), venue="DERIBIT", engine=engine)
        session.blueprint.instruments = (instrument,)
        asyncio.run(session.snapshots._snapshot())
        start = session._exec_client().generate_fill_reports.await_args.args[0].start
        self.assertLessEqual(start, before)

    def test_unhealthy_snapshot_preserves_last_trusted_evidence(self):
        engine = self.make_engine(venue="DERIBIT", key="ta_" + "7" * 32)
        instrument = "BTC_USDC-PERPETUAL.DERIBIT"
        engine.reconciler.apply_snapshot(Snapshot((), {instrument: "0.0001"}, frozenset(), True, (instrument,)))
        before = engine.journal.query_one("SELECT * FROM exposures WHERE instrument_id=?", (instrument,))
        engine._venue_open_ids = frozenset({"known-open"})
        engine._venue_fill_ids = frozenset({"known-fill"})
        engine.reconciler.apply_snapshot(Snapshot((), {}, frozenset(), False, (instrument,)))
        after = engine.journal.query_one("SELECT * FROM exposures WHERE instrument_id=?", (instrument,))
        self.assertEqual((engine._venue_open_ids, engine._venue_fill_ids), (frozenset({"known-open"}), frozenset({"known-fill"})))
        self.assertEqual({k: after[k] for k in before if k != "updated_at"},
                         {k: before[k] for k in before if k != "updated_at"})

    def test_journal_or_fee_failure_invalidates_reconciliation(self):
        from nautilus_trader.model.enums import LiquiditySide, OrderSide
        from nautilus_trader.model.identifiers import InstrumentId
        for method in ("backfill_venue_fills", "apply_venue_fill_commissions"):
            with self.subTest(method=method):
                engine = self.make_engine(venue="DERIBIT", key="ta_" + ("6" if method.startswith("backfill") else "7") * 32)
                session = _session(AsyncMock(return_value=[]), venue="DERIBIT", engine=engine)
                report = SimpleNamespace(trade_id="USDC-1", instrument_id=InstrumentId.from_str("BTC_USDC-PERPETUAL.DERIBIT"),
                    client_order_id="old-order", venue_order_id="USDC-2", order_side=OrderSide.BUY,
                    last_qty="0.0001", last_px="65000", commission="0.00325 USDC",
                    liquidity_side=LiquiditySide.TAKER, ts_event=1_800_000_000_000_000_000)
                session._exec_client().generate_fill_reports.return_value = [report]
                with patch.object(engine.ledger, method, side_effect=JournalUnavailable("offline test")):
                    snapshot = asyncio.run(session.snapshots._snapshot())
                self.assertFalse(snapshot.healthy)
                self.assertIs(snapshot.account_clear, False)

    def test_report_scope_is_owned_by_blueprint_and_includes_pending_markets(self):
        import os

        from algorover.venues.node_blueprint import build_blueprint
        target = "BTC_USDC-PERPETUAL.DERIBIT"
        pending = "ETH_USDC-PERPETUAL.DERIBIT"
        with patch.dict(os.environ, {"DERIBIT_DEMO_API_KEY": "test-key", "DERIBIT_DEMO_API_SECRET": "test-secret"}):
            blueprint = build_blueprint(venue="DERIBIT", mode="demo", venue_record={"account_type": "MARGIN"},
                markets=[{"instrument_id": target}], extra_instruments=(pending,))
        self.assertEqual(blueprint.exec_clients["DERIBIT"].report_instrument_ids, (target, pending))

    def test_partial_cancel_late_fill_and_reduce_only_exit_keep_real_units(self):
        engine = self.make_engine(venue="DERIBIT", key="ta_" + "7" * 32)
        instrument = "BTC_USDC-PERPETUAL.DERIBIT"
        def intent(client_id, side, quantity, reduce_only):
            engine.ledger.register_intent({"client_order_id": client_id, "instance_id": None, "instrument_id": instrument,
                "side": side, "order_type": "LIMIT" if side == "BUY" else "MARKET", "quantity": quantity,
                "price": "65000" if side == "BUY" else None, "reduce_only": reduce_only, "origin": "platform"})
            engine.ledger.intent_event(client_id, "submitting")
            engine.ledger.intent_event(client_id, "accepted", venue_order_id=client_id + "-venue")
        def fill(trade_id, client_id, side, quantity, price, fee):
            return {"trade_id": trade_id, "venue": "DERIBIT", "client_order_id": client_id,
                "venue_order_id": client_id + "-venue", "instrument_id": instrument, "side": side,
                "quantity": quantity, "price": price, "commission": fee + " USDC", "order_type": None,
                "liquidity_side": "TAKER", "ts_event": "2026-11-16T02:00:00Z"}
        intent("entry", "BUY", "0.0002", False)
        first = fill("USDC-T1", "entry", "BUY", "0.0001", "65000", "0.00325")
        engine.ledger.backfill_venue_fills([first])
        engine.ledger.intent_event("entry", "cancelled")
        late = fill("USDC-T2", "entry", "BUY", "0.0001", "65000", "0.00325")
        self.assertEqual(engine.ledger.backfill_venue_fills([first, late, late]), 1)
        self.assertEqual(engine.journal.query_one("SELECT filled_quantity FROM intents WHERE client_order_id='entry'")["filled_quantity"], "0.0002")
        intent("exit", "SELL", "0.0002", True)
        engine.ledger.backfill_venue_fills([fill("USDC-T3", "exit", "SELL", "0.0002", "65100", "0.00651")])
        rows = engine.journal.query_all("SELECT quantity, commission FROM fills")
        self.assertEqual(len(rows), 3)
        self.assertEqual(sum(Decimal(r["quantity"]) for r in rows), Decimal("0.0004"))
        # The journal stores the real quantity and currency; the test does not fake Nautilus close P&L events.
        all_fills = engine.journal.query_all("SELECT side, quantity, commission FROM fills")
        self.assertEqual(sum(Decimal(r["quantity"]) * (1 if r["side"] == "BUY" else -1) for r in all_fills), Decimal(0))
        self.assertEqual(sum(Decimal(r["commission"].split()[0]) for r in all_fills), Decimal("0.01301"))

    def test_restarted_order_lookup_passes_its_journaled_venue_id(self):
        engine = self.make_engine(venue="DERIBIT", key="ta_" + "7" * 32)
        target = "BTC_USDC-PERPETUAL.DERIBIT"
        engine.ledger.register_intent({"client_order_id": "saved-order", "instance_id": None, "instrument_id": target,
            "side": "BUY", "order_type": "LIMIT", "quantity": "0.0001", "price": "60000",
            "reduce_only": False, "origin": "platform"})
        engine.ledger.intent_event("saved-order", "submitting")
        engine.ledger.intent_event("saved-order", "accepted", venue_order_id="USDC-4")
        query = AsyncMock(side_effect=RuntimeError("stop after request"))
        session = _session(None, venue="DERIBIT", engine=engine, client=SimpleNamespace(generate_order_status_report=query))
        with self.assertRaisesRegex(RuntimeError, "stop after request"):
            asyncio.run(session.snapshots._query_order("saved-order", target))
        self.assertEqual(str(query.await_args.args[0].venue_order_id), "USDC-4")

    def test_empty_order_reply_is_not_an_absence_proof(self):
        from algorover.trading_engine.errors import NodeUnavailable
        session = _session(None, venue="DERIBIT", client=SimpleNamespace(generate_order_status_report=AsyncMock(return_value=None)),
                           engine=self.make_engine(venue="DERIBIT", key="ta_" + "7" * 32))
        with self.assertRaises(NodeUnavailable):
            asyncio.run(session.snapshots._query_order("unknown-order", "BTC_USDC-PERPETUAL.DERIBIT"))

    def test_empty_bootstrap_loads_definitions_without_claiming_trade_markets(self):
        import os

        from algorover.venues.node_blueprint import build_blueprint
        with patch.dict(os.environ, {"DERIBIT_DEMO_API_KEY": "test-key", "DERIBIT_DEMO_API_SECRET": "test-secret"}):
            blueprint = build_blueprint(venue="DERIBIT", mode="demo", venue_record={"account_type": "MARGIN"}, markets=[])
        # Before first admission there is no instance market, yet instrument definitions are still needed to
        # read existing positions; this does not widen the history or trading scope.
        self.assertTrue(blueprint.data_clients["DERIBIT"].instrument_provider.load_all)
        self.assertTrue(blueprint.exec_clients["DERIBIT"].instrument_provider.load_all)
        self.assertEqual(blueprint.instruments, ())
        self.assertEqual(blueprint.exec_clients["DERIBIT"].report_instrument_ids, ())
