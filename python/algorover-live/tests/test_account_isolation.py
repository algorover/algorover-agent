from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from algorover.identity import dashboard_login
from algorover.identity import facade as auth
from algorover.platform.paths import ACCOUNT_KEY_ENV
from algorover.platform.paths import account_credentials_path
from algorover.platform.paths import activate_account
from algorover.platform.paths import active_account_key
from algorover.platform.paths import bind_account_key
from algorover.platform.paths import clear_bound_account_key
from algorover.platform.paths import deactivate_account
from algorover.platform.paths import find_run_directory
from algorover.platform.paths import iter_run_directories
from algorover.platform.paths import state_root
from algorover.platform.paths import strategy_runs_path
from algorover.identity import dashboard_flow as identity_dashboard_flow


class AccountIsolationTests(unittest.TestCase):
    def tearDown(self) -> None:
        deactivate_account()

    def test_runs_and_credentials_use_canonical_user_namespaces(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"ALGOROVER_HOME": directory}, clear=False
        ):
            os.environ.pop(ACCOUNT_KEY_ENV, None)
            legacy = state_root() / "strategies" / "sample" / "runs" / "legacy-run"
            legacy.mkdir(parents=True)
            (legacy / "run.json").write_text("{}", encoding="utf-8")

            account_a = activate_account("101", "https://marketplace.example")
            run_a = strategy_runs_path("sample") / "run-a"
            run_a.mkdir()
            (run_a / "run.json").write_text("{}", encoding="utf-8")
            credentials_a = account_credentials_path()

            account_b = activate_account("202", "https://marketplace.example")
            self.assertNotEqual(account_a, account_b)
            self.assertNotEqual(credentials_a, account_credentials_path())
            self.assertEqual(list(iter_run_directories()), [])
            with self.assertRaises(FileNotFoundError):
                find_run_directory("run-a")

            activate_account("101", "https://marketplace.example")
            self.assertEqual(find_run_directory("run-a"), run_a)
            self.assertNotIn(legacy, list(iter_run_directories()))

    def test_bound_request_keeps_its_account_during_a_process_account_change(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            account_a = activate_account("101", "https://marketplace.example")
            bind_account_key(account_a)
            os.environ[ACCOUNT_KEY_ENV] = activate_account("202", "https://marketplace.example")
            bind_account_key(account_a)
            self.assertEqual(active_account_key(), account_a)
            clear_bound_account_key()
            self.assertNotEqual(active_account_key(), account_a)

    def test_auth_status_reactivates_the_saved_user_and_logout_clears_it(self) -> None:
        tokens = {
            "access_token": "access",
            "expires_in": 900,
            "refresh_token": "refresh",
            "session_expires_at": "2027-01-01T00:00:00Z",
        }
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ,
            {"ALGOROVER_HOME": directory, "ALGOROVER_MARKETPLACE_ORIGIN": "https://marketplace.example"},
            clear=False,
        ), patch("algorover.identity.facade._request", return_value=({}, {})):
            auth.save_credentials(tokens, {"id": "101", "email": "a@example.test"})
            expected = active_account_key()
            deactivate_account()
            self.assertTrue(auth.status()["authenticated"])
            self.assertEqual(active_account_key(), expected)
            self.assertTrue(auth.logout()["logged_out"])
            self.assertIsNone(active_account_key())

    def test_remote_revocation_clears_the_local_session_on_status_validation(self) -> None:
        tokens = {
            "access_token": "access",
            "expires_in": 900,
            "refresh_token": "refresh",
            "session_expires_at": "2027-01-01T00:00:00Z",
        }
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ,
            {"ALGOROVER_HOME": directory, "ALGOROVER_MARKETPLACE_ORIGIN": "https://marketplace.example"},
            clear=False,
        ):
            auth.save_credentials(tokens, {"id": "101", "email": "a@example.test"})
            with patch("algorover.identity.facade._request", side_effect=auth.AuthError("INVALID_TOKEN", status=401)):
                self.assertEqual(auth.status(validate_remote=True), {"authenticated": False, "reason": "REFRESH_REJECTED"})
            self.assertFalse((Path(directory) / "auth" / "credentials.json").exists())
            self.assertIsNone(active_account_key())

    def test_a_renewal_the_marketplace_cannot_answer_keeps_the_session_and_the_account(self) -> None:
        from algorover.services.identity import IdentityService
        tokens = {"access_token": "access", "expires_in": -1, "refresh_token": "refresh",
                  "session_expires_at": "2027-01-01T00:00:00Z"}
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ,
            {"ALGOROVER_HOME": directory, "ALGOROVER_MARKETPLACE_ORIGIN": "https://marketplace.example"},
            clear=False,
        ):
            auth.save_credentials(tokens, {"id": "101", "email": "a@example.test", "display_name": "A"})
            expected = active_account_key()
            for failure, code in ((auth.AuthError("AUTH_SERVICE_UNAVAILABLE", status=503), "auth_service_unavailable"),
                                  (auth.AuthError("HTTP_502", status=502), "auth_service_unavailable"),
                                  (auth.AuthError("RATE_LIMITED", status=429), "rate_limited")):
                deactivate_account()
                with self.subTest(code=failure.code), \
                     patch("algorover.identity.facade._request", side_effect=failure), \
                     self.assertLogs("algorover.auth", level="WARNING"):
                    status = auth.status()
                    self.assertEqual((status["authenticated"], status["state"], status["reason"]), (False, "unavailable", failure.code))
                    self.assertEqual(status["user"]["id"], "101")
                    # The saved session stays and the account is bound again for local work.
                    self.assertTrue((Path(directory) / "auth" / "credentials.json").exists())
                    self.assertEqual(active_account_key(), expected)
                    operation = IdentityService().status_operation({})
                    self.assertEqual(operation, {"authenticated": False, "account_ref": expected, "state": "unavailable", "reason": code})
                    self.assertEqual(IdentityService().profile({})["display_name"], "A")
            # A final refusal still ends the session as before.
            with patch("algorover.identity.facade._request", side_effect=auth.AuthError("INVALID_REFRESH_TOKEN", status=401)):
                self.assertEqual(auth.status(), {"authenticated": False, "reason": "REFRESH_REJECTED"})
                self.assertEqual(IdentityService().status_operation({}),
                                 {"authenticated": False, "account_ref": None, "state": "unauthenticated"})
            self.assertFalse((Path(directory) / "auth" / "credentials.json").exists())
            self.assertIsNone(active_account_key())

    def test_dashboard_login_cannot_replace_an_existing_account_session(self) -> None:
        old_tokens = {
            "access_token": "old-access",
            "expires_in": 900,
            "refresh_token": "old-refresh",
            "session_expires_at": "2027-01-01T00:00:00Z",
        }
        new_tokens = {**old_tokens, "access_token": "new-access", "refresh_token": "new-refresh"}
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ,
            {"ALGOROVER_HOME": directory, "ALGOROVER_MARKETPLACE_ORIGIN": "https://marketplace.example"},
            clear=False,
        ), patch(
            "algorover.identity.facade._request", return_value=({"user": {"id": 202, "email": "b@example.test"}}, {})
        ) as request:
            auth.save_credentials(old_tokens, {"id": "101", "email": "a@example.test"})
            with patch.dict(dashboard_login.FLOWS, {"login-b": {"expires_at": float("inf")}}), self.assertRaisesRegex(auth.AuthError, "ACCOUNT_SWITCH_REQUIRES_LOGOUT"):
                identity_dashboard_flow._save_dashboard_tokens("login-b", new_tokens)
            stored = json.loads((Path(directory) / "auth" / "credentials.json").read_text(encoding="utf-8"))
            self.assertEqual(stored["access_token"], "old-access")
            self.assertTrue(any(call.args[0] == "/api/auth/logout" for call in request.call_args_list))


if __name__ == "__main__":
    unittest.main()
