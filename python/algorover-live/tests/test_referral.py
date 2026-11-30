"""Invite codes and universal redeem codes against the local Marketplace stand-in.

``identity.login.referral.set`` binds the optional invite code of the sign-in form to the open flow,
``account.referral.get`` reads the account center invite section, and ``redeem.code.*`` carry a universal
code (bound to no strategy) to the one Invite-only strategy the user picks.
"""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from algorover.identity import dashboard_login, facade as auth
from algorover.identity.errors import AuthError
from algorover.marketplace_client import transport as marketplace
from algorover.marketplace_client.transport import MarketplaceRequestError
from algorover.platform.paths import deactivate_account
from algorover.runtime_operations import LiveRuntimeOperations
from algorover_core.runtime_operations import OwnerFailure
from support.fake_inspection import FakeInspection
from support.fake_marketplace import (
    EMAIL_CODE, INVITE_CODE, OTHER_INVITE_CODE, FakeMarketplace, strategy_archive,
)
from support.stub_tasks import StubJobs
from algorover.marketplace_client import account as marketplace_client_account
from algorover.marketplace_client import transport as marketplace_client_transport
from algorover.identity import dashboard_flow as identity_dashboard_flow


RUNTIME_ID = f"sha256:{'9' * 64}"
ACCOUNT = "a" * 64
SLUG = "e2e-trend"
UNIVERSAL = "EP-UNVR-9QX2-H8WD-4TRC"
LOGIN_ID = "L" * 32


class MarketplaceCase(unittest.TestCase):
    """A Live state root whose Marketplace is the stand-in."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.market = FakeMarketplace(slug=SLUG, version="1.0.0", archive=strategy_archive("e2e_trend"), port=0)
        self.market.__enter__()
        self.addCleanup(self.market.__exit__)
        for patcher in (
            patch.dict(os.environ, {"ALGOROVER_HOME": directory.name}),
            patch.object(auth, "marketplace_origin", return_value=self.market.origin),
            patch.object(marketplace, "marketplace_origin", return_value=self.market.origin),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        dashboard_login.FLOWS.clear()
        self.addCleanup(dashboard_login.FLOWS.clear)
        self.addCleanup(deactivate_account)

    def operations(self) -> LiveRuntimeOperations:
        return LiveRuntimeOperations(self.root, runtime_id=RUNTIME_ID, inspection=FakeInspection(),
                                     jobs=StubJobs(self.root / "runtime-jobs"))

    def sign_in(self, operations: LiveRuntimeOperations, referral_code: str | None = None) -> str:
        login_id = operations.execute("identity.login.start", {}).output["login_id"]
        if referral_code is not None:
            operations.execute("identity.login.referral.set",
                               {"login_id": login_id, "referral_code": referral_code, "locale": "zh-CN"})
        operations.execute("identity.login.email.request", {"login_id": login_id, "email": "e2e@example.test"})
        operations.execute("identity.login.email.confirm", {"login_id": login_id, "code": EMAIL_CODE})
        return login_id


class LoginReferralTests(MarketplaceCase):
    def test_the_invite_code_is_bound_to_the_flow_with_the_page_language_and_cleared_by_an_empty_one(self) -> None:
        operations = self.operations()
        login_id = operations.execute("identity.login.start", {}).output["login_id"]
        flow_token = dashboard_login.FLOWS[login_id]["flow_token"]
        bound = operations.execute("identity.login.referral.set", {
            "login_id": login_id, "referral_code": f" {OTHER_INVITE_CODE} ", "locale": "ko"})
        self.assertEqual(bound.output, {"accepted": True})
        self.assertEqual(self.market.flow_referrals[flow_token], {"referral_code": OTHER_INVITE_CODE, "locale": "ko"})
        cleared = operations.execute("identity.login.referral.set", {"login_id": login_id, "referral_code": ""})
        self.assertEqual(cleared.output, {"accepted": False})
        self.assertNotIn(flow_token, self.market.flow_referrals)
        self.assertEqual(self.market.unexpected, [])

    def test_an_unknown_code_a_closed_programme_and_an_older_server_are_told_apart(self) -> None:
        operations = self.operations()
        login_id = operations.execute("identity.login.start", {}).output["login_id"]

        def refused(code: str = OTHER_INVITE_CODE) -> str:
            with self.assertRaises(OwnerFailure) as failure:
                operations.execute("identity.login.referral.set", {"login_id": login_id, "referral_code": code})
            return failure.exception.code

        self.assertEqual(refused("AR-0000-0000"), "referral_code_invalid")
        self.market.referral_enabled = False
        self.assertEqual(refused(), "referral_unavailable")
        self.market.referral_routes = False  # a Server from before invite codes: 404 without an error code
        self.assertEqual(refused(), "referral_unavailable")
        # The flow itself is untouched: the sign-in goes on without a code.
        self.assertTrue(operations.execute("identity.login.email.request", {
            "login_id": login_id, "email": "e2e@example.test"}).output["accepted"])

    def test_an_expired_flow_and_malformed_input_are_refused_before_the_server_is_asked(self) -> None:
        operations = self.operations()
        for arguments, code in (
            ({"login_id": LOGIN_ID, "referral_code": OTHER_INVITE_CODE}, "login_expired"),
            ({"login_id": LOGIN_ID, "referral_code": "A" * 33}, "invalid_request"),
            ({"login_id": LOGIN_ID, "referral_code": None}, "invalid_request"),
            ({"login_id": LOGIN_ID, "referral_code": OTHER_INVITE_CODE, "locale": "fr"}, "invalid_request"),
            ({"login_id": "short", "referral_code": OTHER_INVITE_CODE}, "invalid_request"),
        ):
            with self.subTest(arguments=arguments), self.assertRaises(OwnerFailure) as failure:
                operations.execute("identity.login.referral.set", arguments)
            self.assertEqual(failure.exception.code, code)
        self.assertEqual(self.market.requests, [])

    def test_a_flow_the_server_no_longer_knows_is_reported_as_expired(self) -> None:
        operations = self.operations()
        login_id = operations.execute("identity.login.start", {}).output["login_id"]
        self.market._flows.clear()
        with self.assertRaises(OwnerFailure) as failure:
            operations.execute("identity.login.referral.set", {"login_id": login_id, "referral_code": OTHER_INVITE_CODE})
        self.assertEqual(failure.exception.code, "login_expired")


class AccountReferralTests(MarketplaceCase):
    def test_the_invite_section_needs_an_account(self) -> None:
        with self.assertRaises(OwnerFailure) as failure:
            self.operations().execute("account.referral.get", {"locale": "en"})
        self.assertEqual(failure.exception.code, "account_required")
        self.assertEqual(self.market.requests, [])

    def test_the_signed_in_account_reads_its_code_and_rewards(self) -> None:
        operations = self.operations()
        self.sign_in(operations, OTHER_INVITE_CODE)
        self.market.universal_codes[UNIVERSAL] = {"validity_days": 20, "status": "unused", "claimed_strategy_slug": None}
        answer = operations.execute("account.referral.get", {"locale": "zh-TW"}).output
        self.assertEqual((answer["enabled"], answer["code"], answer["invited"]), (True, INVITE_CODE, True))
        self.assertEqual(answer["rewards"], [{
            "role": "invitee", "code": UNIVERSAL, "validity_days": 20, "status": "unused",
            "claimed_strategy_slug": None, "claimed_at": None, "issued_at": "2026-01-01T00:00:00.000Z"}])
        self.assertEqual(self.market.unexpected, [])

    def test_the_page_language_is_sent_as_a_query(self) -> None:
        with patch.object(auth, "authenticated_request", return_value=({"enabled": True}, {})) as request:
            identity_dashboard_flow.account_referral("zh-CN")
            identity_dashboard_flow.account_referral()
        self.assertEqual([call.args[0] for call in request.call_args_list],
                         ["/api/account/referral?locale=zh-CN", "/api/account/referral"])

    def test_an_older_server_and_a_lost_session_are_told_apart(self) -> None:
        operations = self.operations()
        self.sign_in(operations)
        self.market.referral_routes = False
        with self.assertRaises(OwnerFailure) as failure:
            operations.execute("account.referral.get", {})
        self.assertEqual((failure.exception.code, failure.exception.retry_safe), ("referral_unavailable", False))
        for error, code, retry_safe in (
            (AuthError("INVALID_TOKEN", status=401), "auth_required", False),
            (AuthError("AUTH_SERVICE_UNAVAILABLE"), "auth_service_unavailable", True),
            (AuthError("HTTP_502", status=502), "auth_service_unavailable", True),
        ):
            with self.subTest(code=code), patch.object(auth, "authenticated_request", side_effect=error), \
                    self.assertRaises(OwnerFailure) as failure:
                operations.execute("account.referral.get", {})
            self.assertEqual((failure.exception.code, failure.exception.retry_safe), (code, retry_safe))
        with self.assertRaises(OwnerFailure) as failure:
            operations.execute("account.referral.get", {"locale": "fr"})
        self.assertEqual(failure.exception.code, "invalid_request")


class UniversalRedeemTests(MarketplaceCase):
    def setUp(self) -> None:
        super().setUp()
        self.market.universal_codes[UNIVERSAL] = {"validity_days": 20, "status": "unused", "claimed_strategy_slug": None}

    def claim(self, operations: LiveRuntimeOperations, **arguments: str) -> dict:
        return operations.execute("redeem.code.claim", {
            "code": UNIVERSAL, "idempotency_key": "redeem-key-000000001", **arguments}).output

    def test_a_preview_always_says_it_can_redeem_universal_codes(self) -> None:
        signed_out = self.operations().execute("redeem.code.resolve", {"code": UNIVERSAL}).output
        self.assertEqual(self.market.redeem_requests, [{"code": UNIVERSAL, "accept_universal": True}])
        self.assertEqual(signed_out, {"validity_days": 20, "universal": True, "strategy": None, "agent": None,
                                      "code_status": "available", "claimed_strategy": None})
        operations = self.operations()
        self.sign_in(operations)
        viewer = operations.execute("redeem.code.resolve", {"code": UNIVERSAL}).output["viewer"]
        # No strategy yet, so nothing to bring up to date: the viewer is passed on as answered.
        self.assertEqual(viewer, {"entitled": False, "expires_at": None, "expired": False, "used_by_viewer": False})

    def test_a_universal_code_is_spent_on_the_chosen_strategy(self) -> None:
        operations = self.operations()
        self.sign_in(operations)
        for arguments, code in (({}, "redeem_strategy_required"),
                                ({"strategy_slug": "open-strategy"}, "redeem_strategy_not_eligible")):
            with self.subTest(arguments=arguments), self.assertRaises(OwnerFailure) as failure:
                self.claim(operations, **arguments)
            self.assertEqual(failure.exception.code, code)
        self.assertEqual(self.market.universal_codes[UNIVERSAL]["status"], "unused")
        claimed = self.claim(operations, strategy_slug=SLUG)
        self.assertEqual((claimed["result"], claimed["strategy"]), ("claimed", {"slug": SLUG, "name": "E2E Trend"}))
        self.assertEqual(self.market.redeem_requests[-1], {"code": UNIVERSAL, "renew": True, "strategy_slug": SLUG})
        self.assertEqual(self.market.redeem_requests[0], {"code": UNIVERSAL, "renew": True})
        used = operations.execute("redeem.code.resolve", {"code": UNIVERSAL}).output
        self.assertEqual((used["code_status"], used["claimed_strategy"], used["viewer"]["used_by_viewer"]),
                         ("used", {"slug": SLUG, "name": "E2E Trend"}, True))
        referral = operations.execute("account.referral.get", {}).output
        self.assertEqual((referral["rewards"][0]["status"], referral["rewards"][0]["claimed_strategy_slug"]),
                         ("claimed", SLUG))
        self.assertEqual(self.market.unexpected, [])

    def test_a_client_the_server_finds_too_old_is_told_to_upgrade(self) -> None:
        with patch.object(marketplace_client_account, "redeem_resolve",
                          side_effect=lambda code, **_: marketplace_client_account._optional_identity_post(
                              "/api/live/redeem-codes/resolve", {"code": code}, authenticated=False)):
            with self.assertRaises(OwnerFailure) as failure:
                self.operations().execute("redeem.code.resolve", {"code": UNIVERSAL})
        self.assertEqual(failure.exception.code, "redeem_code_upgrade_required")

    def test_new_server_codes_stay_structured(self) -> None:
        for code in ("REDEEM_STRATEGY_REQUIRED", "REDEEM_STRATEGY_NOT_ELIGIBLE", "REDEEM_CODE_UPGRADE_REQUIRED"):
            self.assertEqual(marketplace_client_transport._structured_marketplace_code(code, 409), code)
        self.assertIsInstance(MarketplaceRequestError("REDEEM_STRATEGY_REQUIRED", 409, False), RuntimeError)


if __name__ == "__main__":
    unittest.main()
