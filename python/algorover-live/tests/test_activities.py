"""``app.activities.list``: the sidebar's activities, read from the Server without an account."""

from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

from algorover.marketplace_client import transport
from algorover.runtime_operations import LiveRuntimeOperations
from algorover_runtime_host.contracts.operation import first_operation_registry
from algorover_core.contracts.schema_validation import validate_instance
from support.fake_inspection import FakeInspection
from support.stub_tasks import StubJobs
from algorover.marketplace_client import transport as marketplace_client_transport

RUNTIME_ID = f"sha256:{'9' * 64}"
OPERATION = next(item for item in first_operation_registry().payload.operations if item.id == "app.activities.list")
UNAVAILABLE = {"available": False, "activities": []}


def server_activity(**changes: object) -> dict[str, object]:
    return {"id": 7, "title": "Drawdown review week", "description": "Compare maximum drawdown and closed trades.",
            "details": None, "url": "https://t.me/+8g9d-oCgn0wyMDI0",
            "translations": {"zh-CN": {"title": "回撤观察周", "description": "比较策略的最大回撤与已平仓样本。"}}, **changes}


class _Response(io.BytesIO):
    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def answered(body: object):
    return lambda request, *, timeout: _Response(json.dumps(body).encode("utf-8"))


class ActivitiesTests(unittest.TestCase):
    def execute(self) -> dict[str, object]:
        """Run the operation as the Host does: validated input, validated output."""
        validate_instance({}, OPERATION.input_schema)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            adapter = LiveRuntimeOperations(root, runtime_id=RUNTIME_ID, inspection=FakeInspection(),
                                            jobs=StubJobs(root / "runtime-jobs"), account_owner=lambda: None)
            output = adapter.execute("app.activities.list", {}).output
        validate_instance(output, OPERATION.output_schema)
        return output

    def test_live_reads_it_for_the_sidebar_and_for_the_chat_tool(self) -> None:
        self.assertTrue(OPERATION.model_visible)
        self.assertEqual([profile.value for profile in OPERATION.profiles], ["live"])

    def test_it_reads_the_published_list_without_an_account(self) -> None:
        requests = []

        def opened(request, *, timeout):
            requests.append((request, timeout))
            return _Response(json.dumps({"activities": [server_activity(), server_activity(id=3, translations={})]})
                             .encode("utf-8"))

        with patch.object(marketplace_client_transport, "urlopen", side_effect=opened), \
                patch("algorover.identity.facade.authenticated_request") as signed:
            output = self.execute()
        signed.assert_not_called()
        self.assertEqual(len(requests), 1)
        request, timeout = requests[0]
        url = urlsplit(request.full_url)
        self.assertEqual((url.path, url.query, request.get_method(), timeout), ("/api/v1/activities", "", "GET", 4.0))
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(output, {"available": True, "activities": [
            {"id": 7, "title": "Drawdown review week", "description": "Compare maximum drawdown and closed trades.",
             "details": None, "url": "https://t.me/+8g9d-oCgn0wyMDI0",
             "translations": {"zh-CN": {"title": "回撤观察周", "description": "比较策略的最大回撤与已平仓样本。"}}},
            {"id": 3, "title": "Drawdown review week", "description": "Compare maximum drawdown and closed trades.",
             "details": None, "url": "https://t.me/+8g9d-oCgn0wyMDI0", "translations": {}}]})

    def test_details_are_passed_on_with_their_translations_and_a_server_without_them_still_reads(self) -> None:
        rules = "Post your review in the community before Sunday. Three reviews are picked for a redeem code."
        detailed = server_activity(details=rules, translations={"zh-CN": {"details": "周日前在社群发布复盘，抽取三份送兑换码。"}})
        older = {key: value for key, value in server_activity(id=3).items() if key != "details"}
        with patch.object(marketplace_client_transport, "urlopen", side_effect=answered({"activities": [detailed, older]})):
            first, second = self.execute()["activities"]
        self.assertEqual((first["details"], first["translations"]), (rules, {"zh-CN": {"details": "周日前在社群发布复盘，抽取三份送兑换码。"}}))
        self.assertIsNone(second["details"])

    def test_no_activity_is_an_available_empty_list(self) -> None:
        with patch.object(marketplace_client_transport, "urlopen", side_effect=answered({"activities": []})):
            self.assertEqual(self.execute(), {"available": True, "activities": []})

    def test_a_language_may_carry_its_own_link_which_must_be_https(self) -> None:
        translations = {"zh-CN": {"title": "回撤观察周", "url": "https://example.com/zh/review"}, "ko": {"url": "https://example.com/ko/review"}}
        with patch.object(marketplace_client_transport, "urlopen", side_effect=answered({"activities": [server_activity(translations=translations)]})):
            output = self.execute()
        self.assertEqual(output["activities"][0]["translations"], {"ko": translations["ko"], "zh-CN": translations["zh-CN"]})
        for link in ("http://example.com/ko", "javascript:alert(1)", "https://", 5, ""):
            body = {"activities": [server_activity(translations={"ko": {"url": link}})]}
            with self.subTest(link=link), patch.object(marketplace_client_transport, "urlopen", side_effect=answered(body)), \
                    self.assertLogs("algorover.services.activities", level="WARNING"):
                self.assertEqual(self.execute(), {"available": False, "activities": []})

    def test_a_translation_may_cover_one_field_and_unknown_languages_are_left_out(self) -> None:
        translations = {"ko": {"title": "낙폭 점검 주간"}, "zh-TW": {}, "fr": {"title": "Semaine"}}
        with patch.object(marketplace_client_transport, "urlopen", side_effect=answered({"activities": [server_activity(translations=translations)]})):
            output = self.execute()
        self.assertEqual(output["activities"][0]["translations"], {"ko": {"title": "낙폭 점검 주간"}})

    def test_it_keeps_the_first_five(self) -> None:
        rows = [server_activity(id=number) for number in range(1, 8)]
        with patch.object(marketplace_client_transport, "urlopen", side_effect=answered({"activities": rows})):
            output = self.execute()
        self.assertEqual([item["id"] for item in output["activities"]], [1, 2, 3, 4, 5])

    def test_a_failed_read_answers_unavailable_instead_of_failing(self) -> None:
        failures = [
            URLError("timed out"),
            HTTPError("https://api.algorover.ai/api/v1/activities", 503, "failed", {}, io.BytesIO(b"{}")),  # type: ignore[arg-type]
            HTTPError("https://api.algorover.ai/api/v1/activities", 404, "failed", {}, io.BytesIO(b"{}")),  # type: ignore[arg-type]
        ]
        for failure in failures:
            with self.subTest(failure=failure), patch.object(marketplace_client_transport, "urlopen", side_effect=failure), \
                    patch.object(transport.time, "sleep"):
                self.assertEqual(self.execute(), UNAVAILABLE)

    def test_a_response_that_is_not_the_published_shape_shows_nothing(self) -> None:
        bodies = [
            ["not", "an", "object"],
            {"items": []},
            {"activities": {}},
            {"activities": [server_activity(url="http://example.com/")]},
            {"activities": [server_activity(url="javascript:alert(1)")]},
            {"activities": [server_activity(url="https://")]},
            {"activities": [server_activity(title="  ")]},
            {"activities": [server_activity(description="x" * 301)]},
            {"activities": [server_activity(details="x" * 2001)]},
            {"activities": [server_activity(details="")]},
            {"activities": [server_activity(id="7")]},
            {"activities": [server_activity(translations={"ko": {"title": ""}})]},
            {"activities": [server_activity(), "broken"]},
        ]
        for body in bodies:
            with self.subTest(body=body), patch.object(marketplace_client_transport, "urlopen", side_effect=answered(body)):
                self.assertEqual(self.execute(), UNAVAILABLE)


if __name__ == "__main__":
    unittest.main()
