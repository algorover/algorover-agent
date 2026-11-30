"""EP-397: keep-position resume regression with real strategy save/load, NodeSession and an isolated SQLite."""
from __future__ import annotations

import asyncio
import base64
import json
import copy
from dataclasses import replace
from decimal import Decimal
import importlib
from pathlib import Path
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.config import BacktestEngineConfig, LoggingConfig, StrategyConfig
from nautilus_trader.trading.strategy import Strategy
from nautilus_trader.model.data import BarType
from nautilus_trader.model.enums import OmsType, OrderSide
from nautilus_trader.model.identifiers import PositionId, TradeId, ClientOrderId, StrategyId
from nautilus_trader.model.position import Position
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs
from nautilus_trader.test_kit.stubs.execution import TestExecStubs

from algorover.trading_engine.app import netting_resume
from algorover.trading_engine.node import strategy_state
from algorover.trading_engine.node.node_host import NodeSession
from algorover.trading_engine.node.session_common import _Declared
from algorover.trading_engine.rules.reconcile import Snapshot
from test_trading_engine import EngineFixture, BTC


class NettingKeepTests(EngineFixture):
    def native(self, name, *, capital=10000):
        root = Path(__file__).resolve().parents[4] / "strategies"
        if not root.is_dir():
            self.skipTest("strategy source checkout is not available")
        with patch.object(sys, "path", [str(root), *sys.path]):
            module = importlib.import_module(f"strategies.{name}.strategy")
        cls, config_cls = ((module.NettingDcaTest, module.NettingDcaTestConfig) if name == "netting_dca_test"
                           else (module.NettingGridTest, module.NettingGridTestConfig))
        instrument = TestInstrumentProvider.btcusdt_perp_binance()
        values = CryptoPerpetual.to_dict(instrument)
        values.update(size_precision=4, size_increment="0.0001", min_quantity="0.0001")
        instrument = CryptoPerpetual.from_dict(values)
        native = BacktestEngine(config=BacktestEngineConfig(logging=LoggingConfig(bypass_logging=True)))
        self.addCleanup(native.dispose)
        strategy = cls(config_cls(instrument_id=instrument.id,
                                  bar_type=BarType.from_str(f"{instrument.id}-1-MINUTE-LAST-EXTERNAL"),
                                  oms_type="NETTING", initial_capital=capital, leverage=1,
                                  order_fraction=.01, max_equivalent_leverage=1))
        native.add_strategy(strategy)
        native.cache.add_instrument(instrument)
        return native, strategy, instrument

    def session(self, native, strategy, row):
        session = object.__new__(NodeSession)
        session.engine = self.engine
        session.node = NS(kernel=NS(cache=native.cache, trader=native.trader))
        session._declared = {row["instance_id"]: _Declared(row, strategy, NS(instance_id=row["instance_id"]), "stateful")}
        session._original_trader_start = lambda: None
        session._starting_capital = {}
        session._started = set()
        session._monitor_log_mark = None
        session.snapshots._snapshot = AsyncMock(return_value=Snapshot((), {BTC: "0.0058"}, frozenset(), True, (BTC,),
                                                            ({"currency": "USDT", "total": "10000"},)))
        return session

    def setup_checkpoint(self, name):
        instance_id = self.deploy()
        self.settle()
        native, strategy, instrument = self.native(name)
        with self.engine.journal.transaction() as tx:
            row = tx.one("SELECT * FROM instances WHERE instance_id = ?", (instance_id,))
            spec = copy.deepcopy(row["spec"])
            spec.update(strategy_slug=name.replace("_", "-"), resume="stateful", venue="BINANCE")
            tx.update("instances", "instance_id", instance_id, {"spec": spec})
        row = self.engine.journal.query_one("SELECT * FROM instances WHERE instance_id = ?", (instance_id,))
        strategy_state.set_context(strategy, resumed=False, segment_id="first", adopted_instruments=[],
                                   instance_id=instance_id, package_digest=row["package_digest"])
        strategy.start()
        strategy.model.position, strategy.model.cost = Decimal(".0058"), Decimal("73946.70")
        strategy.model.layers_filled = 3
        strategy.model.opened_at, strategy.model.next_decision = Decimal("100.123"), Decimal("220.456")
        strategy.model.peak_equity = Decimal("11000")
        strategy.model.fees, strategy.model.funding = Decimal(".01"), Decimal("-.002")
        strategy.model.cycle_funding = Decimal("-.002")
        model_module = importlib.import_module(f"strategies.{name}.model")
        strategy.model.frame = model_module.Frame(Decimal("120.001"), Decimal("73946.70"), Decimal("73946.70"), Decimal("10000"))
        strategy.model.orders = {1: model_module.OrderPlan(1, True, Decimal(".0058"), False, "ENTRY",
                                                         Decimal("428.89"), Decimal(".0058"), {"checkpoint-open"}, True)}
        strategy.model.sequence = 1
        strategy.model.funding_events = {"funding-1"}
        strategy.native_ids = {1: ClientOrderId("O-checkpoint")}
        strategy.model_ids = {"O-checkpoint": 1}
        strategy.last_bar_ts = 120000000000
        order = TestExecStubs.market_order(instrument=instrument, strategy_id=strategy.id,
                                          order_side=OrderSide.BUY, quantity=instrument.make_qty(.0058))
        fill = TestEventStubs.order_filled(order, instrument, trade_id=TradeId("checkpoint-open"),
                                         position_id=PositionId("keep-position"), last_px=instrument.make_price(73946.70),
                                         last_qty=instrument.make_qty(.0058))
        native.cache.add_position(Position(instrument, fill), OmsType.NETTING)
        self.own(instance_id, "0.0058")
        session = self.session(native, strategy, row)
        session.gateway = NS(suppress_strategy=lambda *_args: None)
        # The native stop hook runs as usual; the trading command boundary simulates being suppressed by the real Runtime Gateway.
        with patch.object(strategy, "cancel_all_orders"), patch.object(strategy, "close_all_positions"):
            self.assertTrue(asyncio.run(session.closing._stop_strategy(instance_id)))
        self.assertTrue(strategy.is_stopped)
        self.assertTrue(asyncio.run(session.closing._finalize_keep(instance_id)))
        saved = self.engine.load_strategy_state(instance_id, row["package_digest"])
        return row, fill, session, saved

    def test_real_stop_checkpoint_and_host_resume_preserve_both_models(self):
        for name in ("netting_dca_test", "netting_grid_test"):
            with self.subTest(strategy=name):
                row, fill, source, saved = self.setup_checkpoint(name)
                native, target, instrument = self.native(name)
                native.cache.add_position(Position(instrument, fill), OmsType.NETTING)
                session = self.session(native, target, row)
                asyncio.run(session.startup._start_trader({row["instance_id"]}, "10000"))
                self.assertTrue(target.is_running)
                self.assertEqual((target.model.position, target.model.cost, target.model.layers_filled),
                                 (Decimal(".0058"), Decimal("73946.70"), 3))
                self.assertEqual((target.model.fees, target.model.funding, target.model.opened_at,
                                  target.model.next_decision, target.model.peak_equity, target.last_bar_ts),
                                 (Decimal(".01"), Decimal("-.002"), Decimal("100.123"), Decimal("220.456"), Decimal("11000"), 120000000000))
                self.assertEqual(target.model.orders[1].fills, {"checkpoint-open"})
                self.assertEqual(target.model.funding_events, {"funding-1"})
                self.assertEqual(target.native_ids, {1: ClientOrderId("O-checkpoint")})
                self.assertEqual(target.model.sequence, 1)
                self.assertEqual(len(native.cache.orders()), 0)  # The resume itself submits no duplicate open or unexpected close.
                self.assertEqual(self.engine.load_strategy_state(row["instance_id"], row["package_digest"]),
                                 (netting_resume.KIND, b"{}"))  # The old checkpoint is revoked before running.

    def test_changed_wallet_ledger_identity_and_missing_state_are_rejected(self):
        row, fill, source, saved = self.setup_checkpoint("netting_dca_test")
        native, target, instrument = self.native("netting_dca_test")
        native.cache.add_position(Position(instrument, fill), OmsType.NETTING)
        session = self.session(native, target, row)
        snapshot = asyncio.run(session.snapshots._snapshot())
        for wrong in (None, ("auto", b"{}"), (netting_resume.KIND, b"{}"), (netting_resume.KIND, b"invalid")):
            with self.subTest(saved=wrong), self.assertRaises(strategy_state.StateError):
                netting_resume.restore(session, session._declared[row["instance_id"]], snapshot, wrong)
        changed = replace(snapshot, account=({"currency": "USDT", "total": "9999.9"},))
        with self.assertRaises(strategy_state.StateError):
            netting_resume.restore(session, session._declared[row["instance_id"]], changed, saved)
        with self.assertRaises(strategy_state.StateError):
            netting_resume.restore(session, session._declared[row["instance_id"]], replace(snapshot, healthy=False), saved)
        other = copy.deepcopy(row)
        other["package_digest"] = "changed"
        with self.assertRaises(strategy_state.StateError):
            netting_resume.decode(saved, other)
        target.model = None
        # A missing checkpoint is recorded explicitly as a reason that cannot be retried automatically, not as the generic strategy_error.
        with patch.object(self.engine, "load_strategy_state", return_value=None), patch.object(self.engine.instances, "instance_failed") as failed:
            asyncio.run(session.startup._start_trader({row["instance_id"]}, "10000"))
        self.assertEqual(failed.call_args.args[1], "strategy_state_invalid")

    def test_capture_refuses_late_fill_or_uncertain_order(self):
        row, _, session, _ = self.setup_checkpoint("netting_grid_test")
        strategy = session._declared[row["instance_id"]].strategy
        strategy.model.position = Decimal(".006")
        self.assertFalse(asyncio.run(session.closing._finalize_keep(row["instance_id"])))
        strategy.model.position = Decimal(".0058")
        strategy.execution_uncertain = True
        self.assertFalse(asyncio.run(session.closing._finalize_keep(row["instance_id"])))

    def test_keep_operation_routes_only_the_selected_stateful_strategies(self):
        row, _, _, _ = self.setup_checkpoint("netting_grid_test")
        op = {"kind": "stop_keep", "instance_id": row["instance_id"]}
        with patch.object(self.engine.node, "finalize_keep", create=True, return_value=True) as finalize:
            self.assertTrue(self.engine.operations._confirmed(op))
            finalize.assert_called_once_with(row["instance_id"])
            spec = copy.deepcopy(row["spec"])
            spec["strategy_slug"] = "some-other-strategy"
            with self.engine.journal.transaction() as tx:
                tx.update("instances", "instance_id", row["instance_id"], {"spec": spec})
            finalize.reset_mock()
            self.assertTrue(self.engine.operations._confirmed(op))
            finalize.assert_not_called()

    def test_changed_configuration_and_unjournaled_recovery_cannot_trade(self):
        row, fill, _, saved = self.setup_checkpoint("netting_grid_test")
        native, target, instrument = self.native("netting_grid_test", capital=20000)
        native.cache.add_position(Position(instrument, fill), OmsType.NETTING)
        session = self.session(native, target, row)
        with patch.object(self.engine.instances, "instance_failed") as failed:
            asyncio.run(session.startup._start_trader({row["instance_id"]}, "10000"))
        self.assertFalse(target.is_running)
        self.assertEqual(failed.call_args.args[1], "strategy_state_invalid")
        self.assertEqual(native.cache.orders(), [])
        # The journal changed after the checkpoint; even if the visible position is unchanged, the old cost/progress cannot be restored.
        native2, target2, instrument = self.native("netting_grid_test")
        native2.cache.add_position(Position(instrument, fill), OmsType.NETTING)
        session2 = self.session(native2, target2, row)
        with patch.object(self.engine, "load_strategy_state", return_value=saved), \
             patch.object(netting_resume, "ledger", return_value="changed"), \
             patch.object(self.engine.instances, "instance_failed") as failed:
            asyncio.run(session2.startup._start_trader({row["instance_id"]}, "10000"))
        self.assertFalse(target2.is_running)
        self.assertEqual(failed.call_args.args[1], "strategy_state_invalid")

    def test_first_empty_start_still_works_without_checkpoint(self):
        instance_id = self.deploy()
        self.settle()
        native, target, _ = self.native("netting_grid_test")
        row = self.engine.journal.query_one("SELECT * FROM instances WHERE instance_id = ?", (instance_id,))
        row["spec"].update(strategy_slug="netting-grid-test", resume="stateful", venue="BINANCE")
        session = self.session(native, target, row)
        with patch.object(self.engine.instances, "resume_context", return_value={"resumed": False, "segment_id": "first",
                                                                     "adopted_instruments": []}):
            asyncio.run(session.startup._start_trader({instance_id}, "10000"))
        self.assertTrue(target.is_running)
        self.assertEqual(target.model.position, 0)
        self.assertEqual(native.cache.orders(), [])

    def test_other_stateful_strategy_retains_legacy_restore_flow(self):
        class Legacy(Strategy):
            def on_load(self, value):
                self.loaded = value["legacy"]

        instance = self.deploy()
        self.settle()
        row = self.engine.journal.query_one("SELECT * FROM instances WHERE instance_id = ?", (instance,))
        row["spec"].update(strategy_slug="legacy-strategy", resume="stateful")
        native = BacktestEngine(config=BacktestEngineConfig(logging=LoggingConfig(bypass_logging=True)))
        self.addCleanup(native.dispose)
        target = Legacy(StrategyConfig())
        native.add_strategy(target)
        session = self.session(native, target, row)
        saved = json.dumps({"legacy": base64.b64encode(b"preserved").decode()}).encode()
        self.engine.save_strategy_state(instance, "stateful", saved, row["package_digest"])
        asyncio.run(session.startup._start_trader({instance}, "10000"))
        self.assertTrue(target.is_running)
        self.assertEqual(target.loaded, b"preserved")
        self.assertNotIn("netting_checkpoint_sha256", target.algorover_context)
        self.assertEqual(self.engine.load_strategy_state(instance, row["package_digest"]), ("stateful", saved))

    def test_foreign_position_is_never_claimed_by_resume(self):
        row, _, _, _ = self.setup_checkpoint("netting_dca_test")
        native, target, instrument = self.native("netting_dca_test")
        order = TestExecStubs.market_order(instrument=instrument, strategy_id=StrategyId("Foreign-001"),
                                          order_side=OrderSide.BUY, quantity=instrument.make_qty(.0058))
        fill = TestEventStubs.order_filled(order, instrument, last_qty=instrument.make_qty(.0058),
                                         last_px=instrument.make_price(73946.70), position_id=PositionId("foreign"))
        native.cache.add_position(Position(instrument, fill), OmsType.NETTING)
        session = self.session(native, target, row)
        with patch.object(self.engine.instances, "instance_failed") as failed:
            asyncio.run(session.startup._start_trader({row["instance_id"]}, "10000"))
        self.assertFalse(target.is_running)
        self.assertEqual(failed.call_args.args[1], "strategy_state_invalid")
        self.assertEqual(native.cache.orders(), [])

    def test_platform_unresolved_intent_blocks_an_apparently_empty_order_report(self):
        row, fill, _, saved = self.setup_checkpoint("netting_grid_test")
        self.entry_order(row["instance_id"])
        with self.engine.journal.transaction() as tx:
            tx.execute("UPDATE intents SET instance_id = NULL, origin = 'platform', state = 'unresolved' WHERE client_order_id = 'O-ENTRY'")
        native, target, instrument = self.native("netting_grid_test")
        native.cache.add_position(Position(instrument, fill), OmsType.NETTING)
        session = self.session(native, target, row)
        with self.assertRaises(strategy_state.StateError):
            netting_resume.restore(session, session._declared[row["instance_id"]], asyncio.run(session.snapshots._snapshot()), saved)
        self.assertFalse(target.is_running)

    def test_scope_keeps_legacy_auto_other_strategies_and_dydx_unchanged(self):
        for spec in ({"strategy_slug": "netting-dca-test", "resume": "auto"},
                     {"strategy_slug": "other", "resume": "stateful"},
                     {"strategy_slug": "netting-grid-test", "resume": "none"},
                     {"strategy_slug": "netting-dca-test", "resume": "stateful", "venue": "DYDX"}):
            self.assertFalse(netting_resume.enabled(spec))
        self.assertTrue(netting_resume.enabled({"strategy_slug": "netting-grid-test", "resume": "stateful", "venue": "OKX"}))
