"""``market.funding.opportunities``: a bounded Server read that answers "unavailable" instead of failing."""

from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from algorover.runtime_operations import LiveRuntimeOperations
from algorover.services.funding import REASONS
from algorover_runtime_host.contracts.operation import first_operation_registry
from algorover_core.contracts.schema_validation import validate_instance
from support.fake_inspection import FakeInspection
from support.stub_tasks import StubJobs
from algorover.marketplace_client import catalog as marketplace_client_catalog
from algorover.marketplace_client import transport as marketplace_client_transport

RUNTIME_ID = f"sha256:{'9' * 64}"
OPERATION = next(item for item in first_operation_registry().payload.operations
                 if item.id == "market.funding.opportunities")
NOW = 1_794_476_793_805


def server_item(**changes: object) -> dict[str, object]:
    return {
        "exchange": "binance", "symbol": "BTCUSDC", "spotSymbol": "BTCUSDT", "base": "BTC", "quote": "USDC",
        "spotQuote": "USDT", "direction": "forward", "fundingRate": "0.0001", "intervalHours": 8,
        "nextFundingAt": NOW + 3_600_000, "currentAnnualized": 0.1095, "spread": 0.001,
        "openInterestUsd": 12345678.9, "sevenDayAnnualized": None,
        "trend": [{"startAt": NOW - (7 - day) * 86_400_000, "endAt": NOW - (6 - day) * 86_400_000,
                   "rate": None if day < 5 else 0.0002} for day in range(7)],
        "historyAsOf": NOW - 120_000, "historyPending": False, "fundingAt": NOW - 5_000, "spotAt": NOW - 4_000,
        "perpAt": NOW - 4_000, "oiAt": None, **changes,
    }


def server_page(*items: dict[str, object], matched: int | None = None, **changes: object) -> dict[str, object]:
    return {"schemaVersion": "1", "calculatedAt": NOW, "updatedAt": NOW - 5_000, "stale": False,
            "total": len(items), "matchedTotal": len(items) if matched is None else matched, "items": list(items),
            **changes}


class _Response(io.BytesIO):
    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def http_error(status: int, body: object, headers: dict[str, str] | None = None) -> HTTPError:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    return HTTPError("https://api.algorover.ai/api/v1/funding-opportunities", status, "failed",
                     headers or {}, io.BytesIO(raw))  # type: ignore[arg-type]


class FundingOpportunitiesTests(unittest.TestCase):
    def adapter(self, root: Path) -> LiveRuntimeOperations:
        return LiveRuntimeOperations(root, runtime_id=RUNTIME_ID, inspection=FakeInspection(),
                                     jobs=StubJobs(root / "runtime-jobs"), account_owner=lambda: None)

    def execute(self, arguments: dict[str, object]) -> dict[str, object]:
        """Run the operation as the Host does: validated input, validated output."""
        validate_instance(arguments, OPERATION.input_schema)
        with tempfile.TemporaryDirectory() as temporary:
            output = self.adapter(Path(temporary)).execute("market.funding.opportunities", arguments).output
        validate_instance(output, OPERATION.output_schema)
        return output

    def test_it_asks_the_server_for_a_filtered_bounded_page_without_an_account(self) -> None:
        requests = []

        def opened(request, *, timeout):
            requests.append((request, timeout))
            return _Response(json.dumps(server_page(server_item(), matched=3)).encode("utf-8"))

        with patch.object(marketplace_client_transport, "urlopen", side_effect=opened), \
                patch("algorover.identity.facade.authenticated_request") as signed:
            output = self.execute({"asset": "btc", "exchange": "binance", "direction": "forward",
                                   "sort": "sevenDayAnnualized", "order": "asc", "min_open_interest_usd": 2_500_000.5,
                                   "limit": 5})
        signed.assert_not_called()
        request, timeout = requests[0]
        url = urlsplit(request.full_url)
        self.assertEqual((url.path, request.get_method(), timeout), ("/api/v1/funding-opportunities", "GET", 4.0))
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(parse_qs(url.query), {
            "sort": ["sevenDayAnnualized"], "order": ["asc"], "limit": ["5"], "asset": ["BTC"],
            "exchange": ["binance"], "direction": ["forward"], "minOpenInterestUsd": ["2500000.5"]})
        self.assertEqual((output["available"], output["reason"], output["total"], output["matched_total"]),
                         (True, None, 1, 3))
        self.assertEqual((output["calculated_at"], output["updated_at"], output["stale"]), (NOW, NOW - 5_000, False))
        item = output["items"][0]
        self.assertEqual(
            (item["exchange"], item["symbol"], item["spot_symbol"], item["quote"], item["funding_rate"],
             item["interval_hours"], item["current_annualized"], item["seven_day_annualized"], item["oi_at"]),
            ("binance", "BTCUSDC", "BTCUSDT", "USDC", "0.0001", 8, 0.1095, None, None))
        self.assertEqual([point["rate"] for point in item["trend"]], [None] * 5 + [0.0002] * 2)
        self.assertEqual(item["trend"][0]["end_at"], item["trend"][1]["start_at"])

    def test_defaults_ask_for_the_ten_highest_predicted_rates(self) -> None:
        with patch.object(marketplace_client_catalog, "funding_opportunities", return_value=server_page()) as called:
            output = self.execute({})
        called.assert_called_once_with(sort="currentAnnualized", order="desc", limit=10, asset=None, exchange=None,
                                       direction=None, min_open_interest_usd=None)
        self.assertEqual((output["available"], output["total"], output["matched_total"], output["items"]),
                         (True, 0, 0, []))

    def test_the_open_interest_minimum_is_sent_as_a_plain_decimal(self) -> None:
        sent = []

        def opened(request, *, timeout):
            sent.append(parse_qs(urlsplit(request.full_url).query).get("minOpenInterestUsd"))
            return _Response(json.dumps(server_page()).encode("utf-8"))

        with patch.object(marketplace_client_transport, "urlopen", side_effect=opened):
            for value in (0, 1e12, 0.00000001, 1_000_000):
                self.execute({"min_open_interest_usd": value})
        self.assertEqual(sent, [["0"], ["1000000000000"], ["0.00000001"], ["1000000"]])

    def test_a_request_without_any_response_is_sent_twice_then_answers_unreachable(self) -> None:
        with patch.object(marketplace_client_transport, "urlopen", side_effect=URLError("handshake timed out")) as opened, \
                patch("algorover.marketplace_client.transport.time.sleep"), \
                self.assertLogs("algorover.marketplace_client", "WARNING"), \
                self.assertLogs("algorover.services.funding", "WARNING"):
            output = self.execute({"asset": "ETH"})
        self.assertEqual(opened.call_count, 2)
        self.assertEqual((output["available"], output["reason"], output["retryable"], output["items"], output["total"]),
                         (False, "network_unreachable", True, [], 0))
        self.assertEqual((output["calculated_at"], output["stale"]), (None, None))

    def test_a_second_attempt_that_answers_is_a_normal_result(self) -> None:
        answers = [TimeoutError("read timed out"), _Response(json.dumps(server_page(server_item())).encode("utf-8"))]

        def opened(request, *, timeout):
            answer = answers.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        with patch.object(marketplace_client_transport, "urlopen", side_effect=opened), \
                patch("algorover.marketplace_client.transport.time.sleep"), \
                self.assertLogs("algorover.marketplace_client", "WARNING"):
            output = self.execute({})
        self.assertEqual((output["available"], output["total"]), (True, 1))

    def test_server_refusals_are_reasons_not_failures(self) -> None:
        error = lambda code, retryable: {"error": {"code": code, "message": "x", "retryable": retryable}}
        cases = (
            (http_error(429, error("RATE_LIMITED", True), {"Retry-After": "37"}), "rate_limited", True, 37),
            (http_error(429, error("RATE_LIMITED", True)), "rate_limited", True, None),
            (http_error(503, error("SERVICE_UNAVAILABLE", True)), "service_unavailable", True, None),
            (http_error(502, b"<html>bad gateway</html>"), "response_invalid", True, None),
            # A Server deployed before the filters rejects them: say so once, do not ask again.
            (http_error(400, error("INVALID_ARGUMENT", False)), "request_rejected", False, None),
            (http_error(404, {"message": "Route not found"}), "request_rejected", False, None),
        )
        for failure, reason, retryable, retry_after in cases:
            with self.subTest(reason=reason, status=failure.code), \
                    patch.object(marketplace_client_transport, "urlopen", side_effect=failure) as opened, \
                    self.assertLogs("algorover.services.funding", "WARNING"):
                output = self.execute({"limit": 30})
                self.assertEqual(opened.call_count, 1)
                self.assertEqual((output["available"], output["reason"], output["retryable"],
                                  output["retry_after_seconds"], output["items"]),
                                 (False, reason, retryable, retry_after, []))

    def test_a_body_outside_the_published_shape_is_never_passed_on(self) -> None:
        item = server_item()
        bodies = (
            b"not json", b"[]", b"\xff\xfe",
            server_page(item, schemaVersion="2"),
            {key: value for key, value in server_page(item).items() if key != "matchedTotal"},
            server_page(item, matched=0),
            server_page(item, stale="no"),
            server_page(item, calculatedAt="now"),
            server_page(*[item] * 31),
            server_page({key: value for key, value in item.items() if key != "spread"}),
            server_page(server_item(exchange="kraken")),
            server_page(server_item(direction="long")),
            server_page(server_item(quote="USD")),
            server_page(server_item(fundingRate=0.0001)),
            server_page(server_item(fundingRate="abc")),
            server_page(server_item(currentAnnualized=None)),
            server_page(server_item(currentAnnualized=True)),
            server_page(server_item(openInterestUsd="12")),
            server_page(server_item(trend=item["trend"][:6])),
            server_page(server_item(trend=[{"startAt": 1, "endAt": 2}] * 7)),
            server_page(server_item(nextFundingAt=-1)),
            server_page(server_item(historyPending=1)),
            server_page("BTCUSDT"),
        )
        for body in bodies:
            raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            with self.subTest(body=raw[:80]), patch.object(marketplace_client_transport, "urlopen", return_value=_Response(raw)), \
                    self.assertLogs("algorover.services.funding", "WARNING"):
                output = self.execute({})
                self.assertEqual((output["available"], output["reason"], output["items"]),
                                 (False, "response_invalid", []))

    def test_non_finite_numbers_are_rejected(self) -> None:
        raw = json.dumps(server_page(server_item())).replace("0.1095", "NaN").encode("utf-8")
        with patch.object(marketplace_client_transport, "urlopen", return_value=_Response(raw)), \
                self.assertLogs("algorover.services.funding", "WARNING"):
            self.assertEqual(self.execute({})["reason"], "response_invalid")

    def test_an_unexpected_error_still_answers_unavailable(self) -> None:
        with patch.object(marketplace_client_catalog, "funding_opportunities", side_effect=AssertionError("unexpected")), \
                self.assertLogs("algorover.services.funding", "ERROR"):
            output = self.execute({})
        self.assertEqual((output["available"], output["reason"], output["retryable"]),
                         (False, "unexpected_failure", True))

    def test_the_contract_lists_every_reason(self) -> None:
        reasons = OPERATION.output_schema["properties"]["reason"]["enum"]
        self.assertEqual(set(reasons), {*REASONS, None})
        self.assertEqual([profile.value for profile in OPERATION.profiles], ["live"])
        self.assertTrue(OPERATION.model_visible)
        self.assertEqual((OPERATION.effect.value, OPERATION.approval.value), ("read_remote", "none"))
        for rejected in ({"asset": "BTC/USDT"}, {"exchange": "Binance"}, {"limit": 31}, {"limit": 0},
                         {"min_open_interest_usd": -1}, {"direction": "long"}, {"locale": "en"}):
            with self.subTest(rejected=rejected), self.assertRaises(Exception):
                validate_instance(rejected, OPERATION.input_schema)


if __name__ == "__main__":
    unittest.main()
