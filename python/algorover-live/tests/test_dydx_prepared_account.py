"""The confirmed dYdX account stays the same across prepare, start and asynchronous node creation."""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import patch

from algorover.trading_engine.server import default_blueprint_factory
from algorover.trading_engine.node.node_host import NodeSession
from algorover.venues.dydx.node_config import checked_dydx_credentials, current_dydx_identity, dydx_public_identity
from algorover_core.trading.protocol import ProtocolError
from test_trading_engine import EngineFixture

# Fixed values for offline tests only; no venue connection.
KEY_A = "01" * 32
KEY_B = "02" * 32
KEY_C = "03" * 32


def own_wallet(key: str) -> dict[str, str]:
    """Credentials when the private key belongs to the main wallet itself: the main wallet address is the address derived from the key."""
    from nautilus_trader.core import nautilus_pyo3 as native

    return {"private_key": key, "wallet_address": native.DydxWallet.from_private_key(key).address()}


class DydxPreparedAccountTests(EngineFixture):
    def setUp(self):
        super().setUp()
        self.engine = self.make_engine(venue="DYDX", key="ta_" + "2" * 32)
        self.account = dydx_public_identity(own_wallet(KEY_A), "demo")

    def prepare(self, key="prepare-" + "x" * 16):
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=self.account):
            return self.command("instance.prepare", key, mode="demo", venue="DYDX", preset="default")["result"]

    def test_pending_cancel_blocks_opening_until_terminal_even_across_restart(self):
        from algorover.trading_engine.rules.risk import decide_strategy_intent
        from test_trading_engine import BTC

        prepared = self.prepare()
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=self.account):
            instance = self.command("instance.start", "pending-start-" + "x" * 16,
                                    prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]
        self.settle()
        self.entry_order(instance)
        self.engine.ledger.intent_event("O-ENTRY", "unresolved", pending_operation="cancel")
        risk = self.engine.instances.risk_for(instance)
        self.assertEqual(decide_strategy_intent(risk, BTC, reduce_only=False, is_cancel=False), "opening_blocked")
        self.assertIsNone(decide_strategy_intent(risk, BTC, reduce_only=True, is_cancel=False))
        self.assertIsNone(decide_strategy_intent(risk, BTC, reduce_only=False, is_cancel=True))
        self.engine.ledger.intent_event("O-ENTRY", "partially_filled", filled="0.3")
        self.engine.ledger.resolve_intent("O-ENTRY", {"state": "accepted", "filled": "0.3"})
        self.assertEqual(self.engine.journal.query_one("SELECT state, filled_quantity FROM intents WHERE client_order_id = ?", ("O-ENTRY",)),
                         {"state": "unresolved", "filled_quantity": "0.3"})
        # Even if the query finds it absent several times, an in-flight cancel still cannot be inferred as rejected.
        with patch.object(self.engine.node, "query_order", return_value=None):
            for _ in range(4):
                self.engine.reconciler.reconcile_cycle()
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM intents WHERE client_order_id = ?", ("O-ENTRY",))["state"], "unresolved")
        self.engine.close()
        self.engine = self.make_engine(venue="DYDX", key="ta_" + "2" * 32)
        self.engine.ledger.resolve_intent("O-ENTRY", {"state": "accepted", "filled": "0.3"})
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM intents WHERE client_order_id = ?", ("O-ENTRY",))["state"], "unresolved")
        self.assertEqual(self.engine.instances.risk_for(instance).mode(BTC), "reduce_only")
        self.engine.ledger.intent_event("O-ENTRY", "cancelled")
        self.assertIsNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key = ?", ("dydx_pending_operation:O-ENTRY",)))
        self.assertEqual(self.engine.instances.risk_for(instance).mode(BTC), "normal")

    def test_confirmed_normal_open_order_after_submit_timeout_is_not_frozen(self):
        from test_trading_engine import BTC

        prepared = self.prepare()
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=self.account):
            instance = self.command("instance.start", "normal-start-" + "x" * 16,
                                    prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]
        self.entry_order(instance)
        self.engine.ledger.intent_event("O-ENTRY", "unresolved")
        self.engine.ledger.resolve_intent("O-ENTRY", {"state": "accepted", "filled": "0"})
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM intents WHERE client_order_id = ?", ("O-ENTRY",))["state"], "accepted")
        self.assertEqual(self.engine.instances.risk_for(instance).mode(BTC), "normal")

    def test_definitely_unsent_modify_can_restore_open_order(self):
        from test_trading_engine import BTC

        prepared = self.prepare()
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=self.account):
            instance = self.command("instance.start", "modify-start-" + "x" * 16,
                                    prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]
        self.entry_order(instance)
        self.engine.ledger.intent_event("O-ENTRY", "unresolved", pending_operation="update")
        self.assertEqual(self.engine.instances.risk_for(instance).mode(BTC), "reduce_only")
        self.engine.ledger.intent_event("O-ENTRY", "accepted", operation_not_sent="update")
        self.assertEqual(self.engine.instances.risk_for(instance).mode(BTC), "normal")

    def test_later_unsent_operation_cannot_clear_earlier_pending_or_unknown_order(self):
        from test_trading_engine import BTC

        prepared = self.prepare()
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=self.account):
            instance = self.command("instance.start", "reentrant-start-" + "x" * 16,
                                    prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]
        self.entry_order(instance)
        self.engine.ledger.intent_event("O-ENTRY", "unresolved", pending_operation="cancel:first")
        self.engine.ledger.intent_event("O-ENTRY", "unresolved", pending_operation="cancel:second")
        self.engine.ledger.intent_event("O-ENTRY", "accepted", operation_not_sent="cancel:second")
        self.assertEqual(self.engine.instances.risk_for(instance).mode(BTC), "reduce_only")
        self.assertEqual(self.engine.journal.query_one("SELECT value FROM meta WHERE key = ?", ("dydx_pending_operation:O-ENTRY",))["value"], "cancel:first")
        self.engine.ledger.resolve_intent("O-ENTRY", {"state": "accepted", "filled": "0", "venue_order_id": "V-1"})
        row = self.engine.journal.query_one("SELECT state, venue_order_id FROM intents WHERE client_order_id = ?", ("O-ENTRY",))
        self.assertEqual(row, {"state": "unresolved", "venue_order_id": "V-1"})
        self.engine.ledger.resolve_intent("O-ENTRY", {"state": "cancelled", "venue_order_id": "V-OTHER"})
        row = self.engine.journal.query_one("SELECT state, venue_order_id FROM intents WHERE client_order_id = ?", ("O-ENTRY",))
        self.assertEqual(row, {"state": "unresolved", "venue_order_id": "V-1"})
        self.assertEqual(self.engine.instances.risk_for(instance).mode(BTC), "reduce_only")

    def test_unsent_new_operation_does_not_clear_preexisting_submit_uncertainty(self):
        prepared = self.prepare()
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=self.account):
            instance = self.command("instance.start", "unknown-start-" + "x" * 16,
                                    prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]
        self.entry_order(instance)
        self.engine.ledger.intent_event("O-ENTRY", "unresolved")
        self.engine.ledger.intent_event("O-ENTRY", "unresolved", pending_operation="cancel:new")
        self.engine.ledger.intent_event("O-ENTRY", "accepted", operation_not_sent="cancel:new")
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM intents WHERE client_order_id = ?", ("O-ENTRY",))["state"], "unresolved")

    def test_unresolved_risk_refresh_cannot_overwrite_concurrent_pending_event(self):
        import threading
        from algorover.trading_engine.store.journal import Tx
        from test_trading_engine import BTC

        prepared = self.prepare()
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=self.account):
            instance = self.command("instance.start", "race-start-" + "x" * 16,
                                    prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]
        self.entry_order(instance)
        read_started, release = threading.Event(), threading.Event()
        original = Tx.all
        failures = []

        def delayed_read(tx, sql, parameters=()):
            rows = original(tx, sql, parameters)
            if threading.current_thread().name == "risk-refresh-test" and "state = 'unresolved'" in sql:
                read_started.set()
                if not release.wait(2):
                    raise AssertionError("测试未释放并发刷新")
            return rows

        def run(action):
            try:
                action()
            except Exception as error:
                failures.append(error)

        with patch.object(Tx, "all", delayed_read):
            first = threading.Thread(name="risk-refresh-test", target=run, args=(self.engine._refresh_unresolved_risk,))
            first.start()
            self.assertTrue(read_started.wait(2))
            second = threading.Thread(target=run, args=(lambda: self.engine.ledger.intent_event("O-ENTRY", "unresolved", pending_operation="cancel:race"),))
            second.start()
            release.set()
            first.join(2)
            second.join(2)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM intents WHERE client_order_id = ?", ("O-ENTRY",))["state"], "unresolved")
        self.assertEqual(self.engine.instances.risk_for(instance).mode(BTC), "reduce_only")

    def test_submit_timeout_and_failed_identity_lookup_keep_opening_blocked(self):
        from datetime import datetime, timedelta, timezone
        from algorover.trading_engine.errors import NodeUnavailable
        from test_trading_engine import BTC

        prepared = self.prepare()
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=self.account):
            instance = self.command("instance.start", "timeout-start-" + "x" * 16,
                                    prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]
        self.settle()
        self.entry_order(instance)
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET state = 'submitting', updated_at = '2020-01-01T00:00:00Z' WHERE client_order_id = ?", ("O-ENTRY",))
        original_refresh = self.engine._refresh_unresolved_risk_tx
        observed = []
        def checked_refresh(tx):
            observed.append(tx.one("SELECT state FROM intents WHERE client_order_id = ?", ("O-ENTRY",))["state"])
            original_refresh(tx)
        with patch.object(self.engine, "_refresh_unresolved_risk_tx", side_effect=checked_refresh):
            self.engine._expire_submissions()
        self.assertEqual(observed, ["unresolved"])
        self.assertEqual(self.engine.instances.risk_for(instance).mode(BTC), "reduce_only")
        with patch.object(self.engine.node, "query_order", side_effect=NodeUnavailable("identity unavailable")):
            for _ in range(3):
                with self.assertRaises(NodeUnavailable):
                    self.engine.reconciler.reconcile_cycle()
        self.assertEqual(self.engine.journal.query_one("SELECT state, absent_cycles FROM intents WHERE client_order_id = ?", ("O-ENTRY",)),
                         {"state": "unresolved", "absent_cycles": 0})
        # A query returning None may also mean the client ID cannot be mapped; it is not evidence of a rejection.
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with patch.object(self.engine.node, "query_order", return_value=None):
            for minutes in range(4):
                self.engine.clock = lambda minutes=minutes: start + timedelta(minutes=minutes)
                self.engine.reconciler.reconcile_cycle()
        self.assertEqual(self.engine.journal.query_one("SELECT state, absent_cycles FROM intents WHERE client_order_id = ?", ("O-ENTRY",)),
                         {"state": "unresolved", "absent_cycles": 0})
        self.assertEqual(self.engine.instances.risk_for(instance).mode(BTC), "reduce_only")

    def test_later_order_query_failure_cannot_clear_unresolved_risk(self):
        from algorover.trading_engine.errors import NodeUnavailable
        from test_trading_engine import BTC

        prepared = self.prepare()
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=self.account):
            instance = self.command("instance.start", "multi-start-" + "x" * 16,
                                    prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]
        self.settle()
        self.entry_order(instance, "O-FIRST")
        self.entry_order(instance, "O-SECOND")
        self.engine.ledger.intent_event("O-FIRST", "unresolved")
        self.engine.ledger.intent_event("O-SECOND", "unresolved")
        def query(client_order_id, _instrument):
            if client_order_id == "O-FIRST":
                return {"state": "cancelled", "filled": "0"}
            raise NodeUnavailable("identity unavailable")
        with patch.object(self.engine.node, "query_order", side_effect=query):
            with self.assertRaises(NodeUnavailable):
                self.engine.reconciler.reconcile_cycle()
        rows = self.engine.journal.query_all("SELECT client_order_id, state FROM intents ORDER BY client_order_id")
        self.assertEqual(rows, [{"client_order_id": "O-FIRST", "state": "cancelled"},
                                {"client_order_id": "O-SECOND", "state": "unresolved"}])
        self.assertEqual(self.engine.instances.risk_for(instance).mode(BTC), "reduce_only")

    def test_confirmation_freezes_only_public_identity(self):
        prepared = self.prepare()
        shown = self.engine.handle_request("prepared.get", {"prepared_ref": prepared["prepared_ref"]}, None)["prepared"]
        self.assertEqual(shown["summary"]["dydx_account"], self.account)
        row = self.engine.journal.query_one("SELECT spec FROM prepared WHERE prepared_ref = ?", (prepared["prepared_ref"],))
        self.assertEqual(row["spec"]["dydx_account"], self.account)
        self.assertEqual(self.account["wallet_address"], self.account["signer_address"])
        self.assertNotIn(KEY_A, str(row))
        self.assertNotIn(KEY_A, str(shown))

    def test_start_rejects_changed_wallet_or_subaccount(self):
        for n, changed in enumerate((dydx_public_identity(own_wallet(KEY_B), "demo"),
                                     {**self.account, "subaccount": 1})):
            prepared = self.prepare("prepare-" + str(n) * 18)
            with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=changed):
                with self.assertRaises(ProtocolError) as caught:
                    self.command("instance.start", "start-" + str(n) * 18, prepared_ref=prepared["prepared_ref"])
            self.assertEqual(caught.exception.code, "venue_account_mismatch")
            row = self.engine.journal.query_one("SELECT consumed_by FROM prepared WHERE prepared_ref = ?", (prepared["prepared_ref"],))
            self.assertIsNone(row["consumed_by"])

    def test_old_prepared_without_frozen_account_fails_closed(self):
        prepared = self.prepare()
        with self.engine.journal.transaction() as tx:
            row = tx.one("SELECT spec FROM prepared WHERE prepared_ref = ?", (prepared["prepared_ref"],))
            row["spec"].pop("dydx_account")
            tx.update("prepared", "prepared_ref", prepared["prepared_ref"], {"spec": row["spec"]})
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=self.account):
            with self.assertRaises(ProtocolError) as caught:
                self.command("instance.start", "old-start-" + "x" * 16, prepared_ref=prepared["prepared_ref"])
        self.assertEqual(caught.exception.code, "venue_account_mismatch")

    def test_changed_delegated_signer_is_rejected_before_start_and_node_build(self):
        # Switching the delegated signing key under the same main wallet and subaccount cannot reuse the original confirmation.
        master = self.account["wallet_address"]
        self.account = dydx_public_identity({"private_key": KEY_B, "wallet_address": master}, "demo")
        changed_credentials = {"private_key": KEY_C, "wallet_address": master, "subaccount": 0}
        changed = dydx_public_identity(changed_credentials, "demo")
        self.assertEqual((changed["wallet_address"], changed["subaccount"]), (master, 0))
        self.assertNotEqual(self.account["signer_address"], master)
        self.assertNotEqual(changed["signer_address"], self.account["signer_address"])
        prepared = self.prepare()
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=changed):
            with self.assertRaises(ProtocolError) as caught:
                self.command("instance.start", "signer-start-" + "x" * 16, prepared_ref=prepared["prepared_ref"])
        self.assertEqual(caught.exception.code, "venue_account_mismatch")
        row = self.engine.journal.query_one("SELECT consumed_by FROM prepared WHERE prepared_ref = ?", (prepared["prepared_ref"],))
        self.assertIsNone(row["consumed_by"])
        with self.assertRaises(ProtocolError) as caught:
            checked_dydx_credentials(changed_credentials, "demo", [self.account])
        self.assertEqual(caught.exception.code, "venue_account_mismatch")

    def test_old_prepared_without_signer_fails_closed(self):
        prepared = self.prepare()
        with self.engine.journal.transaction() as tx:
            row = tx.one("SELECT spec FROM prepared WHERE prepared_ref = ?", (prepared["prepared_ref"],))
            row["spec"]["dydx_account"].pop("signer_address")
            tx.update("prepared", "prepared_ref", prepared["prepared_ref"], {"spec": row["spec"]})
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=self.account):
            with self.assertRaises(ProtocolError) as caught:
                self.command("instance.start", "old-signer-" + "x" * 16, prepared_ref=prepared["prepared_ref"])
        self.assertEqual(caught.exception.code, "venue_account_mismatch")
        with self.assertRaises(ProtocolError):
            checked_dydx_credentials(own_wallet(KEY_A), "demo", [row["spec"]["dydx_account"]])

    def test_start_with_same_account_creates_instance(self):
        prepared = self.prepare()
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=self.account):
            instance = self.command("instance.start", "same-start-" + "x" * 16,
                                    prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]
        self.assertEqual(self.instance(instance)["spec"]["dydx_account"], self.account)

    def test_missing_or_invalid_credentials_are_rejected(self):
        with patch("algorover.venues.account_environment.load_venue_environment"), patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ProtocolError) as caught:
                current_dydx_identity("demo")
            self.assertEqual(caught.exception.code, "credentials_missing")
        for credentials in ({"private_key": "invalid"}, {"private_key": KEY_A}):
            with self.subTest(credentials=list(credentials)), self.assertRaises(ProtocolError) as caught:
                checked_dydx_credentials(credentials, "demo", [self.account])
            self.assertEqual(caught.exception.code, "credentials_missing")

    def test_node_checks_actual_credentials_after_start_and_rejects_old_instances(self):
        record = {"venues": [{"account_type": "MARGIN"}], "markets": []}
        spec = {"record": record, "dydx_account": self.account}
        journal = SimpleNamespace(query_all=lambda *_: [{"spec": spec}], query_one=lambda *_: {"spec": spec})
        engine = SimpleNamespace(config=SimpleNamespace(venue="DYDX", mode="demo"), journal=journal)
        def build(**kwargs):
            return checked_dydx_credentials(own_wallet(KEY_B), "demo", kwargs["expected_accounts"])
        with patch("algorover.venues.account_environment.load_venue_environment"), \
                patch("algorover.venues.node_blueprint.build_blueprint", side_effect=build):
            factory = default_blueprint_factory(engine)
            with self.assertRaises(ProtocolError) as caught:
                factory([], ())
        self.assertEqual(caught.exception.code, "venue_account_mismatch")
        # On the first reconciliation without a strategy, other instances waiting to run and old records
        # without identity must not be ignored.
        journal.query_all = lambda *_: [{"spec": spec}, {"spec": {"record": record}}]
        def build_old(**kwargs):
            return checked_dydx_credentials(own_wallet(KEY_A), "demo", kwargs["expected_accounts"])
        with patch("algorover.venues.account_environment.load_venue_environment"), \
                patch("algorover.venues.node_blueprint.build_blueprint", side_effect=build_old):
            with self.assertRaises(ProtocolError) as caught:
                default_blueprint_factory(engine)([], ())
        self.assertEqual(caught.exception.code, "venue_account_mismatch")
        self.assertEqual(checked_dydx_credentials(own_wallet(KEY_A), "demo", [self.account])["private_key"], KEY_A)

    def test_node_build_maps_identity_error_to_terminal_startup_reason(self):
        engine = SimpleNamespace(node_phase=lambda *_: None, node_instruments=lambda: (), phase_reason=None,
                                 phase_parameters=None, config=SimpleNamespace(venue="DYDX", mode="demo"))
        def build(*_):
            return checked_dydx_credentials(own_wallet(KEY_B), "demo", [self.account])
        session = NodeSession(SimpleNamespace(_blueprint_factory=build), engine)
        with patch("algorover.trading_engine.node.session_common.clear_adapter_caches"):
            with self.assertRaises(ProtocolError):
                session.build._build(None)
        self.assertEqual(session._end_reason, "dydx_account_identity_mismatch")

    def test_mismatch_stops_retry_and_preserves_existing_exposure_and_order(self):
        prepared = self.prepare()
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=self.account):
            instance = self.command("instance.start", "prior-start-" + "x" * 16,
                                    prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]
        self.settle()
        self.own(instance)
        self.entry_order(instance)
        self.node_options["startup_failure"] = "dydx_account_identity_mismatch"
        self.engine = self.make_engine(venue="DYDX", key="ta_" + "2" * 32)
        builds = len(self.nodes)
        self.settle(8)
        self.assertEqual(len(self.nodes) - builds, 1)
        self.assertEqual((self.engine.phase, self.engine.phase_reason), ("failed", "dydx_account_identity_mismatch"))
        row = self.instance(instance)
        self.assertEqual((row["actual"], row["actual_reason"]), ("failed", "dydx_account_identity_mismatch"))
        self.assertEqual(self.engine.journal.query_one("SELECT position_qty FROM exposures WHERE instance_id = ?", (instance,))["position_qty"], "0.5")
        self.assertEqual(self.engine.journal.query_one("SELECT state FROM intents WHERE instance_id = ?", (instance,))["state"], "accepted")
        self.assertIsNone(self.engine.journal.query_one("SELECT value FROM meta WHERE key = 'rebind_requested'"))
        segment = self.engine.journal.query_one("SELECT ended_at, end_reason FROM instance_segments WHERE instance_id = ?", (instance,))
        self.assertIsNotNone(segment["ended_at"])
        self.assertEqual(segment["end_reason"], "dydx_account_identity_mismatch")
        self.assertIsNone(self.engine.node)
        actions = self.engine.handle_request("state.snapshot", {}, None)["engine"]["actions"]
        self.assertNotIn("archive_and_rebind", [action["action"] for action in actions])
        # After the credentials are corrected, the engine restarts and the user retries; the original ownership is kept.
        self.node_options["startup_failure"] = None
        self.engine = self.make_engine(venue="DYDX", key="ta_" + "2" * 32)
        # A resume also needs identity verification; use a fixed test identity to avoid depending on this machine's credentials.
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=self.account) as identity:
            self.command("instance.set_desired", "retry-" + "x" * 16, instance_id=instance, desired="running")
            identity.assert_called_once_with("demo")
        self.settle(8)
        self.assertEqual(self.instance(instance)["actual"], "running")
        self.assertEqual(self.engine.journal.query_one("SELECT instance_id FROM exposures WHERE instrument_id = ?", ("BTCUSDT-PERP.BINANCE",))["instance_id"], instance)

    def test_mismatch_preserves_an_in_progress_flatten(self):
        prepared = self.prepare()
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=self.account):
            instance = self.command("instance.start", "flatten-start-" + "x" * 16,
                                    prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]
        self.settle()
        self.own(instance)
        self.engine._stop_node()
        self.node_options["startup_failure"] = "dydx_account_identity_mismatch"
        self.command("instance.set_desired", "flatten-" + "x" * 16, instance_id=instance,
                     desired="stopped", stop_policy="flatten")
        self.settle(8)
        row = self.instance(instance)
        self.assertEqual((row["actual"], row["desired"]), ("flattening", "stopped"))
        self.assertEqual(self.engine.phase, "failed")
        self.assertEqual(str(self.venue.positions["BTCUSDT-PERP.BINANCE"]), "0.5")
        operation = self.engine.journal.query_one("SELECT kind, state FROM operations WHERE instance_id = ?", (instance,))
        self.assertEqual(operation["kind"], "stop_flatten")
        self.assertIn(operation["state"], ("active", "waiting"))
        segment = self.engine.journal.query_one("SELECT ended_at, end_reason FROM instance_segments WHERE instance_id = ?", (instance,))
        self.assertIsNotNone(segment["ended_at"])
        self.assertEqual(segment["end_reason"], "dydx_account_identity_mismatch")

    def test_retry_alone_does_not_restart_the_failed_engine(self):
        prepared = self.prepare()
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=self.account):
            instance = self.command("instance.start", "failed-start-" + "x" * 16,
                                    prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]
        self.node_options["startup_failure"] = "dydx_account_identity_mismatch"
        self.settle(8)
        builds = len(self.nodes)
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=self.account) as identity:
            self.command("instance.set_desired", "early-retry-" + "x" * 16, instance_id=instance, desired="running")
            identity.assert_called_once_with("demo")
        self.settle(8)
        self.assertEqual(self.instance(instance)["actual"], "pending")
        self.assertEqual(self.engine.phase, "failed")
        self.assertEqual(len(self.nodes), builds)
