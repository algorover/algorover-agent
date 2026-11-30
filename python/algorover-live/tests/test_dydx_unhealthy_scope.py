"""Verify that the conservative handling of unhealthy snapshots applies only to dYdX demo."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from algorover.trading_engine.node.node_host import NodeSession
from algorover.trading_engine.venue_specific.dydx.readonly import ReadonlyView
from algorover.trading_engine.app import engine as engine_module
from algorover.trading_engine.store.journal import now_iso
from algorover.trading_engine.rules.reconcile import Snapshot, VenueOrder
from test_trading_engine import EngineFixture
from algorover.trading_engine.app import queries as app_queries


class DydxUnhealthyScopeTests(EngineFixture):
    def _engine_for(self, venue, mode, suffix):
        return self.make_engine(venue=venue, mode=mode, key="ta_" + str(suffix) * 32)

    def test_starting_unbound_demo_account_is_pending_verification_not_mismatched(self):
        # Verify the first start through the real display path: with no binding yet it must not claim another account was found.
        engine = self._engine_for("DYDX", "demo", "e")
        engine.node = SimpleNamespace(_dydx_demo_session=SimpleNamespace(allows_new_order=lambda: False))
        self.addCleanup(lambda: setattr(engine, "node", None))
        engine._dydx_readonly = ReadonlyView()
        engine._dydx_recovery_preview = SimpleNamespace(get=lambda _: None)
        with engine.journal.transaction() as tx:
            tx.execute("INSERT INTO account_snapshots (ts,payload) VALUES (?,?)",
                       (now_iso(), '[{"currency":"USDC","total":"123"}]'))
        before = engine.journal.query_all("SELECT * FROM exposures")
        with patch("algorover.trading_engine.venue_specific.dydx.readonly._generation", return_value=(1, 2, 3, 4, 5)), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly.subprocess.run") as query:
            view = engine.handle_request("market.view", {}, None)
        self.assertTrue(view["reconcile"]["pending"])
        self.assertEqual(view["readonly_snapshot"]["problem"]["code"], "readonly_account_unbound")
        query.assert_not_called()
        self.assertEqual(view["account"]["rows"], [])
        self.assertIsNone(view["account"]["last_success_at"])
        self.assertEqual(view["positions"], [])
        self.assertFalse(view["reconcile"]["healthy"])
        self.assertFalse(engine.node._dydx_demo_session.allows_new_order())
        self.assertEqual(engine.journal.query_all("SELECT * FROM exposures"), before)

    def test_last_success_time_is_history_only_and_scoped_to_unverified_demo(self):
        at = now_iso()
        for index, (venue, mode) in enumerate((("DYDX", "demo"), ("DYDX", "live"),
                                                ("BINANCE", "demo"), ("GATEIO", "live")), 10):
            with self.subTest(venue=venue, mode=mode):
                engine = self._engine_for(venue, mode, format(index, "x"))
                with engine.journal.transaction() as tx:
                    tx.execute("INSERT INTO account_snapshots (ts,payload) VALUES (?,?)",
                               (at, '[{"currency":"USDC","total":"123"}]'))
                engine._dydx_readonly = SimpleNamespace(get=lambda _: (None, None))
                engine._dydx_recovery_preview = SimpleNamespace(get=lambda _: None)
                view = engine.handle_request("market.view", {}, None)
                if (venue, mode) == ("DYDX", "demo"):
                    self.assertEqual(view["account"]["last_success_at"], at)
                    self.assertIsNone(view["account"]["read_at"])
                    self.assertEqual(view["account"]["rows"], [])
                    self.assertTrue(view["account"]["stale"])
                    self.assertIsNone(view["reconcile"])
                else:
                    self.assertNotIn("last_success_at", view["account"])
                    self.assertEqual(view["account"]["rows"][0]["total"], "123")

    def test_readonly_failure_is_visible_without_replacing_real_reconcile_failure(self):
        engine = self._engine_for("DYDX", "demo", "c")
        failure = {"code": "readonly_timeout", "diagnostic_ref": "1234abcd",
                   "last_success_at": now_iso()}
        engine._dydx_readonly = SimpleNamespace(get=lambda _: (None, failure), is_current=lambda *_: True)
        preview = MagicMock()
        preview.get.return_value = None
        engine._dydx_recovery_preview = preview
        view = engine.handle_request("market.view", {}, None)
        self.assertEqual(view["readonly_snapshot"], {"state": "failed", "problem": {
            "step": "account_snapshot", "code": "readonly_timeout", "diagnostic_ref": "1234abcd"}})
        self.assertEqual(view["account"]["last_success_at"], failure["last_success_at"])
        self.assertIsNone(view["reconcile"])
        self.assertEqual(view["positions"], [])
        preview.get.assert_not_called()  # When idle only the account snapshot is sampled; no abnormal-order preview is started.
        original = {"step": "report_query", "code": "network_unreachable", "diagnostic_ref": "original"}
        engine._reconciled = {"at": now_iso(), "healthy": False, "problem": original}
        view = engine.handle_request("market.view", {}, None)
        self.assertEqual(view["reconcile"]["problem"], original)
        self.assertEqual(view["readonly_snapshot"]["problem"]["code"], "readonly_timeout")
        self.assertEqual(engine._reconciled["problem"], original)


    def test_pending_confirmation_and_health_reporting_are_scoped(self):
        for suffix, (venue, mode) in enumerate((("DYDX", "demo"), ("DYDX", "live"),
                                                ("BINANCE", "demo"), ("BINANCE", "live")), 10):
            with self.subTest(venue=venue, mode=mode):
                engine = self._engine_for(venue, mode, format(suffix, "x"))
                instrument = f"BTC-USD-PERP.{venue}"
                with engine.journal.transaction() as tx:
                    tx.insert("exposures", {"instrument_id": instrument, "state": "flat", "instance_id": None,
                                            "position_qty": "0", "open_orders": 0, "unconfirmed_cycles": 1,
                                            "detail": {}, "updated_at": "t"})
                engine.reconciler.apply_snapshot(Snapshot((), {}, frozenset(), False, (instrument,)))
                row = engine.journal.query_one("SELECT * FROM exposures WHERE instrument_id = ?", (instrument,))
                self.assertEqual(row["unconfirmed_cycles"], 1 if (venue, mode) == ("DYDX", "demo") else 0)
                self.assertFalse(engine._reconciled["healthy"])
                engine.reconciler.apply_snapshot(Snapshot((), {}, frozenset(), True, (instrument,)))
                row = engine.journal.query_one("SELECT * FROM exposures WHERE instrument_id = ?", (instrument,))
                self.assertEqual(row["unconfirmed_cycles"], 0)
                self.assertTrue(engine._reconciled["healthy"])

    def test_unknown_order_in_unhealthy_snapshot_preserves_other_venues_behavior(self):
        for suffix, (venue, mode) in enumerate((("DYDX", "demo"), ("DYDX", "live"),
                                                ("BINANCE", "demo"), ("BINANCE", "live")), 10):
            with self.subTest(venue=venue, mode=mode):
                engine = self._engine_for(venue, mode, format(suffix, "x"))
                instrument = f"BTC-USD-PERP.{venue}"
                foreign = VenueOrder("foreign", "venue-1", instrument, "BUY", "1", "0", False, "ACCEPTED")
                engine.reconciler.apply_snapshot(Snapshot((foreign,), {}, frozenset(), False, (instrument,)))
                row = engine.journal.query_one("SELECT * FROM exposures WHERE instrument_id = ?", (instrument,))
                if (venue, mode) == ("DYDX", "demo"):
                    self.assertIsNone(row)
                else:
                    self.assertEqual(row["state"], "unattributed")

    def test_unverified_bound_account_is_readonly_outside_gate_and_stays_unhealthy(self):
        engine = self._engine_for("DYDX", "demo", "a")
        fingerprint = "a" * 64
        with engine.journal.transaction() as tx:
            tx.set_meta("venue_account_id", fingerprint)
        engine.node = SimpleNamespace(_dydx_demo_session=SimpleNamespace(allows_new_order=lambda: False))
        self.addCleanup(lambda: setattr(engine, "node", None))
        original = {"step": "connection", "code": "execution_disconnected",
                    "detail": "private stream disconnected", "diagnostic_ref": "1234abcd"}
        engine._reconciled = {"at": now_iso(), "healthy": False, "problem": original}
        engine._dydx_recovery_preview = SimpleNamespace(get=lambda _: None)
        readonly = {"fingerprint": fingerprint, "positions": [{"instrument_id": "BTC-USD-PERP.DYDX",
                    "instance_id": None, "side": "LONG", "quantity": "0.1"}],
                    "account": [{"currency": "USDC", "total": "100", "free": "90"}],
                    "read_at": now_iso(), "age": 1, "indexer_height": 10}
        def get(current):
            self.assertFalse(current._dydx_order_gate._is_owned())
            return readonly, None
        def is_current(current, data):
            self.assertFalse(current._dydx_order_gate._is_owned())
            return data is readonly
        engine._dydx_readonly = SimpleNamespace(get=get, is_current=is_current)
        before = engine.journal.query_all("SELECT * FROM exposures")
        result = engine.handle_request("market.view", {}, None)
        self.assertFalse(result["reconcile"]["healthy"])
        self.assertEqual(result["reconcile"]["problem"], original)
        self.assertEqual(result["readonly_snapshot"], {"state": "available"})
        self.assertEqual(result["positions"], readonly["positions"])
        self.assertEqual(result["readonly"]["source"], "dydx_testnet_indexer")
        self.assertFalse(result["account"]["stale"])
        self.assertFalse(engine.node._dydx_demo_session.allows_new_order())
        self.assertEqual(engine.journal.query_all("SELECT * FROM exposures"), before)
        original_query = app_queries._q_market_locked
        query_count = [0]
        current_generation = [True]
        def query_with_credential_change(*args):
            query_count[0] += 1
            if query_count[0] == 2:
                # Simulate the credentials switching after the read-only get returns, when the trading gate is reacquired.
                current_generation[0] = False
            return original_query(*args)
        engine._dydx_readonly = SimpleNamespace(get=get, is_current=lambda *_: current_generation[0])
        with patch.object(app_queries, "_q_market_locked", side_effect=query_with_credential_change):
            changed = engine.handle_request("market.view", {}, None)
        self.assertNotIn("readonly", changed)
        self.assertFalse(changed["reconcile"]["healthy"])
        engine._dydx_readonly = SimpleNamespace(get=get, is_current=is_current)
        with engine.journal.transaction() as tx:
            tx.set_meta("venue_account_id", "b" * 64)
        self.assertNotIn("readonly", engine.handle_request("market.view", {}, None))


class DydxDemoGuardInstallationTests(TestCase):
    def test_only_demo_dydx_client_is_marked_after_build_before_start(self):
        for venue, mode in (("DYDX", "demo"), ("DYDX", "live"), ("BINANCE", "demo"), ("BINANCE", "live")):
            with self.subTest(venue=venue, mode=mode):
                blueprint = SimpleNamespace(venue=venue, instruments=[], venue_account_id="a" * 64,
                                            data_clients={}, exec_clients={}, data_factories={}, exec_factories={})
                timeouts = dict.fromkeys(("open_check", "position_check", "check_startup_delay", "connection",
                                          "reconciliation", "portfolio", "disconnection", "post_stop"), 30.0)
                runner = SimpleNamespace(_blueprint_factory=lambda *_: blueprint, timeouts=timeouts)
                engine = MagicMock()
                engine.config = SimpleNamespace(venue=venue, mode=mode)
                engine.node_instruments.return_value = ()
                engine.reconciliation_skipped_orders.return_value = []
                session = NodeSession(runner, engine)
                node, client = MagicMock(), MagicMock()
                order = MagicMock()
                order.attach_mock(node.build, "build")
                order.attach_mock(client.set_dydx_demo_reconciliation_guard, "set_guard")
                with patch("algorover.trading_engine.node.session_common.clear_adapter_caches"), \
                     patch("algorover.trading_engine.node.build.TradingNode", return_value=node), \
                     patch("algorover.trading_engine.venue_specific.dydx.demo_session.DydxDemoSession"), \
                     patch.object(session, "_exec_client", return_value=client), \
                     patch.object(session.build, "_record_connects", side_effect=RuntimeError("stop before startup")):
                    with self.assertRaisesRegex(RuntimeError, "stop before startup"):
                        session.build._build(None)
                self.assertEqual(order.mock_calls[0].__str__(), "call.build()")
                if (venue, mode) == ("DYDX", "demo"):
                    client.set_dydx_demo_reconciliation_guard.assert_called_once_with(True)
                    self.assertEqual(order.mock_calls[1].__str__(), "call.set_guard(True)")
                    callback = client.set_dydx_identity_callbacks.call_args.kwargs["are_order_fills_committed"]
                    self.assertIs(callback, session._dydx_demo_session.are_order_fills_committed)
                else:
                    client.set_dydx_demo_reconciliation_guard.assert_not_called()
                    client.set_dydx_identity_callbacks.assert_not_called()
                node.kernel.start_async.assert_not_called()

