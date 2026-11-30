"""Offline regression tests for the Aster Live account identity, credential form and engine recovery gate."""

import asyncio
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from algorover.venues.aster import account as aster_account
from algorover.venues.aster import credentials as aster_credentials
from algorover.venues import credential_check
from algorover.venues.environment import credential_requirements
from algorover.venues.node_blueprint import build_blueprint, venue_account_id
from algorover.venues.aster.node_config import require_aster_identity
from algorover.venues.adapters import resolve_adapter
from algorover.trading_engine.prepare import execution_plan
from algorover.venues.capabilities import venue_gaps
from algorover_core.trading.protocol import ProtocolError
from test_trading_engine import EngineFixture
from algorover.trading_engine.venue_specific.aster import node as aster_node


ADDRESS, KEY = "0x" + "1" * 40, "0x" + "2" * 64


class AsterIdentityTests(unittest.TestCase):
    def test_opening_health_uses_exchange_time_and_consumed_candle_watermark(self):
        from algorover.trading_engine.node.node_host import NodeSession
        session = NodeSession.__new__(NodeSession)
        now = 1_800_000_000_000_000_000
        latest = now // 60_000_000_000 * 60_000_000_000
        quote = SimpleNamespace(ts_event=now - 1_000_000_000)
        bar = SimpleNamespace(ts_event=latest - 60_000_000_000)
        client = SimpleNamespace(is_connected=True, opening_health_ok=lambda: True)
        kernel = SimpleNamespace(clock=SimpleNamespace(timestamp_ns=lambda: now),
            cache=SimpleNamespace(quote_tick=lambda _: quote, bar=lambda _: bar),
            data_engine=SimpleNamespace(_clients={"ASTER": client}), exec_engine=SimpleNamespace(_clients={"ASTER": client}))
        session.node, session._state = SimpleNamespace(kernel=kernel), "running"
        session.blueprint = SimpleNamespace(instruments=("BTCUSDT-PERP.ASTER",), data_clients={"ASTER": SimpleNamespace(
            required_bar_types=("BTCUSDT-PERP.ASTER-1-MINUTE-LAST-EXTERNAL",))})
        self.assertFalse(aster_node.opening_health(session))
        bar.ts_event = latest
        self.assertTrue(aster_node.opening_health(session))
        quote.ts_event = now - 31_000_000_000
        self.assertFalse(aster_node.opening_health(session))

    def test_identity_is_main_account_not_agent_key(self):
        first = venue_account_id({"account_address": ADDRESS, "private_key": KEY}, "ASTER", "live")
        self.assertEqual(len(first), 64)
        self.assertEqual(first, venue_account_id({"account_address": ADDRESS.upper().replace("0X", "0x"),
                                                "private_key": "0x" + "3" * 64}, "ASTER", "live"))
        self.assertNotEqual(first, venue_account_id({"account_address": "0x" + "4" * 40}, "ASTER", "live"))

    def test_form_fields_are_mode_scoped_and_secrets_are_not_in_data_config(self):
        fields = credential_requirements(resolve_adapter("ASTER"), "live")
        self.assertEqual([r["field"] for r in fields], ["account_address", "private_key"])
        self.assertEqual(fields[0]["environment_variable"], "ASTER_LIVE_ACCOUNT_ADDRESS")
        self.assertEqual(credential_requirements(resolve_adapter("ASTER"), "demo"), [])
        with patch.dict(os.environ, {"ASTER_LIVE_ACCOUNT_ADDRESS": ADDRESS, "ASTER_LIVE_PRIVATE_KEY": KEY}):
            blueprint = build_blueprint(venue="ASTER", mode="live", venue_record={"account_type": "MARGIN", "oms_type": "NETTING",
                "adapter_options": {"account_address": "bad", "private_key": "bad", "futures_leverages": {"BTCUSDT": 100}}},
                markets=[{"instrument_id": "BTCUSDT-PERP.ASTER", "leverage": 2,
                          "bar_type": "BTCUSDT-PERP.ASTER-2-MINUTE-LAST-EXTERNAL"}])
            self.assertFalse(hasattr(blueprint.data_clients["ASTER"], "private_key"))
            self.assertEqual(blueprint.exec_clients["ASTER"].private_key, KEY)
            self.assertIsNone(blueprint.exec_clients["ASTER"].futures_leverages)
            self.assertEqual(tuple(blueprint.data_clients["ASTER"].required_bar_types), ("BTCUSDT-PERP.ASTER-1-MINUTE-LAST-EXTERNAL",))
            internal = build_blueprint(venue="ASTER", mode="live", venue_record={"account_type": "MARGIN"},
                markets=[{"instrument_id": "BTCUSDT-PERP.ASTER", "bar_type": "BTCUSDT-PERP.ASTER-1-MINUTE-LAST-INTERNAL"}])
            self.assertEqual(tuple(internal.data_clients["ASTER"].required_bar_types), ())
            with self.assertRaises(ProtocolError):
                build_blueprint(venue="ASTER", mode="live", venue_record={"account_type": "MARGIN"}, markets=[],
                                expected_accounts=["another-account"])
            with self.assertRaises(ProtocolError):
                build_blueprint(venue="ASTER", mode="demo", venue_record={"account_type": "MARGIN"}, markets=[])

    def test_connect_leaves_the_exchange_leverage_unchanged(self):
        from nautilus_trader.adapters.aster import execution

        with patch.dict(os.environ, {"ASTER_LIVE_ACCOUNT_ADDRESS": ADDRESS, "ASTER_LIVE_PRIVATE_KEY": KEY}):
            blueprint = build_blueprint(
                venue="ASTER", mode="live",
                venue_record={"account_type": "MARGIN", "default_leverage": 5},
                markets=[{"instrument_id": "ETHUSDT-PERP.ASTER", "leverage": 5}],
            )
        account = SimpleNamespace(set_leverage=Mock())
        client = SimpleNamespace(
            account_id="ASTER-test",
            _config=blueprint.exec_clients["ASTER"],
            _http=SimpleNamespace(request=AsyncMock(side_effect=execution.AsterError("-4028"))),
            _provider=SimpleNamespace(initialize=AsyncMock()),
            _verify_mode=AsyncMock(),
            _ws=SimpleNamespace(connect=AsyncMock()),
            _await_account_registered=AsyncMock(),
            _cache=SimpleNamespace(account=lambda _: account),
            _maintain=lambda: None,
            create_task=lambda _: None,
        )
        client._verify_leverages = execution.AsterExecutionClient._verify_leverages.__get__(client)
        with patch.object(execution, "verify_agent", new_callable=AsyncMock):
            asyncio.run(execution.AsterExecutionClient._connect(client))
        client._http.request.assert_not_awaited()
        account.set_leverage.assert_not_called()
        client._ws.connect.assert_awaited_once()

    def test_aster_and_okx_execution_plans_both_use_account_leverage(self):
        cases = (("ASTER", "ETHUSDT-PERP.ASTER"), ("OKX", "ETH-USDT-SWAP.OKX"))
        for venue, instrument in cases:
            with self.subTest(venue=venue):
                record = {
                    "venues": [{"account_type": "MARGIN", "oms_type": "NETTING", "default_leverage": 5}],
                    "markets": [{"instrument_id": instrument}],
                    "strategy": {"parameters": {"leverage": 2}},
                }
                plan = execution_plan(venue, "live", record, {"resume": "none", "adopt_external_position": False},
                                      "exchange_account_total_at_start_v1")
                self.assertEqual(plan["instruments"], [{
                    "instrument_id": instrument, "bar_types": [], "leverage": 5.0, "leverage_control": "venue_account",
                }])
                self.assertIn({"code": "leverage_venue_account", "parameters": {"venue": venue}}, plan["notices"])

    def test_complex_strategies_are_refused_before_execution(self):
        record = {"venues": [{"account_type": "MARGIN", "oms_type": "HEDGING"}],
                  "markets": [{"instrument_id": "BTCUSDT-PERP.ASTER", "bar_type": "BTCUSDT-PERP.ASTER-1-MINUTE-LAST-EXTERNAL"}]}
        self.assertTrue(venue_gaps("ASTER", "live", record, required_order_types=("STOP_MARKET",), required_operations=("modify", "order_list")))


class AsterBindingTests(EngineFixture):
    def test_prepare_freezes_the_current_main_account(self):
        engine = self.make_engine(venue="ASTER", key="ta_" + "2" * 32)
        with patch.object(engine.preparer, "prepare", return_value={"summary": {}}), patch(
                "algorover.venues.aster.node_config.current_aster_identity", return_value="a" * 64):
            spec = engine.commands._prepare_spec({"mode": engine.config.mode, "venue": "ASTER"})
        self.assertEqual(spec["aster_account_id"], "a" * 64)
        with self.assertRaises(ProtocolError): require_aster_identity([spec["aster_account_id"]], "b" * 64)
        with self.assertRaises(ProtocolError): require_aster_identity([None], "a" * 64)

    def _aster_fill(self):
        engine = self.make_engine(venue="ASTER", key="ta_" + "2" * 32)
        engine.ledger.register_intent({"client_order_id": "a-1", "instance_id": None,
            "instrument_id": "BTCUSDT-PERP.ASTER", "side": "BUY", "order_type": "MARKET", "quantity": "0.002",
            "price": None, "reduce_only": False, "origin": "platform"})
        engine.ledger.intent_event("a-1", "submitting")
        fill = {"venue": "ASTER", "trade_id": "BTCUSDT:7", "client_order_id": "a-1", "venue_order_id": "BTCUSDT:42",
            "instance_id": None, "instrument_id": "BTCUSDT-PERP.ASTER", "side": "BUY", "quantity": "0.001",
            "price": "10000", "commission": "-0.001 USDT", "liquidity_side": "MAKER",
            "order_type": "MARKET", "ts_event": "2026-11-14T00:00:00Z"}
        return engine, fill

    def test_fill_and_intent_quantity_commit_once_and_conflict_refuses(self):
        from algorover.trading_engine.store.journal import JournalUnavailable
        engine, fill = self._aster_fill()
        self.assertTrue(engine.ledger.fill_recorded(fill))
        self.assertFalse(engine.ledger.fill_recorded(fill))
        intent = engine.journal.query_one("SELECT * FROM intents WHERE client_order_id='a-1'")
        self.assertEqual((intent["state"], intent["filled_quantity"]), ("partially_filled", "0.001"))
        with self.assertRaises(JournalUnavailable): engine.ledger.fill_recorded({**fill, "quantity": "0.002"})
        self.assertEqual(len(engine.journal.query_all("SELECT * FROM fills")), 1)
        self.assertEqual(engine.ledger.backfill_venue_fills([{**fill, "trade_id": "BTCUSDT:8"}]), 1)
        intent = engine.journal.query_one("SELECT * FROM intents WHERE client_order_id='a-1'")
        self.assertEqual((intent["state"], intent["filled_quantity"]), ("filled", "0.002"))

    def test_journal_failure_rolls_back_fill_and_cumulative_together(self):
        engine, fill = self._aster_fill()
        with patch.object(engine.ledger, "_apply_intent_state", side_effect=RuntimeError("offline crash")):
            with self.assertRaises(RuntimeError): engine.ledger.fill_recorded(fill)
        self.assertEqual(engine.journal.query_all("SELECT * FROM fills"), [])
        self.assertEqual(engine.journal.query_one("SELECT * FROM intents WHERE client_order_id='a-1'")["filled_quantity"], "0")

    def test_late_partial_fill_keeps_the_cancelled_order_terminal(self):
        engine, fill = self._aster_fill()
        engine.ledger.intent_event("a-1", "accepted")
        engine.ledger.intent_event("a-1", "cancelled")
        # The cancelled terminal state arrives first; a late real partial fill must still be booked but must not reopen the order.
        engine.ledger.fill_recorded(fill)
        engine.ledger.fill_recorded(fill)
        row = engine.journal.query_one("SELECT * FROM intents WHERE client_order_id='a-1'")
        self.assertEqual((row["state"], row["filled_quantity"]), ("cancelled", "0.001"))
        self.assertEqual(len(engine.journal.query_all("SELECT * FROM fills")), 1)
        engine.ledger.fill_recorded({**fill, "trade_id": "BTCUSDT:8"})
        row = engine.journal.query_one("SELECT * FROM intents WHERE client_order_id='a-1'")
        self.assertEqual((row["state"], row["filled_quantity"]), ("filled", "0.002"))

    def test_binding_needs_healthy_baseline_and_never_rebinds(self):
        engine = self.make_engine(venue="ASTER", key="ta_" + "2" * 32)
        fingerprint = venue_account_id({"account_address": ADDRESS}, "ASTER", "live")
        self.assertFalse(engine.bind_venue_account(fingerprint))
        self.assertTrue(engine.bind_venue_account(fingerprint, verified_snapshot=True))
        self.assertTrue(engine.bind_venue_account(fingerprint, verified_snapshot=True))
        self.assertFalse(engine.bind_venue_account("a" * 64, verified_snapshot=True))
        self.assertNotIn("archive_and_rebind", [item["action"] for item in engine.engine_view()["actions"]])
        self.assertEqual(engine.journal.query_one("SELECT value FROM meta WHERE key='venue_account_id'")["value"], fingerprint)
        self.assertIsNone(engine.journal.query_one("SELECT value FROM meta WHERE key='rebind_requested'"))

    def test_legacy_short_identity_is_not_automatically_overwritten(self):
        engine = self.make_engine(venue="ASTER", key="ta_" + "2" * 32)
        with engine.journal.transaction() as tx:
            tx.set_meta("venue_account_id", "legacy")
        self.assertFalse(engine.bind_venue_account("a" * 64, verified_snapshot=True))

    def test_an_unbound_journal_with_trade_footprints_cannot_become_a_new_baseline(self):
        engine, _ = self._aster_fill()
        self.assertFalse(engine.bind_venue_account("a" * 64, verified_snapshot=True))
        self.assertIsNone(engine.journal.query_one("SELECT value FROM meta WHERE key='venue_account_id'"))


class AsterCredentialTests(unittest.IsolatedAsyncioTestCase):
    async def test_joint_margin_view_reaches_credentials_starting_capital_and_live_snapshot(self):
        from algorover.venues.account_readers import read_account_snapshot
        from algorover.trading_engine.starting_capital import read_starting_capital
        signer = "0x" + "3" * 40
        payload = {"canTrade": True, "totalWalletBalance": "10", "totalMarginBalance": "620",
                   "totalUnrealizedProfit": "20", "availableBalance": "590",
                   "totalInitialMargin": "30", "totalMaintMargin": "5",
                   "assets": [{"asset": "USDT", "walletBalance": "10"}, {"asset": "BTC", "walletBalance": "0.01"}]}

        async def request(method, path, **kwargs):
            self.assertEqual(method, "GET")  # The local fake allows no account configuration or trading writes.
            return {"/fapi/v3/multiAssetsMargin": {"multiAssetsMargin": True},
                    "/fapi/v3/accountWithJoinMargin": payload,
                    "/fapi/v3/positionSide/dual": {"dualSidePosition": False},
                    "/fapi/v3/agent": [{"agentAddress": signer, "canRead": True, "canPerpTrade": True,
                                        "expired": 4_000_000_000_000}]}[path]

        http = SimpleNamespace(request=AsyncMock(side_effect=request), signer=signer)
        config = SimpleNamespace()
        with patch.object(aster_account, "client", return_value=http), patch.object(
                credential_check, "_exec_config", return_value=config), patch.object(aster_credentials, "websocket_check", AsyncMock()):
            checked = await credential_check._check("ASTER", "live")
            capital = await read_starting_capital("ASTER", "live", config, "USDT")
            snapshot = await read_account_snapshot("ASTER", SimpleNamespace(_http=http))
        self.assertEqual(checked["result"], "ok")
        self.assertEqual(checked["balances"], [{"currency": "USDT", "total": "620"}])
        self.assertEqual(capital, 620)
        self.assertEqual((snapshot[0]["total"], snapshot[0]["free"], snapshot[0]["margin_used"]), ("620", "590", "30"))
        self.assertTrue(all(call.args[1] != "/fapi/v3/account" for call in http.request.call_args_list))

    async def test_check_reads_account_agent_and_private_stream_without_trading(self):
        config = SimpleNamespace()
        rows = [{"currency": "USDT", "total": "10", "free": "10"}]
        with patch.object(credential_check, "_exec_config", return_value=config), patch(
                "algorover.venues.account_readers.read_initial_balances", AsyncMock(return_value=rows)), patch.object(aster_credentials, "permission_check", AsyncMock(return_value=True)), patch.object(aster_credentials, "websocket_check", AsyncMock()):
            result = await credential_check._check("ASTER", "live")
        self.assertEqual(result["result"], "ok")
        self.assertEqual([r["step"] for r in result["steps"]], ["fields", "rest", "permissions", "websocket"])

    async def test_balances_preserve_equity_and_free_and_deposit_error_is_visible(self):
        payload = {"totalMarginBalance": "12", "totalUnrealizedProfit": "2", "availableBalance": "10",
                   "totalInitialMargin": "2", "totalMaintMargin": "0.5"}
        http = SimpleNamespace(request=AsyncMock(side_effect=[{"multiAssetsMargin": True}, payload]))
        rows = await aster_account.balances(http)
        self.assertEqual((rows[0]["total"], rows[0]["free"], rows[0]["margin_used"]), ("12", "10", "2"))
        from nautilus_trader.adapters.aster.http import AsterError
        self.assertEqual(credential_check.classify("ASTER", AsterError("-5050")).code, "account_empty")
        http.request.side_effect = [{"multiAssetsMargin": True}, {**payload, "canTrade": False}]
        with self.assertRaises(AsterError) as disabled:
            await aster_account.balances(http)
        self.assertEqual(disabled.exception.venue_code, "permission_missing")

    async def test_reported_initial_margin_is_independent_of_equity_minus_available(self):
        from algorover.venues.account_readers import read_account_snapshot, read_initial_balances
        payload = {"totalMarginBalance": "4.540514114448239", "totalUnrealizedProfit": "0",
                   "availableBalance": "4.54235400", "totalInitialMargin": "0", "totalMaintMargin": "0"}
        for multi_asset in (False, True):
            for margin in ("0", "1.25"):
                with self.subTest(multi_asset=multi_asset, margin=margin):
                    http = SimpleNamespace(request=AsyncMock(side_effect=
                        [{"multiAssetsMargin": multi_asset}, {**payload, "totalInitialMargin": margin}] * 2))
                    observed = await read_account_snapshot("ASTER", SimpleNamespace(_http=http))
                    with patch.object(aster_account, "client", return_value=http):
                        initial = await read_initial_balances("ASTER", SimpleNamespace(), "live", "USDT",
                                                              timeout_seconds=10)
                    self.assertEqual(initial, observed)
                    self.assertEqual(observed[0]["margin_used"], margin)
                    self.assertEqual((observed[0]["total"], observed[0]["free"]),
                                     (payload["totalMarginBalance"], payload["availableBalance"]))
                    endpoint = "/fapi/v3/accountWithJoinMargin" if multi_asset else "/fapi/v3/account"
                    self.assertEqual(http.request.call_args_list[1].args[1], endpoint)

    async def test_multi_asset_permissions_allow_margin_mode_and_keep_agent_and_position_guards(self):
        from nautilus_trader.adapters.aster.http import AsterError
        config = SimpleNamespace()
        for mode in (True, False):
            http = SimpleNamespace(request=AsyncMock(side_effect=[{"dualSidePosition": False}, {"multiAssetsMargin": mode}]))
            with patch.object(aster_account, "client", return_value=http), patch(
                    "nautilus_trader.adapters.aster.execution.verify_agent", AsyncMock()) as agent:
                self.assertTrue(await aster_credentials.permission_check(config))
                agent.assert_awaited_once_with(http)
            self.assertTrue(all(call.args[0] == "GET" for call in http.request.call_args_list))
        http.request.side_effect = [{"dualSidePosition": True}]
        with patch.object(aster_account, "client", return_value=http), patch(
                "nautilus_trader.adapters.aster.execution.verify_agent", AsyncMock()):
            with self.assertRaises(AsterError) as hedged:
                await aster_credentials.permission_check(config)
        self.assertEqual(hedged.exception.venue_code, "position_mode_unsupported")

    async def test_negative_pnl_and_no_free_margin_do_not_become_empty_equity(self):
        # The combined equity already includes the collateral value of other currencies; it must not fall
        # back to the USDT wallet amount or add unrealized P&L again.
        payload = {"totalWalletBalance": "10", "totalMarginBalance": "500", "totalUnrealizedProfit": "-20",
                   "availableBalance": "0", "totalInitialMargin": "500", "totalMaintMargin": "5"}
        http = SimpleNamespace(request=AsyncMock(side_effect=[{"multiAssetsMargin": True}, payload]))
        rows = await aster_account.balances(http)
        self.assertEqual((rows[0]["total"], rows[0]["free"], rows[0]["margin_used"], rows[0]["unrealized_pnl"]),
                         ("500", "0", "500", "-20"))
        from nautilus_trader.adapters.aster.http import AsterError
        self.assertEqual(credential_check.classify("ASTER", AsterError("invalid_account_response")).code, "venue_unavailable")


if __name__ == "__main__":
    unittest.main()
