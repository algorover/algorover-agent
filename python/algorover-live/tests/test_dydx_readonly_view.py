"""The dYdX read-only snapshot does not change trading state or the trust boundary."""

from __future__ import annotations

import json
import io
import os
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from contextlib import redirect_stdout

from algorover.trading_engine.venue_specific.dydx.readonly import ReadonlyView, _fetch, _main
from algorover_core.trading.states import now_iso
from test_trading_engine import EngineFixture


class ReadonlyTests(unittest.TestCase):
    def test_child_reports_safe_classified_errors_without_exception_text(self):
        # The child process may return only stable error codes and diagnostic references; proxy or credential
        # exceptions must not be carried back to the page.
        for error, code in ((TimeoutError("private-token"), "readonly_timeout"),
                            (ValueError("account_mismatch"), "readonly_account_mismatch"),
                            (KeyError("private-token"), "readonly_invalid_response"),
                            (RuntimeError("HTTP 429 private-token"), "venue_rate_limited"),
                            (RuntimeError("HTTP 503 private-token"), "venue_unavailable"),
                            (RuntimeError("private-token"), "readonly_query_failed")):
            with self.subTest(code=code), patch("sys.argv", ["readonly", "-"]), \
                 patch("algorover.trading_engine.venue_specific.dydx.readonly._fetch", new=AsyncMock(side_effect=error)):
                output = io.StringIO()
                with redirect_stdout(output), self.assertRaises(SystemExit):
                    _main()
                payload = json.loads(output.getvalue())
                self.assertEqual(payload["error"]["code"], code)
                self.assertTrue(payload["error"]["diagnostic_ref"])
                self.assertNotIn("private-token", output.getvalue())

    def test_failed_refresh_keeps_only_success_time_and_resets_it_on_account_change(self):
        engine = SimpleNamespace(node=None, _stopping=threading.Event())
        view = ReadonlyView()
        view._version, view._bound = 1, "account"
        at = "2026-01-01T00:00:00Z"
        data = {"fingerprint": "account", "read_at": at}
        failure = {"error": {"code": "readonly_timeout", "diagnostic_ref": "1234abcd"}}
        with patch("algorover.trading_engine.venue_specific.dydx.readonly._generation", return_value=1) as generation, \
             patch("algorover.trading_engine.venue_specific.dydx.readonly._bound", return_value="account"), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly.subprocess.run", side_effect=[
                 SimpleNamespace(stdout=json.dumps(data), returncode=0),
                 SimpleNamespace(stdout=json.dumps(failure), returncode=1)]), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly.threading.Thread"):
            view._refresh(engine, 1, "account")
            view._refresh(engine, 1, "account")
            current, error = view.get(engine)
            self.assertIsNone(current)
            self.assertEqual(error["last_success_at"], at)
            self.assertEqual(error["code"], "readonly_timeout")
            self.assertTrue(view.is_current(engine, error))
            generation.return_value = 2
            self.assertEqual(view.get(engine), (None, None))
            self.assertFalse(view.is_current(engine, error))

    def test_identity_mismatch_clears_readonly_history(self):
        engine = SimpleNamespace(node=None, _stopping=threading.Event())
        view = ReadonlyView()
        view._version, view._bound = 1, "account"
        view._last_success_at = now_iso()
        child = SimpleNamespace(returncode=1, stdout=json.dumps({"error": {
            "code": "readonly_account_mismatch", "diagnostic_ref": "1234abcd"}}))
        with patch("algorover.trading_engine.venue_specific.dydx.readonly._generation", return_value=1), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly._bound", return_value="account"), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly.subprocess.run", return_value=child):
            view._refresh(engine, 1, "account")
        self.assertIsNone(view._last_success_at)
        self.assertIsNone(view._data)
        self.assertNotIn("last_success_at", view._error)

    def test_child_error_crosses_real_process_boundary_as_safe_json(self):
        # Really start a child process to verify the stdout/exit-code contract; the query boundary uses a
        # stand-in, with no credentials read and no outbound connection.
        code = '''
from unittest.mock import AsyncMock, patch
from algorover.trading_engine.venue_specific.dydx.readonly import _main
with patch("sys.argv", ["readonly", "-"]), patch("algorover.trading_engine.venue_specific.dydx.readonly._fetch", new=AsyncMock(side_effect=TimeoutError("secret-proxy-token"))):
 _main()
'''
        child = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True,
                               text=True, encoding="utf-8", timeout=10)
        self.assertEqual(child.returncode, 1)
        self.assertNotIn("secret-proxy-token", child.stdout + child.stderr)
        engine = SimpleNamespace(node=None, _stopping=threading.Event())
        view = ReadonlyView()
        view._version, view._bound = 1, "account"
        with patch("algorover.trading_engine.venue_specific.dydx.readonly._generation", return_value=1), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly._bound", return_value="account"), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly.subprocess.run", return_value=child):
            view._refresh(engine, 1, "account")
        self.assertEqual(view._error["code"], "readonly_timeout")
        self.assertEqual(view._error["diagnostic_ref"], json.loads(child.stdout)["error"]["diagnostic_ref"])
        self.assertIsNone(view._data)

    def test_child_cannot_supply_arbitrary_error_text(self):
        engine = SimpleNamespace(node=None, _stopping=threading.Event())
        view = ReadonlyView()
        view._version, view._bound = 1, "account"
        child = SimpleNamespace(returncode=1, stdout=json.dumps({"error": {
            "code": "secret-proxy-token", "diagnostic_ref": "1234abcd"}}))
        with patch("algorover.trading_engine.venue_specific.dydx.readonly._generation", return_value=1), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly._bound", return_value="account"), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly.subprocess.run", return_value=child):
            view._refresh(engine, 1, "account")
        self.assertEqual(view._error["code"], "readonly_invalid_response")
        self.assertNotIn("secret-proxy-token", json.dumps(view._error))

    def test_cached_result_recheck_rejects_changed_credentials_binding_or_result(self):
        engine = SimpleNamespace(node=object(), _stopping=threading.Event())
        view = ReadonlyView()
        data = {"fingerprint": "account", "read_at": now_iso()}
        view._version, view._bound, view._data = 1, "account", data
        with patch("algorover.trading_engine.venue_specific.dydx.readonly._generation", return_value=1) as generation, \
             patch("algorover.trading_engine.venue_specific.dydx.readonly._bound", return_value="account") as bound:
            self.assertTrue(view.is_current(engine, data))
            self.assertFalse(view.is_current(engine, dict(data)))
            generation.return_value = 2
            self.assertFalse(view.is_current(engine, data))
            generation.return_value = 1
            bound.return_value = "new-account"
            self.assertFalse(view.is_current(engine, data))
            bound.return_value = "account"
            engine._stopping.set()
            self.assertFalse(view.is_current(engine, data))

    def test_running_node_allows_bound_readonly_result(self):
        # The read-only result is for display only; it does not require a healthy execution connection and does not change node state.
        node = object()
        engine = SimpleNamespace(node=node, _stopping=threading.Event())
        view = ReadonlyView()
        view._version, view._bound, view._inflight = 1, "account", True
        data = {"fingerprint": "account", "read_at": now_iso()}
        with patch("algorover.trading_engine.venue_specific.dydx.readonly._generation", return_value=1), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly._bound", return_value="account"), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly.subprocess.run", return_value=SimpleNamespace(
                 stdout=json.dumps(data))):
            view._refresh(engine, 1, "account")
        self.assertEqual(view._data, data)
        self.assertIs(engine.node, node)

    def test_running_node_without_bound_account_never_displays_cached_data(self):
        engine = SimpleNamespace(node=object(), _stopping=threading.Event())
        view = ReadonlyView()
        view._version, view._bound = 1, None
        view._data = {"old": True}
        with patch("algorover.trading_engine.venue_specific.dydx.readonly._generation", return_value=1), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly._bound", return_value=None), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly.threading.Thread") as thread:
            self.assertEqual(view.get(engine), (None, {"code": "readonly_account_unbound"}))
            thread.assert_not_called()
        self.assertIsNone(view._data)

    def test_unbound_inflight_result_is_discarded_if_node_starts(self):
        engine = SimpleNamespace(node=object(), _stopping=threading.Event())
        view = ReadonlyView()
        view._version, view._bound, view._inflight = 1, None, True
        with patch("algorover.trading_engine.venue_specific.dydx.readonly._generation", return_value=1), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly._bound", return_value=None), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly.subprocess.run", return_value=SimpleNamespace(
                 stdout=json.dumps({"fingerprint": "account", "read_at": now_iso()}))):
            view._refresh(engine, 1, None)
        self.assertIsNone(view._data)
        self.assertFalse(view._inflight)

    def test_real_native_wheel_reads_fake_indexer_in_subprocess(self):
        # Use the real PyO3 HTTP client and local fake responses; no actual account credentials are read.
        payload = {"subaccount": {"address": "offline-wallet", "subaccountNumber": 4,
                   "equity": "1250.25", "freeCollateral": "400", "updatedAtHeight": "42",
                   "latestProcessedBlockHeight": "42", "assetPositions": {},
                   "openPerpetualPositions": {"ETH-USD": {"market": "ETH-USD", "status": "OPEN", "side": "LONG",
                       "size": "1", "maxSize": "1", "entryPrice": "1000", "realizedPnl": "0",
                       "createdAtHeight": "40", "createdAt": "2026-01-01T00:00:00Z", "sumOpen": "1",
                       "sumClose": "0", "netFunding": "0", "unrealizedPnl": "250.25"}}}}
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Age", "2")
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *_):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        code = '''
import asyncio,json,sys
from types import SimpleNamespace
from unittest.mock import patch
from nautilus_trader.core import nautilus_pyo3 as native
import algorover.venues.environment,algorover.venues.node_blueprint
from algorover.trading_engine.venue_specific.dydx.readonly import _fetch
http=lambda **kwargs:native.DydxHttpClient(base_url=sys.argv[1],**kwargs)
fake=SimpleNamespace(DydxHttpClient=http,DydxNetwork=native.DydxNetwork)
with patch("nautilus_trader.core.nautilus_pyo3",fake), patch("algorover.venues.dydx.node_config.current_dydx_identity",return_value={"wallet_address":"offline-wallet","subaccount":4}), patch("algorover.venues.environment.resolve_proxy_url",return_value=None):
 print(json.dumps(asyncio.run(_fetch(None))))
'''
        try:
            child_env = {**os.environ, "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
            result = subprocess.run([sys.executable, "-B", "-c", code, f"http://127.0.0.1:{server.server_port}"],
                                    capture_output=True, text=True, timeout=15, env=child_env)
            self.assertEqual(result.returncode, 0, result.stderr)
            value = json.loads(result.stdout)
            self.assertEqual((value["age"], value["indexer_height"]), (2, 42))
            self.assertEqual((value["account"][0]["total"], value["positions"][0]["quantity"]), ("1250.25", "1"))
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_inflight_result_discarded_after_account_or_file_changes(self):
        generation = [1]
        engine = SimpleNamespace(node=None, _stopping=threading.Event())
        view = ReadonlyView()
        view._version, view._bound, view._inflight = 1, "account", True
        def run(*_args, **_kwargs):
            generation[0] = 2
            return SimpleNamespace(stdout=json.dumps({"fingerprint": "account"}))
        with patch("algorover.trading_engine.venue_specific.dydx.readonly._generation", side_effect=lambda: generation[0]), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly._bound", return_value="account"), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly.subprocess.run", side_effect=run):
            view._refresh(engine, 1, "account")
        self.assertIsNone(view._data)
        self.assertFalse(view._inflight)

    def test_failure_does_not_retain_old_data(self):
        engine = SimpleNamespace(node=None, _stopping=threading.Event())
        view = ReadonlyView()
        view._version, view._bound, view._inflight = 1, "account", True
        view._data = {"old": True}
        with patch("algorover.trading_engine.venue_specific.dydx.readonly._generation", return_value=1), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly._bound", return_value="account"), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly.subprocess.run", side_effect=RuntimeError("private diagnostic")):
            view._refresh(engine, 1, "account")
        self.assertIsNone(view._data)
        self.assertEqual(view._error["code"], "readonly_query_failed")

    def test_journal_failure_does_not_leave_inflight_stuck(self):
        engine = SimpleNamespace(node=None, _stopping=threading.Event())
        view = ReadonlyView()
        view._version, view._bound, view._inflight = 1, "account", True
        with patch("algorover.trading_engine.venue_specific.dydx.readonly._generation", return_value=1), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly._bound", side_effect=RuntimeError("unavailable")), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly.subprocess.run", return_value=SimpleNamespace(
                 stdout=json.dumps({"fingerprint": "account", "read_at": now_iso()}))):
            view._refresh(engine, 1, "account")
        self.assertFalse(view._inflight)
        self.assertIsNone(view._data)
        self.assertEqual(view._error["code"], "readonly_query_failed")

    def test_read_time_is_the_child_response_time_and_repeated_polls_are_deduplicated(self):
        engine = SimpleNamespace(node=None, _stopping=threading.Event())
        view = ReadonlyView()
        view._version, view._bound, view._inflight = 1, "account", True
        view._last_attempt = 100.0
        data = {"fingerprint": "account", "read_at": "2026-01-01T00:00:00Z"}
        with patch("algorover.trading_engine.venue_specific.dydx.readonly._generation", return_value=1), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly._bound", return_value="account"), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly.time.monotonic", return_value=101), \
             patch("algorover.trading_engine.venue_specific.dydx.readonly.subprocess.run", return_value=SimpleNamespace(
                 stdout=json.dumps(data))) as run:
            view._refresh(engine, 1, "account")
            self.assertEqual(view.get(engine)[0]["read_at"], data["read_at"])
            self.assertEqual(view.get(engine)[0]["read_at"], data["read_at"])
            run.assert_called_once()


class ReadonlyFetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_response_projects_equity_and_unowned_positions(self):
        evidence = {"address": "test-address", "subaccount_number": 0, "open_position_count": 1,
                    "open_positions": [{"market": "BTC-USD", "side": "SHORT", "status": "OPEN", "size": "-0.1",
                                        "entry_price": "100", "unrealized_pnl": "2"}],
                    "equity": "200", "free_collateral": "150", "response_age_seconds": None,
                    "latest_processed_block_height": 123}
        # The current PyO3 client has no cancel_all_requests; the read-only child process exiting is enough to release the connection.
        client = SimpleNamespace(request_account_snapshot_evidence=AsyncMock(return_value=evidence))
        native = SimpleNamespace(DydxNetwork=SimpleNamespace(TESTNET="testnet"), DydxHttpClient=lambda **_: client)
        identity = {"wallet_address": "test-address", "subaccount": 0}
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=identity), \
             patch("algorover.venues.environment.resolve_proxy_url", return_value=None), \
             patch("nautilus_trader.core.nautilus_pyo3", native):
            result = await _fetch(None)
            self.assertEqual(result["account"][0]["total"], "200")
            self.assertEqual((result["positions"][0]["side"], result["positions"][0]["instance_id"]), ("SHORT", None))
            self.assertEqual(result["positions"][0]["quantity"], "0.1")
            self.assertIsNone(result["age"])
            self.assertIsInstance(result["read_at"], str)
            with self.assertRaisesRegex(ValueError, "account_mismatch"):
                await _fetch("another-account")
            evidence["open_position_count"] = 0
            with self.assertRaisesRegex(ValueError, "invalid_response"):
                await _fetch(None)

    async def test_open_position_requires_side_consistent_nonzero_size(self):
        position = {"market": "BTC-USD", "side": "LONG", "status": "OPEN", "size": "1.25",
                    "entry_price": "100", "unrealized_pnl": "2"}
        evidence = {"address": "test-address", "subaccount_number": 0, "open_position_count": 1,
                    "open_positions": [position], "equity": "200", "free_collateral": "150",
                    "response_age_seconds": None, "latest_processed_block_height": 123}
        client = SimpleNamespace(request_account_snapshot_evidence=AsyncMock(return_value=evidence))
        native = SimpleNamespace(DydxNetwork=SimpleNamespace(TESTNET="testnet"), DydxHttpClient=lambda **_: client)
        identity = {"wallet_address": "test-address", "subaccount": 0}
        with patch("algorover.venues.dydx.node_config.current_dydx_identity", return_value=identity), \
             patch("algorover.venues.environment.resolve_proxy_url", return_value=None), \
             patch("nautilus_trader.core.nautilus_pyo3", native):
            for side, size, expected in (("LONG", "1.25", "1.25"),
                                         ("SHORT", "-0.123456789012345678901234567890123", "0.123456789012345678901234567890123")):
                with self.subTest(side=side, size=size):
                    position.update(side=side, size=size)
                    result = await _fetch(None)
                    self.assertEqual((result["positions"][0]["side"], result["positions"][0]["quantity"]),
                                     (side, expected))
            for side, size in (("LONG", "-1"), ("SHORT", "1"), ("LONG", "0"), ("SHORT", "-0"),
                               ("LONG", "NaN"), ("SHORT", "-Infinity"), ("UNKNOWN", "1")):
                with self.subTest(side=side, size=size):
                    position.update(side=side, size=size)
                    with self.assertRaisesRegex(ValueError, "invalid_response"):
                        await _fetch(None)


class MarketReadonlyTests(EngineFixture):
    def test_real_market_view_exposes_only_readonly_source_without_journal_changes(self):
        engine = self.make_engine(venue="DYDX", key="ta_" + "a" * 32)
        result = {"positions": [{"instrument_id": "BTC-USD-PERP.DYDX", "instance_id": None,
                                 "side": "LONG", "quantity": "0.1"}],
                  "account": [{"currency": "USDC", "total": "100", "free": "90"}],
                  "read_at": now_iso(), "age": None, "indexer_height": 10}
        engine._dydx_readonly = SimpleNamespace(get=lambda _: (result, None), is_current=lambda *_: True)
        before = engine.journal.query_all("SELECT * FROM exposures")
        market = engine.handle_request("market.view", {}, None)
        self.assertEqual(market["readonly"]["source"], "dydx_testnet_indexer")
        self.assertIsNone(market["readonly"]["response_age_seconds"])
        self.assertTrue(market["account"]["stale"])
        self.assertEqual(market["positions"][0]["instance_id"], None)
        self.assertEqual(engine.journal.query_all("SELECT * FROM exposures"), before)
        self.assertIsNone(engine.node)
        self.assertIsNone(market["reconcile"])
        self.assertEqual(market["readonly_snapshot"], {"state": "available"})

    def test_idle_loading_and_pending_recovery_are_distinct(self):
        engine = self.make_engine(venue="DYDX", key="ta_" + "a" * 32)
        engine._dydx_readonly = SimpleNamespace(get=lambda _: (None, None))
        engine._dydx_recovery_preview = SimpleNamespace(get=lambda _: None)
        idle = engine.handle_request("market.view", {}, None)
        self.assertEqual(idle["readonly_snapshot"], {"state": "loading"})
        self.assertIsNone(idle["reconcile"])
        # When the old node has exited, the pending-verification marker still requires trading reconciliation.
        with engine.journal.transaction() as tx:
            tx.set_meta("dydx_recovery_pending:order", "pending")
        recovering = engine.handle_request("market.view", {}, None)
        self.assertTrue(recovering["reconcile"]["pending"])
        self.assertFalse(recovering["reconcile"]["healthy"])

    def test_other_venues_and_dydx_live_never_query(self):
        cases = (("DYDX", "live"), ("BINANCE", "demo"), ("DERIBIT", "demo"),
                 ("GATEIO", "demo"), ("KALSHI", "demo"), ("LIGHTER", "demo"))
        for index, (venue, mode) in enumerate(cases, 10):
            with self.subTest(venue=venue, mode=mode):
                engine = self.make_engine(venue=venue, mode=mode, key="ta_" + format(index, "x") * 32)
                engine._dydx_readonly = SimpleNamespace(get=lambda _: self.fail("unexpected query"))
                idle = engine.handle_request("market.view", {}, None)
                self.assertIsNone(idle["reconcile"])
                self.assertNotIn("readonly", idle)
                self.assertNotIn("readonly_snapshot", idle)
                for healthy in (True, False):
                    status = {"at": now_iso(), "healthy": healthy}
                    if not healthy:
                        status["problem"] = {"step": "report_query", "code": "network_unreachable"}
                    engine._reconciled = status
                    view = engine.handle_request("market.view", {}, None)
                    self.assertEqual(view["reconcile"], {**status, "stale": False})
                    self.assertNotIn("readonly_snapshot", view)

