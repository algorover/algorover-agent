"""The prepare-time credential preflight: reuse of a recent pass, a fresh check otherwise, and what refuses."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from algorover_core.runtime_operations import OwnerFailure
from algorover_core.trading.protocol import ProtocolError

from algorover.trading_engine import credential_preflight as preflight


def _iso(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) + delta).isoformat().replace("+00:00", "Z")


def _dydx_partial() -> dict:
    """Complete evidence from a fresh check; the private stream was not tested, so the overall result is still partial."""
    return {"result": "partial", "checked_at": _iso(timedelta(seconds=-5)), "steps": [
        *[{"step": name, "status": "passed"} for name in ("fields", "signer", "rest", "account_ownership")],
        {"step": "websocket", "status": "skipped"}]}


class RefuseTests(unittest.TestCase):
    def test_check_scope_metadata_does_not_change_trading_preflight(self) -> None:
        """The check-scope note does not change the trading gate: a pass still passes and an explicit refusal still blocks."""
        for venue, reason in (("LIGHTER", "check_not_implemented"), ("KALSHI", "permission_info_unavailable")):
            check = {"result": "ok", "warnings": [{"code": "permissions_unverified"}], "steps": [
                {"step": "permissions", "status": "skipped", "code": reason}]}
            with self.subTest(venue=venue):
                preflight.refuse_if_failed(venue, "live", check)
            for result in ("authentication_failed", "permission_missing", "account_mode_unsupported"):
                refused = {**check, "result": result, "steps": [
                    {"step": "permissions", "status": "failed", "code": result}]}
                with self.subTest(venue=venue, result=result), self.assertRaises(ProtocolError) as caught:
                    preflight.refuse_if_failed(venue, "live", refused)
                self.assertEqual(caught.exception.code, "credential_check_failed")
                self.assertEqual(caught.exception.parameters["result"], result)

    def test_dydx_partial_requires_complete_nonconflicting_evidence(self) -> None:
        preflight.refuse_if_failed("DYDX", "demo", _dydx_partial())
        for missing in ("fields", "signer", "rest", "account_ownership"):
            check = _dydx_partial()
            check["steps"] = [step for step in check["steps"] if step["step"] != missing]
            with self.subTest(missing=missing), self.assertRaises(ProtocolError):
                preflight.refuse_if_failed("DYDX", "demo", check)
        for extra in ({"step": "websocket", "status": "failed"},
                      {"step": "account_ownership", "status": "skipped"},
                      {"step": "account_ownership", "status": "passed"}, "invalid"):
            check = _dydx_partial()
            check["steps"].append(extra)
            with self.subTest(extra=extra), self.assertRaises(ProtocolError):
                preflight.refuse_if_failed("DYDX", "demo", check)
        for result in ("permission_missing", "account_key_mismatch"):
            check = {**_dydx_partial(), "result": result}
            with self.subTest(result=result), self.assertRaises(ProtocolError):
                preflight.refuse_if_failed("DYDX", "demo", check)
        with self.assertRaises(ProtocolError):
            preflight.refuse_if_failed("BINANCE", "demo", _dydx_partial())

    def test_a_refused_or_under_permitted_key_refuses_with_the_check_evidence(self) -> None:
        for result in ("permission_missing", "authentication_failed", "ip_not_allowed", "environment_mismatch",
                       "account_mode_unsupported", "clock_skew"):
            with self.subTest(result), self.assertRaises(ProtocolError) as caught:
                preflight.refuse_if_failed("GATEIO", "demo", {"result": result, "checked_at": "2026-11-09T08:00:00Z", "steps": [
                    {"step": "fields", "status": "passed"},
                    {"step": "rest", "status": "failed", "code": result, "venue_code": "FORBIDDEN", "venue_message": "no futures",
                     "missing": ["futures"]}]})
            self.assertEqual(caught.exception.code, "credential_check_failed")
            self.assertEqual(caught.exception.parameters["result"], result)
            self.assertEqual(caught.exception.parameters["venue_code"], "FORBIDDEN")
            self.assertEqual(caught.exception.parameters["venue_message"], "no futures")
            self.assertEqual(caught.exception.parameters["missing"], ["futures"])

    def test_a_pass_and_results_that_are_not_about_the_key_do_not_refuse(self) -> None:
        for result in ("ok", *sorted(preflight.TRANSIENT_RESULTS)):
            with self.subTest(result):
                preflight.refuse_if_failed("BINANCE", "live", {"result": result, "steps": []})
        preflight.refuse_if_failed("BINANCE", "live", {"steps": []})  # no result at all


class CheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.stored: dict | None = None
        self.remembered: list[tuple[str, str, dict, str]] = []
        self.fresh_result: dict | Exception = {"result": "ok", "checked_at": _iso(timedelta()), "steps": []}
        self.fresh_checks = 0
        patches = [
            patch("algorover.venues.credential_store.stored_check", lambda _venue, _mode, _variables: self.stored),
            patch("algorover.venues.credential_store.saved_fingerprint", lambda _variables: "fp-1"),
            patch("algorover.venues.credential_store.remember_check",
                  lambda venue, mode, result, *, fingerprint: self.remembered.append((venue, mode, result, fingerprint))),
            patch("algorover.venues.environment.credential_requirements",
                  lambda _adapter, _mode: [{"environment_variable": "GATEIO_DEMO_API_KEY"}, {"environment_variable": "GATEIO_DEMO_API_SECRET"}]),
            patch("algorover.venues.adapters.resolve_adapter", lambda venue: {"venue": venue}),
            patch("algorover.platform.paths.state_root", lambda: "/nonexistent"),
            patch("algorover.inspection.Inspection.__init__", lambda _self, _root, _runtime_id: None),
            patch("algorover.inspection.Inspection.check_credentials", self._fresh_check),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def _fresh_check(self, venue: str, mode: str, values: dict) -> dict:
        self.fresh_checks += 1
        self.assertEqual(values, {})
        if isinstance(self.fresh_result, Exception):
            raise self.fresh_result
        return self.fresh_result

    def test_a_recent_pass_of_the_saved_values_is_reused_without_a_new_check(self) -> None:
        self.stored = {"result": "ok", "checked_at": _iso(timedelta(seconds=-30)), "steps": []}
        self.assertIs(preflight.credential_check("GATEIO", "demo"), self.stored)
        self.assertEqual(self.fresh_checks, 0)

    def test_dydx_reuses_only_fresh_authorization_evidence(self) -> None:
        self.stored = _dydx_partial()
        self.assertIs(preflight.credential_check("DYDX", "demo"), self.stored)
        self.assertEqual(self.fresh_checks, 0)
        for stored in ({"result": "ok", "checked_at": _iso(timedelta()), "steps": []},
                       {**_dydx_partial(), "steps": [{"step": "rest", "status": "passed"}]},
                       {**_dydx_partial(), "checked_at": _iso(timedelta(seconds=-601))}):
            self.stored, self.fresh_checks = stored, 0
            with self.subTest(stored=stored):
                self.assertIs(preflight.credential_check("DYDX", "demo"), self.fresh_result)
                self.assertEqual(self.fresh_checks, 1)

    def test_a_failed_or_old_pass_is_checked_again_and_remembered(self) -> None:
        for stored in ({"result": "permission_missing", "checked_at": _iso(timedelta(seconds=-5)), "steps": []},
                       {"result": "ok", "checked_at": _iso(timedelta(seconds=-preflight.REUSE_SECONDS - 1)), "steps": []},
                       {"result": "ok", "steps": []}, None):
            with self.subTest(stored):
                self.stored, self.fresh_checks, self.remembered = stored, 0, []
                self.assertEqual(preflight.credential_check("GATEIO", "demo"), self.fresh_result)
                self.assertEqual(self.fresh_checks, 1)
                self.assertEqual(self.remembered, [("GATEIO", "demo", self.fresh_result, "fp-1")])

    def test_a_check_that_cannot_run_is_no_verdict(self) -> None:
        self.fresh_result = OwnerFailure("owner_internal_failure")
        self.assertIsNone(preflight.credential_check("GATEIO", "demo"))
        self.assertEqual(self.remembered, [])

    def test_freshness_reads_iso_times_and_rejects_the_rest(self) -> None:
        self.assertTrue(preflight._fresh(_iso(timedelta(seconds=-1))))
        self.assertTrue(preflight._fresh(datetime.now(timezone.utc).replace(tzinfo=None).isoformat()))
        self.assertFalse(preflight._fresh(_iso(timedelta(seconds=-preflight.REUSE_SECONDS - 1))))
        self.assertFalse(preflight._fresh(_iso(timedelta(seconds=60))))  # a clock ahead of ours is not trusted
        self.assertFalse(preflight._fresh("yesterday"))
        self.assertFalse(preflight._fresh(None))


if __name__ == "__main__":
    unittest.main()
