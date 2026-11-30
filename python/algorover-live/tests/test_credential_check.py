"""Exchange API key check: result codes, the stream logins, the subprocess and the service."""

from __future__ import annotations

import asyncio
import base64
from decimal import Decimal
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from algorover_core.failures import failure_request
from algorover_core.runtime_operations import OwnerFailure
from algorover_runtime_host.logs import HostLogFormatter

from algorover.runtime_operations import LiveRuntimeOperations
from algorover.inspection import Inspection
from algorover.venues import account_environment, credential_check
from algorover.venues.account_readers import AccountSnapshotError
from algorover.venues.credential_check import RESULTS, CheckFailure, classify
from algorover.venues.okx.credentials import okx_login
from algorover.venues.hyperliquid.account import OwnershipProblem
from support.fake_inspection import FakeInspection
from algorover.venues.binance import account as binance_account
from algorover.venues.bitget import account as bitget_account
from algorover.venues.bybit import account as bybit_account
from algorover.venues.okx import account as okx_account
from algorover.venues.binance import credentials as binance_credentials
from algorover.venues.bitget import credentials as bitget_credentials
from algorover.venues.bybit import credentials as bybit_credentials
from algorover.venues.hyperliquid import credentials as hyperliquid_credentials
from algorover.venues.okx import credentials as okx_credentials

RUNTIME_ID = "sha256:" + "7" * 64
ACCOUNT = "a" * 64


class ClassifyTests(unittest.TestCase):
    """Exchange answers seen in real calls with an invalid key (2026-09-30)."""

    def test_okx_codes_from_rest_and_stream(self) -> None:
        rest = ValueError('Unexpected HTTP status code 401 Unauthorized: {"msg":"API key doesn\'t exist","code":"50119"}')
        failure = classify("OKX", rest)
        self.assertEqual((failure.code, failure.venue_code), ("authentication_failed", "50119"))
        for code, expected in (("50101", "environment_mismatch"), ("50110", "ip_not_allowed"),
                               ("50102", "clock_skew"), ("60032", "authentication_failed"),
                               ("50120", "permission_missing")):
            with self.subTest(code=code):
                self.assertEqual(classify("OKX", ValueError(f'{{"code":"{code}","msg":"x"}}')).code, expected)

    def test_binance_codes_kept_by_the_account_reader(self) -> None:
        for venue_code, expected in (("HTTP 451", "region_restricted"), ("-2015", "authentication_failed")):
            with self.subTest(venue_code=venue_code):
                failure = classify("BINANCE", AccountSnapshotError("query_failed", venue_code=venue_code))
                self.assertEqual((failure.code, failure.venue_code), (expected, venue_code))

    def test_binance_1021_is_clock_skew_only_with_evidence(self) -> None:
        """QA 2026-11-02: a request delayed 6 s past a 5 s window got -1021 "outside of the recvWindow"
        and the product said the computer clock was wrong; the message and the request age tell."""
        outside, ahead = ("Timestamp for this request is outside of the recvWindow.",
                          "Timestamp for this request was 1000ms ahead of the server's time.")
        for label, error, expected in (
                ("ahead", AccountSnapshotError("query_failed", venue_code="-1021", venue_message=ahead,
                                               recv_window_ms=5000, request_age_ms=300), "clock_skew"),
                ("young request refused: the clock lags", AccountSnapshotError(
                    "query_failed", venue_code="-1021", venue_message=outside, recv_window_ms=5000, request_age_ms=340),
                 "clock_skew"),
                ("old request: delay or clock", AccountSnapshotError(
                    "query_failed", venue_code="-1021", venue_message=outside, recv_window_ms=5000, request_age_ms=6340),
                 "timestamp_rejected"),
                ("no evidence at all", AccountSnapshotError("query_failed", venue_code="-1021"), "timestamp_rejected"),
                ("engine text without timing", RuntimeError('BinanceClientError: {"code":-1021,"msg":"%s"}' % outside),
                 "timestamp_rejected")):
            with self.subTest(label=label):
                failure = classify("BINANCE", error)
                self.assertEqual((failure.code, failure.venue_code), (expected, "-1021"))
        failure = classify("BINANCE", AccountSnapshotError("query_failed", venue_code="-1021", venue_message=outside,
                                                           recv_window_ms=5000, request_age_ms=6340))
        self.assertEqual(failure.fields(), {"venue_message": outside, "recv_window_ms": 5000, "request_age_ms": 6340})
        self.assertIn("timestamp_rejected", RESULTS)

    def test_bybit_bitget_and_gate_adapter_texts_are_classified(self) -> None:
        """2026-11-02: the native adapters raise plain texts, which classified as unknown_error."""
        cases = (
            ("BYBIT", "Bybit error 10005: Permission denied, please check your API key permissions.", "permission_missing", "10005", []),
            ("BYBIT", "Bybit error 10003: API key is invalid.", "authentication_failed", "10003", []),
            ("BYBIT", "Bybit error 10010: Unmatched IP, please check your API key's bound IP addresses.", "ip_not_allowed", "10010", []),
            ("BYBIT", "Bybit error 10002: The request time exceeds the time window range.", "timestamp_rejected", "10002", []),
            ("BITGET", "Bitget API error 40014: Incorrect permissions", "permission_missing", "40014", []),
            ("BITGET", "Bitget API error 40012: apikey/password is incorrect", "authentication_failed", "40012", []),
            ("BITGET", "Bitget API error 40018: Invalid IP", "ip_not_allowed", "40018", []),
            ("BITGET", "Bitget API error 40008: Request timestamp expired", "timestamp_rejected", "40008", []),
            ("BITGET", "Bitget API error 401: unexpected response: <html>", "authentication_failed", "401", []),
            ("GATEIO", "Gate.io API error (HTTP 401) FORBIDDEN: Request API key does not have futures permission", "permission_missing", "FORBIDDEN", ["futures"]),
            ("GATEIO", "Gate.io API error (HTTP 401) READ_ONLY: read only key", "permission_missing", "READ_ONLY", ["trade"]),
            ("GATEIO", "Gate.io API error (HTTP 401) INVALID_KEY: Invalid key provided", "authentication_failed", "INVALID_KEY", []),
            ("GATEIO", "Gate.io API error (HTTP 401) IP_FORBIDDEN: IP is not allowed", "ip_not_allowed", "IP_FORBIDDEN", []),
            ("GATEIO", "Gate.io API error (HTTP 400) USER_NOT_FOUND: user has no futures account", "account_mode_unsupported", "USER_NOT_FOUND", []),
            ("GATEIO", "Gate.io API error (HTTP 429) TOO_MANY_REQUESTS: slow down", "venue_rate_limited", "TOO_MANY_REQUESTS", []),
        )
        for venue, text, code, venue_code, missing in cases:
            with self.subTest(venue=venue, text=text[:40]):
                failure = classify(venue, ValueError(text))
                self.assertEqual((failure.code, failure.venue_code, failure.missing), (code, venue_code, missing))
        # The readers keep the exchange's code themselves.
        kept = classify("BITGET", AccountSnapshotError("venue_error", venue_code="40014", venue_message="Incorrect permissions"))
        self.assertEqual((kept.code, kept.venue_message), ("permission_missing", "Incorrect permissions"))

    def test_rate_limits_and_exchange_server_errors_have_their_own_class(self) -> None:
        for venue, error, expected in (
                ("OKX", AccountSnapshotError("venue_error", venue_code="50011"), ("venue_rate_limited", "50011")),
                ("OKX", AccountSnapshotError("venue_error", venue_code="50001"), ("venue_unavailable", "50001")),
                ("OKX", AccountSnapshotError("venue_error", venue_code="HTTP 503"), ("venue_unavailable", "HTTP 503")),
                ("OKX", AccountSnapshotError("venue_error", venue_code="HTTP 429"), ("venue_rate_limited", "HTTP 429")),
                ("BINANCE", AccountSnapshotError("query_failed", venue_code="-1003"), ("venue_rate_limited", "-1003")),
                ("BINANCE", RuntimeError("BinanceServerError(status=502, message='Bad Gateway')"),
                 ("venue_unavailable", "HTTP 502"))):
            with self.subTest(venue=venue, error=str(error)):
                failure = classify(venue, error)
                self.assertEqual((failure.code, failure.venue_code), expected)

    def test_no_answer_from_the_native_http_client_is_a_network_failure(self) -> None:
        """Nautilus raises HttpError (and HttpTimeoutError) only when no HTTP answer arrived."""
        from nautilus_trader.core import nautilus_pyo3 as native

        for error in (native.HttpError("error sending request for url (https://www.okx.com/api/v5/account/balance)"),
                      native.HttpTimeoutError("error sending request for url (https://www.okx.com/x)")):
            with self.subTest(error=type(error).__name__):
                failure = classify("OKX", error)
                self.assertEqual((failure.code, failure.venue_code), ("network_unreachable", None))
                self.assertTrue(failure.detail.startswith(type(error).__name__ + ": error sending request"))

    def test_network_unsupported_and_unknown(self) -> None:
        # credentials_invalid from local configuration does not change how an unknown remote ValueError is classified.
        self.assertEqual(classify("OKX", ValueError("invalid value")).code, "unknown_error")
        self.assertEqual(classify("OKX", TimeoutError()).code, "network_unreachable")
        self.assertEqual(classify("OKX", RuntimeError("error sending request: proxy tunnel failed")).code,
                         "network_unreachable")
        self.assertEqual(classify("KRAKEN", AccountSnapshotError("unsupported_environment")).code, "venue_unsupported")
        unknown = classify("OKX", RuntimeError("something else https://x.example/api?signature=abc"))
        self.assertEqual(unknown.code, "unknown_error")
        self.assertNotIn("signature=abc", unknown.detail)  # signed URLs never reach the user


class OkxLoginTests(unittest.TestCase):
    def test_login_message_is_signed_like_okx_documents(self) -> None:
        message = okx_login("key", "secret", "pass", now=lambda: 1_700_000_000.9)
        digest = hmac.new(b"secret", b"1700000000GET/users/self/verify", hashlib.sha256).digest()
        self.assertEqual(message, {"op": "login", "args": [{"apiKey": "key", "passphrase": "pass",
                                                            "timestamp": "1700000000",
                                                            "sign": base64.b64encode(digest).decode()}]})

    def run_login(self, reply: bytes | None) -> None:
        from nautilus_trader.core import nautilus_pyo3 as native

        sent: list[bytes] = []

        class Client:
            @classmethod
            async def connect(cls, loop_, config, handler):
                cls.handler, cls.url = handler, config
                return cls()

            async def send_text(self, data):
                sent.append(data)
                if reply is not None:
                    Client.handler(reply)

            async def disconnect(self):
                sent.append(b"disconnected")

        config = SimpleNamespace(environment=native.OKXEnvironment.DEMO, base_url_ws=None, proxy_url=None,
                                 api_key="k", api_secret="s", api_passphrase="p")
        with patch.object(native, "WebSocketClient", Client), patch.object(credential_check, "WEBSOCKET_TIMEOUT_SECONDS", 0.3):
            try:
                asyncio.run(okx_credentials.websocket_check(config))
            finally:
                self.assertEqual(sent[-1], b"disconnected")
                self.assertEqual(json.loads(sent[0])["op"], "login")

    def test_okx_stream_login_answers(self) -> None:
        self.run_login(b'{"event":"login","code":"0","msg":"","connId":"a"}')
        with self.assertRaises(CheckFailure) as refused:
            self.run_login(b'{"event":"error","code":"50101","msg":"APIKey does not match current environment."}')
        self.assertEqual((refused.exception.code, refused.exception.venue_code), ("environment_mismatch", "50101"))
        with self.assertRaises(CheckFailure) as silent:
            self.run_login(None)
        self.assertEqual(silent.exception.code, "network_unreachable")


class BinanceStreamTests(unittest.TestCase):
    def test_the_stream_is_disconnected_but_its_listen_key_never_closed(self) -> None:
        """Closing the listen key would stop the stream of an engine trading with the same key."""
        from nautilus_trader.adapters.binance import factories
        from nautilus_trader.adapters.binance.common.enums import (
            BinanceAccountType, BinanceEnvironment, BinanceKeyType,
        )
        from nautilus_trader.adapters.binance.websocket import user

        calls: list[str] = []

        class Stream:
            def __init__(self, **options):
                calls.append(f"init http={options['http_client'] is not None}")

            async def connect(self):
                calls.append("connect")

            async def session_logon(self):
                calls.append("logon")

            async def subscribe_user_data_stream(self):
                calls.append("subscribe")

            async def unsubscribe_user_data_stream(self):  # pragma: no cover - must not be called
                calls.append("unsubscribe")

            async def disconnect(self):
                calls.append("disconnect")

        config = SimpleNamespace(account_type=BinanceAccountType.USDT_FUTURES, environment=BinanceEnvironment.DEMO,
                                 api_key="k", api_secret="s" * 64, key_type=BinanceKeyType.HMAC, base_url_http=None,
                                 base_url_ws=None, base_url_ws_stream=None, proxy_url=None, us=False)
        cached = factories.get_cached_binance_http_client
        with patch.object(user, "BinanceUserDataWebSocketClient", Stream), \
                patch.object(cached, "__wrapped__", lambda **options: object()):
            asyncio.run(binance_credentials.websocket_check(config))
        self.assertEqual(calls, ["init http=True", "connect", "logon", "subscribe", "disconnect"])


class CheckFlowTests(unittest.TestCase):
    def run_check(self, *, config=None, rest=None, websocket=None, venue="OKX", permissions=None, mode="demo"):
        def exec_config(venue, mode):
            if isinstance(config, Exception):
                raise config
            return SimpleNamespace()

        async def read(*_args, **_kwargs):
            if isinstance(rest, Exception):
                raise rest
            return rest or []

        checks = {venue: websocket} if websocket else {}
        granted = {venue: permissions} if permissions else {}
        with patch.object(credential_check, "_exec_config", exec_config), \
                patch("algorover.venues.account_readers.read_initial_balances", read), \
                patch.object(credential_check, "_websocket_check", checks.get), \
                patch.object(credential_check, "_permission_check", granted.get):
            return credential_check.check_credentials(venue, mode)

    def test_a_live_key_that_may_withdraw_passes_with_a_warning(self) -> None:
        async def may_withdraw(config):
            return credential_check.WITHDRAWAL_ENABLED

        rows = [{"currency": "USDT", "total": "1000"}]
        live = self.run_check(rest=rows, venue="BINANCE", permissions=may_withdraw, mode="live")
        self.assertEqual((live["result"], live["warnings"]), ("ok", [{"code": "withdrawal_enabled"}]))
        self.assertEqual(live["steps"][-2]["status"], "passed")
        demo = self.run_check(rest=rows, venue="BINANCE", permissions=may_withdraw)
        self.assertNotIn("warnings", demo)

    def test_okx_names_a_key_that_may_withdraw(self) -> None:
        for perm, expected in (("read_only,trade", True), ("read_only,trade,withdraw", "withdrawal_enabled")):
            async def read(config, perm=perm):
                return {"perm": perm, "acctLv": "2"}

            with self.subTest(perm=perm), patch("algorover.venues.okx.account.read_okx_account_config", read):
                self.assertEqual(asyncio.run(okx_credentials.permission_check(SimpleNamespace())), expected)

    def test_steps_stop_at_the_first_failure(self) -> None:
        missing = self.run_check(config=CheckFailure("credentials_missing", None, "api_passphrase"))
        self.assertEqual((missing["result"], [s["step"] for s in missing["steps"]]), ("credentials_missing", ["fields"]))
        refused = self.run_check(rest=AccountSnapshotError("query_failed", venue_code="HTTP 451"), venue="BINANCE")
        self.assertEqual((refused["result"], refused["steps"][-1]["step"], refused["steps"][-1]["venue_code"]),
                         ("region_restricted", "rest", "HTTP 451"))

    def test_the_rest_step_keeps_the_exchange_message_and_request_timing(self) -> None:
        outside = "Timestamp for this request is outside of the recvWindow."
        refused = self.run_check(rest=AccountSnapshotError("query_failed", venue_code="-1021", venue_message=outside,
                                                           recv_window_ms=5000, request_age_ms=6340), venue="BINANCE")
        step = refused["steps"][-1]
        self.assertEqual(refused["result"], "timestamp_rejected")
        self.assertEqual((step["code"], step["venue_code"], step["venue_message"], step["recv_window_ms"], step["request_age_ms"]),
                         ("timestamp_rejected", "-1021", outside, 5000, 6340))
        clean = self.run_check(rest=AccountSnapshotError("query_failed", venue_code="HTTP 451"), venue="BINANCE")
        self.assertNotIn("venue_message", clean["steps"][-1])
        self.assertNotIn("recv_window_ms", clean["steps"][-1])

    def test_a_configuration_that_cannot_build_is_a_result_not_a_crash(self) -> None:
        names = {"OKX_DEMO_API_KEY": "key", "OKX_DEMO_API_SECRET": "secret", "OKX_DEMO_API_PASSPHRASE": "phrase"}
        error = ValueError("Matching variant not found https://venue.example/path?signature=abc")
        with patch.dict(os.environ, names), \
                patch("algorover.venues.node_blueprint.build_blueprint", side_effect=error):
            result = credential_check.check_credentials("OKX", "demo")
        self.assertEqual(result["result"], "unknown_error")
        step = result["steps"][-1]
        self.assertEqual((step["step"], step["status"], step["code"]), ("fields", "failed", "unknown_error"))
        self.assertIn("ValueError: Matching variant not found", step["detail"])
        self.assertNotIn("signature=abc", step["detail"])

    def test_the_result_says_whether_the_algorover_proxy_carried_it(self) -> None:
        self.assertIs(self.run_check(rest=[])["via_company_proxy"], False)
        with patch("algorover.venues.credential_check.company_proxy_url", return_value="https://proxy.example:443"):
            self.assertIs(self.run_check(rest=[])["via_company_proxy"], True)

    def test_a_check_that_fails_before_any_request_names_no_connection_route(self) -> None:
        with patch("algorover.venues.credential_check.company_proxy_url", return_value="https://proxy.example:443"):
            missing = self.run_check(config=CheckFailure("credentials_missing", None, "api_key, api_secret"))
            refused = self.run_check(rest=AccountSnapshotError("query_failed", venue_code="HTTP 451"), venue="BINANCE")
        self.assertEqual(missing["result"], "credentials_missing")
        self.assertNotIn("via_proxy", missing)
        self.assertNotIn("via_company_proxy", missing)
        self.assertIs(refused["via_company_proxy"], True)

    def test_a_passing_check_shows_the_largest_balances_and_the_stream_login(self) -> None:
        async def login(config):
            return None

        rows = [{"currency": c, "total": t} for c, t in (("BTC", "0.5"), ("USDT", "1000"), ("ETH", "0"),
                                                        ("A", "1"), ("B", "2"), ("C", "3"), ("D", "4"))]
        passed = self.run_check(rest=rows, websocket=login)
        self.assertEqual(passed["result"], "ok")
        self.assertEqual([(s["step"], s["status"]) for s in passed["steps"]],
                         [("fields", "passed"), ("rest", "passed"), ("permissions", "skipped"), ("websocket", "passed")])
        self.assertNotIn("warnings", passed)
        self.assertEqual([row["currency"] for row in passed["balances"]], ["USDT", "D", "C", "B", "A"])
        other = self.run_check(rest=rows, venue="BYBIT")
        self.assertEqual(other["steps"][-1], {"step": "websocket", "status": "skipped", "code": "check_not_implemented"})

    def test_skipped_checks_distinguish_implementation_and_environment_limits(self) -> None:
        """The reason only adds to the check scope; it does not change existing success results or permission warnings."""
        for venue in ("LIGHTER", "GATEIO"):
            with self.subTest(venue=venue):
                answer = self.run_check(venue=venue, rest=[{"currency": "USDC", "total": "100"}])
                permission = next(step for step in answer["steps"] if step["step"] == "permissions")
                self.assertEqual(permission, {"step": "permissions", "status": "skipped", "code": "check_not_implemented"})
                self.assertEqual(answer["result"], "ok")

        for venue in ("BINANCE", "BYBIT"):
            with self.subTest(venue=venue):
                answer = self.run_check(venue=venue, permissions=AsyncMock(return_value=False))
                permission = next(step for step in answer["steps"] if step["step"] == "permissions")
                self.assertEqual(permission, {"step": "permissions", "status": "skipped", "code": "environment_not_covered"})
                self.assertEqual(answer["result"], "ok")

    def test_a_refused_read_is_explained_by_the_keys_permissions(self) -> None:
        # Binance answers -2015 for a bad key, an IP outside the whitelist and a missing permission alike.
        refused = AccountSnapshotError("authentication_failed", venue_code="-2015")

        async def no_futures(config):
            raise CheckFailure("permission_missing", "apiRestrictions", "futures not enabled", ["futures"])

        async def all_granted(config):
            return True

        missing = self.run_check(rest=refused, venue="BINANCE", permissions=no_futures)
        self.assertEqual(missing["result"], "permission_missing")
        self.assertEqual([(s["step"], s["status"], s.get("missing")) for s in missing["steps"]],
                         [("fields", "passed", None), ("rest", "failed", None), ("permissions", "failed", ["futures"])])
        key = self.run_check(rest=refused, venue="BINANCE", permissions=all_granted)
        self.assertEqual((key["result"], key["steps"][-1]["status"]), ("authentication_failed", "passed"))
        unexplained = self.run_check(rest=refused, venue="BINANCE")
        self.assertEqual((unexplained["result"], unexplained["steps"][-1]), ("authentication_failed", {
            "step": "permissions", "status": "skipped", "code": "check_not_implemented"}))

    def test_a_permission_refusal_without_a_name_is_refined(self) -> None:
        # Bybit 10005 says "permission denied" and no more; the key read names the permission.
        refused = ValueError("Bybit error 10005: Permission denied, please check your API key permissions.")

        async def read_key(config, timeout_seconds):
            return {"readOnly": 1, "permissions": {"ContractTrade": ["Order", "Position"]}}

        with patch("algorover.venues.bybit.account.read_bybit_api_key", read_key):
            named = self.run_check(rest=refused, venue="BYBIT", permissions=bybit_credentials.permission_check)
        self.assertEqual(named["result"], "permission_missing")
        self.assertEqual([(s["step"], s["status"], s.get("missing")) for s in named["steps"]],
                         [("fields", "passed", None), ("rest", "failed", None), ("permissions", "failed", ["trade"])])
        # Gate names the permission in its label: nothing to refine, and no Gate step exists.
        gate = self.run_check(rest=ValueError("Gate.io API error (HTTP 401) FORBIDDEN: no futures permission"), venue="GATEIO")
        self.assertEqual((gate["result"], gate["steps"][-1]["step"], gate["steps"][-1]["missing"]),
                         ("permission_missing", "rest", ["futures"]))

    def test_bybit_permissions_name_read_only_and_contract_trade(self) -> None:
        for key, expected in (
            ({"readOnly": 0, "permissions": {"ContractTrade": ["Order", "Position"], "Derivatives": []}}, True),
            ({"readOnly": 0, "permissions": {"ContractTrade": [], "Derivatives": ["DerivativesTrade"]}}, True),
            ({"readOnly": 0, "permissions": {"Derivatives": ["DerivativesTrade"], "Wallet": ["AccountTransfer"]}}, True),
            ({"readOnly": 0, "permissions": {"Derivatives": ["DerivativesTrade"], "Wallet": ["Withdraw"]}}, "withdrawal_enabled"),
            ({"readOnly": 0, "permissions": {"ContractTrade": ["Order"], "Spot": ["SpotTrade"]}}, ["futures"]),
            ({"readOnly": 0, "permissions": {}}, ["futures"]),
            ({"readOnly": 1, "permissions": {"ContractTrade": ["Order", "Position"]}}, ["trade"]),
            (None, False),  # demo/testnet key: no such read, the step is skipped
        ):
            async def read_key(config, timeout_seconds, key=key):
                return key

            with self.subTest(key=key), patch("algorover.venues.bybit.account.read_bybit_api_key", read_key):
                try:
                    answer = asyncio.run(bybit_credentials.permission_check(SimpleNamespace()))
                except CheckFailure as failure:
                    answer = failure.missing
                self.assertEqual(answer, expected)

    def test_a_bitget_account_switching_modes_is_not_ready(self) -> None:
        for account_mode, expected in (("unified", True), ("hybrid", True), ("upgrading", "account_mode_unsupported"),
                                       ("switching", "account_mode_unsupported")):
            async def read_settings(config, timeout_seconds, account_mode=account_mode):
                return {"accountMode": account_mode, "holdMode": "one_way_mode"}

            with self.subTest(account_mode=account_mode), \
                    patch("algorover.venues.bitget.account.read_bitget_account_settings", read_settings):
                try:
                    answer = asyncio.run(bitget_credentials.permission_check(SimpleNamespace()))
                except CheckFailure as failure:
                    answer = failure.code
                self.assertEqual(answer, expected)
        async def refused(config, timeout_seconds):
            raise AccountSnapshotError("venue_error", venue_code="40014", venue_message="Incorrect permissions")

        with patch("algorover.venues.bitget.account.read_bitget_account_settings", refused):
            checked = self.run_check(rest=[{"currency": "USDT", "total": "5"}], venue="BITGET",
                                     permissions=bitget_credentials.permission_check)
        self.assertEqual((checked["result"], checked["steps"][-1]["venue_code"]), ("permission_missing", "40014"))

    def test_a_read_only_okx_key_and_spot_mode_fail_before_the_stream_login(self) -> None:
        async def login(config):
            raise AssertionError("the stream login runs only after the permissions passed")

        for account, result, missing in (({"perm": "read_only", "acctLv": "2"}, "permission_missing", ["trade"]),
                                         ({"perm": "read_only,trade", "acctLv": "1"}, "account_mode_unsupported", None)):
            async def read_config(config, account=account):
                return account

            with self.subTest(account=account), patch("algorover.venues.okx.account.read_okx_account_config", read_config):
                checked = self.run_check(rest=[{"currency": "USDT", "total": "50"}], websocket=login,
                                         permissions=okx_credentials.permission_check)
                self.assertEqual((checked["result"], checked["steps"][-1]["step"], checked["steps"][-1].get("missing")),
                                 (result, "permissions", missing))

    def hyperliquid(self, rows, *, ownership=None, perp_funds=True, abstraction="disabled", unified_free="50"):
        """A Hyperliquid check; ``ownership`` is what the role reads conclude, ``abstraction`` what
        ``userAbstraction`` answers, ``perp_funds``/``unified_free`` what the standard-mode perp read
        and the unified-mode spot read answer (an exception: that read failed)."""
        def mock(answer):
            return AsyncMock(side_effect=answer) if isinstance(answer, Exception) else AsyncMock(return_value=answer)

        free = unified_free if isinstance(unified_free, Exception) else Decimal(unified_free)
        with patch("algorover.venues.hyperliquid.account.read_ownership", AsyncMock(return_value=ownership)), \
                patch("algorover.venues.hyperliquid.account.read_abstraction", mock(abstraction)), \
                patch("algorover.venues.hyperliquid.account.holds_perp_funds", mock(perp_funds)), \
                patch("algorover.venues.hyperliquid.account.unified_free_funds", mock(free)):
            return self.run_check(rest=rows, venue="HYPERLIQUID", permissions=hyperliquid_credentials.permission_check)

    def test_hyperliquid_agent_address_fails_and_names_the_main_account(self) -> None:
        """The ticket: balances=[] and result=ok, with startup then failing on an empty account."""
        problem = OwnershipProblem("account_address_is_agent", "agent", "0xAAAA…aaaa")
        checked = self.hyperliquid([], ownership=problem)
        self.assertEqual(checked["result"], "account_address_is_agent")
        step = checked["steps"][-1]
        self.assertEqual((step["step"], step["status"], step["account"]), ("account_ownership", "failed", "0xAAAA…aaaa"))
        self.assertNotIn("warnings", checked)

    def test_hyperliquid_settles_in_usdc_not_usdt(self) -> None:
        checked = self.hyperliquid([{"currency": "USDC", "total": "999.00000000"}])
        self.assertEqual((checked["result"], checked.get("warnings")), ("ok", None))
        self.assertEqual(checked["balances"], [{"currency": "USDC", "total": "999.00000000"}])
        self.assertEqual([s["step"] for s in checked["steps"]], ["fields", "rest", "account_ownership", "websocket"])
        self.assertEqual(checked["steps"][2]["status"], "passed")

    def test_the_settlement_currency_agrees_with_the_venue_catalog(self) -> None:
        from algorover_core.venue_catalog import _profile

        self.assertEqual(hyperliquid_credentials.SETTLEMENT_CURRENCY, _profile("HYPERLIQUID").settle_currency)

    def test_hyperliquid_empty_account_warns(self) -> None:
        for rows in ([], [{"currency": "USDC", "total": "0"}], [{"currency": "HYPE", "total": "3"}]):
            with self.subTest(rows=rows):
                checked = self.hyperliquid(rows)
                self.assertEqual((checked["result"], checked["warnings"]),
                                 ("ok", [{"code": "hyperliquid_account_empty", "currency": "USDC"}]))

    def test_hyperliquid_standard_account_with_usdc_only_in_spot_warns(self) -> None:
        for mode in ("disabled", "default", "dexAbstraction"):
            with self.subTest(mode=mode):
                checked = self.hyperliquid([{"currency": "USDC", "total": "50"}], abstraction=mode, perp_funds=False)
                self.assertEqual((checked["warnings"], checked["account_mode"]),
                                 ([{"code": "hyperliquid_funds_in_spot", "currency": "USDC"}], mode))
                funded = self.hyperliquid([{"currency": "USDC", "total": "50"}], abstraction=mode, perp_funds=True)
                self.assertEqual((funded.get("warnings"), funded["account_mode"]), (None, mode))

    def test_hyperliquid_unified_account_is_judged_by_its_spot_state_not_the_perp_zeros(self) -> None:
        """The ticket: a unified account's clearinghouseState reads 0 while its USDC is the spot balance."""
        for mode in ("unifiedAccount", "portfolioMargin"):
            with self.subTest(mode=mode):
                checked = self.hyperliquid([{"currency": "USDC", "total": "50"}], abstraction=mode, perp_funds=False)
                self.assertEqual((checked["result"], checked.get("warnings"), checked["account_mode"]), ("ok", None, mode))
                held = self.hyperliquid([{"currency": "USDC", "total": "50"}], abstraction=mode, perp_funds=False, unified_free="0")
                self.assertEqual(held["warnings"], [{"code": "hyperliquid_funds_on_hold", "currency": "USDC"}])
                self.assertEqual(held["account_mode"], mode)

    def test_hyperliquid_empty_account_needs_no_mode_read(self) -> None:
        checked = self.hyperliquid([], abstraction=TimeoutError())
        self.assertEqual(checked["warnings"], [{"code": "hyperliquid_account_empty", "currency": "USDC"}])
        self.assertNotIn("account_mode", checked)

    def test_a_failed_hyperliquid_read_is_no_finding(self) -> None:
        rows = [{"currency": "USDC", "total": "50"}]
        for name, options in (("account mode", {"abstraction": TimeoutError(), "perp_funds": False}),
                              ("perp account", {"abstraction": "disabled", "perp_funds": TimeoutError()}),
                              ("spot account", {"abstraction": "unifiedAccount", "unified_free": TimeoutError()})):
            with self.subTest(read=name), self.assertLogs("algorover.venues.credential_check", "WARNING") as logged:
                checked = self.hyperliquid(rows, **options)
            self.assertEqual((checked["result"], checked.get("warnings")), ("ok", None))
            self.assertIn(f"hyperliquid {name} read failed", logged.output[0])
            self.assertEqual("account_mode" in checked, name != "account mode")

    def test_other_venues_warn_on_a_proven_empty_account_only(self) -> None:
        for rows, expected in (([], [{"code": "account_empty"}]), ([{"currency": "USD", "total": "0"}], [{"code": "account_empty"}]),
                               ([{"currency": "USD", "total": "5"}], None),
                               # The account_readers mark an unproven zero as unknown.
                               ([{"currency": "USD", "total": None}], None)):
            with self.subTest(rows=rows):
                self.assertEqual(self.run_check(rest=rows, venue="BYBIT").get("warnings"), expected)

    def test_an_empty_account_read_at_startup_has_its_own_code(self) -> None:
        self.assertEqual(classify("HYPERLIQUID", AccountSnapshotError("empty_response")).code, "account_empty")

    def test_binance_permissions_name_reading_and_futures(self) -> None:
        config = SimpleNamespace(account_type=SimpleNamespace(is_futures=True))
        for restrictions, expected in (({"enableReading": True, "enableFutures": True}, True),
                                       ({"enableReading": True, "enableFutures": True, "enableWithdrawals": False}, True),
                                       ({"enableReading": True, "enableFutures": True, "enableWithdrawals": True},
                                        "withdrawal_enabled"),
                                       ({"enableReading": True, "enableFutures": False}, ["futures"]),
                                       ({"enableReading": False}, ["reading", "futures"]),
                                       (None, False)):
            async def read(config, timeout_seconds, restrictions=restrictions):
                return restrictions

            with self.subTest(restrictions=restrictions), patch("algorover.venues.binance.account.read_binance_api_restrictions", read):
                try:
                    answer = asyncio.run(binance_credentials.permission_check(config))
                except CheckFailure as failure:
                    answer = failure.missing
                self.assertEqual(answer, expected)

    def test_a_passing_check_warns_when_the_futures_account_holds_no_settlement_currency(self) -> None:
        async def granted(config):
            return True

        for rows in ([{"currency": "BTC", "total": "0.1"}], [{"currency": "USDT", "total": "0"}]):
            with self.subTest(rows=rows):
                checked = self.run_check(rest=rows, venue="BINANCE", permissions=granted)
                self.assertEqual((checked["result"], checked["warnings"]), ("ok", [{"code": "balance_empty", "currency": "USDT"}]))
        funded = self.run_check(rest=[{"currency": "USDT", "total": "1000"}], venue="BINANCE", permissions=granted)
        self.assertNotIn("warnings", funded)

    def test_a_failed_stream_login_after_a_good_rest_read(self) -> None:
        async def login(config):
            raise CheckFailure("ip_not_allowed", "50110", "IP not whitelisted")

        failed = self.run_check(rest=[], websocket=login)
        self.assertEqual((failed["result"], failed["steps"][-1]["step"]), ("ip_not_allowed", "websocket"))


class PermissionReadTests(unittest.TestCase):
    def binance_config(self, environment):
        from nautilus_trader.adapters.binance.common.enums import BinanceAccountType, BinanceKeyType

        return SimpleNamespace(environment=environment, api_key="k" * 64, api_secret="s" * 64, key_type=BinanceKeyType.HMAC,
                               account_type=BinanceAccountType.USDT_FUTURES, us=False, base_url_http=None, proxy_url=None,
                               recv_window_ms=5000)

    def test_binance_restrictions_are_one_signed_get_on_the_live_spot_api(self) -> None:
        from nautilus_trader.adapters.binance.common.enums import BinanceEnvironment
        from algorover.venues import account_readers

        sent = []

        class Http:
            async def request(self, method, url, headers, keys, timeout_secs):
                sent.append((str(method), url, timeout_secs))
                return SimpleNamespace(status=200, body=json.dumps({"enableReading": True, "enableFutures": False}).encode())

        real = binance_account._binance_read_client

        def client(config, timeout_seconds, base_url=None):
            made = real(config, timeout_seconds, base_url)
            made._client = Http()
            return made

        with patch.object(binance_account, "_binance_read_client", client):
            answer = asyncio.run(binance_account.read_binance_api_restrictions(self.binance_config(BinanceEnvironment.LIVE), 7))
            demo = asyncio.run(binance_account.read_binance_api_restrictions(self.binance_config(BinanceEnvironment.DEMO), 7))
        self.assertEqual(answer, {"enableReading": True, "enableFutures": False})
        self.assertIsNone(demo)  # no such endpoint for demo keys: the step is skipped
        (method, url, timeout), = sent
        self.assertIn("GET", method)
        self.assertTrue(url.startswith("https://api.binance.com/sapi/v1/account/apiRestrictions?timestamp="), url)
        self.assertIn("&signature=", url)
        self.assertEqual(timeout, 7)

    def test_okx_config_is_read_with_the_signed_get_of_the_balance(self) -> None:
        from algorover.venues import account_readers

        paths = []

        async def signed_get(config, path):
            paths.append(path)
            return [{"perm": "read_only,trade", "acctLv": "2"}]

        with patch.object(okx_account, "_okx_signed_get", signed_get):
            self.assertEqual(asyncio.run(okx_account.read_okx_account_config(SimpleNamespace()))["acctLv"], "2")
        self.assertEqual(paths, ["/api/v5/account/config"])


    def test_bybit_key_read_is_one_signed_get_on_mainnet_only(self) -> None:
        from nautilus_trader.core import nautilus_pyo3 as native
        from algorover.venues import account_readers

        sent = []

        class Http:
            async def get(self, url, headers, timeout_secs):
                sent.append((url, headers, timeout_secs))
                return SimpleNamespace(status=200, body=json.dumps({"retCode": 0, "retMsg": "OK", "result": {
                    "readOnly": 0, "uta": 1, "permissions": {"ContractTrade": ["Order", "Position"]}}}).encode())

        def config(environment, base_url=None):
            return SimpleNamespace(environment=environment, api_key="key", api_secret="secret", base_url_http=base_url,
                                   proxy_url=None, recv_window_ms=5000)

        with patch.object(account_readers, "_read_http_client", lambda proxy_url: Http()):
            answer = asyncio.run(bybit_account.read_bybit_api_key(config(native.BybitEnvironment.MAINNET), 7))
            demo = asyncio.run(bybit_account.read_bybit_api_key(config(native.BybitEnvironment.DEMO), 7))
            custom = asyncio.run(bybit_account.read_bybit_api_key(config(None, "https://example.test"), 7))
        self.assertEqual(answer["permissions"], {"ContractTrade": ["Order", "Position"]})
        self.assertIsNone(demo)
        self.assertIsNone(custom)
        (url, headers, timeout), = sent
        self.assertEqual((url, timeout), ("https://api.bybit.com/v5/user/query-api", 7))
        expected = hmac.new(b"secret", f"{headers['X-BAPI-TIMESTAMP']}key5000".encode(), hashlib.sha256).hexdigest()
        self.assertEqual((headers["X-BAPI-API-KEY"], headers["X-BAPI-RECV-WINDOW"], headers["X-BAPI-SIGN"]),
                         ("key", "5000", expected))

    def test_bybit_refusals_keep_their_code_and_words(self) -> None:
        from nautilus_trader.core import nautilus_pyo3 as native
        from algorover.venues import account_readers

        class Http:
            async def get(self, url, headers, timeout_secs):
                return SimpleNamespace(status=200, body=json.dumps({"retCode": 10003, "retMsg": "API key is invalid.", "result": {}}).encode())

        config = SimpleNamespace(environment=native.BybitEnvironment.MAINNET, api_key="key", api_secret="secret",
                                 base_url_http=None, proxy_url=None, recv_window_ms=5000)
        with patch.object(account_readers, "_read_http_client", lambda proxy_url: Http()), \
                self.assertRaises(AccountSnapshotError) as caught:
            asyncio.run(bybit_account.read_bybit_api_key(config, 7))
        self.assertEqual((caught.exception.venue_code, caught.exception.venue_message), ("10003", "API key is invalid."))
        self.assertEqual(classify("BYBIT", caught.exception).code, "authentication_failed")

    def test_bitget_settings_read_signs_the_pre_hash_and_marks_demo(self) -> None:
        from algorover.venues import account_readers

        sent = []

        class Http:
            def __init__(self, status, payload):
                self.status, self.payload = status, payload

            async def get(self, url, headers, timeout_secs):
                sent.append((url, headers, timeout_secs))
                return SimpleNamespace(status=self.status, body=json.dumps(self.payload).encode())

        def config(demo, base_url=None):
            return SimpleNamespace(api_key="key", api_secret="secret", api_passphrase="pass", base_url_http=base_url,
                                   resolved_environment=lambda: SimpleNamespace(is_demo=demo))

        settings = {"code": "00000", "msg": "success", "data": {"accountMode": "unified", "holdMode": "hedge_mode"}}
        with patch.object(account_readers, "_read_http_client", lambda proxy_url: Http(200, settings)):
            live = asyncio.run(bitget_account.read_bitget_account_settings(config(False), 7))
            demo = asyncio.run(bitget_account.read_bitget_account_settings(config(True, "https://example.test/"), 7))
        self.assertEqual((live["accountMode"], demo["holdMode"]), ("unified", "hedge_mode"))
        (url, headers, timeout), (demo_url, demo_headers, _timeout) = sent
        self.assertEqual((url, timeout, demo_url), ("https://api.bitget.com/api/v3/account/settings", 7,
                                                     "https://example.test/api/v3/account/settings"))
        self.assertNotIn("paptrading", headers)
        self.assertEqual(demo_headers["paptrading"], "1")
        pre_hash = f"{headers['ACCESS-TIMESTAMP']}GET/api/v3/account/settings".encode()
        self.assertEqual(headers["ACCESS-SIGN"], base64.b64encode(hmac.new(b"secret", pre_hash, hashlib.sha256).digest()).decode())
        self.assertEqual((headers["ACCESS-KEY"], headers["ACCESS-PASSPHRASE"]), ("key", "pass"))
        refusal = {"code": "40014", "msg": "Incorrect permissions", "data": None}
        with patch.object(account_readers, "_read_http_client", lambda proxy_url: Http(400, refusal)), \
                self.assertRaises(AccountSnapshotError) as caught:
            asyncio.run(bitget_account.read_bitget_account_settings(config(False), 7))
        self.assertEqual((caught.exception.venue_code, caught.exception.venue_message), ("40014", "Incorrect permissions"))


class AccountEnvironmentTests(unittest.TestCase):
    def test_the_account_proxy_is_loaded_and_the_process_proxy_restored(self) -> None:
        """The engine and the check read the proxy from the account's credentials file."""
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / ".env"
            environment = {"ALGOROVER_PROXY_URL": "http://service:1"}
            with patch.dict(os.environ, environment, clear=False), \
                    patch.object(account_environment, "account_credentials_path", lambda: path), \
                    patch.dict(account_environment._PROCESS_PROXY, {"ALGOROVER_PROXY_URL": "http://service:1",
                                                                  "ALGOROVER_PROXY_MODE": None}):
                path.write_text("OKX_DEMO_API_KEY=k\nALGOROVER_PROXY_URL=http://account:2\n")
                account_environment.load_venue_environment("OKX", "demo")
                self.assertEqual((os.environ["OKX_DEMO_API_KEY"], os.environ["ALGOROVER_PROXY_URL"]),
                                 ("k", "http://account:2"))
                path.write_text("")
                account_environment.load_venue_environment("OKX", "demo")
                self.assertNotIn("OKX_DEMO_API_KEY", os.environ)
                self.assertEqual(os.environ["ALGOROVER_PROXY_URL"], "http://service:1")

    def test_clients_without_a_proxy_option_get_the_account_proxy_from_the_standard_variables(self) -> None:
        """P25: Bitget / Gate.io clients only read HTTPS_PROXY / ALL_PROXY."""
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / ".env"
            with patch.dict(os.environ, {}, clear=False), \
                    patch.object(account_environment, "account_credentials_path", lambda: path), \
                    patch.dict(account_environment._PROCESS_PROXY, {"ALGOROVER_PROXY_URL": None, "ALGOROVER_PROXY_MODE": None}), \
                    patch.dict(account_environment._PROCESS_STANDARD_PROXY, {"HTTPS_PROXY": None, "ALL_PROXY": "socks5://own:3"}):
                path.write_text("ALGOROVER_PROXY_URL=http://account:2\n")
                account_environment.load_venue_environment("GATEIO", "demo")
                self.assertEqual(os.environ["HTTPS_PROXY"], "http://account:2")
                self.assertNotEqual(os.environ.get("ALL_PROXY"), "http://account:2")  # the service's own wins
                path.write_text("ALGOROVER_PROXY_URL=http://account:2\nALGOROVER_PROXY_MODE=direct\n")
                account_environment.load_venue_environment("GATEIO", "demo")
                self.assertNotIn("HTTPS_PROXY", os.environ)


class SubprocessTests(unittest.TestCase):
    def test_form_values_reach_the_check_on_stdin_only(self) -> None:
        from algorover import inspect as inspect_package  # noqa: F401 - the package exists
        from algorover.inspect import __main__ as inspect_main

        seen: dict[str, str] = {}

        def run_check(venue, mode):
            seen.update({key: value for key, value in os.environ.items() if key.startswith("OKX_DEMO_")})
            return {"venue": venue, "mode": mode, "result": "ok", "steps": [], "balances": []}

        with tempfile.TemporaryDirectory() as temporary, \
                patch.dict(os.environ, {"OKX_DEMO_API_KEY": "saved", "OKX_DEMO_API_SECRET": "saved-secret"}), \
                patch("algorover.venues.account_environment.load_venue_environment", lambda venue, mode: None), \
                patch("algorover.venues.credential_check.check_credentials", run_check), \
                patch.object(sys, "stdin", io.StringIO(json.dumps({"values": {"api_key": "typed"}}))):
            output = Path(temporary) / "check.json"
            inspect_main.main(["check-credentials", "--venue", "okx", "--mode", "demo",
                               "--runtime-id", RUNTIME_ID, "--output", str(output)])
            written = json.loads(output.read_text())
        self.assertEqual((seen["OKX_DEMO_API_KEY"], seen["OKX_DEMO_API_SECRET"]), ("typed", "saved-secret"))
        self.assertEqual((written["schema"], written["result"]), ("algorover-credential-check-v1", "ok"))
        self.assertNotIn("typed", output.name)

    def test_the_real_subprocess_answers_for_an_unknown_venue(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"ALGOROVER_HOME": temporary}):
            inspection = Inspection(Path(temporary), RUNTIME_ID)
            result = inspection.check_credentials("NOSUCHVENUE", "demo", {})
        self.assertEqual((result["result"], result["steps"][0]["step"]), ("venue_unsupported", "fields"))
        self.assertFalse(list((Path(temporary) / "inspect" / "credential-checks").glob("*.json")))

    def _failed_child(self, stderr: bytes, *, returncode: int = 1) -> tuple[dict, str]:
        completed = SimpleNamespace(returncode=returncode, stdout=b"", stderr=stderr)
        with tempfile.TemporaryDirectory() as temporary, \
                patch("algorover.inspection.subprocess.run", return_value=completed), \
                self.assertLogs("algorover.services.inspection", "WARNING") as captured, \
                self.assertRaises(OwnerFailure) as raised, \
                failure_request("req_credentialcheck01"):
            Inspection(Path(temporary), RUNTIME_ID).check_credentials(
                "BYBIT", "live", {"api_key": "typed-secret", "api_secret": "typed-secret-2"})
        self.assertEqual(raised.exception.code, "owner_internal_failure")
        record = captured.records[0]
        self.assertEqual(record.request_id, "req_credentialcheck01")
        text = HostLogFormatter().format(record)
        return record.params, text

    def test_failed_subprocess_log_keeps_the_exception_message(self) -> None:
        messages = (
            "resp {\"account\":\"acct-one\",\"sign\":\"sign-one\"}",
            "bad private key 0xexample",
            "invalid mnemonic word-one word-two",
            "…'cutoff' is not valid",
            "proxy url http://user:localpass@10.0.0.1:8080",
        )
        for message in messages:
            stderr = "\n".join((
                "Traceback (most recent call last):",
                "  File \"/src/algorover/venues/environment.py\", line 198, in resolve_proxy_url",
                f"ValueError: {message}",
            )).encode()
            with self.subTest(message=message):
                params, text = self._failed_child(stderr)
                self.assertEqual(params["venue"], "BYBIT")
                self.assertEqual(params["mode"], "live")
                self.assertEqual(params["returncode"], 1)
                self.assertEqual(params["error"], "ValueError")
                self.assertEqual(params["at"], "environment.py:198:resolve_proxy_url")
                self.assertEqual(params["detail"], message)
                self.assertIn(json.dumps(message, ensure_ascii=False), text)
                self.assertNotIn("typed-secret", text)

    def test_project_frame_is_kept_when_the_innermost_frame_is_stdlib(self) -> None:
        cases = (
            ("\n".join((
                "Traceback (most recent call last):",
                "  File \"/src/algorover/venues/account_environment.py\", line 40, in load_venue_environment",
                "    path.read_text()",
                "  File \"/usr/lib/python3.12/pathlib.py\", line 1030, in read_text",
                "UnicodeDecodeError: 'utf-8' codec can't decode byte 0xff: PROXYFILESECRET",
            )), "UnicodeDecodeError", "account_environment.py:40:load_venue_environment", "PROXYFILESECRET", "pathlib.py"),
            ("\n".join((
                "Traceback (most recent call last):",
                "  File \"/src/algorover/services/inspection.py\", line 12, in check_credentials",
                "    tempfile.mkstemp()",
                "  File \"/usr/lib/python3.12/tempfile.py\", line 395, in _mkstemp_inner",
                "PermissionError: [Errno 13] Permission denied: '/tmp/DIRSECRET'",
            )), "PermissionError", "inspection.py:12:check_credentials", "DIRSECRET", "tempfile.py"),
        )
        for body, error, location, secret, stdlib in cases:
            with self.subTest(error=error):
                params, text = self._failed_child(body.encode())
                self.assertEqual(params["error"], error)
                self.assertEqual(params["at"], location)
                self.assertNotIn(stdlib, params["at"])
                self.assertIn(secret, params["detail"])
                self.assertIn(secret, text)

    def test_multiline_validation_error_uses_the_project_frame(self) -> None:
        stderr = "\n".join((
            "Traceback (most recent call last):",
            "  File \"/src/algorover/venues/cfg.py\", line 9, in build",
            "    Model()",
            "  File \"/usr/lib/python3.12/site-packages/pydantic/main.py\", line 250, in __init__",
            "ValidationError: 1 validation error for Model",
            "api_secret",
            "  Value error [type=value_error, input_value='PYDANTICSECRET', input_type=str]",
        )).encode()
        params, text = self._failed_child(stderr)
        self.assertEqual((params["error"], params["at"]), ("ValidationError", "cfg.py:9:build"))
        self.assertIn("PYDANTICSECRET", params["detail"])
        self.assertIn("PYDANTICSECRET", text)

    def test_unparsed_stderr_keeps_the_text_and_its_size(self) -> None:
        stderr = b"thread panicked at 'PANICSECRET'\n"
        params, text = self._failed_child(stderr)
        self.assertEqual(params["error"], "unparsed")
        self.assertEqual(params["stderr_bytes"], len(stderr))
        self.assertIn("PANICSECRET", params["detail"])
        self.assertIn("PANICSECRET", text)

    def test_credential_check_that_cannot_start_logs_venue_and_error_type(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, \
                patch("algorover.inspection.subprocess.run", side_effect=FileNotFoundError("missing interpreter")), \
                self.assertLogs("algorover.services.inspection", "WARNING") as captured, \
                self.assertRaises(OwnerFailure) as raised, \
                failure_request("req_credentialcheck01"):
            Inspection(Path(temporary), RUNTIME_ID).check_credentials("BYBIT", "demo", {"api_key": "typed-secret"})
        self.assertEqual(raised.exception.code, "owner_internal_failure")
        record = captured.records[0]
        self.assertEqual(record.params["error"], "FileNotFoundError")
        self.assertIn("missing interpreter", record.params["detail"])
        self.assertEqual(record.request_id, "req_credentialcheck01")
        text = HostLogFormatter().format(record)
        self.assertIn("missing interpreter", text)
        self.assertNotIn("typed-secret", text)

    def test_timeout_logs_the_exception_text(self) -> None:
        expired = subprocess.TimeoutExpired(cmd=["check-credentials"], timeout=45)
        with tempfile.TemporaryDirectory() as temporary, \
                patch("algorover.inspection.subprocess.run", side_effect=expired), \
                self.assertLogs("algorover.services.inspection", "WARNING") as captured:
            result = Inspection(Path(temporary), RUNTIME_ID).check_credentials("BYBIT", "live", {"api_key": "typed-secret"})
        self.assertEqual(result["result"], "network_unreachable")
        record = captured.records[0]
        self.assertEqual(record.params["error"], "TimeoutExpired")
        self.assertIn("check-credentials", record.params["detail"])
        text = HostLogFormatter().format(record)
        self.assertIn("check-credentials", text)
        self.assertNotIn("typed-secret", text)

    def test_classified_rejection_logs_result_step_and_venue_code_without_detail(self) -> None:
        def run(arguments, **kwargs):
            output = Path(arguments[arguments.index("--output") + 1])
            output.write_text(json.dumps({
                "schema": "algorover-credential-check-v1", "runtime_id": RUNTIME_ID,
                "venue": "BYBIT", "mode": "live", "result": "credentials_missing", "balances": [],
                "steps": [{"step": "fields", "status": "failed", "code": "credentials_missing", "venue_code": "10003",
                           "detail": "missing api_key DETAILSECRET"}],
            }), encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        with tempfile.TemporaryDirectory() as temporary, \
                patch("algorover.inspection.subprocess.run", side_effect=run), \
                self.assertLogs("algorover.services.inspection", "WARNING") as captured:
            result = Inspection(Path(temporary), RUNTIME_ID).check_credentials("BYBIT", "live", {"api_key": "typed-secret"})
        self.assertEqual(result["steps"][0]["detail"], "missing api_key DETAILSECRET")
        record = captured.records[0]
        self.assertEqual(record.event, "credentials.check_result")
        self.assertEqual(record.result, "credentials_missing")
        self.assertEqual(record.params, {"venue": "BYBIT", "mode": "live", "step": "fields", "venue_code": "10003"})
        text = HostLogFormatter().format(record)
        self.assertNotIn("DETAILSECRET", json.dumps(record.params))
        self.assertNotIn("DETAILSECRET", text)


class ServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        patcher = patch.dict(os.environ, {"ALGOROVER_HOME": temporary.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.inspection = FakeInspection()
        self.operations = LiveRuntimeOperations(Path(temporary.name), runtime_id=RUNTIME_ID, inspection=self.inspection,
                                                account_owner=lambda: ACCOUNT)
        self.operations.execute("credentials.save", {"venue": "TEST", "mode": "demo",
                                                     "values": {"api_key": "k", "api_secret": "s"}})

    def checks(self) -> dict:
        listed = self.operations.execute("credentials.list", {}).output["credentials"]
        return next(item for item in listed if item["venue"] == "TEST")["checks"]

    def test_saved_check_is_remembered_until_the_credentials_change(self) -> None:
        self.inspection.check_result = "environment_mismatch"
        result = self.operations.execute("credentials.test", {"venue": "test", "mode": "demo"}).output
        self.assertEqual(result["result"], "environment_mismatch")
        self.assertEqual(self.inspection.checked, [("TEST", "demo", {})])
        self.assertEqual(self.checks()["demo"]["result"], "environment_mismatch")
        self.assertNotIn("fingerprint", self.checks()["demo"])
        with patch("algorover.services.credentials.CHECK_INTERVAL_SECONDS", 0.0):
            self.operations.execute("credentials.save", {"venue": "TEST", "mode": "demo", "values": {"api_key": "k2"}})
        self.assertEqual(self.checks(), {})

    def test_a_remembered_check_keeps_its_warnings(self) -> None:
        """Back on the page, a passing check that warned must not read as all clear."""
        warnings = [{"code": "hyperliquid_account_empty", "currency": "USDC"}]
        with patch.object(self.inspection, "check_credentials",
                          return_value={"result": "ok", "steps": [], "warnings": warnings}):
            self.operations.execute("credentials.test", {"venue": "test", "mode": "demo"})
        self.assertEqual(self.checks()["demo"]["warnings"], warnings)

    def test_a_remembered_check_keeps_the_skipped_reason_and_permission_boundary(self) -> None:
        """The saved step reason and the permission-unknown flag are returned unchanged for both credential entry points."""
        steps = [{"step": "permissions", "status": "skipped", "code": "permission_info_unavailable"}]
        warnings = [{"code": "permissions_unverified"}]
        with patch.object(self.inspection, "check_credentials",
                          return_value={"result": "ok", "steps": steps, "warnings": warnings}):
            self.operations.execute("credentials.test", {"venue": "test", "mode": "demo"})
        saved = self.checks()["demo"]
        self.assertEqual(saved["result"], "ok")
        self.assertEqual(saved["steps"], steps)
        self.assertEqual(saved["warnings"], warnings)

    def test_unsaved_values_are_checked_and_not_remembered(self) -> None:
        self.operations.execute("credentials.test.unsaved",
                                {"venue": "TEST", "mode": "demo", "values": {"api_key": "typed", "api_secret": ""}})
        self.assertEqual(self.inspection.checked, [("TEST", "demo", {"api_key": "typed"})])
        self.assertEqual(self.checks(), {})
        with patch("algorover.services.credentials.CHECK_INTERVAL_SECONDS", 0.0), self.assertRaises(OwnerFailure) as bad:
            self.operations.execute("credentials.test.unsaved",
                                    {"venue": "TEST", "mode": "demo", "values": {"unknown": "x"}})
        self.assertEqual(bad.exception.code, "credential_value_invalid")

    def test_checks_of_one_exchange_and_mode_are_spaced(self) -> None:
        self.operations.execute("credentials.test", {"venue": "TEST", "mode": "demo"})
        with self.assertRaises(OwnerFailure) as limited:
            self.operations.execute("credentials.test", {"venue": "TEST", "mode": "demo"})
        self.assertEqual((limited.exception.code, limited.exception.retry_safe), ("rate_limited", True))
        self.operations.execute("credentials.test", {"venue": "TEST", "mode": "live"})  # another mode is free


if __name__ == "__main__":
    unittest.main()
