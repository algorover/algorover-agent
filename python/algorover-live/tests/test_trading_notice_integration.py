from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import SubmitOrder
from nautilus_trader.model.enums import OrderSide, OrderStatus, TriggerType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.trading.strategy import Strategy

from algorover_core.trading import protocol
from algorover.trading_engine.app.engine import Engine, EngineConfig
from algorover.trading_engine.node.gateway import IntentGateway, StrategyBinding
from algorover.trading_engine.store.journal import Journal
from algorover.trading_engine.node.session_common import _Declared
from algorover.trading_engine.prepare import EnginePreparer
from algorover.trading_engine.node.runner import NodeRunner
from algorover.trading_engine.server import default_blueprint_factory
from algorover.trading_engine.node.strategy_state import MAX_STATE_BYTES
from entitlement_fixtures import open_entitlement


BTC = "BTCUSDT-PERP.BINANCE"
SOL = "SOLUSDT-PERP.BINANCE"


class CheckpointStrategy(Strategy):
    def __init__(self) -> None:
        super().__init__()
        self.checkpoint = "saved"


class NoticeIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary_root = Path(__file__).resolve().parents[3] / ".local" / "tmp"
        temporary_root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=temporary_root, prefix="trading-notice-")
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.journal = Journal(root / "journal.sqlite3")
        self.addCleanup(self.journal.close)
        self.runner = NodeRunner(lambda instances, extra: default_blueprint_factory(self.engine)(instances, extra))
        preparer = EnginePreparer(venue="BINANCE", mode="demo")
        preparer.access_slug = lambda slug: slug  # no installed package to read a custom copy's source from
        self.engine = Engine(EngineConfig("local", "ta_" + "1" * 32, "notice-tests", "BINANCE", "demo", "tests", 10),
                             self.journal, preparer, self.runner.new_session)
        self.engine.start(run_controller=False)
        self.addCleanup(self.engine.close)
        self.session = self.runner.new_session(self.engine)

    def create_instance(self, instrument: str) -> str:
        prepared_ref = "prepared_" + str(self.journal.last_event_seq())
        spec = {"strategy_slug": "checkpoint", "strategy_version": "1", "package_digest": "sha256:" + "1" * 64,
                "instruments": [instrument], "summary": {}}
        with self.journal.transaction() as tx:
            tx.insert("prepared", {"prepared_ref": prepared_ref, "mode": "demo", "spec": spec,
                                   "risk_digest": "risk", "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(),
                                   "consumed_by": None, "strategy_entitlement": open_entitlement("checkpoint")})
            result, _ = self.engine.commands._cmd_start(tx, "", {"prepared_ref": prepared_ref})
        return result["instance_id"]

    def view(self, instance_id: str) -> dict:
        snapshot = self.engine.handle_request("state.snapshot", {}, None)
        return next(item for item in snapshot["instances"] if item["instance_id"] == instance_id)

    def test_account_risk_and_event_context_match_each_instance(self) -> None:
        btc = self.create_instance(BTC)
        sol = self.create_instance(SOL)
        self.engine.risk_event(None, "market_data_stale", BTC, True)
        self.assertEqual(self.view(btc)["risk"]["mode"], "reduce_only")
        self.assertEqual(self.view(sol)["risk"], {"mode": "normal", "reasons": [], "restrictions": []})
        events = self.journal.events_since(0, types=("instance.risk_changed",))
        self.assertEqual([item["payload"]["instance_id"] for item in events], [btc])
        self.assertEqual(events[-1]["payload"]["restrictions"], self.view(btc)["risk"]["restrictions"])
        self.engine.handle_request("instance.set_desired", {"instance_id": btc, "desired": "stopped", "stop_policy": "keep"},
                                   "stop-risk-instance")
        self.engine.tick()
        self.engine.risk_event(None, "market_data_stale", BTC, False)
        event = self.journal.events_since(0, types=("instance.risk_changed",))[-1]["payload"]
        self.assertEqual((event["actual_state"], event["desired_state"]), ("stopped", "stopped"))
        self.assertEqual(self.view(btc)["actual"]["state"], "stopped")

    def test_new_instance_inherits_only_applicable_account_risk(self) -> None:
        self.engine.risk_event(None, "market_data_stale", BTC, True)
        self.engine.risk_event(None, "resync_pending", "*", True)
        sol = self.create_instance(SOL)
        self.assertEqual(self.view(sol)["risk"]["reasons"], [{"code": "resync_pending", "scope": "*"}])
        self.engine.risk_event(None, "resync_pending", "*", False)
        self.assertEqual(self.view(sol)["risk"]["mode"], "normal")

    def test_unchanged_valid_state_recovers_without_clearing_exposure_risk(self) -> None:
        instance_id = self.create_instance(BTC)
        strategy = CheckpointStrategy()
        row = self.journal.query_one("SELECT * FROM instances WHERE instance_id = ?", (instance_id,))
        declared = _Declared(row, strategy, StrategyBinding(instance_id, str(strategy.id), (BTC,)), "auto")
        self.session.monitoring._save_one(declared)
        strategy.checkpoint = "x" * (MAX_STATE_BYTES + 1)
        self.session.monitoring._save_one(declared)
        self.session.monitoring._snapshot_problem(instance_id, "exposure", True)
        self.assertEqual({item["code"] for item in self.view(instance_id)["risk"]["reasons"]},
                         {"snapshot_unavailable", "strategy_state_unavailable"})
        strategy.checkpoint = "saved"
        self.session.monitoring._save_one(declared)
        self.assertEqual(self.view(instance_id)["risk"]["reasons"], [{"code": "snapshot_unavailable", "scope": "*"}])
        self.assertEqual(len(self.journal.query_all("SELECT * FROM strategy_state")), 1)
        self.session.monitoring._snapshot_problem(instance_id, "exposure", False)
        self.assertEqual(self.view(instance_id)["risk"]["mode"], "normal")

    def test_prejournal_denial_is_visible_without_changing_risk(self) -> None:
        instance_id = self.create_instance(BTC)
        kernel = BacktestEngine(BacktestEngineConfig(logging=LoggingConfig(bypass_logging=True)))
        self.addCleanup(kernel.dispose)
        strategy = CheckpointStrategy()
        kernel.add_strategy(strategy)
        gateway = IntentGateway(kernel.kernel, self.engine, [StrategyBinding(instance_id, str(strategy.id), (BTC,))])
        gateway.install()
        order = strategy.order_factory.limit(InstrumentId.from_str(BTC), OrderSide.BUY,
                                             Quantity.from_str("0.001"), Price.from_str("100.00"),
                                             emulation_trigger=TriggerType.BID_ASK)
        strategy.cache.add_order(order)
        gateway._on_risk_execute(SubmitOrder(strategy.trader_id, strategy.id, order, UUID4(), 0))
        self.assertEqual(order.status, OrderStatus.DENIED)
        self.assertEqual(self.journal.query_all("SELECT * FROM intents"), [])
        self.assertEqual(self.view(instance_id)["risk"]["mode"], "normal")
        events = self.journal.events_since(0, types=("strategy.order_blocked",))
        self.assertEqual(events[-1]["payload"], {"instance_id": instance_id, "instrument_id": BTC,
                                                "reason": "emulation_unsupported", "operation": "submit"})
        event = events[-1]
        message = protocol.event(self.engine.config.trading_account_key, event["seq"], event["type"], event["ts"], event["payload"])
        self.assertEqual(message["event_type"], "strategy.order_blocked")
        self.assertEqual(message["payload"], events[-1]["payload"])
