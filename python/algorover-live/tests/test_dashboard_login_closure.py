from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from threading import Event
import time
import unittest
from unittest.mock import patch

from algorover.identity import facade as auth, dashboard_login, google_browser
from algorover.identity.errors import AuthError
from algorover.platform.paths import deactivate_account
from algorover.identity import dashboard_flow as identity_dashboard_flow
from algorover.identity import token_files as identity_token_files


class DashboardLoginClosureTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.environment = patch.dict(os.environ, {"ALGOROVER_HOME": self.directory.name})
        self.environment.start()
        dashboard_login.FLOWS.clear()
        self.login_id = "a" * 32
        dashboard_login.FLOWS[self.login_id] = {"flow_token": "flow", "csrf_token": "csrf", "expires_at": time.time() + 600}
        self.tokens = {"ok": True, "access_token": "access", "refresh_token": "refresh", "expires_in": 900,
                       "session_expires_at": "2030-01-01T00:00:00Z"}

    def tearDown(self):
        dashboard_login.FLOWS.clear()
        deactivate_account()
        self.environment.stop()
        self.directory.cleanup()

    def test_success_is_durable_and_browser_status_has_no_tokens(self):
        with patch.object(auth, "_request", return_value=({"user": {"id": "42", "email": "test@example.test"}}, {})):
            result = identity_dashboard_flow._save_dashboard_tokens(self.login_id, self.tokens)
        self.assertTrue(result["authenticated"])
        self.assertNotIn("access_token", result)
        self.assertEqual(identity_dashboard_flow.dashboard_google_status(self.login_id), {"status": "authenticated"})
        self.assertTrue(Path(self.directory.name, "auth", "credentials.json").exists())
        with patch.object(auth, "_request") as remote:
            self.assertTrue(auth.status(maintain_installations=False)["authenticated"])
            remote.assert_not_called()

    def test_the_whole_session_is_in_the_owner_only_credential_file(self):
        user = {"id": "42", "email": "test@example.test"}
        with patch.object(auth, "_request", return_value=({"user": user}, {})):
            self.assertEqual(identity_dashboard_flow._save_dashboard_tokens(self.login_id, self.tokens), {"authenticated": True, "user": user})
        path = Path(self.directory.name, "auth", "credentials.json")
        record = json.loads(path.read_text(encoding="utf-8"))
        # The refresh token is beside the access token: nothing is kept in a system keyring (ADR 0037).
        self.assertEqual(record["refresh_token"], "refresh")
        self.assertFalse({"storage", "keyring_user"} & set(record))
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        # A renewal sends the token it read back from the file and saves the rotated one there.
        renewed = {**self.tokens, "access_token": "access-2", "refresh_token": "refresh-2"}
        with patch.object(auth, "_request", return_value=(renewed, {})) as remote:
            self.assertEqual(auth.refresh_access_token(), "access-2")
        self.assertEqual(remote.call_args.kwargs["payload"], {"refresh_token": "refresh"})
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["refresh_token"], "refresh-2")

    def test_the_identity_modules_do_not_load_a_system_keyring(self):
        # A keyring read can wait on a system prompt while it holds the login lock (macOS Keychain
        # after a Runtime update), which stalled every operation that asks who is signed in.
        code = "import sys, algorover.identity.facade, algorover.services.identity; sys.exit('keyring' in sys.modules)"
        completed = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=60,
                                   env={**os.environ, "PYTHONPATH": os.pathsep.join(item for item in sys.path if item)})
        self.assertEqual(completed.returncode, 0, completed.stderr.decode(errors="replace"))

    def test_a_session_saved_by_a_keyring_release_asks_for_a_new_sign_in(self):
        path, _ = identity_token_files._paths()
        legacy = {"access_token": "access", "access_expires_at": time.time() + 600,
                  "session_expires_at": "2030-01-01T00:00:00Z", "user": {"id": "42"},
                  "storage": "keyring", "keyring_user": "0" * 24 + ":42:refresh-token"}
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as stream:
            json.dump(legacy, stream)
        with patch.object(auth, "_request") as remote, self.assertLogs("algorover.auth", level="WARNING") as logs:
            self.assertEqual(auth.status(maintain_installations=False), {"authenticated": False, "reason": "NO_CREDENTIALS"})
            remote.assert_not_called()
        self.assertEqual(logs.records[0].event, "auth.credentials.retired")
        self.assertFalse(path.exists())
        # Nothing of the old session is left to refuse another account.
        with patch.object(auth, "_request", return_value=({"user": {"id": "77"}}, {})):
            self.assertTrue(identity_dashboard_flow._save_dashboard_tokens(self.login_id, self.tokens)["authenticated"])
        self.assertTrue(auth.status(maintain_installations=False)["authenticated"])

    def test_cancel_before_confirmation_response_revokes_late_tokens_without_saving(self):
        entered, release = Event(), Event()
        calls = []
        def request(path, **kwargs):
            calls.append(path)
            if path.endswith("/email/confirm"):
                entered.set()
                self.assertTrue(release.wait(3))
                return self.tokens, {}
            if path == "/api/me":
                return {"user": {"id": "42"}}, {}
            return {}, {}
        with patch.object(auth, "_request", side_effect=request), ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(identity_dashboard_flow.dashboard_email_confirm, self.login_id, "123456")
            self.assertTrue(entered.wait(3))
            identity_dashboard_flow.dashboard_login_cancel(self.login_id)
            release.set()
            with self.assertRaises(AuthError) as caught:
                pending.result(timeout=3)
            self.assertEqual(caught.exception.code, "LOGIN_EXPIRED")
        self.assertIn("/api/auth/logout", calls)
        self.assertFalse(Path(self.directory.name, "auth", "credentials.json").exists())

    def test_cancel_is_local_even_when_remote_is_unavailable(self):
        with patch.object(auth, "_request", side_effect=AuthError("AUTH_SERVICE_UNAVAILABLE")):
            with self.assertRaises(AuthError):
                identity_dashboard_flow.dashboard_login_cancel(self.login_id)
        self.assertNotIn(self.login_id, dashboard_login.FLOWS)

    def test_storage_failure_revokes_family_and_does_not_activate(self):
        with patch.object(auth, "_request", return_value=({"user": {"id": "42"}}, {})) as request, \
             patch.object(identity_token_files, "_save_unlocked", side_effect=AuthError("CREDENTIAL_STORE_ERROR")), \
             patch.object(identity_dashboard_flow, "activate_account") as activate:
            with self.assertRaises(AuthError):
                identity_dashboard_flow._save_dashboard_tokens(self.login_id, self.tokens)
            self.assertTrue(any(call.args[0] == "/api/auth/logout" for call in request.call_args_list))
            activate.assert_not_called()

    def test_browser_opens_only_validated_marketplace_ticket_and_starts_one_poller(self):
        with patch.object(auth, "_request", return_value=({"url": "https://api.example.test/api/auth/google/browser?ticket=test"}, {})), \
             patch.object(identity_dashboard_flow, "marketplace_origin", return_value="https://api.example.test"), \
             patch.object(google_browser, "browser_available", return_value=True), \
             patch.object(identity_dashboard_flow.webbrowser, "open", return_value=True) as browser, \
             patch.object(google_browser, "Thread") as worker:
            self.assertEqual(identity_dashboard_flow.dashboard_google_open(self.login_id),
                             {"opened": True, "status": "pending", "browser_opened": True})
            self.assertEqual(identity_dashboard_flow.dashboard_google_open(self.login_id),
                             {"opened": True, "status": "pending", "browser_opened": True})
            browser.assert_called_once()
            worker.return_value.start.assert_called_once()
        with patch.object(auth, "_request") as remote:
            result = identity_dashboard_flow.dashboard_google_status(self.login_id)
            self.assertEqual(result["status"], "pending")
            remote.assert_not_called()
            self.assertNotIn("ticket", str(result))

    def test_browser_rejects_foreign_destination_and_reports_opener_failure(self):
        with patch.object(identity_dashboard_flow, "marketplace_origin", return_value="https://api.example.test"), \
             patch.object(google_browser, "browser_available", return_value=True), \
             patch.object(identity_dashboard_flow.webbrowser, "open", return_value=False) as browser:
            for foreign in ("https://attacker.test/api/auth/google/browser?ticket=t",
                            "http://api.example.test/api/auth/google/browser?ticket=t",
                            "https://api.example.test/api/auth/google/other?ticket=t",
                            "https://api.example.test/api/auth/google/browser?ticket=t&next=x",
                            "https://api.example.test/api/auth/google/browser?ticket=" + "t" * 2048):
                with patch.object(auth, "_request", return_value=({"url": foreign}, {})):
                    with self.assertRaises(AuthError) as caught:
                        identity_dashboard_flow.dashboard_google_open(self.login_id)
                    self.assertEqual(caught.exception.code, "PROTOCOL_ERROR")
            browser.assert_not_called()
        # A loopback HTTP Marketplace exists only on this machine: it cannot be handed out as a link.
        with patch.object(identity_dashboard_flow, "marketplace_origin", return_value="http://127.0.0.1:8787"), \
             patch.object(google_browser, "browser_available", return_value=True), \
             patch.object(identity_dashboard_flow.webbrowser, "open", return_value=False), \
             patch.object(google_browser, "Thread") as worker, \
             patch.object(auth, "_request", return_value=({"url": "http://127.0.0.1:8787/api/auth/google/browser?ticket=t"}, {})):
            with self.assertRaises(AuthError) as caught:
                identity_dashboard_flow.dashboard_google_open(self.login_id)
            self.assertEqual(caught.exception.code, "BROWSER_OPEN_FAILED")
            worker.assert_not_called()
        self.assertEqual(identity_dashboard_flow.dashboard_google_status(self.login_id), {"status": "failed", "error": "BROWSER_OPEN_FAILED"})

    def test_without_a_browser_the_sign_in_address_is_returned_and_polled(self):
        link = "https://api.example.test/api/auth/google/browser?ticket=t-1"
        for available, opener in ((False, {"return_value": True}), (True, {"return_value": False}),
                                  (True, {"side_effect": OSError("no display")})):
            dashboard_login.FLOWS[self.login_id] = {"flow_token": "flow", "csrf_token": "csrf", "expires_at": time.time() + 600}
            with self.subTest(available=available, opener=opener), \
                 patch.object(auth, "_request", return_value=({"url": link}, {})) as remote, \
                 patch.object(identity_dashboard_flow, "marketplace_origin", return_value="https://api.example.test"), \
                 patch.object(google_browser, "browser_available", return_value=available), \
                 patch.object(identity_dashboard_flow.webbrowser, "open", **opener) as browser, \
                 patch.object(google_browser, "Thread") as worker, \
                 self.assertNoLogs("algorover.auth"):
                expected = {"opened": True, "status": "pending", "browser_opened": False, "authorization_url": link}
                self.assertEqual(identity_dashboard_flow.dashboard_google_open(self.login_id), expected)
                # Opening again while pending hands back the same link without a second ticket.
                self.assertEqual(identity_dashboard_flow.dashboard_google_open(self.login_id), expected)
                self.assertEqual(remote.call_count, 1)
                self.assertEqual(browser.call_count, 1 if available else 0)
                worker.return_value.start.assert_called_once()
                status = identity_dashboard_flow.dashboard_google_status(self.login_id)
                self.assertEqual(status["status"], "pending")
                self.assertNotIn("ticket", str(status))

    def test_a_followed_link_is_renewed_on_the_same_flow_without_a_second_poller(self):
        first = "https://api.example.test/api/auth/google/browser?ticket=t-1"
        second = "https://api.example.test/api/auth/google/browser?ticket=t-2"
        with patch.object(auth, "_request", side_effect=[({"url": first}, {}), ({"url": second}, {})]) as remote, \
             patch.object(identity_dashboard_flow, "marketplace_origin", return_value="https://api.example.test"), \
             patch.object(google_browser, "browser_available", return_value=False), \
             patch.object(google_browser, "Thread") as worker:
            identity_dashboard_flow.dashboard_google_open(self.login_id)
            self.assertEqual(identity_dashboard_flow.dashboard_google_status(self.login_id),
                             {"status": "pending", "error": "", "link_opened": False})
            # The Marketplace saw the browser follow the link: the page learns it on the next status read.
            dashboard_login.FLOWS[self.login_id]["google_link_opened"] = True
            self.assertEqual(identity_dashboard_flow.dashboard_google_status(self.login_id)["link_opened"], True)
            # Opening again hands back the spent link; renewing asks for a fresh ticket on the same flow.
            self.assertEqual(identity_dashboard_flow.dashboard_google_open(self.login_id)["authorization_url"], first)
            self.assertEqual(identity_dashboard_flow.dashboard_google_open(self.login_id, renew=True),
                             {"opened": True, "status": "pending", "browser_opened": False, "authorization_url": second})
            self.assertEqual(remote.call_count, 2)
            self.assertEqual(remote.call_args.args[0], "/api/auth/dashboard/google/browser/start")
            worker.return_value.start.assert_called_once()
            status = identity_dashboard_flow.dashboard_google_status(self.login_id)
            self.assertEqual((status["status"], status["link_opened"]), ("pending", False))
            self.assertNotIn("ticket", str(status))

    def test_renew_keeps_the_old_link_when_the_marketplace_does_not_answer(self):
        link = "https://api.example.test/api/auth/google/browser?ticket=t-1"
        with patch.object(auth, "_request", side_effect=[({"url": link}, {}), AuthError("HTTP_502", status=502)]), \
             patch.object(identity_dashboard_flow, "marketplace_origin", return_value="https://api.example.test"), \
             patch.object(google_browser, "browser_available", return_value=False), \
             patch.object(google_browser, "Thread"):
            identity_dashboard_flow.dashboard_google_open(self.login_id)
            with self.assertRaises(AuthError):
                identity_dashboard_flow.dashboard_google_open(self.login_id, renew=True)
            self.assertEqual(identity_dashboard_flow.dashboard_google_open(self.login_id)["authorization_url"], link)
            self.assertEqual(identity_dashboard_flow.dashboard_google_status(self.login_id)["status"], "pending")

    def test_renew_without_a_handed_out_link_or_without_a_pending_flow_is_a_plain_open(self):
        link = "https://api.example.test/api/auth/google/browser?ticket=t-1"
        # The Host opened its own browser: there is no link to renew, the answer is unchanged.
        with patch.object(auth, "_request", return_value=({"url": link}, {})) as remote, \
             patch.object(identity_dashboard_flow, "marketplace_origin", return_value="https://api.example.test"), \
             patch.object(google_browser, "browser_available", return_value=True), \
             patch.object(identity_dashboard_flow.webbrowser, "open", return_value=True), \
             patch.object(google_browser, "Thread"):
            identity_dashboard_flow.dashboard_google_open(self.login_id)
            self.assertEqual(identity_dashboard_flow.dashboard_google_open(self.login_id, renew=True),
                             {"opened": True, "status": "pending", "browser_opened": True})
            self.assertEqual(remote.call_count, 1)
            self.assertNotIn("link_opened", identity_dashboard_flow.dashboard_google_status(self.login_id))
        # Nothing pending yet: renew starts the sign-in like a first open.
        dashboard_login.FLOWS[self.login_id] = {"flow_token": "flow", "csrf_token": "csrf", "expires_at": time.time() + 600}
        with patch.object(auth, "_request", return_value=({"url": link}, {})), \
             patch.object(identity_dashboard_flow, "marketplace_origin", return_value="https://api.example.test"), \
             patch.object(google_browser, "browser_available", return_value=False), \
             patch.object(google_browser, "Thread") as worker:
            self.assertEqual(identity_dashboard_flow.dashboard_google_open(self.login_id, renew=True)["authorization_url"], link)
            worker.return_value.start.assert_called_once()

    def test_poller_records_that_the_marketplace_saw_the_link_followed(self):
        dashboard_login.FLOWS[self.login_id].update(google_status="pending", google_deadline=time.time() + 600,
                                                    google_link="https://api.example.test/api/auth/google/browser?ticket=t-1")
        answers = [({"status": "pending"}, {}), ({"status": "pending", "link_opened": True}, {}), (self.tokens, {})]
        seen = []
        with patch.object(auth, "_request", side_effect=answers) as request, \
             patch.object(identity_dashboard_flow, "_save_dashboard_tokens") as save, \
             patch.object(google_browser.time, "sleep", side_effect=lambda _s: seen.append(identity_dashboard_flow.dashboard_google_status(self.login_id)["link_opened"])):
            google_browser.poll_login(self.login_id, request=request, save=save)
        self.assertEqual(seen, [False, True])
        save.assert_called_once_with(self.login_id, self.tokens)

    def test_browser_available_needs_a_graphical_session_on_unix(self):
        for platform, environment, available in (("linux", {}, False), ("linux", {"DISPLAY": ":0"}, True),
                                                 ("linux", {"WAYLAND_DISPLAY": "wayland-0"}, True),
                                                 ("freebsd14", {}, False), ("darwin", {}, True), ("win32", {}, True)):
            with self.subTest(platform=platform, environment=environment), \
                 patch.object(google_browser.sys, "platform", platform), \
                 patch.dict(os.environ, environment, clear=True):
                self.assertIs(google_browser.browser_available(), available)

    def test_poller_saves_once_and_stops_after_denied_or_expired(self):
        dashboard_login.FLOWS[self.login_id].update(google_status="pending", google_deadline=time.time() + 600)
        with patch.object(auth, "_request", return_value=(self.tokens, {})) as request, patch.object(identity_dashboard_flow, "_save_dashboard_tokens") as save:
            google_browser.poll_login(self.login_id, request=request, save=save)
            save.assert_called_once_with(self.login_id, self.tokens)
        with patch.object(auth, "_request", return_value=({"status": "failed"}, {})) as request, patch.object(identity_dashboard_flow, "_save_dashboard_tokens") as save:
            google_browser.poll_login(self.login_id, request=request, save=save)
            save.assert_not_called()
        self.assertEqual(identity_dashboard_flow.dashboard_google_status(self.login_id)["status"], "failed")

    def test_poller_retries_a_lost_answer_until_the_tokens_arrive(self):
        dashboard_login.FLOWS[self.login_id].update(google_status="pending", google_deadline=time.time() + 600)
        answers = [({"status": "pending"}, {}), AuthError("AUTH_SERVICE_UNAVAILABLE"),
                   AuthError("HTTP_502", status=502), AuthError("RATE_LIMITED", status=429), (self.tokens, {})]
        with patch.object(auth, "_request", side_effect=answers) as request, \
             patch.object(identity_dashboard_flow, "_save_dashboard_tokens") as save, \
             patch.object(google_browser.time, "sleep") as sleep:
            google_browser.poll_login(self.login_id, request=request, save=save)
        save.assert_called_once_with(self.login_id, self.tokens)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [2, 4, 8, 15])

    def test_poller_stops_on_a_final_answer(self):
        for answer, code in ((AuthError("GOOGLE_NOT_CONFIGURED", status=503), "GOOGLE_NOT_CONFIGURED"),
                             (AuthError("AUTH_REQUIRED", status=403), "AUTH_REQUIRED"),
                             (({"status": "expired"}, {}), "LOGIN_EXPIRED")):
            dashboard_login.FLOWS[self.login_id].update(google_status="pending", google_deadline=time.time() + 600)
            with patch.object(auth, "_request", side_effect=[answer]) as request, \
                 patch.object(identity_dashboard_flow, "_save_dashboard_tokens") as save, \
                 patch.object(google_browser.time, "sleep"):
                google_browser.poll_login(self.login_id, request=request, save=save)
            save.assert_not_called()
            self.assertEqual(identity_dashboard_flow.dashboard_google_status(self.login_id), {"status": "failed", "error": code})

    def test_poller_reports_an_unexpected_failure_instead_of_waiting_forever(self):
        dashboard_login.FLOWS[self.login_id].update(google_status="pending", google_deadline=time.time() + 600)
        with patch.object(auth, "_request", return_value=(self.tokens, {})) as request, \
             patch.object(identity_dashboard_flow, "_save_dashboard_tokens", side_effect=RuntimeError("boom")) as save, \
             self.assertLogs("algorover.auth", level="ERROR"):
            google_browser.poll_login(self.login_id, request=request, save=save)
        self.assertEqual(identity_dashboard_flow.dashboard_google_status(self.login_id), {"status": "failed", "error": "INTERNAL_ERROR"})

    def test_profile_read_is_asked_again_before_the_new_login_is_revoked(self):
        answers = [AuthError("AUTH_SERVICE_UNAVAILABLE"), ({"user": {"id": "42"}}, {})]
        with patch.object(auth, "_request", side_effect=answers) as request, patch.object(auth.time, "sleep"):
            self.assertTrue(identity_dashboard_flow._save_dashboard_tokens(self.login_id, self.tokens)["authenticated"])
        self.assertNotIn("/api/auth/logout", [call.args[0] for call in request.call_args_list])
        self.assertEqual(identity_dashboard_flow.dashboard_google_status(self.login_id), {"status": "authenticated"})

    def test_profile_read_gives_up_after_three_lost_answers_and_revokes(self):
        def request(path, **kwargs):
            if path == "/api/me":
                raise AuthError("AUTH_SERVICE_UNAVAILABLE")
            return {}, {}
        with patch.object(auth, "_request", side_effect=request) as remote, patch.object(auth.time, "sleep"):
            with self.assertRaises(AuthError) as caught:
                identity_dashboard_flow._save_dashboard_tokens(self.login_id, self.tokens)
        self.assertEqual(caught.exception.code, "AUTH_SERVICE_UNAVAILABLE")
        paths = [call.args[0] for call in remote.call_args_list]
        self.assertEqual(paths, ["/api/me", "/api/me", "/api/me", "/api/auth/logout"])
        self.assertNotIn(self.login_id, dashboard_login.FLOWS)

    def test_a_final_profile_answer_is_not_retried(self):
        with patch.object(auth, "_request", side_effect=[AuthError("INVALID_TOKEN", status=401), ({}, {})]) as remote:
            with self.assertRaises(AuthError):
                identity_dashboard_flow._save_dashboard_tokens(self.login_id, self.tokens)
        self.assertEqual([call.args[0] for call in remote.call_args_list], ["/api/me", "/api/auth/logout"])

    def test_local_file_error_while_saving_is_a_credential_store_error_and_revokes(self):
        with patch.object(auth, "_request", return_value=({"user": {"id": "42"}}, {})) as request, \
             patch.object(identity_token_files, "_paths", side_effect=PermissionError("denied")):
            with self.assertRaises(AuthError) as caught:
                identity_dashboard_flow._save_dashboard_tokens(self.login_id, self.tokens)
        self.assertEqual((caught.exception.code, caught.exception.stage), ("CREDENTIAL_STORE_ERROR", "dashboard_save"))
        self.assertIn("/api/auth/logout", [call.args[0] for call in request.call_args_list])
        self.assertNotIn(self.login_id, dashboard_login.FLOWS)

    def test_email_confirmation_whose_answer_was_lost_is_sent_again(self):
        def request(path, **kwargs):
            if path.endswith("/email/confirm"):
                request.confirms += 1
                if request.confirms == 1:
                    raise AuthError("HTTP_502", status=502)
                return self.tokens, {}
            if path == "/api/me":
                return {"user": {"id": "42"}}, {}
            return {}, {}
        request.confirms = 0
        with patch.object(auth, "_request", side_effect=request), patch.object(auth.time, "sleep"), \
             self.assertLogs("algorover.auth", level="WARNING") as logs:
            self.assertTrue(identity_dashboard_flow.dashboard_email_confirm(self.login_id, "123456")["authenticated"])
        self.assertEqual(request.confirms, 2)
        self.assertIn("code=HTTP_502 http_status=502", logs.output[0])

    def test_a_wrong_email_code_is_not_sent_again(self):
        with patch.object(auth, "_request", side_effect=AuthError("INVALID_EMAIL_CODE", status=400)) as remote:
            with self.assertRaises(AuthError):
                identity_dashboard_flow.dashboard_email_confirm(self.login_id, "123456")
        self.assertEqual(remote.call_count, 1)
        self.assertIn(self.login_id, dashboard_login.FLOWS)

    def test_a_failed_sign_in_step_is_logged_with_its_original_cause_under_the_request(self):
        from urllib.error import URLError
        from algorover_core.failures import failure_request
        from algorover_core.runtime_operations import OwnerFailure
        from algorover.services.identity import IdentityService

        lost = AuthError("AUTH_SERVICE_UNAVAILABLE")
        lost.__cause__ = URLError(ConnectionResetError("reset"))
        gateway = AuthError("HTTP_502", status=502, request_id="srv-1")
        for error, expected in ((lost, "code=AUTH_SERVICE_UNAVAILABLE cause=ConnectionResetError"),
                                (gateway, "code=HTTP_502 http_status=502 server_request_id=srv-1")):
            with patch.object(identity_dashboard_flow, "dashboard_email_confirm", side_effect=error), \
                 failure_request("req_test"), self.assertLogs("algorover.auth", level="WARNING") as logs:
                with self.assertRaises(OwnerFailure) as caught:
                    IdentityService().login_email_confirm({"login_id": self.login_id, "code": "123456"})
            self.assertEqual(caught.exception.code, "auth_service_unavailable")
            record = logs.records[0]
            self.assertIn("identity.login.email.confirm failed as auth_service_unavailable", record.getMessage())
            self.assertIn(expected, record.getMessage())
            self.assertEqual((record.request_id, record.operation_id, record.code),
                             ("req_test", "identity.login.email.confirm", error.code))
            self.assertNotIn("123456", record.getMessage())
