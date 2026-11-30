"""``custom_strategy.submit``: one saved revision goes to the strategy submissions service.

A loopback HTTP server stands in for the service (repository ``algorover-strategy-submissions``)
and records what Live sends; tokens come from a patched identity facade.
"""

from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

from algorover_core.runtime_operations import OwnerFailure

from algorover.custom_strategies import submission
from algorover.custom_strategies.package import content_digests
from algorover.identity.errors import AuthError
from algorover.platform.paths import bound_account
from algorover.runtime_operations import LiveRuntimeOperations
from support.fake_inspection import FakeInspection
from support.stub_tasks import StubJobs
from test_custom_strategies import ACCOUNT, RUNTIME_ID, SLUG, install_source, passing_check


class FakeSubmissions:
    """Answers each POST with the next scripted (status, body) and keeps what it received."""

    def __init__(self) -> None:
        self.answers: list[tuple[int, dict]] = []
        self.received: list[dict] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers["Content-Length"]))
                owner.received.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
                status, payload = owner.answers.pop(0) if owner.answers else (201, {"ok": True})
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


STORED = {"ok": True, "duplicate": False, "submission_id": 3, "revision": 1, "received_at": "2026-10-26T08:00:00.000Z",
          "sha256": "0" * 64}


class SubmitTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.service = FakeSubmissions()
        self.addCleanup(self.service.close)
        environment = patch.dict(os.environ, {"ALGOROVER_HOME": str(self.root), submission.ORIGIN_ENV: self.service.origin})
        environment.start()
        self.addCleanup(environment.stop)
        self.strategies = self.root / "accounts" / ACCOUNT / "strategies"
        install_source(self.strategies)
        inspection = FakeInspection()
        inspection.check_package = passing_check
        self.operations = LiveRuntimeOperations(self.root, runtime_id=RUNTIME_ID, inspection=inspection,
                                                jobs=StubJobs(self.root / "runtime-jobs"), account_owner=lambda: ACCOUNT)
        for target, value in (("algorover.trading_usage.account_trading_snapshots", []),
                              ("algorover.identity.facade.access_token", "token-old"),
                              ("algorover.identity.facade.refresh_access_token", "token-new")):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        created = self.call("custom_strategy.create", {"source_slug": SLUG, "source_version": "1.2.0", "label": "ATR 加仓",
                                                       "idempotency_key": "create-key-0000001"}).output
        self.custom_id = created["custom_strategy"]["custom_id"]

    def call(self, operation: str, arguments: dict):
        with bound_account(ACCOUNT):
            return self.operations.execute(operation, arguments)

    def commit(self, key: str = "commit-key-000001", period: int = 20) -> None:
        self.call("custom_strategy.revision.commit", {"custom_id": self.custom_id, "parameters": {"period": period},
                                                      "idempotency_key": key})

    def submit(self, **extra):
        return self.call("custom_strategy.submit", {"custom_id": self.custom_id, "strategy_name": "我的 ATR 加仓",
                                                    "summary": " ATR 过滤的通道突破 ", "introduction": "第一段\n第二段",
                                                    "contact": "tg: @alice", "language": "zh-CN",
                                                    "description": "加了 ATR 过滤\n第二行", "idempotency_key": "submit-key-00001",
                                                    **extra})

    def strategy(self, operation: str = "custom_strategy.get") -> dict:
        output = self.call(operation, {"custom_id": self.custom_id} if operation.endswith(".get") else {}).output
        if operation.endswith(".get"):
            return output["custom_strategy"]
        return next(item for item in output["custom_strategies"] if item["custom_id"] == self.custom_id)

    def test_the_current_revision_is_sent_with_its_description(self) -> None:
        self.commit()
        self.service.answers.append((201, STORED))
        result = self.submit()
        self.assertEqual((result.effect, result.output),
                         ("applied", {"submitted": True, "duplicate": False, "received_at": "2026-10-26T08:00:00.000Z"}))
        request = self.service.received[0]
        self.assertEqual(request["path"], "/v1/submissions")
        self.assertEqual(request["headers"]["authorization"], "Bearer token-old")
        self.assertEqual(request["headers"]["content-type"], "application/zip")
        header = request["headers"][submission.META_HEADER.lower()]
        meta = json.loads(base64.urlsafe_b64decode(header + "=" * (-len(header) % 4)))
        revision = self.strategies / f"custom_{self.custom_id}_r1"
        self.assertEqual(meta, {
            "strategy_name": "我的 ATR 加仓", "summary": "ATR 过滤的通道突破", "introduction": "第一段\n第二段",
            "contact": "tg: @alice", "language": "zh-CN", "description": "加了 ATR 过滤\n第二行", "custom_id": self.custom_id,
            "local_revision": 1, "source": {"type": "fork", "slug": SLUG, "version": "1.2.0"},
            "client_version": meta["client_version"], "content_digest": content_digests(revision)["content_digest"]})
        with zipfile.ZipFile(io.BytesIO(request["body"])) as archive:
            names = sorted(archive.namelist())
            default = json.loads(archive.read("configs/default.json"))
        # Only package files: no revision record, marker, descriptor or runs.
        self.assertEqual(names, sorted(["__init__.py", "strategy.py", "helpers.py", "marketplace.json", "configs/default.json"]))
        self.assertEqual(default["strategy"]["period"], 20)
        self.assertEqual(submission.build_archive(revision)[0], request["body"])

    def test_a_submitted_revision_is_remembered_on_this_machine(self) -> None:
        self.commit()
        self.assertIsNone(self.strategy()["submitted"])
        self.service.answers.append((201, STORED))
        self.submit()
        expected = {"revision": 1, "submitted_at": "2026-10-26T08:00:00.000Z"}
        for operation in ("custom_strategy.get", "custom_strategy.list"):
            self.assertEqual(self.strategy(operation)["submitted"], expected)
        self.commit("commit-key-000002", period=21)
        detail = self.strategy()
        # r2 is current and not submitted; the card still says which revision was.
        self.assertEqual(detail["submitted"], expected)
        self.assertEqual([(item["revision"], item["submitted_at"]) for item in detail["revisions"]],
                         [(2, None), (1, "2026-10-26T08:00:00.000Z")])
        # A duplicate (the service answers with the first receipt time) and a later revision.
        self.service.answers += [(200, {**STORED, "duplicate": True}), (201, {**STORED, "received_at": "2026-10-27T09:00:00.000Z"})]
        self.assertTrue(self.submit(revision=1, idempotency_key="submit-key-00002").output["duplicate"])
        self.submit(idempotency_key="submit-key-00003")
        detail = self.strategy()
        self.assertEqual(detail["submitted"], {"revision": 2, "submitted_at": "2026-10-27T09:00:00.000Z"})
        self.assertEqual([item["submitted_at"] for item in detail["revisions"]],
                         ["2026-10-27T09:00:00.000Z", "2026-10-26T08:00:00.000Z"])
        record = json.loads((self.root / "accounts" / ACCOUNT / "custom-strategies" / self.custom_id / "strategy.json").read_text())
        self.assertEqual(record["submissions"], [{"revision": 1, "submitted_at": "2026-10-26T08:00:00.000Z"},
                                                 {"revision": 2, "submitted_at": "2026-10-27T09:00:00.000Z"}])
        # The revision index entries are unchanged, so each still matches its own record.
        self.assertTrue(all("submitted_at" not in item for item in record["revisions"]))

    def test_a_refusal_or_failure_marks_nothing(self) -> None:
        self.commit()
        self.service.answers += [(422, {"error": {"code": "package_invalid", "reason": "file_not_allowed", "path": "x"}}),
                                 (503, {"error": {"code": "auth_unavailable"}})]
        self.assertFalse(self.submit().output["submitted"])
        with self.assertRaises(OwnerFailure):
            self.submit(idempotency_key="submit-key-00002")
        self.assertIsNone(self.strategy()["submitted"])

    def test_a_receipt_without_a_time_is_marked_with_now(self) -> None:
        self.commit()
        self.service.answers.append((201, {"ok": True}))
        self.assertEqual(self.submit().output["received_at"], "")
        self.assertRegex(self.strategy()["submitted"]["submitted_at"], r"^20\d\d-\d\d-\d\dT")

    def test_an_older_revision_can_be_chosen_and_a_missing_one_is_refused(self) -> None:
        self.commit()
        self.commit("commit-key-000002", period=21)
        self.submit(revision=1)
        header = self.service.received[0]["headers"][submission.META_HEADER.lower()]
        self.assertEqual(json.loads(base64.urlsafe_b64decode(header + "=" * (-len(header) % 4)))["local_revision"], 1)
        for revision in (9, None):
            if revision is None:
                created = self.call("custom_strategy.create", {"source_slug": SLUG, "source_version": "1.2.0",
                                                               "idempotency_key": "create-key-0000002"}).output
                self.custom_id = created["custom_strategy"]["custom_id"]
            with self.subTest(revision=revision), self.assertRaises(OwnerFailure) as raised:
                self.submit(**({"revision": revision} if revision else {}))
            self.assertEqual(raised.exception.code, "custom_revision_not_found")

    def test_an_expired_token_is_refreshed_once(self) -> None:
        self.commit()
        self.service.answers += [(401, {"error": {"code": "auth_invalid"}}), (201, STORED)]
        self.assertTrue(self.submit().output["submitted"])
        self.assertEqual([item["headers"]["authorization"] for item in self.service.received],
                         ["Bearer token-old", "Bearer token-new"])

    def test_a_refused_package_comes_back_for_the_page(self) -> None:
        self.commit()
        self.service.answers.append((422, {"error": {"code": "package_invalid", "message": "not allowed",
                                                     "reason": "file_not_allowed", "path": "README.md"}}))
        result = self.submit()
        self.assertEqual((result.effect, result.output), ("known_no_effect", {"submitted": False, "rejection": {
            "code": "package_invalid", "reason": "file_not_allowed", "path": "README.md", "message": "not allowed"}}))

    def test_service_failures_have_owner_codes(self) -> None:
        self.commit()
        cases = [((403, {"error": {"code": "auth_forbidden"}}), "custom_submission_forbidden", "known_no_effect", False),
                 ((429, {"error": {"code": "daily_limit_reached"}}), "rate_limited", "known_no_effect", True),
                 ((503, {"error": {"code": "auth_unavailable"}}), "service_unavailable", "known_no_effect", True),
                 ((401, {}), "auth_required", "known_no_effect", False)]
        for answer, code, effect, retry in cases:
            self.service.answers[:] = [answer, answer]
            with self.subTest(code=code), self.assertRaises(OwnerFailure) as raised:
                self.submit()
            self.assertEqual((raised.exception.code, raised.exception.effect, raised.exception.retry_safe), (code, effect, retry))

    def test_no_answer_leaves_the_outcome_unknown(self) -> None:
        self.commit()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            closed = f"http://127.0.0.1:{probe.getsockname()[1]}"
        with patch.dict(os.environ, {submission.ORIGIN_ENV: closed}), self.assertRaises(OwnerFailure) as raised:
            self.submit()
        self.assertEqual((raised.exception.code, raised.exception.effect), ("service_unavailable", "unknown"))

    def test_signed_out_and_unconfigured(self) -> None:
        self.commit()
        with patch("algorover.identity.facade.access_token", side_effect=AuthError("AUTH_REQUIRED", status=401)):
            with self.assertRaises(OwnerFailure) as raised:
                self.submit()
        self.assertEqual(raised.exception.code, "auth_required")
        for origin in ("", "http://example.com", "https://example.com/path"):
            with self.subTest(origin=origin), patch.dict(os.environ, {submission.ORIGIN_ENV: origin}):
                with self.assertRaises(OwnerFailure) as raised:
                    self.submit()
                self.assertEqual(raised.exception.code, "custom_submission_unconfigured")
        self.assertEqual(self.service.received, [])

    def test_the_local_environment_defaults_to_the_local_service(self) -> None:
        without = {key: value for key, value in os.environ.items() if key not in {submission.ORIGIN_ENV, "ALGOROVER_ENV"}}
        with patch.dict(os.environ, without, clear=True):
            self.assertEqual(submission.submissions_origin(), "https://submit.algorover.ai")
            os.environ["ALGOROVER_ENV"] = "local"
            self.assertEqual(submission.submissions_origin(), "http://127.0.0.1:8790")
            os.environ[submission.ORIGIN_ENV] = "https://submit.example.com"
            self.assertEqual(submission.submissions_origin(), "https://submit.example.com")


if __name__ == "__main__":
    unittest.main()
