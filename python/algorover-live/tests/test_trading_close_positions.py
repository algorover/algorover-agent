"""EP-410: a platform flatten places orders for all instruments at once; while the market is closed, orders
the venue has accepted do not count as failures, and rejected ones are named.

OKX (QA 2026-11-12): an isolated-margin closing order opened a reverse short against a cross-margin long.
Closing orders are sent with the margin mode of each position at the venue."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from decimal import Decimal
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from nautilus_trader.model.enums import OrderStatus

from algorover.trading_engine.node import node_host
from algorover_core.trading.footprint import Footprint
from algorover.trading_engine.node.node_host import NodeSession
from algorover.trading_engine.app.operations import StepFailed
from algorover.trading_engine.rules.reconcile import Snapshot
from algorover.venues.okx import account as okx_account
from algorover.trading_engine.node import session_common as node_session_common
from algorover.trading_engine.node.closing import Closing

IWM, IYR, SPY = "IWM:ARCA.ALPACA", "IYR:ARCA.ALPACA", "SPY:ARCA.ALPACA"
ETH, BTC, ETH_SPOT = "ETH-USDT-SWAP.OKX", "BTC-USDT-SWAP.OKX", "ETH-USDT.OKX"
HELD = {IWM: "117", IYR: "-324", SPY: "43"}
CLOSED = {OrderStatus.FILLED, OrderStatus.REJECTED, OrderStatus.DENIED, OrderStatus.CANCELED, OrderStatus.EXPIRED}


class _Order:
    def __init__(self, instrument_id, side, quantity, reduce_only) -> None:
        self.instrument_id = str(instrument_id)
        self.side = side
        self.quantity = quantity
        self.is_reduce_only = reduce_only
        self.status = OrderStatus.INITIALIZED

    @property
    def is_closed(self) -> bool:
        return self.status in CLOSED


class _Actor:
    """The platform strategy: records each order and lets the venue answer per instrument."""

    def __init__(self, answers: dict[str, OrderStatus]) -> None:
        self.answers = answers
        self.submitted: list[str] = []
        self.orders: list[tuple[_Order, dict | None]] = []
        self.order_factory = NS(market=lambda instrument_id, side, quantity, reduce_only=False:
                                _Order(instrument_id, side, quantity, reduce_only))

    def submit_order(self, order: _Order, params: dict | None = None) -> None:
        self.submitted.append(order.instrument_id)
        self.orders.append((order, params))
        order.status = self.answers[order.instrument_id]

    def sent(self) -> list[tuple[str, str, str, dict | None]]:
        return [(order.instrument_id, order.side.name, str(order.quantity), params) for order, params in self.orders]


def _session(positions: dict[str, str], answers: dict[str, OrderStatus], *, not_loaded=(), legs_reader=None,
             venue="ALPACA", holdings: dict[str, dict[str, str]] | None = None, account: tuple[dict, ...] = ()):
    actor = _Actor(answers)
    session = object.__new__(NodeSession)
    session.platform = actor
    session._declared = {}
    session.blueprint = NS(position_legs_reader=legs_reader, venue=venue)
    session._exec_client = lambda: "client"
    session.engine = NS(footprints=lambda: {owner: Footprint({}, {}, held) for owner, held in (holdings or {}).items()})
    session.node = NS(kernel=NS(cache=NS(
        instrument=lambda instrument_id: None if str(instrument_id) in not_loaded
        else NS(make_qty=lambda quantity, round_down=False: quantity))))
    session.gateway = NS(platform=lambda instance_id, command_id=None: nullcontext())

    async def snapshot(instruments=None):
        return Snapshot((), positions, frozenset(), True, tuple(instruments or ()), account)

    session.snapshots._snapshot = snapshot
    return session, actor


def _close(session, instruments=(IWM, IYR, SPY)):
    return asyncio.run(session.closing._close_positions(list(instruments), None, "cmd"))


class ClosePositionsTests(unittest.TestCase):
    def setUp(self) -> None:
        wait = patch.object(node_session_common, "CLOSE_WAIT", 0.05)
        wait.start()
        self.addCleanup(wait.stop)

    def test_a_resting_order_does_not_block_the_other_markets(self) -> None:
        """The venue holds the first market order until the session opens; the others still go out."""
        session, actor = _session(HELD, {IWM: OrderStatus.ACCEPTED, IYR: OrderStatus.FILLED, SPY: OrderStatus.FILLED})
        self.assertTrue(_close(session))
        self.assertEqual(actor.submitted, [IWM, IYR, SPY])

    def test_every_market_resting_is_not_a_failure(self) -> None:
        session, actor = _session(HELD, {market: OrderStatus.ACCEPTED for market in HELD})
        self.assertTrue(_close(session))
        self.assertEqual(actor.submitted, [IWM, IYR, SPY])

    def test_a_refused_market_is_named_and_the_others_still_go_out(self) -> None:
        session, actor = _session(HELD, {IWM: OrderStatus.ACCEPTED, IYR: OrderStatus.REJECTED, SPY: OrderStatus.FILLED})
        with self.assertRaises(StepFailed) as failure:
            _close(session)
        self.assertIn(f"{IYR}: rejected", str(failure.exception))
        self.assertNotIn(IWM, str(failure.exception))
        self.assertNotIn(SPY, str(failure.exception))
        self.assertEqual(actor.submitted, [IWM, IYR, SPY])

    def test_an_order_the_venue_never_acknowledged_is_a_failure(self) -> None:
        session, actor = _session(HELD, {IWM: OrderStatus.ACCEPTED, IYR: OrderStatus.FILLED, SPY: OrderStatus.SUBMITTED})
        with self.assertRaises(StepFailed) as failure:
            _close(session)
        self.assertIn(f"{SPY}: not acknowledged", str(failure.exception))
        self.assertEqual(actor.submitted, [IWM, IYR, SPY])

    def test_a_market_that_is_not_loaded_does_not_stop_the_rest(self) -> None:
        session, actor = _session(HELD, {IWM: OrderStatus.FILLED, IYR: OrderStatus.FILLED, SPY: OrderStatus.FILLED},
                                  not_loaded=(IYR,))
        with self.assertRaises(StepFailed) as failure:
            _close(session)
        self.assertIn(f"{IYR}: instrument not loaded", str(failure.exception))
        self.assertEqual(actor.submitted, [IWM, SPY])

    def test_flat_markets_get_no_order(self) -> None:
        session, actor = _session({IWM: "0", IYR: "0"}, {})
        self.assertTrue(_close(session, (IWM, IYR)))
        self.assertEqual(actor.submitted, [])


def _legs(venue: dict[str, list[tuple[str, str]]], asked: list | None = None):
    """The venue's raw positions per symbol: ``(signed quantity, margin mode)``."""
    async def read(client, symbols):
        if asked is not None:
            asked.append((client, symbols))
        return {symbol: [{"quantity": quantity, "margin_mode": mode} for quantity, mode in rows]
                for symbol, rows in venue.items() if symbol in symbols}
    return read


class MarginModeCloseTests(unittest.TestCase):
    """A venue that keeps a position per margin mode: each close order names its position's mode."""

    def setUp(self) -> None:
        wait = patch.object(node_session_common, "CLOSE_WAIT", 0.05)
        wait.start()
        self.addCleanup(wait.stop)

    def test_a_cross_long_is_closed_in_cross_margin(self) -> None:
        """The ticket: a cross long closed by an isolated order opens an isolated short instead."""
        asked: list = []
        session, actor = _session({ETH: "51.752"}, {ETH: OrderStatus.FILLED},
                                  legs_reader=_legs({"ETH-USDT-SWAP": [("51.752", "cross")]}, asked))
        self.assertTrue(_close(session, (ETH,)))
        self.assertEqual(actor.sent(), [(ETH, "SELL", "51.752", {"td_mode": "cross"})])
        self.assertTrue(actor.orders[0][0].is_reduce_only)
        self.assertEqual(asked, [("client", ["ETH-USDT-SWAP"])])

    def test_an_isolated_short_is_closed_in_isolated_margin(self) -> None:
        session, actor = _session({ETH: "-3"}, {ETH: OrderStatus.FILLED},
                                  legs_reader=_legs({"ETH-USDT-SWAP": [("-3", "isolated")]}))
        self.assertTrue(_close(session, (ETH,)))
        self.assertEqual(actor.sent(), [(ETH, "BUY", "3", {"td_mode": "isolated"})])

    def test_a_cross_and_an_isolated_position_each_get_their_own_order(self) -> None:
        session, actor = _session({ETH: "5"}, {ETH: OrderStatus.FILLED},
                                  legs_reader=_legs({"ETH-USDT-SWAP": [("2", "cross"), ("3", "isolated")]}))
        self.assertTrue(_close(session, (ETH,)))
        self.assertEqual(actor.sent(), [(ETH, "SELL", "2", {"td_mode": "cross"}),
                                        (ETH, "SELL", "3", {"td_mode": "isolated"})])

    def test_a_spot_holding_keeps_the_adapters_own_mode(self) -> None:
        """The reader leaves a spot symbol out: one order, no margin mode."""
        session, actor = _session({ETH_SPOT: "1.5", ETH: "2"}, {ETH_SPOT: OrderStatus.FILLED, ETH: OrderStatus.FILLED},
                                  legs_reader=_legs({"ETH-USDT-SWAP": [("2", "cross")]}))
        self.assertTrue(_close(session, (ETH_SPOT, ETH)))
        self.assertEqual(actor.sent(), [(ETH_SPOT, "SELL", "1.5", None), (ETH, "SELL", "2", {"td_mode": "cross"})])

    def test_no_order_goes_out_when_the_margin_modes_cannot_be_read(self) -> None:
        async def unread(client, symbols):
            raise TimeoutError

        session, actor = _session({ETH: "2"}, {ETH: OrderStatus.FILLED}, legs_reader=unread)
        with self.assertRaises(StepFailed) as failure:
            _close(session, (ETH,))
        self.assertIn("margin modes not read (TimeoutError)", str(failure.exception))
        self.assertEqual(actor.submitted, [])

    def test_a_position_that_changed_between_the_reads_is_named_and_the_others_still_close(self) -> None:
        """The snapshot said 2 but the venue now holds 1 (or nothing): no blind order for that market."""
        session, actor = _session({ETH: "2", BTC: "1"}, {ETH: OrderStatus.FILLED, BTC: OrderStatus.FILLED},
                                  legs_reader=_legs({"ETH-USDT-SWAP": [], "BTC-USDT-SWAP": [("1", "isolated")]}))
        with self.assertRaises(StepFailed) as failure:
            _close(session, (ETH, BTC))
        self.assertIn(f"{ETH}: position changed", str(failure.exception))
        self.assertEqual(actor.sent(), [(BTC, "SELL", "1", {"td_mode": "isolated"})])

    def test_flat_markets_do_not_read_the_venue(self) -> None:
        asked: list = []
        session, actor = _session({ETH: "0"}, {}, legs_reader=_legs({}, asked))
        self.assertTrue(_close(session, (ETH,)))
        self.assertEqual((actor.submitted, asked), ([], []))


class OkxPositionLegsTests(unittest.TestCase):
    """``GET /api/v5/account/positions`` -> each contract position with its margin mode."""

    def _read(self, items, symbols):
        from algorover.venues import account_readers

        async def signed_get(config, path):
            self.assertEqual(path, "/api/v5/account/positions")
            return items

        with patch.object(okx_account, "_okx_signed_get", signed_get):
            return asyncio.run(okx_account.read_okx_position_legs(NS(), symbols))

    def test_the_ticket_account_reads_as_two_positions(self) -> None:
        items = [
            {"instId": "ETH-USDT-SWAP", "instType": "SWAP", "mgnMode": "isolated", "posSide": "net", "pos": "-51.752"},
            {"instId": "ETH-USDT-SWAP", "instType": "SWAP", "mgnMode": "cross", "posSide": "net", "pos": "51.752"},
            {"instId": "SOL-USDT-SWAP", "instType": "SWAP", "mgnMode": "cross", "posSide": "net", "pos": "9"},
        ]
        self.assertEqual(self._read(items, ["ETH-USDT-SWAP"]), {"ETH-USDT-SWAP": [
            {"quantity": "-51.752", "margin_mode": "isolated"}, {"quantity": "51.752", "margin_mode": "cross"}]})

    def test_a_contract_without_a_position_is_empty_and_a_spot_symbol_is_left_out(self) -> None:
        items = [{"instId": "BTC-USDT-SWAP", "instType": "SWAP", "mgnMode": "cross", "posSide": "net", "pos": "0"},
                 {"instId": "ETH-USDT", "instType": "MARGIN", "mgnMode": "cross", "posSide": "net", "pos": "1"}]
        self.assertEqual(self._read(items, ["BTC-USDT-SWAP", "ETH-USDT", "BTC-USDT-261225"]),
                         {"BTC-USDT-SWAP": [], "BTC-USDT-261225": []})

    def test_a_long_short_mode_short_leg_is_negative(self) -> None:
        items = [{"instId": "ETH-USDT-SWAP", "instType": "SWAP", "mgnMode": "cross", "posSide": "short", "pos": "4"}]
        self.assertEqual(self._read(items, ["ETH-USDT-SWAP"]),
                         {"ETH-USDT-SWAP": [{"quantity": "-4", "margin_mode": "cross"}]})

    def test_an_answer_without_a_usable_size_or_mode_is_refused(self) -> None:
        from algorover.venues.account_readers import AccountSnapshotError

        for item in ({"instId": "ETH-USDT-SWAP", "instType": "SWAP", "mgnMode": "cross", "pos": "abc"},
                     {"instId": "ETH-USDT-SWAP", "instType": "SWAP", "mgnMode": "", "pos": "1"}):
            with self.subTest(item=item), self.assertRaises(AccountSnapshotError):
                self._read([item], ["ETH-USDT-SWAP"])


class BlueprintReaderTests(unittest.TestCase):
    def test_only_okx_reads_positions_per_margin_mode(self) -> None:
        from algorover.venues import account_readers
        from algorover.venues.registry import venue_hook

        def _position_legs_reader(venue):
            return venue_hook(venue, "account", "position_legs")

        for venue in ("BINANCE", "BYBIT", "BITGET", "GATEIO", "HYPERLIQUID", "ALPACA"):
            self.assertIsNone(_position_legs_reader(venue), venue)
        seen: list = []

        async def legs(config, symbols):
            seen.append((config, symbols))
            return {}

        with patch.object(okx_account, "read_okx_position_legs", legs):
            asyncio.run(_position_legs_reader("OKX")(NS(_config="config"), ["ETH-USDT-SWAP"]))
        self.assertEqual(seen, [("config", ["ETH-USDT-SWAP"])])


USDT_KRW = "USDT-KRW.UPBIT"
WALLET = ({"currency": "KRW", "total": "9533", "free": "9533"}, {"currency": "USDT", "total": "8", "free": "8"})


class SpotFlattenTests(unittest.TestCase):
    """EP-557: Upbit reports no spot positions; flatten sells what the instance bought and keeps older coins."""

    def setUp(self) -> None:
        wait = patch.object(node_session_common, "CLOSE_WAIT", 0.05)
        wait.start()
        self.addCleanup(wait.stop)

    def test_the_instances_own_holding_is_sold_and_older_wallet_coins_stay(self) -> None:
        session, actor = _session({}, {USDT_KRW: OrderStatus.FILLED}, venue="UPBIT",
                                  holdings={"si_a": {USDT_KRW: "4"}}, account=WALLET)
        self.assertTrue(asyncio.run(session.closing._close_positions([USDT_KRW], "si_a", "cmd")))
        self.assertEqual(actor.sent(), [(USDT_KRW, "SELL", "4", None)])
        self.assertFalse(actor.orders[0][0].is_reduce_only)

    def test_never_more_than_the_wallet_has_free(self) -> None:
        session, actor = _session({}, {USDT_KRW: OrderStatus.FILLED}, venue="UPBIT", holdings={"si_a": {USDT_KRW: "4"}},
                                  account=({"currency": "USDT", "total": "4", "free": "2.5"},))
        self.assertTrue(asyncio.run(session.closing._close_positions([USDT_KRW], "si_a", "cmd")))
        self.assertEqual(actor.sent(), [(USDT_KRW, "SELL", "2.5", None)])

    def test_an_instrument_flatten_sells_no_wallet_coins(self) -> None:
        session, actor = _session({}, {}, venue="UPBIT", holdings={"si_a": {USDT_KRW: "4"}}, account=WALLET)
        self.assertTrue(asyncio.run(session.closing._close_positions([USDT_KRW], None, "cmd")))
        self.assertEqual(actor.submitted, [])

    def test_an_instance_that_bought_nothing_sells_nothing(self) -> None:
        session, actor = _session({}, {}, venue="UPBIT", holdings={}, account=WALLET)
        self.assertTrue(asyncio.run(session.closing._close_positions([USDT_KRW], "si_a", "cmd")))
        self.assertEqual(actor.submitted, [])


if __name__ == "__main__":
    unittest.main()
