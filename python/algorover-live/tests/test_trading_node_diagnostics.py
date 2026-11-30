"""What a failed node startup reports about each venue client's connect (node_host)."""

from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from algorover.trading_engine.node.node_host import NodeSession
from algorover.trading_engine.node.connect_diagnostics import (
    _ConnectRecord,
    _connect_outcome,
    _logged_refusal,
    _nautilus_log_mark,
    _recording_connect,
)
from algorover.trading_engine.node.session_common import _position_check_interval, clear_adapter_caches
from algorover.trading_engine.venue_specific import node_venue
from algorover.trading_engine.venue_specific.hyperliquid import node as hyperliquid
from algorover.trading_engine.node import session_common as node_session_common
from algorover.trading_engine.node.build import Build
from algorover.trading_engine.node.startup import Startup


class _WebSocket:
    url = "wss://wspap.okx.com:8443/ws/v5/private?token=secret"

    async def wait_until_active(self) -> None:
        await asyncio.Event().wait()


class _Client:
    def __init__(self, error: Exception | None = None) -> None:
        self._ws_client = _WebSocket()
        self._error = error

    async def _connect(self) -> None:
        await self._update_account_state()
        await self._ws_client.wait_until_active()

    async def _update_account_state(self) -> None:
        if self._error is not None:
            raise self._error


def _outcome(client: _Client) -> str:
    async def scenario() -> str:
        record = _ConnectRecord("execution", "OKX")
        task = asyncio.ensure_future(_recording_connect(client._connect, record)())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        outcome = _connect_outcome(record, 30.0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return outcome

    return asyncio.run(scenario())


class ConnectOutcomeTests(unittest.TestCase):
    def test_a_hung_connect_names_the_step_and_the_endpoint(self) -> None:
        self.assertEqual(
            _outcome(_Client()),
            "no answer within 30 s at `self._ws_client.wait_until_active() → asyncio.Event().wait()` "
            "(wss://wspap.okx.com:8443/ws/v5/private?…)")

    def test_a_failed_connect_names_the_error_without_secrets_and_its_step(self) -> None:
        outcome = _outcome(_Client(ConnectionError("401 api_key=abc123 for https://www.okx.com/api?sign=xyz")))
        self.assertEqual(outcome, "ConnectionError: 401 api_key=[REDACTED] for https://www.okx.com/api?… "
                                  "at `self._update_account_state() → raise self._error` after 0.0 s")

    def test_a_request_cancelled_by_the_shutdown_names_the_step_it_waited_on(self) -> None:
        """Nautilus cancels the pending request when the node gives up: the step is the cause."""
        record = _ConnectRecord("execution", "OKX", error=ValueError("Request canceled: Adapter disconnecting or shutting down"),
                                raised_at="self._update_account_state() → raise self._error", failed_after=30.2)
        self.assertEqual(_connect_outcome(record, 30.0),
                         "no answer within 30 s at `self._update_account_state() → raise self._error`")

    def test_an_early_cancellation_is_reported_as_it_is(self) -> None:
        """A request refused at once (a client cancelled by an earlier node) is not a timeout."""
        outcome = _outcome(_Client(ValueError("Request canceled: Adapter disconnecting or shutting down")))
        self.assertEqual(outcome, "ValueError: Request canceled: Adapter disconnecting or shutting down "
                                  "at `self._update_account_state() → raise self._error` after 0.0 s")


class AdapterCacheTests(unittest.TestCase):
    def test_each_node_gets_new_adapter_http_clients(self) -> None:
        """OKX's disconnect cancels its HTTP client for good; the next node must not reuse it."""
        from nautilus_trader.adapters.okx.factories import get_cached_okx_http_client
        from nautilus_trader.core import nautilus_pyo3 as native

        arguments = dict(api_key="k", api_secret="s", api_passphrase="p", environment=native.OKXEnvironment.DEMO)
        first = get_cached_okx_http_client(**arguments)
        self.assertIs(get_cached_okx_http_client(**arguments), first)  # the factory's own cache
        first.cancel_all_requests()                                      # the stopping node's disconnect
        clear_adapter_caches()
        self.assertIsNot(get_cached_okx_http_client(**arguments), first)

    def test_a_connect_that_never_started(self) -> None:
        self.assertEqual(_connect_outcome(_ConnectRecord("market data", "OKX"), 30.0), "did not start connecting")


class _InstrumentId:
    def __init__(self, text: str, venue: str) -> None:
        self.text, self.venue = text, venue

    def __str__(self) -> str:
        return self.text


def _session(account_reader, *, state: str = "running", reports_error: Exception | None = None,
             venue: str = "OKX", fills: list | None = None, engine=None, client=None):
    """A NodeSession with only what ``_snapshot`` reads: a connected execution client and a clock."""
    from datetime import datetime, timezone
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock, Mock

    from algorover.trading_engine.node.node_host import NodeSession

    reports = AsyncMock(side_effect=reports_error, return_value=[])
    client = client or NS(generate_order_status_reports=reports,
                          generate_position_status_reports=AsyncMock(return_value=[]),
                          generate_fill_reports=AsyncMock(return_value=fills or []))
    session = object.__new__(NodeSession)
    session.node = NS(kernel=NS(exec_engine=NS(check_connected=lambda: True, _clients={venue: client}),
                                clock=NS(timestamp_ns=lambda: 0, utc_now=lambda: datetime.now(timezone.utc))))
    session.blueprint = NS(venue=venue, instruments=("BTC-USDT-SWAP.OKX",), account_reader=account_reader)
    session.engine = engine or NS(note=Mock(), account_updated=Mock())
    session._state, session._hedged, session._health_detail = state, set(), ""
    session._dydx_demo_session, session._account_tried_at = None, 0.0
    session._commission_history_checked = False
    session._via_company_proxy = False
    return session


class NodeStartRefusalTests(unittest.TestCase):
    """Hyperliquid: the address and the key are checked before the node connects, once per start."""

    def session(self, venue="HYPERLIQUID"):
        from types import SimpleNamespace as NS
        from unittest.mock import Mock

        session = _session(None, venue=venue, engine=NS(node_phase=Mock(), note=Mock()))
        session.blueprint.exec_clients = {venue: NS()}
        return session

    def test_a_refused_account_ends_the_start_with_its_reason_and_never_connects(self) -> None:
        from unittest.mock import AsyncMock, Mock, patch

        from algorover.venues.hyperliquid.account import OwnershipProblem

        session = self.session()
        session.node.kernel.start_async = Mock(side_effect=AssertionError("must not connect"))
        problem = OwnershipProblem("account_address_is_agent", "agent", "0xAAAA…aaaa")
        with patch("algorover.venues.hyperliquid.account.read_ownership", AsyncMock(return_value=problem)), \
                self.assertLogs("algorover.trading_engine.node", "WARNING"):
            self.assertEqual(asyncio.run(session._main()), "account_address_is_agent")
        session.engine.node_phase.assert_called_once_with(
            "connecting", "account_address_is_agent", {"role": "agent", "account": "0xAAAA…aaaa"})

    def test_no_answer_is_no_finding(self) -> None:
        from unittest.mock import AsyncMock, patch

        session = self.session()
        with patch("algorover.venues.hyperliquid.account.read_ownership", AsyncMock(side_effect=TimeoutError())), \
                self.assertLogs("algorover.trading_engine.node", "WARNING"):
            self.assertIsNone(asyncio.run(hyperliquid.ownership_refusal(session)))
        session.engine.node_phase.assert_not_called()

    def test_other_venues_are_not_asked(self) -> None:
        from unittest.mock import AsyncMock, patch

        read = AsyncMock(return_value=None)
        with patch("algorover.venues.hyperliquid.account.read_ownership", read):
            self.assertIsNone(asyncio.run(node_venue("OKX", None).ownership_refusal(self.session("OKX"))))
        read.assert_not_called()

    def test_an_empty_account_at_startup_has_its_own_reason(self) -> None:
        from algorover.venues.account_readers import AccountSnapshotError

        async def empty(client):
            raise AccountSnapshotError("empty_response")

        for reader, expected in ((empty, "account_empty"), (None, "account_unavailable")):
            with self.subTest(expected=expected):
                session = self.session("OKX")
                if reader is None:
                    async def refused(client):
                        raise AccountSnapshotError("venue_error", venue_code="50011")
                    reader = refused
                session.blueprint.account_reader = reader
                session._trader_start_requested = True
                from unittest.mock import AsyncMock
                session.node.kernel.start_async = AsyncMock()

                async def scenario():
                    session._stop_event = asyncio.Event()
                    return await session._main()

                with self.assertLogs("algorover.trading_engine.node", "WARNING"):
                    self.assertEqual(asyncio.run(scenario()), expected)
                self.assertEqual(session.engine.node_phase.call_args.args[:2], ("syncing", expected))


class BuildReportsTests(unittest.TestCase):
    """A rebuild after a startup failure reports ``connecting`` with the previous reason, not a blank one."""

    def test_build_keeps_the_carried_failure_reason(self) -> None:
        from types import SimpleNamespace as NS
        from unittest.mock import Mock

        from algorover.trading_engine.node.node_host import NodeSession

        engine = NS(node_phase=Mock(), node_instruments=lambda: [], phase="connecting",
                    phase_reason="position_mode_unsupported", phase_parameters={"venue": "BINANCE", "required": "one_way"})
        session = object.__new__(NodeSession)
        session.engine = engine
        session._instances = []
        session.runner = NS(_blueprint_factory=Mock(side_effect=RuntimeError("stop here: the blueprint is not under test")))
        with self.assertRaises(RuntimeError):
            Build(session)._build(asyncio.new_event_loop())
        engine.node_phase.assert_called_once_with("connecting", "position_mode_unsupported",
                                                  {"venue": "BINANCE", "required": "one_way"})
        self.assertEqual(session._end_reason, "node_configuration_invalid")


class GateConditionSnapshotTests(unittest.TestCase):
    def test_gate_keeps_full_close_order_and_counts_unloaded_order_for_account(self) -> None:
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock

        from nautilus_trader.model.enums import OrderSide, OrderStatus

        btc, eth = "BTC_USDT-PERP.GATEIO", "ETH_USDT-PERP.GATEIO"
        full_close = NS(instrument_id=btc, venue_order_id="9", client_order_id=None,
                        order_side=OrderSide.NO_ORDER_SIDE, order_status=OrderStatus.ACCEPTED,
                        quantity=0, filled_qty=0, reduce_only=True)
        unloaded = NS(instrument_id=eth, order_status=OrderStatus.ACCEPTED)
        client = NS(generate_order_status_reports=AsyncMock(),
                    generate_account_order_status_reports=AsyncMock(side_effect=[
                        [full_close, unloaded], [unloaded],
                    ]),
                    generate_position_status_reports=AsyncMock(return_value=[]),
                    generate_fill_reports=AsyncMock(return_value=[]))
        session = _session(AsyncMock(return_value=[]), venue="GATEIO", client=client)
        session.blueprint.instruments = (btc,)

        # The close-all order counts toward the target instrument. Open orders on other instruments still
        # take part in the whole-account flat proof.
        snapshot = asyncio.run(session.snapshots._snapshot())
        self.assertTrue(snapshot.healthy)
        self.assertEqual([(row.venue_order_id, row.quantity) for row in snapshot.open_orders], [("9", "0")])
        self.assertFalse(snapshot.account_clear)
        snapshot = asyncio.run(session.snapshots._snapshot())
        self.assertTrue(snapshot.healthy)
        self.assertEqual(snapshot.open_orders, ())
        self.assertFalse(snapshot.account_clear)
        client.generate_order_status_reports.assert_not_awaited()

    def test_only_gate_uses_uncached_cancel_for_target_instrument(self) -> None:
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock, Mock

        from nautilus_trader.model.identifiers import InstrumentId

        for venue in ("GATEIO", "BINANCE"):
            with self.subTest(venue=venue):
                hook = AsyncMock(return_value=True)
                session = _session(None, venue=venue, client=NS(cancel_uncached_price_orders=hook))
                session.node.kernel.cache = NS(orders_open=Mock(return_value=[]))
                session.closing._cancel = AsyncMock(return_value=True)
                symbol = f"BTC_USDT-PERP.{venue}"
                self.assertTrue(asyncio.run(session.closing._cancel_instrument_orders([symbol], "old", "stop")))
                if venue == "GATEIO":
                    hook.assert_awaited_once_with([InstrumentId.from_str(symbol)], frozenset())
                else:
                    hook.assert_not_awaited()


class AccountRefreshTests(unittest.TestCase):
    """The account card's equity: the running node reads the account alone between reconciliations."""

    ROWS = [{"currency": "USDT", "total": "930.92", "equity": "928.42", "unrealized_pnl": "-2.5"}]

    def watch(self, session, seconds: float = 0.3) -> None:
        from unittest.mock import patch

        from algorover.trading_engine.node import node_host

        async def run() -> None:
            task = asyncio.ensure_future(session.monitoring._account_watch())
            await asyncio.sleep(seconds)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        with patch.object(node_session_common, "ACCOUNT_REFRESH_SECONDS", 0.05):
            asyncio.run(run())

    def test_the_account_is_read_again_and_again_and_handed_to_the_engine(self) -> None:
        from unittest.mock import AsyncMock

        reader = AsyncMock(return_value=self.ROWS)
        session = _session(reader)
        self.watch(session)
        self.assertGreaterEqual(reader.await_count, 2)
        self.assertLessEqual(reader.await_count, 8)  # paced by the interval, not a busy loop
        session.engine.account_updated.assert_called_with(self.ROWS)
        self.assertEqual(session.engine.account_updated.call_count, reader.await_count)

    def test_a_read_just_made_by_a_reconciliation_is_not_repeated(self) -> None:
        import time
        from unittest.mock import AsyncMock

        reader = AsyncMock(return_value=self.ROWS)
        session = _session(reader)
        session._account_tried_at = time.monotonic() + 60  # as if a reconciliation keeps reading it
        self.watch(session, 0.2)
        reader.assert_not_awaited()

    def test_failed_reads_keep_the_last_account_and_log_once(self) -> None:
        from unittest.mock import AsyncMock

        reader = AsyncMock(side_effect=ConnectionError("down"))
        session = _session(reader)
        with self.assertLogs("algorover.trading_engine.node", "INFO") as logged:
            self.watch(session)
        self.assertGreaterEqual(reader.await_count, 2)
        session.engine.account_updated.assert_not_called()
        self.assertEqual([record.getMessage().split(":")[0] for record in logged.records], ["account refresh failed"])

    def test_a_reconciliation_hands_over_its_own_account_read_once_the_node_runs(self) -> None:
        async def reader(client):
            return self.ROWS

        running = _session(reader)
        self.assertTrue(asyncio.run(running.snapshots._snapshot()).healthy)
        running.engine.account_updated.assert_called_once_with(self.ROWS)
        self.assertGreater(running._account_tried_at, 0)
        # Before the node is ready the venue account is not bound to this trading account yet.
        starting = _session(reader, state="building")
        asyncio.run(starting.snapshots._snapshot())
        starting.engine.account_updated.assert_not_called()

    def test_the_dydx_demo_account_is_only_read_inside_its_verified_session(self) -> None:
        from unittest.mock import AsyncMock

        reader = AsyncMock(return_value=self.ROWS)
        session = _session(reader)
        session.blueprint.venue = "DYDX"
        session.engine.config = NS(venue="DYDX", mode="demo")
        session._dydx_demo_session = object()
        self.watch(session, 0.15)
        reader.assert_not_awaited()


class SnapshotProblemTests(unittest.TestCase):
    """An unhealthy cycle says why: classified, with a reference that finds its log line."""

    def test_account_clear_includes_orders_and_gross_positions_outside_covered_instruments(self) -> None:
        """EP-355: an empty filtered strategy snapshot must not hide open orders or two-sided positions on the account's other instruments."""
        from decimal import Decimal
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock

        from nautilus_trader.model.enums import OrderStatus, PositionSide

        async def rows(client):
            return []

        foreign = "ETH-USDT-SWAP.OKX"
        order = NS(instrument_id=foreign, order_status=OrderStatus.ACCEPTED)
        long = NS(instrument_id=foreign, position_side=PositionSide.LONG,
                  quantity=NS(as_decimal=lambda: Decimal(1)))
        short = NS(instrument_id=foreign, position_side=PositionSide.SHORT,
                   quantity=NS(as_decimal=lambda: Decimal(1)))
        for orders, positions, clear in (([], [], True), ([order], [], False),
                                         ([], [long], False), ([], [long, short], False)):
            with self.subTest(orders=len(orders), positions=len(positions)):
                client = NS(generate_order_status_reports=AsyncMock(return_value=orders),
                            generate_position_status_reports=AsyncMock(return_value=positions),
                            generate_fill_reports=AsyncMock(return_value=[]))
                snapshot = asyncio.run(_session(rows, client=client).snapshots._snapshot())
                self.assertTrue(snapshot.healthy)
                self.assertEqual((snapshot.open_orders, snapshot.positions), ((), {}))
                self.assertIs(snapshot.account_clear, clear)
                # Reuse the account report queries made once each per cycle; no extra API call is added.
                client.generate_order_status_reports.assert_awaited_once()
                client.generate_position_status_reports.assert_awaited_once()
                self.assertIsNone(client.generate_position_status_reports.call_args.args[0].instrument_id)

    def test_an_account_read_without_an_answer_is_classified_and_logged_with_a_reference(self) -> None:
        from nautilus_trader.core import nautilus_pyo3 as native

        async def no_answer(client):
            raise native.HttpError("error sending request for url (https://www.okx.com/api/v5/account/balance)")

        with self.assertLogs("algorover.trading_engine.node", "WARNING") as logged:
            snapshot = asyncio.run(_session(no_answer).snapshots._snapshot())
        problem = snapshot.problem
        self.assertFalse(snapshot.healthy)
        self.assertEqual((problem["step"], problem["stage"], problem["code"], problem["venue_code"]),
                         ("account_read", "running", "network_unreachable", None))
        self.assertEqual(problem["detail"],
                         "HttpError: error sending request for url (https://www.okx.com/api/v5/account/balance)")
        self.assertRegex(problem["diagnostic_ref"], r"^[0-9a-f]{8}$")
        record = logged.records[0]
        self.assertEqual(record.getMessage(), "account read failed: network_unreachable")
        self.assertEqual(record.params, {"venue": "OKX", **problem})

    def test_the_startup_detail_names_the_class_the_venue_code_and_the_reference(self) -> None:
        from algorover.venues.account_readers import AccountSnapshotError

        async def refused(client):
            raise AccountSnapshotError("venue_error", venue_code="50011")

        session = _session(refused, state="building")
        with self.assertLogs("algorover.trading_engine.node", "WARNING"):
            problem = asyncio.run(session.snapshots._snapshot()).problem
        self.assertEqual((problem["stage"], problem["code"]), ("startup", "venue_rate_limited"))
        self.assertEqual(session._health_detail,
                         f"account read failed: venue_rate_limited 50011 [{problem['diagnostic_ref']}] "
                         "AccountSnapshotError: venue_error")

    def test_a_failed_read_says_whether_the_algorover_proxy_carried_it(self) -> None:
        async def no_answer(client):
            raise ConnectionResetError("connection reset")

        session = _session(no_answer)
        self.assertIs(asyncio.run(session.snapshots._snapshot()).problem["via_company_proxy"], False)
        session._via_company_proxy = True
        self.assertIs(asyncio.run(session.snapshots._snapshot()).problem["via_company_proxy"], True)

    def test_a_failed_report_query_is_the_cause(self) -> None:
        async def rows(client):
            return [{"currency": "USDT", "total": "1"}]

        with self.assertLogs("algorover.trading_engine.node", "WARNING"):
            snapshot = asyncio.run(_session(rows, reports_error=TimeoutError()).snapshots._snapshot())
        self.assertEqual((snapshot.healthy, snapshot.problem["step"], snapshot.problem["code"]),
                         (False, "report_query", "read_timeout"))

    def test_a_refused_position_query_is_a_failed_cycle_not_a_flat_account(self) -> None:
        """Binance refused positionRisk with -1021 after a network stall (2026-11-23). The adapter used to
        answer an empty list, which reads as a flat account; it now raises, the cycle is unhealthy and
        the recorded exposure is left as it was."""
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock, Mock

        from nautilus_trader.adapters.binance.execution import BinanceCommonExecutionClient
        from nautilus_trader.adapters.binance.http.error import BinanceClientError

        from algorover.trading_engine.rules.reconcile import claim

        async def rows(client):
            return [{"currency": "USDT", "total": "1"}]

        refused = BinanceClientError(status=400, headers={}, message={
            "code": -1021, "msg": "Timestamp for this request is outside of the recvWindow."})
        adapter = NS(_log=Mock(), _get_binance_position_status_reports=AsyncMock(side_effect=refused))
        client = NS(generate_order_status_reports=AsyncMock(return_value=[]),
                    generate_fill_reports=AsyncMock(return_value=[]),
                    generate_position_status_reports=lambda command:
                        BinanceCommonExecutionClient.generate_position_status_reports(adapter, command))
        session = _session(rows, venue="BINANCE", client=client)
        market = "ETHUSDT-PERP.BINANCE"
        session.blueprint.instruments = (market,)

        with self.assertLogs("algorover.trading_engine.node", "WARNING"):
            snapshot = asyncio.run(session.snapshots._snapshot())

        self.assertEqual((snapshot.healthy, snapshot.problem["step"], snapshot.problem["report_kind"]),
                         (False, "report_query", "positions"))
        self.assertIsNot(snapshot.account_clear, True)
        recorded = {market: {"state": "owned", "instance_id": "si_1", "position_qty": "8.619", "open_orders": 0,
                             "unconfirmed_cycles": 0, "detail": {}}}
        update, = claim(snapshot, intents_by_client_order_id={}, previous=recorded,
                        running_instances={market: {"si_1"}})
        self.assertEqual((update.state, update.instance_id, update.position_qty, update.unconfirmed_cycles,
                          update.discrepancy), ("owned", "si_1", "8.619", 0, None))

    def test_venue_reports_are_matched_to_intents_by_venue_order_id(self) -> None:
        """The snapshot names orders and fills by the journal's client order id, not by the venue's
        echo of it (Gate.io keeps 28 bytes): otherwise our open order is foreign and our fill is unseen."""
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock, Mock

        from nautilus_trader.model.enums import OrderSide, OrderStatus

        async def rows(client):
            return [{"currency": "USDT", "total": "1"}]

        full = "O-20261103-115501-001-abcdef-1"
        order = NS(client_order_id=full[:28], venue_order_id="123456", instrument_id="BTC-USDT-SWAP.OKX",
                   order_side=OrderSide.SELL, quantity="1", filled_qty="0", reduce_only=False,
                   order_status=OrderStatus.ACCEPTED)
        fill = NS(client_order_id=full[:28], venue_order_id="123455", trade_id="7", commission=None)
        client = NS(generate_order_status_reports=AsyncMock(return_value=[order]),
                    generate_position_status_reports=AsyncMock(return_value=[]),
                    generate_fill_reports=AsyncMock(return_value=[fill]))
        known = {"123456": full, "123455": "O-20261103-115501-001-abcdef-2"}
        engine = NS(note=Mock(), account_updated=Mock(),
            ledger=NS(apply_venue_fill_commissions=Mock(), intent_client_order_id=lambda client_id, venue_id: known.get(venue_id, client_id)))
        snapshot = asyncio.run(_session(rows, client=client, engine=engine).snapshots._snapshot())
        self.assertEqual([o.client_order_id for o in snapshot.open_orders], [full])
        self.assertEqual(snapshot.fills_client_order_ids, frozenset({"O-20261103-115501-001-abcdef-2"}))

    def test_each_cycle_offers_the_venue_fills_to_the_journal_for_backfill(self) -> None:
        """A fill the stream dropped is journaled from the venue report, before the exposure check."""
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock, Mock

        from nautilus_trader.model.enums import LiquiditySide, OrderSide

        async def rows(client):
            return [{"currency": "USDT", "total": "1"}]

        fill = NS(client_order_id="O-20261103-115501-001-abcd", venue_order_id="123456", trade_id="7",
                  instrument_id=_InstrumentId("BTC-USDT-SWAP.OKX", "OKX"),
                  order_side=OrderSide.BUY, last_qty="1", last_px="100", commission="0.01 USDT",
                  liquidity_side=LiquiditySide.TAKER, ts_event=1_762_170_901_000_000_000)
        client = NS(generate_order_status_reports=AsyncMock(return_value=[]),
                    generate_position_status_reports=AsyncMock(return_value=[]),
                    generate_fill_reports=AsyncMock(return_value=[fill]))
        backfill = Mock(return_value=1)
        engine = NS(note=Mock(), account_updated=Mock(),
            ledger=NS(apply_venue_fill_commissions=Mock(), backfill_venue_fills=backfill))
        self.assertTrue(asyncio.run(_session(rows, client=client, engine=engine).snapshots._snapshot()).healthy)
        (sent,) = backfill.call_args.args[0]
        self.assertEqual({key: sent[key] for key in ("trade_id", "venue", "client_order_id", "venue_order_id",
                                                     "instrument_id", "side", "quantity", "price", "commission",
                                                     "liquidity_side")},
                         {"trade_id": "7", "venue": "OKX", "client_order_id": "O-20261103-115501-001-abcd",
                          "venue_order_id": "123456", "instrument_id": "BTC-USDT-SWAP.OKX", "side": "BUY",
                          "quantity": "1", "price": "100", "commission": "0.01 USDT", "liquidity_side": "TAKER"})

    def test_a_failing_backfill_does_not_make_the_snapshot_unhealthy(self) -> None:
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock, Mock

        async def rows(client):
            return [{"currency": "USDT", "total": "1"}]

        client = NS(generate_order_status_reports=AsyncMock(return_value=[]),
                    generate_position_status_reports=AsyncMock(return_value=[]),
                    generate_fill_reports=AsyncMock(return_value=[NS(client_order_id="O-1", venue_order_id="1",
                                                                    trade_id="7", commission=None)]))
        engine = NS(note=Mock(), account_updated=Mock(),
            ledger=NS(apply_venue_fill_commissions=Mock(), backfill_venue_fills=Mock(side_effect=RuntimeError)))
        with self.assertLogs("algorover", level="ERROR"):
            self.assertTrue(asyncio.run(_session(rows, client=client, engine=engine).snapshots._snapshot()).healthy)

    def test_each_dydx_report_failure_is_unhealthy_and_cannot_confirm_absence(self) -> None:
        from datetime import datetime, timezone
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock

        from algorover.trading_engine.rules.reconcile import claim, resolve_absence

        async def rows(client):
            return [{"currency": "USDC", "total": "100"}]

        # If one report fails, the partial results of the other reports cannot be taken as the account truth.
        for failed in ("generate_order_status_reports", "generate_position_status_reports", "generate_fill_reports"):
            with self.subTest(failed=failed):
                client = NS(**{name: AsyncMock(side_effect=TimeoutError() if name == failed else None, return_value=[])
                               for name in ("generate_order_status_reports", "generate_position_status_reports",
                                            "generate_fill_reports")})
                session = _session(rows, venue="DYDX", client=client)
                with self.assertLogs("algorover.trading_engine.node", "WARNING"):
                    snapshot = asyncio.run(session.snapshots._snapshot())
                self.assertFalse(snapshot.healthy)
                self.assertEqual(snapshot.problem["step"], "report_query")
                instrument = session.blueprint.instruments[0]
                previous = {instrument: {"state": "owned", "instance_id": "si_1", "position_qty": "0.5",
                                         "open_orders": 1, "unconfirmed_cycles": 1, "detail": {}}}
                update = claim(snapshot, intents_by_client_order_id={}, previous=previous)[0]
                self.assertEqual((update.state, update.instance_id, update.position_qty, update.unconfirmed_cycles),
                                 ("owned", "si_1", "0.5", 1))
                self.assertIsNone(update.discrepancy)
                intent = {"client_order_id": "O-1", "absent_cycles": 2,
                          "absence_first_at": "2026-01-01T00:00:00+00:00",
                          "absence_last_at": "2026-01-01T00:01:00+00:00"}
                verdict, evidence = resolve_absence(intent, snapshot, found=False,
                                                    now=datetime(2026, 1, 1, 1, tzinfo=timezone.utc),
                                                    visibility_delay_seconds=0)
                self.assertEqual((verdict, evidence["absent_cycles"]), ("unresolved", 0))

    def test_dydx_successful_empty_reports_are_healthy(self) -> None:
        async def rows(client):
            return [{"currency": "USDC", "total": "100"}]

        snapshot = asyncio.run(_session(rows, venue="DYDX").snapshots._snapshot())
        self.assertTrue(snapshot.healthy)
        self.assertEqual((snapshot.open_orders, snapshot.positions, snapshot.fills_client_order_ids),
                         ((), {}, frozenset()))

    def test_dydx_order_lookup_preserves_uncertainty_without_freezing_conditional_orders(self) -> None:
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock, Mock
        from nautilus_trader.model.enums import OrderStatus

        async def rows(client):
            return [{"currency": "USDC", "total": "100"}]

        for status, expected, operation in (
            (OrderStatus.PENDING_CANCEL, "unresolved", "cancel"),
            (OrderStatus.PENDING_UPDATE, "accepted", None),  # dYdX untriggered conditional order
            (OrderStatus.SUBMITTED, "unresolved", None),
            (OrderStatus.ACCEPTED, "accepted", None),
            (OrderStatus.CANCELED, "cancelled", None),
            ("unknown", "unresolved", None),
        ):
            with self.subTest(status=status):
                report = NS(order_status=status, filled_qty="0", venue_order_id="venue-1")
                session = _session(rows, venue="DYDX", client=NS(generate_order_status_report=AsyncMock(return_value=report)),
                                   engine=NS(note=Mock(), config=NS(mode="demo")))
                result = asyncio.run(session.snapshots._query_order("O-1", session.blueprint.instruments[0]))
                self.assertEqual((result["state"], result["pending_operation"]), (expected, operation))

    def test_gate_order_lookup_uses_the_journaled_venue_order_id(self) -> None:
        """EP-409: the rebuilt node's cache has no old orders, and Gate finds only recently ended orders by text, so the lookup must use the venue order id."""
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock, Mock
        from nautilus_trader.model.enums import OrderStatus
        from nautilus_trader.model.identifiers import VenueOrderId

        async def rows(client):
            return [{"currency": "USDT", "total": "100"}]

        for venue, mode, journaled, expected in (
            ("GATEIO", "live", {"venue_order_id": "123"}, VenueOrderId("123")),
            ("GATEIO", "live", {"venue_order_id": None}, None),
            ("GATEIO", "live", None, None),
            ("OKX", "live", {"venue_order_id": "123"}, None),  # other venues still look up by client order id
            # EP-498: the client ID in dYdX live reports is the on-chain numeric id, so the lookup can only
            # use the venue order id; demo goes through its own identity recovery.
            ("DYDX", "live", {"venue_order_id": "123"}, VenueOrderId("123")),
            ("DYDX", "demo", {"venue_order_id": "123"}, None),
        ):
            with self.subTest(venue=venue, mode=mode, journaled=journaled):
                report = NS(order_status=OrderStatus.CANCELED, filled_qty="0", venue_order_id="123")
                client = NS(generate_order_status_report=AsyncMock(return_value=report))
                engine = NS(note=Mock(), config=NS(mode=mode), journal=NS(query_one=Mock(return_value=journaled)))
                session = _session(rows, venue=venue, client=client, engine=engine)
                result = asyncio.run(session.snapshots._query_order("O-1", session.blueprint.instruments[0]))
                self.assertEqual(result["state"], "cancelled")
                self.assertEqual(client.generate_order_status_report.await_args.args[0].venue_order_id, expected)

    def test_order_absence_is_evidence_only_when_the_adapter_declares_it(self) -> None:
        """EP-601: older adapters also report a failed order query as None; a not-found counts as evidence of absence only from an execution client that declares order absence authoritative."""
        from types import SimpleNamespace as NS

        async def rows(client):
            return [{"currency": "USDT", "total": "100"}]

        for declared, expected in ((True, True), (False, False), (None, False), ("yes", False)):
            with self.subTest(declared=declared):
                client = NS() if declared is None else NS(order_absence_authoritative=declared)
                self.assertIs(_session(rows, venue="GATEIO", client=client).order_absence_authoritative(), expected)
        session = _session(rows, venue="GATEIO")
        session.node = NS(kernel=NS(exec_engine=NS(_clients={})))  # no execution client yet
        self.assertFalse(session.order_absence_authoritative())

    def test_dydx_live_order_filled_below_its_quantity_resolves_as_filled(self) -> None:
        """EP-498: locally the order is 33 with 30 partially filled, while the on-chain order is 30 and filled; once found by venue order id it resolves as filled."""
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock, Mock
        from nautilus_trader.model.enums import OrderStatus

        async def rows(client):
            return [{"currency": "USDC", "total": "100"}]

        report = NS(order_status=OrderStatus.FILLED, filled_qty="30", venue_order_id="v-1")
        client = NS(generate_order_status_report=AsyncMock(return_value=report))
        engine = NS(note=Mock(), config=NS(mode="live"), journal=NS(query_one=Mock(return_value={"venue_order_id": "v-1"})))
        session = _session(rows, venue="DYDX", client=client, engine=engine)
        result = asyncio.run(session.snapshots._query_order("O-1", session.blueprint.instruments[0]))
        self.assertEqual((result["state"], result["filled"], result["venue_order_id"]), ("filled", "30", "v-1"))

    def test_a_healthy_cycle_has_no_problem(self) -> None:
        async def rows(client):
            return [{"currency": "USDT", "total": "1"}]

        snapshot = asyncio.run(_session(rows).snapshots._snapshot())
        self.assertEqual((snapshot.healthy, snapshot.problem), (True, None))



class ConnectionCauseTests(unittest.TestCase):
    """``connection_failed`` names why: a refused key, a missing permission and silence read alike otherwise."""

    def startup_parameters(self, *, via_company_proxy: bool) -> dict:
        from types import SimpleNamespace as NS
        from unittest.mock import Mock

        from algorover.trading_engine.node.node_host import NodeSession

        engine = NS(node_phase=Mock())
        session = NS(node=NS(kernel=NS(exec_engine=NS(check_connected=lambda: False))), _connects=[], engine=engine,
                     blueprint=NS(venue="BINANCE"), _via_company_proxy=via_company_proxy)
        startup = Startup(session)
        startup._connection_detail = lambda: "detail"
        startup._connection_cause = lambda: "network_unreachable"
        self.assertEqual(startup._startup_failed(), "connection_failed")
        return engine.node_phase.call_args.args[2]

    def test_a_failed_connect_says_when_the_algorover_proxy_carried_it(self) -> None:
        self.assertNotIn("via_company_proxy", self.startup_parameters(via_company_proxy=False))
        self.assertIs(self.startup_parameters(via_company_proxy=True)["via_company_proxy"], True)

    def cause(self, *records: tuple[str, BaseException | None, bool]) -> str | None:
        from types import SimpleNamespace

        from algorover.trading_engine.node.node_host import NodeSession

        session = SimpleNamespace(blueprint=SimpleNamespace(venue="BINANCE"), _connects=[
            (SimpleNamespace(is_connected=connected), _ConnectRecord(channel, "BINANCE", error=error))
            for channel, error, connected in records])
        return Startup(session)._connection_cause()

    def test_the_execution_clients_refusal_is_the_cause(self) -> None:
        refused = RuntimeError("BinanceClientError({'code': -2015, 'msg': 'Invalid API-key, IP, or permissions for action.'})")
        self.assertEqual(self.cause(("market data", TimeoutError(), False), ("execution", refused, False)), "authentication_failed")
        self.assertEqual(self.cause(("execution", RuntimeError("HTTP 451 restricted location"), False)), "region_restricted")
        self.assertEqual(self.cause(("execution", ConnectionResetError("connection reset"), False)), "network_unreachable")

    def test_silence_and_unknown_errors(self) -> None:
        self.assertEqual(self.cause(("execution", None, False)), "no_answer")
        self.assertEqual(self.cause(("execution", asyncio.CancelledError(), False)), "no_answer")
        self.assertIsNone(self.cause(("execution", ValueError("something else"), False)))  # answered, but not in words we know
        self.assertIsNone(self.cause(("execution", None, True)))


class CommissionBackfillTests(unittest.TestCase):
    """userTrades is the fee the account paid. It is written onto journaled fills once per session."""

    def test_user_trades_replace_journaled_fees_once(self) -> None:
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock, Mock

        async def rows(client):
            return [{"currency": "USDT", "total": "1"}]

        trade = NS(id=99, commission="0.01396834", commissionAsset="USDT")
        account = NS(query_user_trades=AsyncMock(return_value=[trade]))
        client = NS(generate_order_status_reports=AsyncMock(return_value=[]),
                    generate_position_status_reports=AsyncMock(return_value=[]),
                    generate_fill_reports=AsyncMock(return_value=[NS(client_order_id="O-1", venue_order_id="1", trade_id="7",
                                                                    commission="0.01396834 USDT")]),
                    _futures_http_account=account, account_type=NS(name="USDT_FUTURES"))
        recorded: list[tuple] = []
        engine = NS(note=Mock(), account_updated=Mock(), journal=NS(query_all=lambda sql, parameters=(): [
                        {"instrument_id": "ETHUSDT-PERP.BINANCE", "ts_event": "2026-09-05T00:00:00Z"},
                        {"instrument_id": "ETHUSDT.BINANCE", "ts_event": "2026-09-05T00:00:00Z"},
                    ]),
            ledger=NS(apply_venue_fill_commissions=lambda venue, reports: recorded.append((venue, list(reports)))))
        session = _session(rows, venue="BINANCE", client=client, engine=engine)
        self.assertTrue(asyncio.run(session.snapshots._snapshot()).healthy)
        self.assertEqual(str(recorded[0][1][0].trade_id), "7")
        self.assertEqual([(item.trade_id, item.commission) for item in recorded[1][1]], [("99", "0.01396834 USDT")])
        self.assertEqual(account.query_user_trades.await_args.args[0], "ETHUSDT")
        account.query_user_trades.reset_mock()
        asyncio.run(session.snapshots._snapshot())
        account.query_user_trades.assert_not_awaited()

    def test_a_failed_backfill_is_tried_again(self) -> None:
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock, Mock

        async def rows(client):
            return [{"currency": "USDT", "total": "1"}]

        account = NS(query_user_trades=AsyncMock(side_effect=TimeoutError("userTrades")))
        client = NS(generate_order_status_reports=AsyncMock(return_value=[]),
                    generate_position_status_reports=AsyncMock(return_value=[]),
                    generate_fill_reports=AsyncMock(return_value=[]),
                    _futures_http_account=account, account_type=NS(name="USDT_FUTURES"))
        engine = NS(note=Mock(), account_updated=Mock(), journal=NS(query_all=lambda sql, parameters=(): [
                        {"instrument_id": "ETHUSDT-PERP.BINANCE", "ts_event": "2026-09-05T00:00:00Z"}]),
            ledger=NS(apply_venue_fill_commissions=Mock()))
        session = _session(rows, venue="BINANCE", client=client, engine=engine)
        with self.assertLogs("algorover.trading_engine.node", "ERROR"):
            asyncio.run(session.snapshots._snapshot())
        self.assertFalse(session._commission_history_checked)
        self.assertEqual(account.query_user_trades.await_count, 1)

    def test_user_trade_pages_do_not_send_the_start_time_again(self) -> None:
        from types import SimpleNamespace as NS

        from algorover.trading_engine.venue_specific.binance.node import _user_trades

        calls: list[dict] = []
        pages = [[NS(id=index, commission="0.1", commissionAsset="USDT", time=1_500) for index in range(1000)],
                 [NS(id=1000, commission="0.2", commissionAsset="USDT", time=1_800)]]

        async def query(symbol, **kwargs):
            calls.append(kwargs)
            return pages[len(calls) - 1]

        trades = asyncio.run(_user_trades(NS(query_user_trades=query), "ETHUSDT", 1_000, 2_000))
        self.assertEqual(len(trades), 1001)
        self.assertEqual(calls[0], {"start_time": 1_000, "end_time": 2_000, "limit": 1000})
        self.assertEqual(calls[1], {"from_id": 1000, "limit": 1000})


class StrategyRefusalTests(unittest.TestCase):
    """EP-557: a strategy that stops itself in on_start is reported with the reason it logged."""

    _EARLIER = "2026-11-18T01:00:00.0Z [ERROR] TRADER-001.KrwUsdtMinuteCycle: an older run's error\n"
    _START = (
        "2026-11-18T01:10:00.1Z [INFO] TRADER-001.KrwUsdtMinuteCycle: STARTING\n"
        "2026-11-18T01:10:00.2Z [ERROR] TRADER-001.ExecClient-UPBIT: another component\n"
        "2026-11-18T01:10:00.3Z [ERROR] TRADER-001.KrwUsdtMinuteCycle: "
        "This strategy requires Bithumb USDT/KRW spot and one-minute bars.\n"
        "2026-11-18T01:10:00.4Z [INFO] TRADER-001.KrwUsdtMinuteCycle: STOPPED\n"
        "2026-11-18T01:10:00.5Z [ERROR] TRADER-001.KrwUsdtMinuteCycle: "
        "InvalidStateTrigger('STOPPED -> START_COMPLETED') state STOPPED\n"
    )

    def _log(self, directory: Path) -> Path:
        path = directory / "nautilus_2026-11-18_011000-000.log"
        path.write_text(self._EARLIER, encoding="utf-8")
        return path

    def test_the_reason_logged_after_the_mark_is_read_without_the_state_trigger_line(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = self._log(Path(temporary))
            mark = _nautilus_log_mark(Path(temporary))
            with path.open("a", encoding="utf-8") as handle:
                handle.write(self._START)
            self.assertEqual(_logged_refusal(mark, "KrwUsdtMinuteCycle"),
                             "This strategy requires Bithumb USDT/KRW spot and one-minute bars.")
            self.assertIsNone(_logged_refusal(mark, "OtherStrategy"))
            self.assertIsNone(_nautilus_log_mark(None))

    def test_a_stopped_strategy_reports_its_reason_and_one_without_a_reason_says_it_stopped(self) -> None:
        from nautilus_trader.common.enums import ComponentState

        with tempfile.TemporaryDirectory() as temporary:
            path = self._log(Path(temporary))
            mark = _nautilus_log_mark(Path(temporary))
            with path.open("a", encoding="utf-8") as handle:
                handle.write(self._START)
            strategy = NS(state=ComponentState.STOPPED, log=NS(name="KrwUsdtMinuteCycle"))
            session = NodeSession.__new__(NodeSession)
            detail = asyncio.run(session.startup._strategy_refusal(strategy, mark))
            self.assertEqual(detail, {"detail": "stopped in on_start: This strategy requires Bithumb USDT/KRW "
                                                "spot and one-minute bars.", "state": "stopped"})
            with patch("algorover.trading_engine.node.connect_diagnostics._REFUSAL_LOG_WAIT", 0.0):
                silent = asyncio.run(session.startup._strategy_refusal(NS(state=ComponentState.STOPPED, log=NS(name="Quiet")),
                                                               mark))
            self.assertEqual(silent, {"detail": "stopped itself in on_start", "state": "stopped"})
            starting = asyncio.run(session.startup._strategy_refusal(NS(state=ComponentState.STARTING, log=NS(name="X")), mark))
            self.assertEqual(starting, {"detail": "strategy did not start", "state": "starting"})


class SelfStopTests(unittest.TestCase):
    """V4.1 UP-08: a strategy that stops itself after it started fails its instance with the reason it logged."""

    _LOGGER = "KrwUsdtMinuteCycle-x52eub"
    _LATER = (f"2026-11-19T02:02:00.0Z [ERROR] TRADER-001.{_LOGGER}: "
              "This spot strategy requires a single net long position.\n"
              f"2026-11-19T02:02:00.1Z [INFO] TRADER-001.{_LOGGER}: STOPPED\n")

    def session(self, directory: Path, *, started=("si_a",), stopping=()):
        from unittest.mock import Mock

        from nautilus_trader.common.enums import ComponentState

        (directory / "nautilus_2026-11-19_020100-000.log").write_text(
            f"2026-11-19T02:01:16.9Z [INFO] TRADER-001.{self._LOGGER}: RUNNING\n", encoding="utf-8")
        session = NodeSession.__new__(NodeSession)
        session.runner = NS(log_directory=directory)
        session.engine = Mock()
        session.gateway = NS(stopping=lambda instance_id: instance_id in stopping)
        session._declared = {"si_a": NS(strategy=NS(is_running=True, state=ComponentState.RUNNING,
                                                    log=NS(name=self._LOGGER)))}
        session._started = set(started)
        session._self_stopped = set()
        session._monitor_log_mark = None
        return session

    def stop_itself(self, session, directory: Path) -> None:
        from nautilus_trader.common.enums import ComponentState

        with (directory / "nautilus_2026-11-19_020100-000.log").open("a", encoding="utf-8") as handle:
            handle.write(self._LATER)
        strategy = session._declared["si_a"].strategy
        strategy.is_running, strategy.state = False, ComponentState.STOPPED

    def test_a_running_strategy_that_stops_itself_fails_once_with_its_reason(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            session = self.session(directory)
            asyncio.run(session.monitoring._check_self_stopped())
            session.engine.instances.instance_failed.assert_not_called()
            self.stop_itself(session, directory)
            asyncio.run(session.monitoring._check_self_stopped())
            asyncio.run(session.monitoring._check_self_stopped())
            session.engine.instances.instance_failed.assert_called_once_with("si_a", "strategy_error", {
                "detail": "stopped while running: This spot strategy requires a single net long position.",
                "state": "stopped"})

    def test_a_platform_stop_and_a_strategy_not_yet_started_are_not_failures(self) -> None:
        for kwargs in ({"stopping": ("si_a",)}, {"started": ()}):
            with self.subTest(**kwargs), tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary)
                session = self.session(directory, **kwargs)
                self.stop_itself(session, directory)
                asyncio.run(session.monitoring._check_self_stopped())
                session.engine.instances.instance_failed.assert_not_called()


class UpbitCommissionBackfillTests(unittest.TestCase):
    """EP-557: Upbit fills journaled with a zero fee are corrected from each order's paid_fee, once per session."""

    def snapshot_session(self, rows, *, fail=()):
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock, Mock

        async def account(client):
            return [{"currency": "KRW", "total": "14937"}]

        asked: list[str] = []

        async def fill_reports(command):
            if command.venue_order_id is None:
                return []  # the snapshot's own account-wide request
            asked.append(command.venue_order_id.value)
            if command.venue_order_id.value in fail:
                raise TimeoutError("GET /v1/order")
            return [NS(trade_id=f"t-{command.venue_order_id.value}", commission="3 KRW")]

        client = NS(generate_order_status_reports=AsyncMock(return_value=[]),
                    generate_position_status_reports=AsyncMock(return_value=[]),
                    generate_fill_reports=AsyncMock(side_effect=fill_reports))
        recorded: list[tuple[str, str]] = []
        engine = NS(note=Mock(), account_updated=Mock(), journal=NS(query_all=lambda sql, parameters=(): rows),
            ledger=NS(apply_venue_fill_commissions=lambda venue, reports: recorded.extend(
                        (str(item.trade_id), item.commission) for item in reports)))
        session = _session(account, venue="UPBIT", client=client, engine=engine)
        session.blueprint.instruments = ("USDT-KRW.UPBIT",)
        return session, asked, recorded

    @staticmethod
    def row(order: str, commission: str, instrument: str = "USDT-KRW.UPBIT") -> dict:
        return {"venue_order_id": order, "instrument_id": instrument, "commission": commission}

    def test_an_order_on_an_instrument_the_node_did_not_load_waits_for_a_node_that_does(self) -> None:
        """The adapter reports no fills for an unloaded instrument; that empty answer is not a check."""
        session, asked, _recorded = self.snapshot_session([self.row("u-1", "0 KRW", "BTC-USDT.UPBIT"),
                                                           self.row("u-2", "0 KRW")])
        asyncio.run(session.snapshots._snapshot())
        self.assertEqual(asked, ["u-2"])
        self.assertTrue(session._commission_history_checked)

    def test_an_order_that_keeps_failing_is_tried_a_bounded_number_of_times(self) -> None:
        session, asked, _recorded = self.snapshot_session([self.row("u-1", "0 KRW")], fail=("u-1",))
        for _ in range(5):
            if session._commission_history_checked:
                break
            with self.assertLogs("algorover.trading_engine.node", "ERROR"):
                asyncio.run(session.snapshots._snapshot())
        self.assertEqual(asked, ["u-1"] * 3)
        self.assertTrue(session._commission_history_checked)
        asyncio.run(session.snapshots._snapshot())
        self.assertEqual(asked, ["u-1"] * 3)

    def test_only_orders_with_a_zero_fee_are_read_back_and_only_once(self) -> None:
        rows = [self.row("u-1", "0 KRW"), self.row("u-1", "0 KRW"), self.row("u-2", "3 KRW"), self.row("u-3", "0 KRW")]
        session, asked, recorded = self.snapshot_session(rows)
        self.assertTrue(asyncio.run(session.snapshots._snapshot()).healthy)
        self.assertEqual(asked, ["u-1", "u-3"])
        self.assertEqual(recorded, [("t-u-1", "3 KRW"), ("t-u-3", "3 KRW")])
        self.assertTrue(session._commission_history_checked)
        asyncio.run(session.snapshots._snapshot())
        self.assertEqual(asked, ["u-1", "u-3"])

    def test_a_snapshot_asks_a_bounded_number_of_orders_and_a_later_one_finishes(self) -> None:
        rows = [self.row(f"u-{index}", "0 KRW") for index in range(7)]
        session, asked, _recorded = self.snapshot_session(rows)
        asyncio.run(session.snapshots._snapshot())
        self.assertEqual(len(asked), 5)
        self.assertFalse(session._commission_history_checked)
        asyncio.run(session.snapshots._snapshot())
        self.assertEqual(sorted(asked), [f"u-{index}" for index in range(7)])
        self.assertTrue(session._commission_history_checked)

    def test_a_failed_order_is_asked_again_and_the_snapshot_stays_healthy(self) -> None:
        session, asked, recorded = self.snapshot_session([self.row("u-1", "0 KRW"), self.row("u-2", "0 KRW")],
                                                         fail=("u-1",))
        with self.assertLogs("algorover.trading_engine.node", "ERROR"):
            self.assertTrue(asyncio.run(session.snapshots._snapshot()).healthy)
        self.assertEqual(recorded, [("t-u-2", "3 KRW")])
        self.assertFalse(session._commission_history_checked)
        with self.assertLogs("algorover.trading_engine.node", "ERROR"):
            asyncio.run(session.snapshots._snapshot())
        self.assertEqual(asked, ["u-1", "u-2", "u-1"])


class PositionCheckTests(unittest.TestCase):
    def test_spot_venues_without_position_reports_are_not_position_checked(self) -> None:
        """EP-557: Upbit/Bithumb report no positions; the check closed a live spot position that was still held."""
        timeouts = {"position_check": 30.0}
        self.assertIsNone(_position_check_interval("UPBIT", timeouts))
        self.assertIsNone(_position_check_interval("bithumb", timeouts))
        self.assertEqual(_position_check_interval("BINANCE", timeouts), 30.0)


if __name__ == "__main__":
    unittest.main()
