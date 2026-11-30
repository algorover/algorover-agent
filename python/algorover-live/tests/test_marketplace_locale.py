from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from algorover.identity import facade as auth
from algorover.marketplace_client.transport import MarketplaceRequestError, _request
from algorover.marketplace_client.catalog import (
    discover,
    guest_discover,
    guest_inspect,
    guest_recommend,
    guest_search,
    inspect,
    recommend,
    search,
)
from algorover.platform.config import marketplace_origin
from algorover_core.failures import failure_envelope


class MarketplaceLocaleTests(unittest.TestCase):
    def test_default_production_marketplace_origin_uses_algorover_api(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(marketplace_origin(), "https://api.algorover.ai")

    def test_public_marketplace_and_mcp_fixtures_do_not_require_dataset_secrets(self) -> None:
        summary = {
            "slug": "alpha", "name": "Alpha", "summary": "A strategy", "category": "trend",
            "version": "1.0.0", "assets": ["BTC"], "venues": ["BINANCE"],
            "data_types": ["bars"], "timeframes": ["1h"], "risk_profile": "balanced",
            "backtest_start": "2026-01-01T00:00:00.000Z", "backtest_end": "2026-04-01T00:00:00.000Z",
            "return_pct": 10.0, "max_drawdown_pct": 5.0, "sharpe": 1.0,
            "capacity_usd": 125000, "published_at": "2026-08-01T00:00:00.000Z", "warnings": [],
        }
        fixtures = {
            "marketplace_search": {"strategies": [summary], "page": 1, "page_size": 30, "total": 1},
            "marketplace_inspect": {"strategy": {**summary, "description": "Details", "package_bytes": 1234,
                "package_sha256": "a" * 64, "download_url": "https://example.test/api/live/strategies/alpha/1.0.0/download"}},
            "mcp_search_strategies": {"structuredContent": {"strategies": [summary]}},
            "mcp_inspect_strategy": {"structuredContent": {"strategy": {**summary, "description": "Details",
                "package_bytes": 1234, "package_sha256": "a" * 64,
                "download_url": "https://example.test/api/live/strategies/alpha/1.0.0/download"}}},
        }

        def walk(value: object) -> None:
            if isinstance(value, dict):
                forbidden = {"dataset", "dataset_url", "dataset_archive_url", "manifest", "manifest_json",
                             "publisher_email", "publisher_shared_token", "token"}
                self.assertTrue(forbidden.isdisjoint(value.keys()))
                for item in value.values():
                    walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)
            elif isinstance(value, str):
                self.assertNotIn("/datasets/", value)
                self.assertNotIn("publisher_shared_token", value.lower())

        walk(fixtures)
        with patch("algorover.marketplace_client.transport._request", return_value=json.dumps(fixtures["marketplace_search"]).encode()):
            self.assertEqual(search(), fixtures["marketplace_search"])
        with patch("algorover.marketplace_client.transport._request", return_value=json.dumps(fixtures["marketplace_inspect"]).encode()):
            self.assertEqual(inspect("alpha", "1.0.0"), fixtures["marketplace_inspect"])

    def test_search_passes_optional_locale(self) -> None:
        with patch("algorover.marketplace_client.transport._request", return_value=b'{"strategies": []}') as request:
            self.assertEqual(search(query="rebound", locale="zh-CN", page=2), {"strategies": []})
        self.assertEqual(request.call_args.args[0], "/api/live/strategies")
        self.assertEqual(request.call_args.args[1]["locale"], "zh-CN")
        self.assertEqual(request.call_args.args[1]["page"], "2")
        self.assertEqual(request.call_args.args[1]["page_size"], "30")
        self.assertNotIn("sort", request.call_args.args[1])

    def test_search_forwards_explicit_relevance_sort(self) -> None:
        with patch("algorover.marketplace_client.transport._request", return_value=b'{"strategies": []}') as request:
            search(query="rebound", sort="relevance", recommendable_only=True)
        self.assertEqual(request.call_args.args[1]["sort"], "relevance")
        self.assertEqual(request.call_args.args[1]["recommendable_only"], "true")

    def test_search_sends_the_access_view_only_when_asked(self) -> None:
        for owner, transport in ((search, "_request"), (guest_search, "_guest_request")):
            with self.subTest(owner=owner.__name__), \
                    patch(f"algorover.marketplace_client.transport.{transport}", return_value=b'{"strategies": []}') as request:
                owner(query="trend")
                self.assertNotIn("access", request.call_args.args[1])
                self.assertNotIn("access_order", request.call_args.args[1])
                owner(query="trend", access="all", access_order="redeem_code_first")
                self.assertEqual((request.call_args.args[1]["access"], request.call_args.args[1]["access_order"]),
                                 ("all", "redeem_code_first"))
                owner(access="redeem_code")
                self.assertEqual(request.call_args.args[1]["access"], "redeem_code")
                self.assertNotIn("access_order", request.call_args.args[1])
                for invalid in ({"access": "locked"}, {"access_order": "redeem_code_first"},
                                {"access": "all", "access_order": "open_first"}):
                    with self.assertRaises(ValueError):
                        owner(**invalid)
                self.assertEqual(request.call_count, 3)

    def test_guest_search_uses_anonymous_live_catalog(self) -> None:
        with patch("algorover.marketplace_client.transport._guest_request", return_value=b'{"strategies": []}') as request:
            self.assertEqual(guest_search(query="rebound", locale="zh-CN", page=2), {"strategies": []})
        self.assertEqual(request.call_args.args[0], "/api/live/guest/strategies")
        self.assertEqual(request.call_args.args[1]["locale"], "zh-CN")
        self.assertEqual(request.call_args.args[1]["page"], "2")
        self.assertEqual(request.call_args.args[1]["page_size"], "30")
        self.assertEqual(request.call_args.args[1]["recommendable_only"], "false")
        self.assertEqual(request.call_args.kwargs["timeout"], 2.0)

    def test_discover_posts_v2_body_to_authenticated_and_guest_routes(self) -> None:
        body = {"locale": "en", "diversity": "none", "limit": 10}
        response = b'{"contract_version":"2.1","strategies":[],"candidate_count":0}'
        with patch("algorover.marketplace_client.transport._request", return_value=response) as request:
            self.assertEqual(discover(body)["candidate_count"], 0)
        request.assert_called_once_with(
            "/api/live/strategies/discover",
            method="POST",
            payload=body,
            structured_errors=True,
            timeout=2.0,
        )
        with patch("algorover.marketplace_client.transport._guest_request", return_value=response) as request:
            self.assertEqual(guest_discover(body)["contract_version"], "2.1")
        request.assert_called_once_with(
            "/api/live/guest/strategies/discover",
            method="POST",
            payload=body,
            structured_errors=True,
            timeout=2.0,
        )

    def test_search_rejects_non_boolean_recommendable_before_network_access(self) -> None:
        with patch("algorover.marketplace_client.transport._request") as request:
            with self.assertRaisesRegex(ValueError, "must be a boolean"):
                search(recommendable_only=1)
        request.assert_not_called()

    def test_search_rejects_invalid_pagination_before_network_access(self) -> None:
        with patch("algorover.marketplace_client.transport._request") as request:
            with self.assertRaisesRegex(ValueError, "positive integer"):
                search(page=0)
            with self.assertRaisesRegex(ValueError, "between 1 and 100"):
                search(page_size=101)
        request.assert_not_called()

    def test_inspect_passes_keyword_only_locale(self) -> None:
        with patch("algorover.marketplace_client.transport._request", return_value=b'{"strategy": {}}') as request:
            inspect("rebound-confirm", "1.0.0", locale="ko")
        request.assert_called_once_with("/api/live/strategies/rebound-confirm/1.0.0", {"locale": "ko"})

    def test_guest_inspect_passes_keyword_only_locale(self) -> None:
        with patch("algorover.marketplace_client.transport._guest_request", return_value=b'{"strategy": {}}') as request:
            guest_inspect("rebound-confirm", "1.0.0", locale="ko")
        request.assert_called_once_with("/api/live/guest/strategies/rebound-confirm/1.0.0", {"locale": "ko"})

    def test_exact_noncurrent_version_is_nonretryable(self) -> None:
        with patch("algorover.identity.facade.authenticated_request", side_effect=auth.AuthError("NOT_FOUND", status=404)):
            with self.assertRaises(MarketplaceRequestError) as caught:
                inspect("alpha", "1.0.0")
        self.assertEqual(caught.exception.code, "VERSION_UNAVAILABLE")
        self.assertEqual(caught.exception.status, 404)
        self.assertFalse(caught.exception.retryable)

    def test_recommend_posts_the_exact_questionnaire(self) -> None:
        questionnaire = {
            "questionnaire_version": "2.0", "profit_style": "trend", "holding_period": "multi_day",
            "pain_point": "loss_streak", "max_drawdown_pct": 15, "trading_mode": "long_short_low_leverage",
            "allocation_band": "25k_100k", "universe": "majors", "locale": "zh-CN",
        }
        with patch("algorover.marketplace_client.transport._request", return_value=b'{"cards": [{}, {}, {}]}') as request:
            self.assertEqual(len(recommend(questionnaire)["cards"]), 3)
        request.assert_called_once_with(
            "/api/live/recommendations", method="POST", payload=questionnaire, structured_errors=True,
        )

    def test_guest_recommend_posts_to_anonymous_live_recommendations(self) -> None:
        questionnaire = {"questionnaire_version": "2.0", "profit_style": "trend", "locale": "zh-CN"}
        with patch("algorover.marketplace_client.transport._guest_request", return_value=b'{"cards": [{}, {}, {}]}') as request:
            self.assertEqual(len(guest_recommend(questionnaire)["cards"]), 3)
        request.assert_called_once_with(
            "/api/live/guest/recommendations", method="POST", payload=questionnaire, structured_errors=True,
        )

    def test_authenticated_post_is_forwarded_without_implicit_query_fields(self) -> None:
        questionnaire = {"questionnaire_version": "2.0"}
        with patch("algorover.identity.facade.authenticated_request", return_value=({"ok": True}, {})) as request:
            self.assertEqual(json.loads(_request("/api/live/recommendations", method="POST", payload=questionnaire)), {"ok": True})
        request.assert_called_once_with("/api/live/recommendations", method="POST", payload=questionnaire, timeout=60)

    def test_recommend_preserves_controlled_error_fields(self) -> None:
        with patch("algorover.identity.facade.authenticated_request", side_effect=auth.AuthError("CATALOG_COVERAGE_INSUFFICIENT", status=409)):
            with self.assertRaises(MarketplaceRequestError) as raised:
                recommend({"questionnaire_version": "2.0"})
        self.assertEqual((raised.exception.code, raised.exception.status, raised.exception.retryable),
                         ("CATALOG_COVERAGE_INSUFFICIENT", 409, True))

    def test_recommend_preserves_unknown_v2_code_and_diagnostic_correlation(self) -> None:
        failure = failure_envelope(
            "NEW_REMOTE_FAILURE",
            owner="server",
            category="internal",
            phase="execution",
            effect="known_no_effect",
            retry_safe=False,
            request_id="req-v2-live",
            diagnostic_id="diag-v2-live",
            recovery={"kind": "contact_support", "audit_id": "diag-v2-live"},
        )
        with patch(
            "algorover.identity.facade.authenticated_request",
            side_effect=auth.AuthError(
                "NEW_REMOTE_FAILURE",
                status=500,
                failure=failure,
                request_id="req-v2-live",
            ),
        ), self.assertRaises(MarketplaceRequestError) as raised:
            recommend({"questionnaire_version": "2.0"})
        self.assertEqual(raised.exception.code, "NEW_REMOTE_FAILURE")
        self.assertFalse(raised.exception.retryable)
        self.assertEqual(raised.exception.request_id, "req-v2-live")
        self.assertEqual(raised.exception.failure, failure)

    def test_structured_retryability_is_derived_from_code(self) -> None:
        cases = {"RATE_LIMITED": True, "SERVICE_UNAVAILABLE": True, "AUTH_SERVICE_UNAVAILABLE": True,
                 "INVALID_REQUEST": False, "INVALID_TOKEN": False}
        for code, retryable in cases.items():
            with self.subTest(code=code), patch("algorover.identity.facade.authenticated_request", side_effect=auth.AuthError(code, status=418)):
                with self.assertRaises(MarketplaceRequestError) as raised:
                    recommend({"questionnaire_version": "2.0"})
                self.assertEqual(raised.exception.retryable, retryable)

    def test_guest_recommendation_network_failure_is_structured(self) -> None:
        from urllib.error import URLError

        with patch("algorover.marketplace_client.transport.urlopen", side_effect=URLError("offline")):
            with self.assertRaises(MarketplaceRequestError) as raised:
                guest_recommend({"questionnaire_version": "2.0"})
        self.assertEqual((raised.exception.code, raised.exception.status, raised.exception.retryable),
                         ("SERVICE_UNAVAILABLE", None, True))

    def test_guest_recommendation_unknown_http_codes_are_bounded(self) -> None:
        from email.message import Message
        from io import BytesIO
        from urllib.error import HTTPError

        cases = ((502, "SERVICE_UNAVAILABLE", True), (418, "INVALID_REQUEST", False))
        for status, code, retryable in cases:
            error = HTTPError("https://api.example.invalid", status, "failed", Message(), BytesIO(b'{"error":{}}'))
            with self.subTest(status=status), patch("algorover.marketplace_client.transport.urlopen", side_effect=error):
                with self.assertRaises(MarketplaceRequestError) as raised:
                    guest_recommend({"questionnaire_version": "2.0"})
            self.assertEqual((raised.exception.code, raised.exception.status, raised.exception.retryable),
                             (code, status, retryable))

    def test_search_failures_are_structured_and_answered_responses_are_not_resent(self) -> None:
        with patch("algorover.identity.facade.authenticated_request",
                   side_effect=auth.AuthError("RATE_LIMITED", status=429)) as request, \
                patch("algorover.marketplace_client.transport.time.sleep") as slept:
            with self.assertRaises(MarketplaceRequestError) as raised:
                search(query="trend", attempts=2)
        self.assertEqual((raised.exception.code, raised.exception.status, raised.exception.retryable),
                         ("RATE_LIMITED", 429, True))
        self.assertEqual(request.call_count, 1)
        slept.assert_not_called()

    def test_search_resends_once_when_the_request_got_no_response(self) -> None:
        unreachable = auth.AuthError("AUTH_SERVICE_UNAVAILABLE")
        unreachable.__cause__ = TimeoutError("_ssl.c:983: The handshake operation timed out")
        with patch("algorover.identity.facade.authenticated_request",
                   side_effect=[unreachable, ({"strategies": [], "total": 0}, {})]) as request, \
                patch("algorover.marketplace_client.transport.time.sleep") as slept, \
                self.assertLogs("algorover.marketplace_client", "WARNING") as logged:
            self.assertEqual(search(query="trend", timeout=4.0, attempts=2), {"strategies": [], "total": 0})
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args.kwargs["timeout"], 4.0)
        slept.assert_called_once()
        self.assertEqual(logged.records[0].getMessage(), "marketplace catalog request got no response "
                         "(/api/live/strategies, attempt 1 of 2): TimeoutError: _ssl.c:983: The handshake operation timed out")
        self.assertEqual((logged.records[0].event, logged.records[0].code),
                         ("marketplace.catalog.no_response", "AUTH_SERVICE_UNAVAILABLE"))

    def test_search_reports_a_retryable_failure_after_its_attempts(self) -> None:
        for attempts in (1, 2):
            with self.subTest(attempts=attempts), \
                    patch("algorover.identity.facade.authenticated_request",
                          side_effect=auth.AuthError("AUTH_SERVICE_UNAVAILABLE")) as request, \
                    patch("algorover.marketplace_client.transport.time.sleep"), \
                    self.assertLogs("algorover.marketplace_client", "WARNING"):
                with self.assertRaises(MarketplaceRequestError) as raised:
                    search(query="trend", attempts=attempts)
                self.assertEqual((raised.exception.code, raised.exception.status, raised.exception.retryable),
                                 ("AUTH_SERVICE_UNAVAILABLE", None, True))
                self.assertEqual(request.call_count, attempts)

    def test_guest_search_resends_after_handshake_and_read_failures(self) -> None:
        import ssl
        from io import BytesIO
        from urllib.error import URLError

        class Response(BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        failures = (URLError(ssl.SSLEOFError(8, "UNEXPECTED_EOF_WHILE_READING")), TimeoutError("The read operation timed out"),
                    ssl.SSLError("record layer failure"))
        for failure in failures:
            with self.subTest(failure=type(failure).__name__), \
                    patch("algorover.marketplace_client.transport.urlopen",
                          side_effect=[failure, Response(b'{"strategies": [], "total": 0}')]) as opened, \
                    patch("algorover.marketplace_client.transport.time.sleep"), \
                    self.assertLogs("algorover.marketplace_client", "WARNING"):
                self.assertEqual(guest_search(query="trend", attempts=2), {"strategies": [], "total": 0})
                self.assertEqual(opened.call_count, 2)

    def test_guest_search_does_not_resend_an_answered_server_failure(self) -> None:
        from email.message import Message
        from io import BytesIO
        from urllib.error import HTTPError

        error = HTTPError("https://api.example.invalid", 503, "failed", Message(), BytesIO(b'{"error":{"code":"SERVICE_UNAVAILABLE"}}'))
        with patch("algorover.marketplace_client.transport.urlopen", side_effect=error) as opened, \
                patch("algorover.marketplace_client.transport.time.sleep") as slept:
            with self.assertRaises(MarketplaceRequestError) as raised:
                guest_search(query="trend", attempts=2)
        self.assertEqual((raised.exception.code, raised.exception.status, raised.exception.retryable),
                         ("SERVICE_UNAVAILABLE", 503, True))
        self.assertEqual(opened.call_count, 1)
        slept.assert_not_called()

    def test_identity_transport_names_a_failure_while_reading_the_response(self) -> None:
        import ssl
        from http.client import IncompleteRead

        from algorover.identity import client as identity_client
        from algorover.identity.errors import AuthError

        for failure in (ssl.SSLError("UNEXPECTED_EOF_WHILE_READING"), TimeoutError("timed out"), IncompleteRead(b"{")):
            class Response:
                headers: dict[str, str] = {}

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self, size: int, failure=failure) -> bytes:
                    raise failure

            with self.subTest(failure=type(failure).__name__), self.assertRaises(AuthError) as raised:
                identity_client.request("https://api.example.invalid", "/api/live/strategies",
                                        urlopen=lambda request, timeout: Response())
            self.assertEqual((raised.exception.code, raised.exception.status), ("AUTH_SERVICE_UNAVAILABLE", None))


if __name__ == "__main__":
    unittest.main()
