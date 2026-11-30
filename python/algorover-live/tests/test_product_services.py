"""Live product services (v2 S4): inspection subprocess, account isolation, login operations.

Acceptance for the product services split (docs/architecture/design/15 group G1):
descriptors match the strategy's own classes, product operations never load
NautilusTrader or strategy code in-process, concurrent requests of different accounts
never see each other's state, and nothing writes the process environment.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from algorover_core.runtime_operations import OwnerFailure

from algorover.identity.errors import AuthError
from algorover.platform.paths import active_account_key, bound_account
from algorover.runtime_operations import LiveRuntimeOperations
from algorover.inspection import Inspection
from support.fake_inspection import FakeInspection
from support.stub_tasks import StubJobs
from support.strategy_package import install_package

RUNTIME_ID = "sha256:" + "7" * 64
ACCOUNT_A = "a" * 64
ACCOUNT_B = "b" * 64
REPOSITORY = Path(__file__).resolve().parents[3]


class InspectionTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        patcher = patch.dict(os.environ, {"ALGOROVER_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.strategies = self.home / "accounts" / ACCOUNT_A / "strategies"
        self.inspection = Inspection(self.home, RUNTIME_ID, wait_seconds=60)

    def describe(self, name: str, **options) -> dict:
        with bound_account(ACCOUNT_A):
            return self.inspection.strategy(self.strategies, name, **options)

    def test_descriptor_matches_the_strategy_classes(self) -> None:
        install_package(self.strategies, "insp_alpha")
        descriptor = self.describe("insp_alpha")
        # Reference: resolve the same package in a separate interpreter the old way.
        script = ("import json,sys;from algorover.platform.paths import bind_account_key;"
                  f"bind_account_key('{ACCOUNT_A}');"
                  "from algorover.strategies.discovery import resolve_strategy;"
                  "s=resolve_strategy('insp_alpha');"
                  "print(json.dumps({'strategy_path':s.strategy_path,'config_path':s.config_path,"
                  "'config_schema':s.config_cls.json_schema()}))")
        reference = json.loads(subprocess.run([sys.executable, "-c", script], check=True, capture_output=True,
                                              text=True, env=os.environ).stdout)
        self.assertEqual({key: descriptor[key] for key in reference}, reference)
        self.assertEqual(descriptor["package_digest"], "sha256:" + "a" * 64)
        self.assertEqual([path.name for path in (self.strategies / "insp_alpha" / ".descriptor").iterdir()],
                         ["a" * 16 + ".json"])

    def test_descriptor_write_keeps_the_temporary_name_short(self) -> None:
        from algorover.inspect.__main__ import write_atomic

        seen: dict[str, str] = {}
        real_mkstemp = tempfile.mkstemp

        def capture(*args, **kwargs):
            seen["prefix"] = kwargs["prefix"]
            seen["suffix"] = kwargs["suffix"]
            return real_mkstemp(*args, **kwargs)

        destination = self.home / ("d" * 64 + ".json")
        with patch("algorover.inspect.__main__.tempfile.mkstemp", side_effect=capture):
            write_atomic(destination, {"schema": "algorover-strategy-descriptor-v1"})
        self.assertEqual((seen["prefix"], seen["suffix"]), (".", ".tmp"))
        self.assertEqual(json.loads(destination.read_text(encoding="utf-8")),
                         {"schema": "algorover-strategy-descriptor-v1"})
        self.assertEqual([path for path in self.home.iterdir() if path.suffix == ".tmp"], [])

    def test_cache_is_keyed_by_package_content_and_reused(self) -> None:
        package = install_package(self.strategies, "insp_beta", package_sha256=None)
        first = self.describe("insp_beta")
        with patch("algorover.inspection.subprocess.run", side_effect=AssertionError("cache miss")):
            self.assertEqual(self.describe("insp_beta"), first)
        (package / "__init__.py").write_text((package / "__init__.py").read_text().replace("period: int = 10",
                                                                                              "period: int = 11"))
        second = self.describe("insp_beta")
        self.assertNotEqual(second["package_digest"], first["package_digest"])
        self.assertIn("11", json.dumps(second["config_schema"]))
        self.assertEqual(len(list((package / ".descriptor").iterdir())), 1)

    def test_broken_strategy_is_reported_by_code(self) -> None:
        install_package(self.strategies, "insp_broken", source="raise RuntimeError('broken on import')\n")
        with self.assertRaises(OwnerFailure) as failure:
            self.describe("insp_broken")
        self.assertEqual(failure.exception.code, "strategy_load_failed")

    def test_slow_inspection_answers_pending_and_the_retry_finds_the_result(self) -> None:
        install_package(self.strategies, "insp_gamma")
        with self.assertRaises(OwnerFailure) as failure:
            self.describe("insp_gamma", wait=0.0)
        self.assertEqual((failure.exception.code, failure.exception.retry_safe), ("strategy_descriptor_pending", True))
        deadline = time.monotonic() + 60
        while True:
            try:
                self.describe("insp_gamma", wait=0.5)
                break
            except OwnerFailure as error:
                self.assertEqual(error.code, "strategy_descriptor_pending")
                self.assertLess(time.monotonic(), deadline)

    def test_product_operations_never_load_nautilus_in_process(self) -> None:
        install_package(self.strategies, "insp_delta")
        script = f"""
import json, os, sys, time
from algorover.runtime_operations import create_runtime_operations
operations = create_runtime_operations(__import__('pathlib').Path(os.environ['ALGOROVER_HOME']), runtime_id='{RUNTIME_ID}')
operations.identity._account_owner = lambda: '{ACCOUNT_A}'
def call(operation, arguments):
    deadline = time.monotonic() + 60
    while True:
        try:
            return operations.execute(operation, arguments).output
        except Exception as error:
            if getattr(error, 'code', None) != 'strategy_descriptor_pending' or time.monotonic() > deadline:
                raise
            time.sleep(0.2)
installed = call('strategy.installed.view', {{'locale': 'en'}})['strategies']
credentials = call('credentials.list', {{}})
resolved = call('strategy.configuration.resolve', {{'strategy_slug': 'insp-delta', 'strategy_version': '1.0.0',
                'preset': 'default', 'overrides': {{'venue': 'BINANCE'}}}})
print(json.dumps({{'presets': installed[0]['presets'], 'venues': [item['venue'] for item in credentials['credentials']],
                  'digest': resolved['package_digest'],
                  'loaded': sorted(name for name in sys.modules if name.startswith(('nautilus_trader', 'strategies')))}}))
"""
        completed = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=os.environ,
                                   timeout=180)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout.strip().splitlines()[-1])
        self.assertEqual(result["loaded"], [])
        self.assertEqual(result["presets"], ["default"])
        self.assertIn("BINANCE", result["venues"])
        self.assertEqual(result["digest"], "sha256:" + "a" * 64)


class AccountIsolationTests(unittest.TestCase):
    """Group G1: concurrent requests of two accounts in one process."""

    def test_concurrent_requests_see_only_their_own_account(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"ALGOROVER_HOME": temporary}):
            root = Path(temporary)
            for account, name in ((ACCOUNT_A, "alpha_only"), (ACCOUNT_B, "beta_only")):
                install_package(root / "accounts" / account / "strategies", name)
            current = threading.local()
            installs: list[tuple[str, str | None]] = []
            operations = LiveRuntimeOperations(
                root, runtime_id=RUNTIME_ID, inspection=FakeInspection(), jobs=StubJobs(root / "runtime-jobs"),
                account_owner=lambda: active_account_key() or getattr(current, "account", None))
            failures: list[str] = []

            def worker(account: str, expected: str) -> None:
                current.account = account
                try:
                    for index in range(40):
                        listed = operations.execute("strategy.installed.list", {"limit": 10}).output["strategies"]
                        viewed = operations.execute("strategy.installed.view", {"locale": "en"}).output["strategies"]
                        if [item["slug"] for item in listed] != [expected.replace("_", "-")] or \
                                [item["name"] for item in viewed] != [expected]:
                            failures.append(f"{account[:4]} saw {listed}")
                        if active_account_key() is not None:
                            failures.append("binding leaked out of the request")
                    started = operations.execute("strategy.install", {
                        "strategy_slug": expected.replace("_", "-"), "strategy_version": "1.0.0",
                        "idempotency_key": f"install-{account[:8]}-000000000"})
                    deadline = time.monotonic() + 20
                    while True:
                        status = operations.execute("job.status.get", {"job_ref": started.job_ref}).output
                        if status["state"] not in {"queued", "running"} or time.monotonic() > deadline:
                            break
                        time.sleep(0.02)
                    if status["state"] != "completed":
                        failures.append(f"install job ended {status['state']}")
                    else:
                        installs.append((status["result"]["arguments"]["strategy_slug"], status["result"]["account"]))
                except Exception as error:  # pragma: no cover - reported below
                    failures.append(repr(error))

            threads = [threading.Thread(target=worker, args=(ACCOUNT_A, "alpha_only")),
                       threading.Thread(target=worker, args=(ACCOUNT_B, "beta_only"))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
            self.assertEqual(failures, [])
            # Task processes run for the requesting account.
            self.assertEqual(sorted(installs), [("alpha-only", ACCOUNT_A), ("beta-only", ACCOUNT_B)])

    def test_operations_never_write_the_process_environment(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"ALGOROVER_HOME": temporary}):
            root = Path(temporary)
            (root / "accounts" / ACCOUNT_A).mkdir(parents=True)
            (root / "accounts" / ACCOUNT_A / ".env").write_text("TEST_DEMO_API_KEY=k\nTEST_LIVE_API_KEY=l\n")
            before = dict(os.environ)
            operations = LiveRuntimeOperations(root, runtime_id=RUNTIME_ID, inspection=FakeInspection(),
                                               account_owner=lambda: ACCOUNT_A)
            operations.execute("credentials.list", {})
            operations.execute("credentials.save", {"venue": "TEST", "mode": "demo",
                                                              "values": {"api_secret": "s"}})
            operations.execute("connection.list", {})
            self.assertEqual(dict(os.environ), before)
            self.assertFalse(any(key.startswith("TEST_") for key in os.environ))


    def test_credentials_are_private_and_never_written_through_a_link(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, tempfile.TemporaryDirectory() as outside, \
                patch.dict(os.environ, {"ALGOROVER_HOME": temporary}):
            root = Path(temporary)
            operations = LiveRuntimeOperations(root, runtime_id=RUNTIME_ID, inspection=FakeInspection(),
                                               account_owner=lambda: ACCOUNT_A)
            saved = operations.execute("credentials.save", {"venue": "TEST", "mode": "demo", "values": {"api_key": "k"}})
            self.assertEqual(saved.output["saved_fields"], ["api_key"])
            path = root / "accounts" / ACCOUNT_A / ".env"
            from algorover.platform.env_file import read_env
            self.assertRegex(path.read_text(encoding="utf-8"), r"\ATEST_DEMO_API_KEY=enc:v1:[A-Za-z0-9_=-]+\n\Z")
            self.assertEqual(read_env(path), {"TEST_DEMO_API_KEY": "k"})
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            target = Path(outside) / "credentials.env"
            target.write_text("UNCHANGED=1\n", encoding="utf-8")
            path.unlink()
            try:
                path.symlink_to(target)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are unavailable")
            for operation, arguments in (("credentials.save", {"venue": "TEST", "mode": "demo", "values": {"api_key": "x"}}),
                                         ("credentials.delete", {"venue": "TEST", "mode": "demo"})):
                with self.subTest(operation=operation), self.assertRaises(OwnerFailure) as refused:
                    operations.execute(operation, arguments)
                self.assertEqual(refused.exception.code, "credential_store_error")
            self.assertEqual(target.read_text(encoding="utf-8"), "UNCHANGED=1\n")


class LoginOperationTests(unittest.TestCase):
    def operations(self) -> LiveRuntimeOperations:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return LiveRuntimeOperations(Path(temporary.name), runtime_id=RUNTIME_ID, inspection=FakeInspection(),
                                     account_owner=lambda: None)

    def test_login_flow_operations_reach_the_identity_owner(self) -> None:
        operations = self.operations()
        login_id = "L" * 32
        with patch("algorover.identity.dashboard_flow.dashboard_login_start", return_value={"login_id": login_id, "expires_in": 600}), \
                patch("algorover.identity.dashboard_flow.dashboard_email_request", return_value={"accepted": True}) as request, \
                patch("algorover.identity.dashboard_flow.dashboard_email_confirm",
                      return_value={"authenticated": True, "user": {"id": "9", "email": "private@example.test"}}), \
                patch("algorover.identity.dashboard_flow.dashboard_google_status", return_value={"status": "failed", "error": "GOOGLE_CREDENTIAL_INVALID"}):
            self.assertEqual(operations.execute("identity.login.start", {}).output["login_id"], login_id)
            self.assertTrue(operations.execute("identity.login.email.request",
                                               {"login_id": login_id, "email": "private@example.test"}).output["accepted"])
            request.assert_called_once_with(login_id, "private@example.test")
            confirmed = operations.execute("identity.login.email.confirm", {"login_id": login_id, "code": "123456"}).output
            self.assertNotIn("private@example.test", json.dumps(confirmed))
            self.assertTrue(confirmed["authenticated"])
            self.assertEqual(operations.execute("identity.login.google.status", {"login_id": login_id}).output,
                             {"status": "failed", "error": "google_credential_invalid"})

    def test_denied_google_sign_in_is_reported_as_denied_not_as_an_unavailable_service(self) -> None:
        operations = self.operations()
        with patch("algorover.identity.dashboard_flow.dashboard_google_status", return_value={"status": "failed", "error": "GOOGLE_LOGIN_FAILED"}):
            self.assertEqual(operations.execute("identity.login.google.status", {"login_id": "L" * 32}).output,
                             {"status": "failed", "error": "google_login_failed"})

    def test_profile_is_available_only_when_signed_in(self) -> None:
        operations = self.operations()
        with patch("algorover.identity.facade.status", return_value={"authenticated": True, "user": {
                "id": "9", "display_name": "Ada", "email": "ada@example.test", "avatar_url": None, "roles": ["x"]}}):
            profile = operations.execute("identity.profile.get", {}).output
        self.assertEqual({key: profile[key] for key in ("display_name", "email", "avatar_url")},
                         {"display_name": "Ada", "email": "ada@example.test", "avatar_url": None})
        self.assertNotIn("roles", profile)
        with patch("algorover.identity.facade.status", return_value={"authenticated": False}), \
                self.assertRaises(OwnerFailure) as failure:
            operations.execute("identity.profile.get", {})
        self.assertEqual(failure.exception.code, "account_required")

    def test_login_failures_map_to_operation_codes(self) -> None:
        operations = self.operations()
        for error, code, retry_safe in (
            (AuthError("INVALID_EMAIL_CODE"), "invalid_email_code", False),
            (AuthError("LOGIN_EXPIRED"), "login_expired", False),
            (AuthError("RATE_LIMITED"), "rate_limited", True),
            (AuthError("SOMETHING_NEW"), "auth_service_unavailable", True),
        ):
            with self.subTest(code=code), \
                    patch("algorover.identity.dashboard_flow.dashboard_email_confirm", side_effect=error), \
                    self.assertRaises(OwnerFailure) as failure:
                operations.execute("identity.login.email.confirm", {"login_id": "L" * 32, "code": "1"})
            self.assertEqual((failure.exception.code, failure.exception.retry_safe), (code, retry_safe))
        with self.assertRaises(OwnerFailure) as failure:
            operations.execute("identity.login.cancel", {"login_id": "short"})
        self.assertEqual(failure.exception.code, "invalid_request")


class BoundaryCheckTests(unittest.TestCase):
    def test_product_services_have_no_process_global_writes_or_subprocess_only_imports(self) -> None:
        sys.path.insert(0, str(REPOSITORY))
        try:
            from scripts.dev.check_product_boundaries import check
        finally:
            sys.path.remove(str(REPOSITORY))
        report = check(REPOSITORY)
        self.assertEqual(report.violations, [])
        self.assertIn("algorover.services.workspace", report.closure)


if __name__ == "__main__":
    unittest.main()
