from __future__ import annotations

import hashlib
import io
from email.message import Message
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
import uuid
from unittest.mock import patch
from urllib.error import HTTPError
import zipfile

from algorover.identity import facade as auth
from algorover_core.failures import failure_envelope
from algorover.packages import lock as packages_lock
from algorover.platform.paths import deactivate_account
from algorover.packages import repository as packages_repository
from algorover import trading_usage
from algorover.marketplace_client import account as marketplace_client_account
from algorover.marketplace_client import install as marketplace_client_install
from algorover.marketplace_client import transport as marketplace_client_transport
from algorover.identity import pending_installations as identity_pending_installations


def package_bytes() -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as package:
        package.writestr("sample/__init__.py", "")
        package.writestr("sample/strategy.py", "strategy = True\n")
    return stream.getvalue()


class DownloadResponse:
    def __init__(self, content: bytes, *, length: int | None = None, digest: str | None = None):
        self.content = content
        self.offset = 0
        self.headers = {
            "Content-Length": str(len(content) if length is None else length),
            "X-Package-SHA256": digest or hashlib.sha256(content).hexdigest(),
        }

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = len(self.content)
        result = self.content[self.offset:self.offset + size]
        self.offset += len(result)
        return result


class MarketplaceInstallationTests(unittest.TestCase):
    def setUp(self) -> None:
        # Signing in binds the account to this thread; the tests that follow must start unbound.
        self.addCleanup(deactivate_account)

    @staticmethod
    def download_error(code: int, payload: object, *, retry_after: str = "3600") -> HTTPError:
        headers = Message(); headers["Retry-After"] = retry_after
        return HTTPError("https://example.test/download", code, "failed", headers,
                         io.BytesIO(json.dumps(payload).encode("utf-8")))

    def test_strategy_lock_uses_opaque_shared_key_for_slug_and_local_name(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}):
            with packages_lock.strategy_operation_lock("sample-strategy"):
                lock_files = list((Path(directory) / "strategies" / ".locks").glob("*.lock"))
            with packages_lock.strategy_operation_lock("sample_strategy"):
                second_lock_files = list((Path(directory) / "strategies" / ".locks").glob("*.lock"))
            self.assertEqual(lock_files, second_lock_files)
            self.assertEqual(len(lock_files), 1)
            self.assertRegex(lock_files[0].name, r"^strategy-[0-9a-f]{64}\.lock$")
            self.assertNotIn("sample", lock_files[0].name)

    def test_marketplace_slug_and_local_strategy_operations_serialize(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}):
            barrier = Barrier(2)
            state_lock = Lock()
            active = 0
            maximum = 0

            def operation(name: str) -> None:
                nonlocal active, maximum
                barrier.wait()
                with packages_lock.strategy_operation_lock(name):
                    with state_lock:
                        active += 1
                        maximum = max(maximum, active)
                    time.sleep(0.03)
                    with state_lock:
                        active -= 1

            with ThreadPoolExecutor(max_workers=2) as executor:
                list(executor.map(operation, ("sample-strategy", "sample_strategy")))
            self.assertEqual(maximum, 1)

    def test_download_validates_length_and_digest_and_removes_temporary_file(self) -> None:
        archive = package_bytes()
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}), \
                patch("algorover.identity.facade.access_token", return_value="token"), \
                patch("algorover.marketplace_client.transport.urlopen", return_value=DownloadResponse(archive)):
            self.assertEqual(marketplace_client_install._download("sample", "1.0.0"), archive)
            self.assertEqual(list((Path(directory) / "strategies").glob(".marketplace-download-*")), [])

    def test_download_refreshes_once_after_one_401(self) -> None:
        archive = package_bytes()
        unauthorized = self.download_error(401, {"error": {"code": "INVALID_TOKEN"}})
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}), \
                patch("algorover.identity.facade.access_token", return_value="old-token"), \
                patch("algorover.identity.facade.refresh_access_token", return_value="new-token") as refresh, \
                patch("algorover.marketplace_client.transport.urlopen", side_effect=[unauthorized, DownloadResponse(archive)]) as request:
            self.assertEqual(marketplace_client_install._download("sample", "1.0.0"), archive)
        refresh.assert_called_once_with()
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[0].args[0].get_header("Authorization"), "Bearer old-token")
        self.assertEqual(request.call_args_list[1].args[0].get_header("Authorization"), "Bearer new-token")
        self.assertTrue(unauthorized.closed)

    def test_noncurrent_download_does_not_install_or_prepare_receipt(self) -> None:
        error = marketplace_client_transport.MarketplaceRequestError("VERSION_UNAVAILABLE", 404, False)
        with patch("algorover.packages.repository.preflight_install"), \
                patch("algorover.marketplace_client.transport._current_user", return_value=("user-1", "token")), \
                patch("algorover.marketplace_client.install._download", side_effect=error), \
                patch("algorover.packages.repository.install_package") as install_package, \
                patch("algorover.identity.pending_installations.prepare_installation") as prepare:
            with self.assertRaises(marketplace_client_transport.MarketplaceRequestError):
                marketplace_client_install.download_and_install("sample", "1.0.0", require_unused=trading_usage.require_strategy_unused)
        install_package.assert_not_called()
        prepare.assert_not_called()

    def test_download_rejects_length_or_digest_mismatch_without_leaving_file(self) -> None:
        archive = package_bytes()
        for response in (DownloadResponse(archive, length=len(archive) + 1), DownloadResponse(archive, digest="0" * 64)):
            with self.subTest(headers=response.headers), tempfile.TemporaryDirectory() as directory, \
                    patch.dict(os.environ, {"ALGOROVER_HOME": directory}), \
                    patch("algorover.identity.facade.access_token", return_value="token"), \
                    patch("algorover.marketplace_client.transport.urlopen", return_value=response):
                with self.assertRaises(RuntimeError):
                    marketplace_client_install._download("sample", "1.0.0")
                self.assertEqual(list((Path(directory) / "strategies").glob(".marketplace-download-*")), [])

    def test_download_preserves_live_quota_details_without_refresh_or_retry(self) -> None:
        quota = lambda limit, used, reset: {"limit": limit, "used": used, "resets_at": reset}
        payload = {"error": {"code": "DOWNLOAD_QUOTA_EXCEEDED", "retryable": True,
            "limiting_scopes": ["network", "live_user"], "quotas": {
                "network": {"daily": quota(100, 100, "2026-08-21T00:00:00Z"), "monthly": quota(500, 42, "2026-09-01T00:00:00Z")},
                "live_user": {"daily": quota(100, 100, "2026-08-21T00:00:00Z"), "monthly": quota(500, 500, "2026-09-01T00:00:00Z")},
            }}}
        error = self.download_error(429, payload, retry_after="2678400")
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}), \
                patch("algorover.identity.facade.access_token", return_value="token"), \
                patch("algorover.identity.facade.refresh_access_token") as refresh, \
                patch("algorover.marketplace_client.transport.urlopen", side_effect=error) as request:
            with self.assertRaises(marketplace_client_transport.MarketplaceRequestError) as raised:
                marketplace_client_install._download("sample", "1.0.0")
        self.assertEqual(raised.exception.code, "DOWNLOAD_QUOTA_EXCEEDED")
        self.assertEqual(raised.exception.retry_after, 2_678_400)
        self.assertEqual(raised.exception.limiting_scopes, ["network", "live_user"])
        self.assertEqual(raised.exception.quotas["live_user"]["monthly"]["used"], 500)
        request.assert_called_once(); refresh.assert_not_called()
        self.assertTrue(error.closed)

    def test_download_accepts_network_live_user_and_both_limiting_scopes(self) -> None:
        reset_day, reset_month = "2026-08-21T00:00:00Z", "2026-09-01T00:00:00Z"
        for scopes in (["network"], ["live_user"], ["network", "live_user"]):
            def usage(scope: str, limit: int) -> int:
                return limit if scope in scopes else 1
            payload = {"error": {"code": "DOWNLOAD_QUOTA_EXCEEDED", "retryable": True,
                "limiting_scopes": scopes, "quotas": {scope: {
                    "daily": {"limit": 100, "used": usage(scope, 100), "resets_at": reset_day},
                    "monthly": {"limit": 500, "used": 1, "resets_at": reset_month},
                } for scope in ("network", "live_user")}}}
            with self.subTest(scopes=scopes), patch("algorover.identity.facade.access_token", return_value="token"), \
                    patch("algorover.marketplace_client.transport.urlopen", side_effect=self.download_error(429, payload)):
                with self.assertRaises(marketplace_client_transport.MarketplaceRequestError) as raised:
                    marketplace_client_install._download("sample", "1.0.0")
            self.assertEqual(raised.exception.code, "DOWNLOAD_QUOTA_EXCEEDED")
            self.assertEqual(raised.exception.limiting_scopes, scopes)

    def test_quota_rejection_does_not_prepare_receipt_or_modify_installation(self) -> None:
        error = marketplace_client_transport.MarketplaceRequestError("DOWNLOAD_QUOTA_EXCEEDED", 429, True,
                                                    retry_after=3600, limiting_scopes=["network"])
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}), \
                patch("algorover.marketplace_client.transport._current_user", return_value=("user-1", "token")), \
                patch("algorover.marketplace_client.install._download", side_effect=error), \
                patch("algorover.identity.pending_installations.prepare_installation") as prepare, \
                patch("algorover.packages.repository.install_package") as install:
            with self.assertRaises(marketplace_client_transport.MarketplaceRequestError):
                marketplace_client_install.download_and_install("sample", "1.0.0", require_unused=trading_usage.require_strategy_unused)
            self.assertFalse((Path(directory) / "strategies" / "sample").exists())
        prepare.assert_not_called(); install.assert_not_called()

    def test_download_maps_quota_unavailable_and_rejects_malformed_or_oversized_errors(self) -> None:
        cases = [
            (self.download_error(503, {"error": {"code": "DOWNLOAD_QUOTA_UNAVAILABLE", "retryable": True}}), "DOWNLOAD_QUOTA_UNAVAILABLE", True),
            (self.download_error(503, {"error": {"code": "DOWNLOAD_QUOTA_UNAVAILABLE", "retryable": False}}), "REMOTE_ERROR", True),
            (self.download_error(429, {"error": {"code": "DOWNLOAD_QUOTA_EXCEEDED", "limiting_scopes": ["network"], "quotas": {}}}), "REMOTE_ERROR", False),
        ]
        oversized = HTTPError("https://example.test/download", 429, "failed", Message(), io.BytesIO(b"x" * (marketplace_client_transport.MAX_ERROR_BYTES + 1)))
        cases.append((oversized, "REMOTE_ERROR", False))
        for error, code, retryable in cases:
            with self.subTest(code=code), patch("algorover.identity.facade.access_token", return_value="token"), \
                    patch("algorover.marketplace_client.transport.urlopen", side_effect=error):
                with self.assertRaises(marketplace_client_transport.MarketplaceRequestError) as raised:
                    marketplace_client_install._download("sample", "1.0.0")
            self.assertEqual((raised.exception.code, raised.exception.retryable), (code, retryable))

    def test_download_preserves_unknown_v2_failure_without_allowlist(self) -> None:
        failure = failure_envelope(
            "NEW_DOWNLOAD_FAILURE",
            owner="server",
            category="internal",
            phase="execution",
            effect="known_no_effect",
            retry_safe=False,
            request_id="req-v2-download",
            diagnostic_id="diag-v2-download",
            recovery={"kind": "contact_support", "audit_id": "diag-v2-download"},
        )
        payload = {"error": {"code": "INTERNAL_ERROR", "retryable": False}, "failure": failure}
        with patch("algorover.identity.facade.access_token", return_value="token"), \
                patch("algorover.marketplace_client.transport.urlopen", side_effect=self.download_error(500, payload)), \
                self.assertRaises(marketplace_client_transport.MarketplaceRequestError) as raised:
            marketplace_client_install._download("sample", "1.0.0")
        self.assertEqual(raised.exception.code, "NEW_DOWNLOAD_FAILURE")
        self.assertFalse(raised.exception.retryable)
        self.assertEqual(raised.exception.request_id, "req-v2-download")
        self.assertEqual(raised.exception.failure, failure)

    def test_installation_log_moves_prepared_to_installed_then_clears_on_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}):
            key = identity_pending_installations.prepare_installation("user-1", "sample", "1.0.0", "2026-08-11T12:00:00.000Z")
            self.assertEqual(uuid.UUID(key).version, 4)
            pending = json.loads((Path(directory) / "auth" / "pending_installations.json").read_text())
            self.assertEqual(pending[0]["status"], "prepared")
            identity_pending_installations.update_pending_installation(key, "installed")
            with patch("algorover.identity.facade._request", return_value=({"recorded": True}, {})) as request:
                auth.sync_pending_installations(token="access", user_id="user-1")
            self.assertEqual(json.loads((Path(directory) / "auth" / "pending_installations.json").read_text()), [])
            self.assertEqual(request.call_args.kwargs["idempotency_key"], key)

    def test_reconcile_drops_unfinished_and_promotes_exact_local_version(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}):
            identity_pending_installations.prepare_installation("user-1", "missing", "1.0.0", "2026-08-11T12:00:00.000Z")
            identity_pending_installations.prepare_installation("user-1", "sample", "2.0.0", "2026-08-11T12:00:01.000Z")
            root = Path(directory) / "strategies" / "sample"
            root.mkdir(parents=True)
            (root / ".marketplace.json").write_text(json.dumps({"slug": "sample", "version": "2.0.0"}))
            identity_pending_installations.reconcile_prepared_installations()
            items = json.loads((Path(directory) / "auth" / "pending_installations.json").read_text())
            self.assertEqual([(item["strategy_slug"], item["status"]) for item in items], [("sample", "installed")])

    def test_reconcile_does_not_require_the_native_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(os.environ, {"ALGOROVER_HOME": directory}), \
                patch.dict(sys.modules, {"algorover.strategies.discovery": None}):
            identity_pending_installations.prepare_installation("user-1", "sample", "1.0.0", "2026-08-11T12:00:00.000Z")
            identity_pending_installations.reconcile_prepared_installations()
            self.assertEqual(identity_pending_installations.pending_installation_counts(), {
                "prepared": 0, "installed": 0, "blocked": 0, "failed": 0,
            })

    def test_reconcile_does_not_rewrite_an_unchanged_outbox(self) -> None:
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(os.environ, {"ALGOROVER_HOME": directory}), \
                patch("algorover.identity.pending_installations._write_pending_unlocked") as write:
            identity_pending_installations.reconcile_prepared_installations()
        write.assert_not_called()

    def test_sync_releases_the_credential_lock_during_remote_requests(self) -> None:
        locked = False

        @contextmanager
        def tracking_lock():
            nonlocal locked
            self.assertFalse(locked)
            locked = True
            try:
                yield
            finally:
                locked = False

        def request(_path: str, **_kwargs):
            self.assertFalse(locked)
            return {"recorded": True}, {}

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}):
            key = identity_pending_installations.prepare_installation("user-1", "sample", "1.0.0", "2026-08-11T12:00:00.000Z")
            identity_pending_installations.update_pending_installation(key, "installed")
            with patch("algorover.identity.token_files._credential_lock", side_effect=tracking_lock), \
                    patch("algorover.identity.facade._request", side_effect=request):
                auth.sync_pending_installations(token="access", user_id="user-1")
            self.assertEqual(identity_pending_installations.pending_installation_counts()["installed"], 0)

    def test_restore_uses_exact_history_version_and_reports_conflict(self) -> None:
        rows = {"installations": [
            {"strategy_slug": "sample", "last_installed_version": "1.2.3"},
            {"strategy_slug": "occupied", "last_installed_version": "2.0.0"},
        ], "limit": 500, "pending_sync": {}}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}), \
                patch("algorover.marketplace_client.account.installation_history", return_value=rows), \
                patch("algorover.marketplace_client.install.download_and_install", return_value={}) as install:
            occupied = Path(directory) / "strategies" / "occupied"
            occupied.mkdir(parents=True)
            result = marketplace_client_install.restore(require_unused=trading_usage.require_strategy_unused)
        install.assert_called_once_with("sample", "1.2.3", require_unused=trading_usage.require_strategy_unused)
        self.assertEqual(result["restored"], ["sample"])
        self.assertEqual(result["results"][1]["status"], "conflict")

    def test_restore_stops_at_quota_exhaustion_and_keeps_completed_items(self) -> None:
        rows = {"installations": [
            {"strategy_slug": "one", "last_installed_version": "1.0.0"},
            {"strategy_slug": "two", "last_installed_version": "2.0.0"},
            {"strategy_slug": "three", "last_installed_version": "3.0.0"},
        ]}
        error = marketplace_client_transport.MarketplaceRequestError("DOWNLOAD_QUOTA_EXCEEDED", 429, True,
            retry_after=3600, limiting_scopes=["live_user"], quotas={"live_user": {
                "daily": {"limit": 20, "used": 20, "resets_at": "2026-08-21T00:00:00Z"},
                "monthly": {"limit": 100, "used": 30, "resets_at": "2026-09-01T00:00:00Z"},
            }})
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}), \
                patch("algorover.marketplace_client.account.installation_history", return_value=rows), \
                patch("algorover.marketplace_client.install.download_and_install", side_effect=[{}, error]) as install:
            result = marketplace_client_install.restore(require_unused=trading_usage.require_strategy_unused)
        self.assertEqual(install.call_count, 2)
        self.assertEqual(result["restored"], ["one"])
        self.assertEqual([item["status"] for item in result["results"]], ["restored", "quota_exceeded"])
        self.assertEqual(result["quota_exceeded"]["limiting_scopes"], ["live_user"])

    def test_sync_marks_conflict_blocked_and_4xx_failed(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}):
            first = identity_pending_installations.prepare_installation("user-1", "one", "1.0.0", "2026-08-11T12:00:00.000Z")
            second = identity_pending_installations.prepare_installation("user-1", "two", "1.0.0", "2026-08-11T12:00:00.000Z")
            identity_pending_installations.update_pending_installation(first, "installed")
            identity_pending_installations.update_pending_installation(second, "installed")
            with patch("algorover.identity.facade._request", side_effect=[auth.AuthError("IDEMPOTENCY_CONFLICT"), auth.AuthError("HTTP_400")]):
                auth.sync_pending_installations(token="access", user_id="user-1")
            items = json.loads((Path(directory) / "auth" / "pending_installations.json").read_text())
            self.assertEqual([item["status"] for item in items], ["blocked", "failed"])

    def test_sync_refreshes_once_after_401(self) -> None:
        tokens = {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 900,
                  "session_expires_at": "2026-10-01T00:00:00Z"}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}):
            auth.save_credentials({**tokens, "access_token": "old-access", "refresh_token": "old-refresh"}, {"id": "user-1"})
            key = identity_pending_installations.prepare_installation("user-1", "sample", "1.0.0", "2026-08-11T12:00:00.000Z")
            identity_pending_installations.update_pending_installation(key, "installed")

            def request(path: str, **kwargs):
                if path.endswith("/refresh"):
                    return tokens, {}
                if kwargs.get("token") == "old-access":
                    raise auth.AuthError("HTTP_401")
                return {"recorded": True}, {}

            with patch("algorover.identity.facade._request", side_effect=request):
                auth.sync_pending_installations(token="old-access", user_id="user-1")
            self.assertEqual(identity_pending_installations.pending_installation_counts()["installed"], 0)

    def test_clear_history_removes_only_matching_local_queue_after_remote_success(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}):
            for user, slug in (("user-1", "sample"), ("user-1", "other"), ("user-2", "sample")):
                key = identity_pending_installations.prepare_installation(user, slug, "1.0.0", "2026-08-11T12:00:00.000Z")
                identity_pending_installations.update_pending_installation(key, "installed")
            with patch("algorover.marketplace_client.transport._current_user", return_value=("user-1", "access")), \
                    patch("algorover.identity.facade.authenticated_request", return_value=({"deleted": True}, {})) as request:
                self.assertEqual(marketplace_client_account.clear_installation_history("sample"), {"deleted": True})
            request.assert_called_once_with("/api/account/installations/sample", method="DELETE")
            items = json.loads((Path(directory) / "auth" / "pending_installations.json").read_text())
            self.assertEqual([(item["user_id"], item["strategy_slug"]) for item in items], [("user-1", "other"), ("user-2", "sample")])

    def test_installation_history_reports_only_the_current_users_pending_counts(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}):
            for user in ("user-1", "user-2"):
                key = identity_pending_installations.prepare_installation(user, "sample", "1.0.0", "2026-08-11T12:00:00.000Z")
                identity_pending_installations.update_pending_installation(key, "installed")
            with patch("algorover.marketplace_client.transport._current_user", return_value=("user-1", "access")), \
                    patch("algorover.identity.facade.authenticated_request", return_value=({"installations": []}, {})):
                history = marketplace_client_account.installation_history()
            self.assertEqual(history["pending_sync"]["installed"], 1)

    def test_same_version_static_content_replacement_and_idempotence(self) -> None:
        def archive(source: str) -> bytes:
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w") as package:
                package.writestr("strategy.py", source)
                package.writestr("__init__.py", "")
            return stream.getvalue()
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}):
            packages_repository.install_package("sample", "1.0.0", archive("old"), content_sha256="a" * 64, require_unused=trading_usage.require_strategy_unused)
            root = Path(directory) / "strategies/sample"
            (root / "runs").mkdir()
            (root / "runs/history.txt").write_text("preserve")
            result = packages_repository.install_package("sample", "1.0.0", archive("new"), content_sha256="b" * 64, require_unused=trading_usage.require_strategy_unused)
            self.assertEqual(result["action"], "updated")
            self.assertEqual((root / "strategy.py").read_text(), "new")
            self.assertEqual((root / "runs/history.txt").read_text(), "preserve")
            unchanged = packages_repository.install_package("sample", "1.0.0", archive("dynamic-only"), content_sha256="b" * 64, require_unused=trading_usage.require_strategy_unused)
            self.assertEqual(unchanged["action"], "unchanged")
            self.assertEqual((root / "strategy.py").read_text(), "new")
            in_use = [{"instance_id": "si_1", "venue": "BINANCE", "mode": "demo", "actual": "running"}]
            with patch("algorover.trading_usage.strategy_instances", return_value=in_use):
                with self.assertRaisesRegex(ValueError, "stop the trading instances"):
                    packages_repository.install_package("sample", "1.0.0", archive("blocked"), content_sha256="c" * 64, require_unused=trading_usage.require_strategy_unused)
            self.assertEqual((root / "strategy.py").read_text(), "new")

    def test_download_carries_validated_static_content_identity(self) -> None:
        archive = package_bytes()
        response = DownloadResponse(archive)
        response.headers["X-Content-SHA256"] = "a" * 64
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}), \
                patch.object(auth, "access_token", return_value="token"), \
                patch.object(marketplace_client_transport, "urlopen", return_value=response):
            metadata: dict[str, str] = {}
            self.assertEqual(marketplace_client_install._download("sample", "1.0.0", metadata=metadata), archive)
            self.assertEqual(metadata, {"content_sha256": "a" * 64})

    def test_install_conflicts_are_rejected_before_authentication_or_download(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}):
            strategy = Path(directory) / "strategies" / "sample"
            strategy.mkdir(parents=True)
            marker = strategy / ".marketplace.json"
            marker.write_text(json.dumps({"slug": "sample", "version": "1.0.0"}))
            packages_repository.preflight_install("sample", "1.0.0", require_unused=trading_usage.require_strategy_unused)

            marker.write_text(json.dumps({"slug": "different", "version": "1.0.0"}))
            with patch("algorover.marketplace_client.transport._current_user") as current, patch("algorover.marketplace_client.install._download") as download:
                with self.assertRaisesRegex(ValueError, "different local strategy"):
                    marketplace_client_install.download_and_install("sample", "2.0.0", require_unused=trading_usage.require_strategy_unused)
            current.assert_not_called(); download.assert_not_called()

            marker.write_text(json.dumps({"slug": "sample", "version": "1.0.0"}))
            in_use = [{"instance_id": "si_1", "venue": "BINANCE", "mode": "demo", "actual": "running"}]
            with patch("algorover.trading_usage.strategy_instances", return_value=in_use), \
                    patch("algorover.marketplace_client.transport._current_user") as current, patch("algorover.marketplace_client.install._download") as download:
                with self.assertRaisesRegex(ValueError, "stop the trading instances"):
                    marketplace_client_install.download_and_install("sample", "2.0.0", require_unused=trading_usage.require_strategy_unused)
            current.assert_not_called(); download.assert_not_called()


if __name__ == "__main__":
    unittest.main()
