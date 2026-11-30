from __future__ import annotations

from email.message import Message
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from algorover.identity.errors import AuthError
from algorover.marketplace_client.transport import MarketplaceRequestError
from algorover.runtime_operations import LiveRuntimeOperations
from algorover_core.runtime_jobs import TaskFailure
from algorover_core.runtime_operations import OwnerFailure
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from algorover.services.strategy_access import StrategyAccessService
from entitlement_fixtures import access_answer
from support.fake_inspection import FakeInspection
from support.stub_tasks import StubJobs
from algorover.packages import repository as packages_repository
from algorover.packages import root as packages_root
from algorover import trading_usage
from algorover.marketplace_client import account as marketplace_client_account
from algorover.marketplace_client import install as marketplace_client_install


RUNTIME_ID = f"sha256:{'9' * 64}"
ACCOUNT = "a" * 64
CODE = "EP-7K3M-9QX2-H8WD-4TRC"


class JsonResponse:
    def __init__(self, value: object) -> None:
        self.body = json.dumps(value).encode("utf-8")

    def __enter__(self) -> "JsonResponse":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, _limit: int = -1) -> bytes:
        return self.body


def http_error(status: int, payload: object) -> HTTPError:
    return HTTPError("https://market.test/x", status, "failed", Message(), io.BytesIO(json.dumps(payload).encode()))


class RedeemClientTests(unittest.TestCase):
    def test_signed_out_preview_posts_without_credentials(self) -> None:
        requests = []

        def opened(request, *, timeout):
            requests.append(request)
            return JsonResponse({"code_status": "available"})

        with patch("algorover.marketplace_client.transport.urlopen", side_effect=opened):
            self.assertEqual(marketplace_client_account.redeem_resolve(CODE, authenticated=False), {"code_status": "available"})
        request = requests[0]
        self.assertTrue(request.full_url.endswith("/api/live/redeem-codes/resolve"))
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(json.loads(request.data), {"code": CODE, "accept_universal": True})
        self.assertIsNone(request.get_header("Authorization"))

    def test_signed_in_calls_send_the_bearer_path_with_an_idempotency_key(self) -> None:
        calls = []

        def request(path, **kwargs):
            calls.append((path, kwargs))
            return {"result": "claimed"}, {}

        with patch("algorover.identity.facade.access_token", return_value="token"), \
                patch("algorover.identity.facade._request", side_effect=request):
            marketplace_client_account.redeem_claim(CODE, "redeem-key-000000001")
            marketplace_client_account.strategy_access(["alpha"], authenticated=True)
        self.assertEqual(calls[0][0], "/api/account/redeem-codes/claim")
        self.assertEqual(calls[0][1]["payload"], {"code": CODE, "renew": True})
        self.assertEqual(calls[0][1]["idempotency_key"], "redeem-key-000000001")
        self.assertEqual(calls[1][0], "/api/live/strategy-access")
        self.assertTrue(calls[1][1]["idempotency_key"])

    def test_a_universal_code_is_claimed_with_the_chosen_strategy(self) -> None:
        calls = []

        def request(path, **kwargs):
            calls.append(kwargs["payload"])
            return {"result": "claimed"}, {}

        with patch("algorover.identity.facade.access_token", return_value="token"), \
                patch("algorover.identity.facade._request", side_effect=request):
            marketplace_client_account.redeem_claim(CODE, "redeem-key-000000001", "alpha")
            marketplace_client_account.redeem_claim(CODE, "redeem-key-000000002", None)
        self.assertEqual(calls, [{"code": CODE, "renew": True, "strategy_slug": "alpha"}, {"code": CODE, "renew": True}])

    def test_server_codes_stay_structured_for_redeem_and_entitled_downloads(self) -> None:
        with patch("algorover.marketplace_client.transport.urlopen",
                   side_effect=http_error(404, {"error": {"code": "REDEEM_CODE_INVALID"}})):
            with self.assertRaises(MarketplaceRequestError) as invalid:
                marketplace_client_account.redeem_resolve("nope", authenticated=False)
        self.assertEqual(invalid.exception.code, "REDEEM_CODE_INVALID")
        with patch("algorover.identity.facade.access_token", return_value="token"), \
                patch("algorover.marketplace_client.transport.urlopen",
                      side_effect=http_error(403, {"error": {"code": "ENTITLEMENT_REQUIRED"}})):
            with self.assertRaises(MarketplaceRequestError) as refused:
                marketplace_client_install._download("alpha", "1.0.0")
        self.assertEqual(refused.exception.code, "ENTITLEMENT_REQUIRED")


class RedeemOperationTests(unittest.TestCase):
    def adapter(self, root: Path, *, authenticated: bool = True, account: str | None = ACCOUNT) -> LiveRuntimeOperations:
        return LiveRuntimeOperations(root, runtime_id=RUNTIME_ID, inspection=FakeInspection(),
                                     jobs=StubJobs(root / "runtime-jobs"), account_owner=lambda: account,
                                     identity_status_owner=lambda: {"authenticated": authenticated,
                                                                    "account_ref": account})

    def test_preview_follows_sign_in_and_claim_requires_an_account(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            with patch("algorover.marketplace_client.account.redeem_resolve",
                       return_value={"code_status": "available"}) as resolve:
                self.adapter(Path(temporary), authenticated=False, account=None).execute(
                    "redeem.code.resolve", {"code": CODE})
            resolve.assert_called_once_with(CODE, authenticated=False)
            with self.assertRaises(OwnerFailure) as signed_out:
                self.adapter(Path(temporary), authenticated=False, account=None).execute(
                    "redeem.code.claim", {"code": CODE, "idempotency_key": "redeem-key-000000001"})
            self.assertEqual(signed_out.exception.code, "account_required")

    def test_claim_and_access_map_server_codes_to_owner_failures(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            adapter = self.adapter(Path(temporary))
            with patch("algorover.marketplace_client.account.redeem_claim",
                       side_effect=MarketplaceRequestError("REDEEM_CODE_ALREADY_USED", 409, False)):
                with self.assertRaises(OwnerFailure) as used:
                    adapter.execute("redeem.code.claim", {"code": CODE, "idempotency_key": "redeem-key-000000001"})
            self.assertEqual(used.exception.code, "redeem_code_already_used")
            for server_code, code in (("REDEEM_STRATEGY_REQUIRED", "redeem_strategy_required"),
                                      ("REDEEM_STRATEGY_NOT_ELIGIBLE", "redeem_strategy_not_eligible"),
                                      ("REDEEM_CODE_UPGRADE_REQUIRED", "redeem_code_upgrade_required")):
                with self.subTest(code=code), patch("algorover.marketplace_client.account.redeem_claim",
                                                    side_effect=MarketplaceRequestError(server_code, 409, False)):
                    with self.assertRaises(OwnerFailure) as refused:
                        adapter.execute("redeem.code.claim", {"code": CODE, "idempotency_key": "redeem-key-000000001"})
                self.assertEqual(refused.exception.code, code)
            with patch("algorover.marketplace_client.account.redeem_claim", return_value={"result": "claimed"}) as claim:
                adapter.execute("redeem.code.claim", {"code": CODE, "idempotency_key": "redeem-key-000000001",
                                                      "strategy_slug": "alpha"})
                adapter.execute("redeem.code.claim", {"code": CODE, "idempotency_key": "redeem-key-000000002"})
            self.assertEqual([call.args for call in claim.call_args_list],
                             [(CODE, "redeem-key-000000001", "alpha"), (CODE, "redeem-key-000000002", None)])
            with patch("algorover.marketplace_client.account.strategy_access",
                       return_value={"items": [{"slug": "alpha", "mode": "redeem_code", "entitled": True}]}) as access:
                result = adapter.execute("catalog.strategy.access", {"slugs": ["alpha"]})
            access.assert_called_once_with(["alpha"], authenticated=True)
            self.assertEqual(result.output["items"][0]["entitled"], True)

    def test_access_that_lapsed_is_not_entitled_for_the_dashboard(self) -> None:
        # The Server's ``entitled`` stays true past the expiry, for clients from before validity.
        lapsed = {"entitled": True, "expires_at": "2026-10-01T00:00:00.000Z", "expired": True}
        with tempfile.TemporaryDirectory() as temporary:
            adapter = self.adapter(Path(temporary))
            with patch("algorover.marketplace_client.account.strategy_access", return_value={"items": [
                {"slug": "lapsed", "mode": "redeem_code", **lapsed},
                {"slug": "valid", "mode": "redeem_code", "entitled": True, "expires_at": "2030-01-01T00:00:00.000Z", "expired": False},
                {"slug": "none", "mode": "redeem_code", "entitled": False, "expires_at": None, "expired": False},
                {"slug": "signed-out", "mode": "redeem_code", "entitled": None, "expires_at": None, "expired": None},
            ]}):
                items = adapter.execute("catalog.strategy.access", {"slugs": ["lapsed"]}).output["items"]
            self.assertEqual([item["entitled"] for item in items], [False, True, False, None])
            self.assertEqual(items[0]["expires_at"], lapsed["expires_at"])
            with patch("algorover.marketplace_client.account.redeem_resolve",
                       return_value={"code_status": "available", "viewer": {**lapsed, "used_by_viewer": False}}):
                viewer = adapter.execute("redeem.code.resolve", {"code": CODE}).output["viewer"]
            self.assertEqual((viewer["entitled"], viewer["expires_at"]), (False, lapsed["expires_at"]))
            # A universal code has no strategy: its viewer carries no entitlement and passes through.
            universal = {"code_status": "available", "universal": True, "strategy": None, "agent": None,
                         "claimed_strategy": None, "validity_days": 20,
                         "viewer": {"entitled": False, "expires_at": None, "expired": False, "used_by_viewer": False}}
            with patch("algorover.marketplace_client.account.redeem_resolve", return_value=universal):
                self.assertEqual(adapter.execute("redeem.code.resolve", {"code": CODE}).output, universal)


class InstallTaskTests(unittest.TestCase):
    def test_signed_out_install_reports_auth_required(self) -> None:
        from algorover.task.__main__ import install

        class Context:
            def progress(self, *_args, **_kwargs) -> None:
                return None

        with patch("algorover.marketplace_client.install.download_and_install", side_effect=AuthError("AUTH_REQUIRED")):
            with self.assertRaises(TaskFailure) as failure:
                install({"strategy_slug": "alpha", "strategy_version": "1.0.0", "runtime_id": RUNTIME_ID}, Context())
        self.assertEqual(failure.exception.code, "auth_required")

    def test_entitlement_refusal_keeps_its_code(self) -> None:
        from algorover.task.__main__ import install

        class Context:
            def progress(self, *_args, **_kwargs) -> None:
                return None

        with patch("algorover.marketplace_client.install.download_and_install",
                   side_effect=MarketplaceRequestError("ENTITLEMENT_REQUIRED", 403, False)):
            with self.assertRaises(TaskFailure) as failure:
                install({"strategy_slug": "alpha", "strategy_version": "1.0.0", "runtime_id": RUNTIME_ID}, Context())
        self.assertEqual(failure.exception.code, "entitlement_required")

    def test_local_refusals_keep_their_reason(self) -> None:
        from algorover.packages.repository import PackageRejected
        from algorover.task.__main__ import install
        from algorover.trading_usage import StrategyUsageRefusal

        class Context:
            def progress(self, *_args, **_kwargs) -> None:
                return None

        in_use = {"action": "update", "count": 1, "instances": [{"venue": "BINANCE", "mode": "demo", "state": "failed"}]}
        unknown = {"action": "update", "venue": "DYDX", "mode": "live", "process": "running"}
        for error, code, retry_safe, parameters in (
                (StrategyUsageRefusal("stop the trading instances", "strategy_in_use", in_use), "strategy_in_use", False, in_use),
                (StrategyUsageRefusal("unreachable", "trading_service_unavailable", unknown),
                 "trading_service_unavailable", True, unknown),
                (PackageRejected("marketplace package is not a valid ZIP file"), "strategy_install_unsafe", False, {}),
                (ValueError("a different local strategy already uses this name"), "strategy_install_rejected", False, {})):
            with self.subTest(code=code), \
                    patch("algorover.marketplace_client.install.download_and_install", side_effect=error):
                with self.assertRaises(TaskFailure) as failure:
                    install({"strategy_slug": "alpha", "strategy_version": "1.0.0", "runtime_id": RUNTIME_ID}, Context())
                self.assertEqual((failure.exception.code, failure.exception.retry_safe, failure.exception.parameters),
                                 (code, retry_safe, parameters))


if __name__ == "__main__":
    unittest.main()


class StrategyEntitlementServiceTests(unittest.TestCase):
    """Run entitlements (redeem-code expiry): strategies installed as open run without asking; any other is
    asked about every time and refused when the Server cannot be reached."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.strategies = Path(temporary.name) / "strategies"
        self.strategies.mkdir()
        identity = SimpleNamespace(require_account=lambda: ACCOUNT)
        self.service = StrategyAccessService(identity, lambda: self.strategies)

    def entitlements(self, answer, slugs=("trend", "custom-abc123-r2")):
        with patch("algorover.marketplace_client.account.strategy_access", side_effect=answer) as asked:
            items = self.service.entitlements({"strategy_slugs": list(slugs)})["entitlements"]
        return items, asked

    def install(self, slug: str, access_mode: str | None) -> None:
        directory = self.strategies / slug.replace("-", "_")
        directory.mkdir()
        marker = {"source": "algorover-marketplace", "slug": slug, "version": "1.0.0"}
        (directory / ".marketplace.json").write_text(
            json.dumps({**marker, **({"access_mode": access_mode} if access_mode else {})}), encoding="utf-8")

    def custom_copy(self, root: object = None) -> None:
        directory = self.strategies / "custom_abc123_r2"
        directory.mkdir()
        (directory / ".marketplace.json").write_text(json.dumps({"source": "custom"}), encoding="utf-8")
        (directory / "revision.json").write_text(json.dumps({"root": root or {"slug": "trend"}}), encoding="utf-8")

    def test_a_custom_copy_runs_under_the_entitlement_of_its_source_strategy(self) -> None:
        self.custom_copy()
        items, asked = self.entitlements(lambda slugs, **_: access_answer(slugs))
        self.assertEqual([(item["strategy_slug"], item["entitlement"]["slug"]) for item in items],
                         [("trend", "trend"), ("custom-abc123-r2", "trend")])
        self.assertEqual(items[0]["entitlement"], items[1]["entitlement"])
        self.assertEqual(asked.call_args.args[0], ["trend"])
        self.assertEqual(asked.call_args.kwargs, {"authenticated": True})

    def test_a_custom_copy_without_its_source_is_refused(self) -> None:
        self.custom_copy(root={"slug": "custom-zzz999-r1"})
        with patch("algorover.marketplace_client.account.strategy_access", side_effect=lambda slugs, **_: access_answer(slugs)):
            with self.assertRaises(OwnerFailure) as refused:
                self.service.require_runnable("custom-abc123-r2")
        self.assertEqual(refused.exception.code, "entitlement_required")

    def test_a_custom_copy_without_its_source_does_not_stop_the_other_strategies_being_checked(self) -> None:
        # One old instance of a deleted custom strategy must not leave the account's others unchecked.
        items, asked = self.entitlements(lambda slugs, **_: access_answer(slugs))
        self.assertEqual([item["strategy_slug"] for item in items], ["trend"])
        self.assertEqual(asked.call_args.args[0], ["trend"])
        items, asked = self.entitlements(lambda slugs, **_: access_answer(slugs), slugs=("custom-abc123-r2",))
        self.assertEqual(items, [])
        asked.assert_not_called()

    def test_strategies_whose_package_is_gone_are_named(self) -> None:
        # A deleted custom strategy is left out and named; a present copy with a bad record is only left out.
        self.install("trend", "open")
        answer = self.service.entitlements({"strategy_slugs": ["trend", "custom-abc123-r2"]})
        self.assertEqual([item["strategy_slug"] for item in answer["entitlements"]], ["trend"])
        self.assertEqual(answer["not_installed"], ["custom-abc123-r2"])
        self.custom_copy(root={"slug": "custom-zzz999-r1"})
        answer = self.service.entitlements({"strategy_slugs": ["trend", "custom-abc123-r2"]})
        self.assertEqual([item["strategy_slug"] for item in answer["entitlements"]], ["trend"])
        self.assertEqual(answer["not_installed"], [])

    def test_strategies_installed_as_open_run_without_asking_the_server(self) -> None:
        self.install("open-one", "open")
        self.install("trend", "redeem_code")
        unreachable = MarketplaceRequestError("SERVICE_UNAVAILABLE", None, True)
        items, asked = self.entitlements(unreachable, slugs=["open-one"])
        self.assertEqual(items, [{"strategy_slug": "open-one", "entitlement": {
            "slug": "open-one", "mode": "open", "entitled": True, "expires_at": None}}])
        asked.assert_not_called()
        with self.assertRaises(OwnerFailure) as refused:
            self.entitlements(unreachable, slugs=["open-one", "trend"])
        self.assertEqual((refused.exception.code, refused.exception.retry_safe), ("strategy_access_unavailable", True))

    def test_a_strategy_installed_without_an_access_mode_follows_the_server(self) -> None:
        self.install("legacy", None)
        items, asked = self.entitlements(lambda slugs, **_: access_answer(slugs, mode="open"), slugs=["legacy"])
        self.assertEqual(items[0]["entitlement"]["mode"], "open")
        asked.assert_called_once()

    def test_an_account_answer_from_the_server_is_passed_on(self) -> None:
        with patch("algorover.marketplace_client.account.strategy_access",
                   side_effect=MarketplaceRequestError("INVALID_TOKEN", 401, False)), \
                self.assertRaises(MarketplaceRequestError):
            self.service.entitlements({"strategy_slugs": ["trend"]})

    def test_a_backtest_needs_an_entitlement_that_allows_running_now(self) -> None:
        cases = [
            (dict(expires_in=timedelta(days=-1), expired=True), "entitlement_expired"),
            (dict(entitled=False, expires_in=None), "entitlement_required"),
            (dict(), None),
            # Validity switched off on the Server: a held entitlement has no expiry and always runs.
            (dict(expires_in=None), None),
        ]
        for answer, code in cases:
            with self.subTest(answer=answer), patch("algorover.marketplace_client.account.strategy_access",
                                                    side_effect=lambda slugs, answer=answer, **_: access_answer(slugs, **answer)):
                if code is None:
                    self.service.require_runnable("trend")
                    continue
                with self.assertRaises(OwnerFailure) as refused:
                    self.service.require_runnable("trend")
                self.assertEqual(refused.exception.code, code)


class InstallAccessModeTests(unittest.TestCase):
    def test_install_records_the_access_mode_the_server_reports(self) -> None:
        with patch("algorover.marketplace_client.account.strategy_access",
                   side_effect=lambda slugs, **_: access_answer(slugs, mode="open")):
            self.assertEqual(marketplace_client_install._access_mode("trend"), "open")
        with patch("algorover.marketplace_client.account.strategy_access",
                   side_effect=MarketplaceRequestError("SERVICE_UNAVAILABLE", None, True)):
            self.assertIsNone(marketplace_client_install._access_mode("trend"))

    def test_the_marker_keeps_the_access_mode(self) -> None:
        import os
        import zipfile

        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as package:
            package.writestr("strategy.py", "")
            package.writestr("__init__.py", "")
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"ALGOROVER_HOME": directory}):
            packages_repository.install_package("sample", "1.0.0", stream.getvalue(), access_mode="redeem_code", require_unused=trading_usage.require_strategy_unused)
            from algorover.packages.installed import recorded_access_mode
            self.assertEqual(recorded_access_mode(packages_root.strategies_root(), "sample"), "redeem_code")
