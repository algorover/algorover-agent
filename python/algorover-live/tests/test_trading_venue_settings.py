"""The node checks what the execution plan asks of the venue account (17 section 6)."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace
import unittest

from nautilus_trader.common.component import LiveClock
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.reports import PositionStatusReport
from nautilus_trader.model.enums import PositionSide
from nautilus_trader.model.identifiers import AccountId, InstrumentId
from nautilus_trader.model.objects import Quantity

from algorover.trading_engine.node.node_host import NodeSession
from algorover.trading_engine.node.connect_diagnostics import _ConnectRecord

BTC = "BTCUSDT-PERP.BINANCE"


class FakeEngine:
    def __init__(self, actual="starting") -> None:
        self.actual = actual
        self.failed: list[tuple] = []
        self.phases: list[tuple] = []
        self.notes: list[tuple] = []
        self.instances = self   # this fake answers the instance calls itself

    def instance_actual(self, instance_id):
        return self.actual

    def instance_failed(self, instance_id, reason, parameters=None):
        self.failed.append((instance_id, reason, parameters))

    def node_phase(self, phase, reason=None, parameters=None):
        self.phases.append((phase, reason, parameters))

    def note(self, event_type, subject, payload):
        self.notes.append((event_type, payload))


def session(engine, *, leverage=None, plan_leverage=5.0, control="set_and_verify"):
    value = NodeSession.__new__(NodeSession)
    value.engine = engine
    value.blueprint = SimpleNamespace(venue="BINANCE", instruments=(BTC,),
                                      exec_clients={"BINANCE": SimpleNamespace(futures_leverages={"BTCUSDT": 5})})
    account = SimpleNamespace(leverage=lambda instrument_id: leverage)
    value.node = SimpleNamespace(kernel=SimpleNamespace(cache=SimpleNamespace(account_for_venue=lambda venue: account)))
    plan = {"instruments": [{"instrument_id": BTC, "leverage": plan_leverage, "leverage_control": control}]}
    value._declared = {"si_a": SimpleNamespace(instance={"spec": {"plan": plan}})}
    value._hedged = set()
    value._state, value._dydx_demo_session = "building", None  # not running: its account reads stay in the snapshot
    return value


class LeverageTests(unittest.TestCase):
    def test_a_leverage_the_venue_did_not_apply_fails_only_that_instance(self) -> None:
        """P23: Binance may cap leverage by position bracket."""
        engine = FakeEngine()
        session(engine, leverage=Decimal(3)).startup._verify_leverage()
        self.assertEqual(engine.failed, [("si_a", "leverage_mismatch",
                                          {"instrument_id": BTC, "expected": "5.0", "actual": "3"})])

    def test_a_matching_or_unverifiable_leverage_passes(self) -> None:
        engine = FakeEngine()
        session(engine, leverage=Decimal(5)).startup._verify_leverage()
        session(engine, leverage=None, control="venue_account").startup._verify_leverage()
        self.assertEqual(engine.failed, [])

    def test_nothing_is_verified_when_the_node_did_not_set_leverage(self) -> None:
        engine = FakeEngine()
        value = session(engine, leverage=None)
        value.blueprint.exec_clients = {"BINANCE": SimpleNamespace()}
        value.startup._verify_leverage()
        self.assertEqual(engine.failed, [])

    def test_a_stopping_instance_is_never_failed_by_its_settings(self) -> None:
        engine = FakeEngine(actual="stopping")
        session(engine, leverage=Decimal(3)).startup._verify_leverage()
        self.assertEqual(engine.failed, [])


class PositionModeTests(unittest.TestCase):
    def test_binance_hedge_mode_refusal_is_reported_as_position_mode(self) -> None:
        """P24: it showed as a generic connection failure."""
        engine = FakeEngine()
        value = session(engine)
        value._connects = [(SimpleNamespace(is_connected=False), _ConnectRecord(
            "exec", "BINANCE", error=ValueError("Cannot use `reduce_only` with Binance Hedge Mode")))]
        self.assertEqual(value.startup._startup_failed(), "position_mode_unsupported")
        self.assertEqual(engine.phases[-1][1:], ("position_mode_unsupported", {"venue": "BINANCE", "required": "one_way"}))

    def test_long_and_short_legs_make_the_snapshot_unhealthy(self) -> None:
        """Long 1 + short 1 nets to 0, which a flatten must not take as flat."""
        engine = FakeEngine()
        value = session(engine)
        instrument = InstrumentId.from_str(BTC)

        def report(side):
            return PositionStatusReport(account_id=AccountId("BINANCE-1"), instrument_id=instrument, position_side=side,
                                        quantity=Quantity.from_str("1"), report_id=UUID4(),
                                        ts_last=0, ts_init=0)

        async def empty(_command):
            return []

        legs = [PositionSide.LONG, PositionSide.SHORT]

        async def positions(_command):
            return [report(side) for side in legs]

        async def account(_client):
            return [{"currency": "USDT", "total": "1"}]

        client = SimpleNamespace(generate_order_status_reports=empty, generate_position_status_reports=positions,
                                 generate_fill_reports=empty)
        value._exec_client = lambda: client
        value.blueprint.account_reader = account
        value.node = SimpleNamespace(kernel=SimpleNamespace(clock=LiveClock(),
                                                            exec_engine=SimpleNamespace(check_connected=lambda: True)))
        snapshot = asyncio.run(value.snapshots._snapshot())
        self.assertFalse(snapshot.healthy)
        self.assertIn("long and short legs", value._health_detail)
        self.assertEqual(engine.notes[-1][1]["kind"], "position_mode_unsupported")
        # Noted when it appears, not every cycle; noted again when it comes back after a fix.
        asyncio.run(value.snapshots._snapshot())
        self.assertEqual(len(engine.notes), 1)
        legs[:] = [PositionSide.LONG]
        self.assertTrue(asyncio.run(value.snapshots._snapshot()).healthy)
        legs[:] = [PositionSide.LONG, PositionSide.SHORT]
        asyncio.run(value.snapshots._snapshot())
        self.assertEqual(len(engine.notes), 2)


class PlatformOrderIdTests(unittest.TestCase):
    def ids(self, venue: str, prefix: str | None = None) -> str:
        from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
        from nautilus_trader.config import LoggingConfig
        from nautilus_trader.model.currencies import USDT
        from nautilus_trader.model.enums import AccountType, OmsType, OrderSide
        from nautilus_trader.model.identifiers import Venue
        from nautilus_trader.model.objects import Money
        from nautilus_trader.test_kit.providers import TestInstrumentProvider

        from algorover.trading_engine.node.platform_strategy import PlatformStrategy

        instrument = TestInstrumentProvider.btcusdt_perp_binance()
        engine = BacktestEngine(BacktestEngineConfig(logging=LoggingConfig(bypass_logging=True)))
        self.addCleanup(engine.dispose)
        engine.add_venue(Venue("BINANCE"), OmsType.NETTING, AccountType.MARGIN, [Money(10_000, USDT)], base_currency=USDT)
        engine.add_instrument(instrument)
        platform = PlatformStrategy.for_venue(venue, prefix)
        engine.add_strategy(platform)
        order = platform.order_factory.market(instrument.id, OrderSide.SELL, instrument.make_qty(1), reduce_only=True)
        return str(order.client_order_id)

    def test_platform_orders_on_okx_have_alphanumeric_client_order_ids(self) -> None:
        """OKX rejected the flatten of an unattributed position: "Parameter clOrdId error"."""
        value = self.ids("OKX")
        self.assertRegex(value, r"^[A-Za-z0-9]{1,32}$")

    def test_other_venues_keep_the_readable_format(self) -> None:
        self.assertIn("-EP-", self.ids("BINANCE"))

    def test_platform_orders_carry_the_broker_prefix(self) -> None:
        """Flatten and stop steps earn the Binance broker rebate like strategy orders do."""
        value = self.ids("BINANCE", "x-3he7VXNy")
        self.assertRegex(value, r"^x-3he7VXNy-EP-[0-9a-z]+-1$")
        self.assertLessEqual(len(value), 35)

    def test_platform_orders_on_bitget_use_compact_client_order_ids(self) -> None:
        value = self.ids("BITGET")
        self.assertNotIn("-", value)
        self.assertLessEqual(len(value), 32)


if __name__ == "__main__":
    unittest.main()
