"""EP-416: fills Nautilus synthesizes for already filled orders when the node is rebuilt must not be journaled again.

Alpaca's generate_fill_reports returns an empty list, so startup reconciliation can only infer fills from
order reports. An inferred market-order fill carries TAKER and zero commission and its trade id is a UUID,
so it looks like a real fill; only OrderFilled.reconciliation marks it. Recording one more fill when the
journal already holds the order's full quantity moves the position's open time back to the rebuild moment.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace
import unittest
import uuid

from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.common.providers import InstrumentProvider
from nautilus_trader.config import StrategyConfig
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.reports import OrderStatusReport, PositionStatusReport
from nautilus_trader.live.config import LiveExecEngineConfig
from nautilus_trader.live.execution_engine import LiveExecutionEngine
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.enums import (
    AccountType, OrderSide, OrderStatus, OrderType, PositionSide, TimeInForce,
)
from nautilus_trader.model.identifiers import AccountId, ClientId, ClientOrderId, TraderId, Venue, VenueOrderId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.portfolio.portfolio import Portfolio
from nautilus_trader.test_kit.mocks.exec_clients import MockLiveExecutionClient
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.component import TestComponentStubs
from nautilus_trader.test_kit.stubs.events import TestEventStubs
from nautilus_trader.trading.strategy import Strategy

from algorover.trading_engine.rules.reconcile import inferred_reconciliation_fill, position_opened_at

from test_trading_engine import BTC, EngineFixture
from algorover.trading_engine.app import fill_ledger

INSTRUMENT = TestInstrumentProvider.btcusdt_perp_binance()
ACCOUNT = AccountId("BINANCE-001")
REAL_FILL_NS = 5 * 1_000_000_000
RECOVERY_NS = 10_000 * 1_000_000_000
# Alpaca reports a fill under the order's own id, a random UUID.
ALPACA_ORDER = "61e69015-8549-4bfd-b9c3-01e75843f47d"


def _reconcile_filled_market_order(ts_last: int, order_type: OrderType = OrderType.MARKET):
    """A filled order the venue reports without any fill report (the Alpaca shape)."""

    async def run():
        loop = asyncio.get_running_loop()
        clock, trader_id = LiveClock(), TraderId("TRADER-001")
        msgbus = MessageBus(trader_id=trader_id, clock=clock)
        cache = TestComponentStubs.cache()
        portfolio = Portfolio(msgbus=msgbus, cache=cache, clock=clock)
        engine = LiveExecutionEngine(loop=loop, msgbus=msgbus, cache=cache, clock=clock, config=LiveExecEngineConfig())
        client = MockLiveExecutionClient(loop=loop, client_id=ClientId("BINANCE"), venue=Venue("BINANCE"),
                                         account_type=AccountType.MARGIN, base_currency=USDT,
                                         instrument_provider=InstrumentProvider(), msgbus=msgbus, cache=cache,
                                         clock=clock)
        portfolio.update_account(TestEventStubs.margin_account_state(account_id=ACCOUNT))
        engine.register_client(client)
        cache.add_instrument(INSTRUMENT)
        strategy = Strategy(StrategyConfig(order_id_tag="R2", oms_type="NETTING"))
        strategy.register(trader_id=trader_id, portfolio=portfolio, msgbus=msgbus, cache=cache, clock=clock)
        engine.register_oms_type(strategy)
        engine.set_reconciliation_owners({ClientOrderId("O-1"): strategy.id}, {}, {})  # the journaled order
        events: list = []
        msgbus.subscribe("events.order.*", events.append)
        client.add_order_status_report(OrderStatusReport(
            account_id=ACCOUNT, instrument_id=INSTRUMENT.id, client_order_id=ClientOrderId("O-1"),
            venue_order_id=VenueOrderId("1"), order_side=OrderSide.BUY, order_type=order_type,
            time_in_force=TimeInForce.GTC, order_status=OrderStatus.FILLED, quantity=Quantity.from_str("1.000"),
            filled_qty=Quantity.from_str("1.000"), avg_px=Decimal("100"), report_id=UUID4(),
            ts_accepted=ts_last, ts_last=ts_last, ts_init=ts_last,
            price=Price.from_str("100.0") if order_type == OrderType.LIMIT else None))
        client.add_position_status_report(PositionStatusReport(
            account_id=ACCOUNT, instrument_id=INSTRUMENT.id, position_side=PositionSide.LONG,
            quantity=Quantity.from_str("1.000"), avg_px_open=Decimal("100"), report_id=UUID4(), ts_last=0, ts_init=0))
        await engine.reconcile_execution_state()
        return [event for event in events if type(event).__name__ == "OrderFilled"], cache

    return asyncio.run(run())


class NautilusInferredFillTests(unittest.TestCase):
    """What the Runtime relies on: how Nautilus marks and times the fill it infers."""

    def test_the_inferred_fill_is_flagged_and_takes_the_report_time(self) -> None:
        fills, cache = _reconcile_filled_market_order(REAL_FILL_NS)
        self.assertEqual(len(fills), 1)
        self.assertTrue(fills[0].reconciliation)
        self.assertEqual(fills[0].ts_event, REAL_FILL_NS)
        self.assertEqual(cache.positions_open()[0].ts_opened, REAL_FILL_NS)

    def test_by_shape_alone_it_looks_like_a_venue_execution(self) -> None:
        """TAKER and zero commission: the flag is the only thing that separates it from a real fill."""
        fills, _ = _reconcile_filled_market_order(RECOVERY_NS)
        event = fills[0]
        row = {"trade_id": str(event.trade_id), "liquidity_side": "TAKER", "commission": str(event.commission),
               "reconciliation": True, "tags": None}
        self.assertFalse(inferred_reconciliation_fill(row))


def _fill(trade_id: str, quantity: str, ts_event: str, *, side: str = "BUY") -> dict:
    return {"trade_id": trade_id, "venue": "BINANCE", "client_order_id": "O-OPEN", "instrument_id": BTC,
            "side": side, "quantity": quantity, "price": "100", "commission": "0.00 USDT", "order_type": "MARKET",
            "liquidity_side": "TAKER", "ts_event": ts_event}


class ReconciliationFillJournalTests(EngineFixture):
    def setUp(self) -> None:
        super().setUp()
        self.engine.ledger.register_intent({"client_order_id": "O-OPEN", "instance_id": None, "instrument_id": BTC,
                                     "side": "BUY", "order_type": "MARKET", "quantity": "117", "reduce_only": False,
                                     "origin": "strategy"})

    def fills(self) -> list[dict]:
        return self.engine.journal.query_all("SELECT * FROM fills ORDER BY ts_event")

    def test_a_reconciliation_fill_of_a_journaled_order_is_not_recorded_again(self) -> None:
        self.engine.ledger.fill_recorded(_fill("REAL-1", "117", "2026-11-12T04:34:11Z"))
        self.engine.ledger.fill_recorded(_fill("INFERRED-1", "117", "2026-11-12T11:07:57Z"), replayed_filled_after="117")
        self.assertEqual([row["trade_id"] for row in self.fills()], ["REAL-1"])
        # The journal still explains the position, and with the venue's own time.
        self.assertEqual(position_opened_at(self.fills(), Decimal("117")), "2026-11-12T04:34:11Z")

    def test_a_reconciliation_fill_the_journal_lacks_is_recorded(self) -> None:
        """The node was down when the order filled: the inferred fill is all the journal can learn."""
        self.engine.ledger.fill_recorded(_fill("INFERRED-1", "117", "2026-11-12T11:07:57Z"), replayed_filled_after="117")
        self.assertEqual([row["trade_id"] for row in self.fills()], ["INFERRED-1"])

    def test_only_the_missing_part_of_a_partly_journaled_order_is_recorded(self) -> None:
        self.engine.ledger.fill_recorded(_fill("REAL-1", "40", "2026-11-12T04:34:11Z"))
        self.engine.ledger.fill_recorded(_fill("REPLAY-1", "40", "2026-11-12T11:07:57Z"), replayed_filled_after="40")
        self.engine.ledger.fill_recorded(_fill("REPLAY-2", "77", "2026-11-12T11:07:58Z"), replayed_filled_after="117")
        self.assertEqual([row["trade_id"] for row in self.fills()], ["REAL-1", "REPLAY-2"])

    def test_a_live_fill_is_never_judged_by_what_the_journal_holds(self) -> None:
        """Only fills Nautilus flags as reconciliation are compared; two live fills of one order both count."""
        self.engine.ledger.fill_recorded(_fill("LIVE-1", "40", "2026-11-12T04:34:11Z"))
        self.engine.ledger.fill_recorded(_fill("LIVE-2", "40", "2026-11-12T04:34:12Z"))
        self.assertEqual([row["trade_id"] for row in self.fills()], ["LIVE-1", "LIVE-2"])

    def test_a_fill_an_older_runtime_journaled_again_on_rebuild_is_dropped_on_start(self) -> None:
        """Runtime 0.0.15 journaled the inferred fill of an already journaled order (the Alpaca shape:
        taker, zero fee). The order's fills then exceed its quantity and the journal can no longer
        say when the position opened. Its Nautilus-derived trade id identifies the surplus row."""
        inferred = str(_reconcile_filled_market_order(RECOVERY_NS)[0][0].trade_id)
        self.assertEqual(uuid.UUID(inferred).version, 5)
        self.engine.ledger.fill_recorded(_fill(ALPACA_ORDER, "117", "2026-11-11T20:34:11Z"))
        self.engine.ledger.fill_recorded(_fill(inferred, "117", "2026-11-12T03:07:57Z"))  # what 0.0.15 did
        self.assertIsNone(position_opened_at(self.fills(), Decimal("117")))
        self.engine = self.make_engine()
        self.assertEqual([row["trade_id"] for row in self.fills()], [ALPACA_ORDER])
        self.assertEqual(position_opened_at(self.fills(), Decimal("117")), "2026-11-11T20:34:11Z")

    def test_an_inferred_fill_journaled_for_a_missed_part_is_kept_on_start(self) -> None:
        inferred = str(_reconcile_filled_market_order(RECOVERY_NS)[0][0].trade_id)
        self.engine.ledger.fill_recorded(_fill(ALPACA_ORDER, "40", "2026-11-11T20:34:11Z"))
        self.engine.ledger.fill_recorded(_fill(inferred, "77", "2026-11-12T03:07:57Z"), replayed_filled_after="117")
        self.engine = self.make_engine()
        self.assertEqual(sorted(row["trade_id"] for row in self.fills()), sorted([ALPACA_ORDER, inferred]))


UPBIT_KEY = "ta_" + "5" * 32
UPBIT_BTC = "BTC-USDT.UPBIT"


def _upbit_fill(trade_id: str, commission: str) -> dict:
    return {"trade_id": trade_id, "venue": "UPBIT", "client_order_id": "O-UP", "instrument_id": UPBIT_BTC,
            "side": "BUY", "quantity": "0.004", "price": "100", "commission": commission, "order_type": "LIMIT",
            "liquidity_side": "NO_LIQUIDITY_SIDE", "ts_event": "2026-11-14T09:00:00Z"}


class NoLiquiditySideVenueTests(EngineFixture):
    """EP-507: Upbit and Bithumb report every venue fill with NO_LIQUIDITY_SIDE."""

    def setUp(self) -> None:
        super().setUp()
        self.engine = self.make_engine(mode="live", venue="UPBIT", key=UPBIT_KEY)
        self.engine.ledger.register_intent({"client_order_id": "O-UP", "instance_id": None, "instrument_id": UPBIT_BTC,
                                     "side": "BUY", "order_type": "LIMIT", "quantity": "0.01",
                                     "reduce_only": False, "origin": "strategy"})

    def trade_ids(self) -> list[str]:
        return [row["trade_id"] for row in self.engine.journal.query_all("SELECT trade_id FROM fills")]

    def test_a_nautilus_inferred_limit_fill_is_still_ignored(self) -> None:
        fills, _ = _reconcile_filled_market_order(REAL_FILL_NS, OrderType.LIMIT)
        event = fills[0]
        self.assertEqual(event.liquidity_side.name, "NO_LIQUIDITY_SIDE")
        self.assertTrue(event.reconciliation)
        self.assertEqual(uuid.UUID(str(event.trade_id)).version, 5)
        row = {"trade_id": str(event.trade_id), "venue": "UPBIT", "liquidity_side": "NO_LIQUIDITY_SIDE",
               "commission": str(event.commission), "reconciliation": True, "tags": None}
        self.assertTrue(inferred_reconciliation_fill(row))
        self.assertTrue(inferred_reconciliation_fill({**row, "venue": "BINANCE"}))

    def test_a_replayed_venue_fill_and_a_zero_fee_fill_are_real(self) -> None:
        venue_trade = "795dff29-bba6-49b2-baab-63473ab7931c"
        for venue in ("UPBIT", "BITHUMB"):
            with self.subTest(venue=venue):
                replayed = {**_upbit_fill(venue_trade, "0.0001 USDT"), "venue": venue, "reconciliation": True}
                self.assertFalse(inferred_reconciliation_fill(replayed))
                self.assertFalse(inferred_reconciliation_fill({**_upbit_fill("T-0", "0 USDT"), "venue": venue}))
                self.assertTrue(inferred_reconciliation_fill({**_upbit_fill("S-1", "0 USDT"), "venue": venue}))
        # A venue that does report maker/taker keeps the old reading of the same shape.
        self.assertTrue(inferred_reconciliation_fill({**_upbit_fill("T-0", "0 USDT"), "venue": "BINANCE"}))
        self.assertTrue(inferred_reconciliation_fill({**_upbit_fill(venue_trade, "0.0001 USDT"),
                                                      "venue": "BINANCE", "reconciliation": True}))
        # Stored rows read back without a venue column still resolve the venue from the instrument.
        self.assertFalse(inferred_reconciliation_fill({key: value for key, value in _upbit_fill("T-0", "0 USDT").items()
                                                       if key != "venue"}))

    def test_a_zero_fee_fill_is_journaled_listed_and_survives_a_restart(self) -> None:
        self.engine.ledger.fill_recorded(_upbit_fill("T-ZERO", "0 USDT"))
        self.engine.ledger.backfill_venue_fills([{**_upbit_fill("T-HIST", "0.0001 USDT"), "client_order_id": "O-UP",
                                           "venue_order_id": None}])
        self.assertEqual(sorted(self.trade_ids()), ["T-HIST", "T-ZERO"])
        self.engine = self.make_engine(mode="live", venue="UPBIT", key=UPBIT_KEY)
        self.assertEqual(sorted(self.trade_ids()), ["T-HIST", "T-ZERO"])
        listed = {item["trade_id"] for item in self.engine.handle_request("fills.list", {"limit": 10}, None)["items"]}
        self.assertEqual(listed, {"T-HIST", "T-ZERO"})


INFERRED_ID = "6f1d2c1e-7a55-5b0e-9d3c-0d1f0a7b2c11"


def _inferred(quantity: str, ts_event: str, trade_id: str = INFERRED_ID) -> dict:
    """The fill Nautilus infers from an order report: UUID trade id, TAKER, zero fee, the report's time."""
    return {**_fill(trade_id, quantity, ts_event), "commission": "0.00000000 USDT"}


def _venue(trade_id: str, quantity: str, ts_event: str) -> dict:
    """One row of the venue's fill report as the node hands it to the backfill."""
    return {**_fill(trade_id, quantity, ts_event), "venue_order_id": "9001", "commission": "0.056 USDT",
            "order_type": None}


class InferredFillReplacementTests(EngineFixture):
    """MM-P0-05: when an inferred fill is journaled first and the venue fill details are backfilled later, the same fill must not be recorded twice."""

    ORDER = "O-OPEN"
    TS = "2026-11-14T10:20:00.123Z"

    def setUp(self) -> None:
        super().setUp()
        self.engine.ledger.register_intent({"client_order_id": self.ORDER, "instance_id": None, "instrument_id": BTC,
                                     "side": "BUY", "order_type": "MARKET", "quantity": "1", "reduce_only": False,
                                     "origin": "strategy"})
        for state in ("submitting", "accepted"):
            self.engine.ledger.intent_event(self.ORDER, state, venue_order_id="9001")

    def intent(self) -> dict:
        return self.engine.journal.query_one(
            "SELECT state, filled_quantity FROM intents WHERE client_order_id = ?", (self.ORDER,))

    def fills(self) -> list[tuple[str, str]]:
        return [(row["trade_id"], row["quantity"]) for row in self.engine.journal.query_all(
            "SELECT trade_id, quantity FROM fills ORDER BY ts_event, trade_id")]

    def marks(self) -> list[str]:
        return [row["key"] for row in self.engine.journal.query_all(
            "SELECT key FROM meta WHERE key LIKE 'inferred_fill:%' ORDER BY key")]

    def infer(self, quantity: str, filled_after: str, ts_event: str | None = None, trade_id: str = INFERRED_ID) -> None:
        """What the gateway does with an inferred OrderFilled: journal it, then mirror the order's filled quantity."""
        self.engine.ledger.fill_recorded(_inferred(quantity, ts_event or self.TS, trade_id), replayed_filled_after=filled_after)
        self.engine.ledger.intent_event(self.ORDER, "filled" if Decimal(filled_after) == 1 else "partially_filled",
                                 filled=filled_after, venue_order_id="9001")

    def test_the_venue_fill_replaces_the_inferred_one(self) -> None:
        self.infer("1", "1")
        self.assertEqual(self.marks(), [f"inferred_fill:BINANCE:{INFERRED_ID}"])

        self.assertEqual(self.engine.ledger.backfill_venue_fills([_venue("7654321", "1", self.TS)]), 1)

        self.assertEqual(self.fills(), [("7654321", "1")])
        self.assertEqual(self.intent(), {"state": "filled", "filled_quantity": "1"})
        self.assertEqual(self.marks(), [])
        # Later cycles report the same execution again and nothing moves.
        self.assertEqual(self.engine.ledger.backfill_venue_fills([_venue("7654321", "1", self.TS)]), 0)
        self.assertEqual(self.fills(), [("7654321", "1")])

    def test_several_venue_fills_replace_one_inferred_fill(self) -> None:
        """The order traded twice; Nautilus inferred one fill at the average price."""
        self.infer("1", "1")
        self.engine.ledger.backfill_venue_fills([_venue("T-1", "0.4", self.TS), _venue("T-2", "0.6", self.TS)])
        self.assertEqual(self.fills(), [("T-1", "0.4"), ("T-2", "0.6")])
        self.assertEqual(self.intent(), {"state": "filled", "filled_quantity": "1"})

    def test_the_inferred_fill_keeps_what_the_venue_report_does_not_explain(self) -> None:
        """The report lists only part of the order's executions: the rest stays on the placeholder."""
        self.infer("1", "1")
        self.engine.ledger.backfill_venue_fills([_venue("T-1", "0.4", "2026-11-14T10:19:59Z")])
        self.assertEqual(self.fills(), [("T-1", "0.4"), (INFERRED_ID, "0.6")])
        self.assertEqual(self.intent(), {"state": "filled", "filled_quantity": "1"})
        self.assertEqual(self.marks(), [f"inferred_fill:BINANCE:{INFERRED_ID}"])
        self.engine.ledger.backfill_venue_fills([_venue("T-1", "0.4", "2026-11-14T10:19:59Z"), _venue("T-2", "0.6", self.TS)])
        self.assertEqual(self.fills(), [("T-1", "0.4"), ("T-2", "0.6")])
        self.assertEqual(self.marks(), [])

    def test_a_stream_fill_and_an_inferred_fill_are_both_settled_by_the_report(self) -> None:
        stream = _fill("T-1", "0.4", "2026-11-14T10:19:59Z")
        self.engine.ledger.fill_recorded(stream)
        self.engine.ledger.intent_event(self.ORDER, "partially_filled", filled="0.4", venue_order_id="9001")
        self.infer("0.6", "1")
        self.engine.ledger.backfill_venue_fills([_venue("T-1", "0.4", "2026-11-14T10:19:59Z"), _venue("T-2", "0.6", self.TS)])
        self.assertEqual(self.fills(), [("T-1", "0.4"), ("T-2", "0.6")])
        self.assertEqual(self.intent(), {"state": "filled", "filled_quantity": "1"})

    def test_a_fill_replayed_from_the_venue_report_is_not_a_placeholder(self) -> None:
        """Startup replays real executions with the reconciliation flag too. The venue lists them, so they stay."""
        self.engine.ledger.fill_recorded(_fill("T-1", "0.4", "2026-11-14T10:19:59Z"), replayed_filled_after="0.4")
        self.engine.ledger.intent_event(self.ORDER, "partially_filled", filled="0.4", venue_order_id="9001")
        self.engine.ledger.backfill_venue_fills([_venue("T-1", "0.4", "2026-11-14T10:19:59Z"), _venue("T-2", "0.6", self.TS)])
        self.assertEqual(self.fills(), [("T-1", "0.4"), ("T-2", "0.6")])
        self.assertEqual((self.intent()["state"], Decimal(self.intent()["filled_quantity"])), ("filled", Decimal(1)))
        self.assertEqual(self.marks(), [])

    def test_the_closed_position_follows_the_fill_that_replaced_its_closing_fill(self) -> None:
        self.infer("1", "1")
        self.engine.ledger.position_closed({"position_id": "P-1", "ts_closed": self.TS, "instance_id": None,
                                     "instrument_id": BTC, "realized_pnl": "1.5", "currency": "USDT",
                                     "closing_trade_id": INFERRED_ID, "trade_ids": [INFERRED_ID]})
        self.engine.ledger.backfill_venue_fills([_venue("7654321", "1", self.TS)])
        self.assertEqual(self.engine.journal.query_one("SELECT closing_trade_id FROM closed_positions"),
                         {"closing_trade_id": "7654321"})
        items = self.engine.handle_request("fills.list", {"limit": 10}, None)["items"]
        self.assertEqual([(item["trade_id"], item["realized_pnl"]) for item in items], [("7654321", "1.5")])

    def test_an_inferred_fill_with_no_venue_report_stays(self) -> None:
        """Alpaca reports no fills: the inferred fill is all the journal will ever have."""
        self.infer("1", "1")
        self.assertEqual(self.engine.ledger.backfill_venue_fills([]), 0)
        self.assertEqual(self.fills(), [(INFERRED_ID, "1")])

    def test_an_order_counted_twice_by_an_older_runtime_is_repaired_at_start(self) -> None:
        with self.engine.journal.transaction() as tx:
            for row in (_inferred("1", self.TS), {**_venue("7654321", "1", self.TS), "order_type": "MARKET"}):
                row.pop("venue_order_id", None)
                tx.insert("fills", row)
            tx.insert("closed_positions", {"position_id": "P-1", "ts_closed": self.TS, "instance_id": None,
                                           "instrument_id": BTC, "realized_pnl": "1.5", "currency": "USDT",
                                           "closing_trade_id": INFERRED_ID})
            tx.execute("UPDATE intents SET state = 'filled', filled_quantity = '2', reconciled_filled = '2' "
                       "WHERE client_order_id = ?", (self.ORDER,))
            fill_ledger.drop_duplicated_inferred_fills(tx)
        self.assertEqual(self.fills(), [("7654321", "1")])
        self.assertEqual(self.engine.journal.query_one(
            "SELECT filled_quantity, reconciled_filled FROM intents WHERE client_order_id = ?", (self.ORDER,)),
            {"filled_quantity": "1", "reconciled_filled": "1"})
        self.assertEqual(self.engine.journal.query_one("SELECT closing_trade_id FROM closed_positions"),
                         {"closing_trade_id": "7654321"})

    def test_the_start_repair_leaves_orders_within_their_quantity_alone(self) -> None:
        """Two real fills of one order, one of them free and with a UUID id (Bybit), are not a duplicate."""
        with self.engine.journal.transaction() as tx:
            tx.insert("fills", _inferred("0.4", "2026-11-14T10:19:59Z"))
            tx.insert("fills", _fill("T-2", "0.6", self.TS))
            tx.execute("UPDATE intents SET state = 'filled', filled_quantity = '1' WHERE client_order_id = ?",
                       (self.ORDER,))
            fill_ledger.drop_duplicated_inferred_fills(tx)
        self.assertEqual(self.fills(), [(INFERRED_ID, "0.4"), ("T-2", "0.6")])
        self.assertEqual(self.intent(), {"state": "filled", "filled_quantity": "1"})

    def test_the_start_repair_does_not_guess_between_fills_that_all_look_real(self) -> None:
        with self.engine.journal.transaction() as tx:
            tx.insert("fills", _fill("T-1", "1", self.TS))
            tx.insert("fills", _fill("T-2", "1", self.TS))
            tx.execute("UPDATE intents SET state = 'filled', filled_quantity = '2' WHERE client_order_id = ?",
                       (self.ORDER,))
            fill_ledger.drop_duplicated_inferred_fills(tx)
        self.assertEqual(self.fills(), [("T-1", "1"), ("T-2", "1")])
        self.assertEqual(self.intent(), {"state": "filled", "filled_quantity": "2"})


OPEN_PLACEHOLDER = "0b6f6c1e-0d4e-5a8a-9c41-6a1f3f0e2a01"
CLOSE_PLACEHOLDER = "0b6f6c1e-0d4e-5a8a-9c41-6a1f3f0e2a02"


class InferredClosePnlTests(EngineFixture):
    """EP-516: Gate.io fills can only be inferred by Nautilus from order status; a placeholder fill has zero
    commission, and only later does platform reconciliation backfill the venue fills.

    Close P&L must deduct the venue's real commission: when a placeholder is replaced only after the close,
    the close is re-booked; when the venue fills were backfilled before Nautilus inferred, the inferred
    closing fill is not journaled and the close must attach to the order's last real fill rather than be lost.
    Real fills of one order share the same time (a market order matched in one go), so the last one is
    taken by insertion order.
    """

    VENUE, INSTRUMENT, KEY, MULTIPLIER = "GATEIO", "BTC_USDT-PERP.GATEIO", "ta_" + "6" * 32, "0.0001"
    # Open short 136 contracts @ 92000, buy to close @ 91300: price difference 136 x 0.0001 x 700 = 9.52;
    # taker 0.05% commission is 0.6256 on the open and 0.62084 on the close.
    SIZES = {"O-OPEN": ("60", "76"), "O-CLOSE": ("50", "86")}
    TOTAL = "136"
    FEES = {"O-OPEN": ("0.276 USDT", "0.3496 USDT"), "O-CLOSE": ("0.22825 USDT", "0.39259 USDT")}
    GROSS, OPEN_FEES_ONLY, NET = "9.52000000", "8.8944", "8.27356"
    TS = {"O-OPEN": "2026-11-16T03:00:00.250Z", "O-CLOSE": "2026-11-16T03:10:00.500Z"}
    REPORT_TS = {"O-OPEN": "2026-11-16T03:00:02Z", "O-CLOSE": "2026-11-16T03:10:02Z"}
    VENUE_ORDER = {"O-OPEN": "58001", "O-CLOSE": "58002"}
    TRADE_IDS = {"O-OPEN": ("G-1", "G-2"), "O-CLOSE": ("G-3", "G-4")}

    def setUp(self) -> None:
        super().setUp()
        self.engine = self.make_engine(venue=self.VENUE, key=self.KEY)
        for order, side in (("O-OPEN", "SELL"), ("O-CLOSE", "BUY")):
            self.engine.ledger.register_intent({"client_order_id": order, "instance_id": None, "instrument_id": self.INSTRUMENT,
                                         "side": side, "order_type": "MARKET", "quantity": self.TOTAL,
                                         "reduce_only": order == "O-CLOSE", "origin": "strategy"})
            for state in ("submitting", "accepted"):
                self.engine.ledger.intent_event(order, state, venue_order_id=self.VENUE_ORDER[order])

    def fill(self, trade_id: str, order: str, quantity: str, ts_event: str, commission: str) -> dict:
        side, price = ("SELL", "92000") if order == "O-OPEN" else ("BUY", "91300")
        return {"trade_id": trade_id, "venue": self.VENUE, "client_order_id": order, "instrument_id": self.INSTRUMENT,
                "side": side, "quantity": quantity, "price": price, "commission": commission, "order_type": "MARKET",
                "liquidity_side": "TAKER", "ts_event": ts_event}

    def infer(self, order: str) -> None:
        """Nautilus sees the order filled but has no fill details: it synthesizes one fill at the average price, with zero commission, a UUID trade id and the query time."""
        placeholder = OPEN_PLACEHOLDER if order == "O-OPEN" else CLOSE_PLACEHOLDER
        self.engine.ledger.fill_recorded(self.fill(placeholder, order, self.TOTAL, self.REPORT_TS[order], "0.00000000 USDT"),
                                  replayed_filled_after=self.TOTAL)
        self.engine.ledger.intent_event(order, "filled", filled=self.TOTAL, venue_order_id=self.VENUE_ORDER[order])

    def backfill(self, *orders: str) -> None:
        """Platform reconciliation backfills the real fills from the venue fill details."""
        self.engine.ledger.backfill_venue_fills([
            {**self.fill(trade_id, order, size, self.TS[order], fee), "venue_order_id": self.VENUE_ORDER[order],
             "order_type": None}
            for order in orders
            for trade_id, size, fee in zip(self.TRADE_IDS[order], self.SIZES[order], self.FEES[order])])

    def close(self) -> None:
        """The Nautilus position is made of two placeholder fills; with their zero commission it computes a price-difference P&L of 9.52."""
        self.engine.ledger.position_closed({
            "position_id": "P-1", "ts_closed": self.REPORT_TS["O-CLOSE"], "instance_id": None,
            "instrument_id": self.INSTRUMENT, "realized_pnl": self.GROSS, "currency": "USDT",
            "closing_trade_id": CLOSE_PLACEHOLDER, "closing_client_order_id": "O-CLOSE",
            "trade_ids": [OPEN_PLACEHOLDER, CLOSE_PLACEHOLDER], "multiplier": self.MULTIPLIER, "inverse": False,
            "precision": 8})

    def booked(self) -> list[tuple[str, str]]:
        return [(row["closing_trade_id"], row["realized_pnl"])
                for row in self.engine.journal.query_all("SELECT closing_trade_id, realized_pnl FROM closed_positions")]

    def shown(self) -> dict[str, str]:
        items = self.engine.handle_request("fills.list", {"limit": 10}, None)["items"]
        return {item["trade_id"]: item["realized_pnl"] for item in items if item["realized_pnl"] is not None}

    def test_a_close_booked_on_placeholders_is_rebooked_with_the_venue_fees(self) -> None:
        self.infer("O-OPEN")
        self.infer("O-CLOSE")
        self.close()
        self.assertEqual(self.booked(), [(CLOSE_PLACEHOLDER, self.GROSS)])

        self.backfill("O-OPEN", "O-CLOSE")

        self.assertEqual(self.booked(), [("G-4", self.NET)])
        self.assertEqual(self.shown(), {"G-4": self.NET})

    def test_the_closing_fees_are_deducted_when_the_closing_fill_is_replaced_after_the_close(self) -> None:
        """The common order: the opening placeholder was replaced long ago, and at the close only the closing fill is still a placeholder."""
        self.infer("O-OPEN")
        self.backfill("O-OPEN")
        self.infer("O-CLOSE")
        self.close()
        self.assertEqual(self.booked(), [(CLOSE_PLACEHOLDER, self.OPEN_FEES_ONLY)])

        self.backfill("O-CLOSE")

        self.assertEqual(self.booked(), [("G-4", self.NET)])
        self.assertEqual(self.shown(), {"G-4": self.NET})

    def test_a_close_reported_after_its_venue_fills_were_backfilled_is_booked_on_them(self) -> None:
        self.infer("O-OPEN")
        self.backfill("O-OPEN")
        self.backfill("O-CLOSE")
        self.infer("O-CLOSE")  # the journal already holds the order's fills: the placeholder is not recorded
        self.assertNotIn(CLOSE_PLACEHOLDER, {row["trade_id"] for row in self.engine.journal.query_all(
            "SELECT trade_id FROM fills")})

        self.close()

        self.assertEqual(self.booked(), [("G-4", self.NET)])
        self.assertEqual(self.shown(), {"G-4": self.NET})

    def test_a_replacement_leaves_a_close_without_the_replaced_fills_alone(self) -> None:
        """Adjust only by the replaced fills: a later close whose fills did not change keeps the figure Nautilus recorded (including funding and other adjustments) as is."""
        self.infer("O-OPEN")
        self.infer("O-CLOSE")
        self.close()
        for trade_id, side, price, ts_event in (("G-5", "SELL", "90000", "2026-11-16T03:20:00Z"),
                                                ("G-6", "BUY", "89000", "2026-11-16T03:30:00Z")):
            self.engine.ledger.fill_recorded({**self.fill(trade_id, "O-OPEN", self.SIZES["O-OPEN"][0], ts_event, "0.01 USDT"),
                                       "client_order_id": None, "side": side, "price": price})
        self.engine.ledger.position_closed({
            "position_id": "P-2", "ts_closed": "2026-11-16T03:30:00Z", "instance_id": None,
            "instrument_id": self.INSTRUMENT, "realized_pnl": "0.95", "currency": "USDT", "closing_trade_id": "G-6",
            "trade_ids": ["G-5", "G-6"], "multiplier": self.MULTIPLIER, "inverse": False, "precision": 8})

        self.backfill("O-OPEN", "O-CLOSE")

        self.assertEqual(sorted(self.booked()), [("G-4", self.NET), ("G-6", "0.95")])


class BitgetInferredClosePnlTests(InferredClosePnlTests):
    """Bitget likewise gets fills only by inference; quantity is in coins, the multiplier is 1, and the amounts match the Gate.io cases."""

    VENUE, INSTRUMENT, KEY, MULTIPLIER = "BITGET", "BTCUSDT-USDT-FUTURES.BITGET", "ta_" + "7" * 32, "1"
    SIZES = {"O-OPEN": ("0.0060", "0.0076"), "O-CLOSE": ("0.0050", "0.0086")}
    TOTAL = "0.0136"


if __name__ == "__main__":
    unittest.main()
