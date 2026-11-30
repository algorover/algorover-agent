from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest

from algorover.services.diagnostics import DiagnosticsReferenceError, FailureDiagnostics, _scrub
from algorover.trading_engine.logs import query as logs_query
from algorover.runtime_operations import LiveRuntimeOperations
from algorover_core.runtime_operations import OwnerFailure


ACCOUNT = "a" * 64
OTHER_ACCOUNT = "b" * 64
NOW = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)


def _write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _log(root: Path, *events: dict[str, object]) -> None:
    path = root / "logs" / "algorover-2026-09-24-p100.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for event in events:
            handle.write(json.dumps({"service": "algorover", **event}) + "\n")


KEY = "ta_" + "1" * 32


def _engine(account: str = ACCOUNT, *, state: str = "ready", reason: str | None = None, process: str = "running",
            instances: list[dict] | None = None) -> tuple[dict, dict | None]:
    engine_view = {"state": state, "since": "2026-09-24T11:56:00Z",
                   "reason": None if reason is None else {"code": reason, "parameters": {}}, "actions": []}
    entry = {"trading_account_key": KEY, "account_ref": account, "venue": "OKX", "mode": "demo", "process": process,
             "engine": engine_view}
    snapshot = None if process != "running" else {"engine": engine_view, "instances": instances or []}
    return entry, snapshot


def _failed_instance(instance_id: str, code: str) -> dict:
    return {"instance_id": instance_id, "mode": "demo", "strategy": {"slug": "kama-trend", "version": "1.0.0"},
            "actual": {"state": "failed", "since": "2026-09-24T11:56:00Z",
                       "reason": {"code": code, "parameters": {"detail": "boom"}}, "actions": []}}


class FailureDiagnosticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.log_requests: list[tuple[str, bool]] = []

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def diagnostics(self, account: str | None = ACCOUNT, trading: list | None = None, logs=None) -> FailureDiagnostics:
        accounts = list(trading or [])
        return FailureDiagnostics(self.root, account, now=NOW,
                                  trading_snapshots=lambda ref: [item for item in accounts if item[0]["account_ref"] == ref],
                                  trading_logs=logs or self.trading_logs)

    def trading_logs(self, key: str, include_process_output: bool) -> dict:
        """``logs.tail`` as the trading service answers it (engine or, engine down, supervisor)."""
        self.log_requests.append((key, include_process_output))
        return logs_query(self.root / "tradingd" / "accounts" / key,
                          {"lines": 500, "include_process_output": include_process_output})

    def test_engine_connection_failure_correlates_engine_logs_and_rules(self) -> None:
        logs = self.root / "tradingd" / "accounts" / KEY / "logs"
        logs.mkdir(parents=True)
        (logs / "nautilus_2026-09-24_115500.log").write_text(
            "2026-09-24T11:55:10Z [INFO] TRADER-001.DataClient: connected\n"
            "2026-09-24T11:55:40Z [ERROR] TRADER-001.ExecClient-OKX: Tunnel connection failed: 407 Proxy Authentication Required\n",
            encoding="utf-8",
        )
        (logs / "engine-output.log").write_text(
            "starting\nTraceback (most recent call last):\nRuntimeError: connect timed out token=supersecretvalue\n", encoding="utf-8")
        _log(
            self.root,
            {"timestamp": "2026-09-24T11:55:50.000+00:00", "level": "WARNING", "event": "dashboard.http.failed", "message": "unrelated but nearby"},
            {"timestamp": "2026-09-24T08:00:00.000+00:00", "level": "ERROR", "event": "dashboard.http.failed", "message": "far away"},
        )

        result = self.diagnostics(trading=[_engine(state="connecting", reason="connection_failed")]).explain(KEY)

        # The list scans engine logs for prepare refusals, then explain reads them again with process output.
        self.assertEqual(self.log_requests, [(KEY, False), (KEY, True)])
        self.assertEqual((result["subject"]["source"], result["subject"]["state"]), ("trading_engine", "retrying"))
        self.assertEqual(result["matches"][0]["rule_id"], "proxy_or_network_unreachable")
        self.assertEqual(result["matches"][0]["confidence"], "owner_classified")
        self.assertTrue(any("407 Proxy" in line for line in result["evidence"]["nautilus"]))
        self.assertTrue(any("connect timed out" in line for line in result["evidence"]["process_output"]))
        encoded = json.dumps(result)
        self.assertNotIn("supersecretvalue", encoded)
        self.assertNotIn(str(Path.home()) + "/", encoded)
        self.assertNotIn("far away", encoded)

    def test_crashed_engine_traceback_comes_from_process_output(self) -> None:
        logs = self.root / "tradingd" / "accounts" / KEY / "logs"
        logs.mkdir(parents=True)
        (logs / "engine-output.log").write_text(
            "Traceback (most recent call last):\nModuleNotFoundError: No module named 'kama_trend'\n", encoding="utf-8")

        result = self.diagnostics(trading=[_engine(process="crash_loop")]).explain(KEY)

        self.assertEqual(result["subject"]["source"], "trading_engine")
        self.assertTrue(any("ModuleNotFoundError" in line for line in result["evidence"]["process_output"]))
        self.assertIn("nautilus_log_missing_or_clean", result["gaps"])
        self.assertNotIn("process_output_missing", result["gaps"])

    def test_unreachable_trading_logs_are_a_gap(self) -> None:
        def unreachable(key: str, include: bool) -> dict:
            raise OSError("trading service down")

        result = self.diagnostics(trading=[_engine(process="crash_loop")], logs=unreachable).explain(KEY)

        self.assertEqual(result["evidence"]["process_output"], [])
        self.assertIn("trading_logs_unavailable", result["gaps"])
        self.assertNotIn("process_output_missing", result["gaps"])

    def test_starting_capital_failures_have_actionable_causes(self) -> None:
        for code, expected in (("starting_capital_authentication_failed", "exchange_authentication_failed"),
                               ("starting_capital_read_failed", "account_sync_failed")):
            with self.subTest(code=code):
                trading = [_engine(instances=[_failed_instance("si_capital", code)])]
                explained = self.diagnostics(trading=trading).explain("si_capital")
                self.assertEqual(explained["matches"][0]["rule_id"], expected)

    def test_an_account_that_cannot_trade_points_at_the_credential_check(self) -> None:
        for code in ("account_empty", "account_address_is_agent", "account_key_mismatch", "account_type_unsupported"):
            with self.subTest(code=code):
                trading = [_engine(instances=[_failed_instance("si_account", code)])]
                match = self.diagnostics(trading=trading).explain("si_account")["matches"][0]
                self.assertEqual(match["rule_id"], "account_not_tradable")
                self.assertIn("credentials.test", match["actions"][0])

    def test_prepare_refusal_is_listed_from_the_engine_log(self) -> None:
        logs = self.root / "tradingd" / "accounts" / KEY / "logs"
        logs.mkdir(parents=True)
        (logs / "algorover-2026-09-24-p9.log").write_text(json.dumps({
            "timestamp": "2026-09-24T11:40:00.000+00:00",
            "level": "ERROR",
            "service": "algorover",
            "event": "trading.instance.prepare_failed",
            "message": "trading.instance.prepare_failed code=instrument_not_listed request_id=req_prepareokx",
            "params": {"code": "instrument_not_listed", "detail": "OKX does not list SOL-USDT-SWAP.OKX"},
        }) + "\n", encoding="utf-8")

        listed = self.diagnostics(trading=[_engine(state="ready")]).list_failures(since_hours=24, limit=10)

        row = next(item for item in listed["failures"] if item["code"] == "instrument_not_listed")
        self.assertEqual(row["kind"], "trading.instance.prepare_failed")
        self.assertEqual(row["request_id"], "req_prepareokx")
        self.assertEqual(row["occurred_at"], "2026-09-24T11:40:00Z")
        explained = self.diagnostics(trading=[_engine(state="ready")]).explain(row["reference"])
        self.assertEqual(explained["matches"][0]["rule_id"], "instrument_not_listed")
        self.assertIsNone(row["strategy"])

    def test_prepare_refusal_names_the_strategy_it_was_preparing(self) -> None:
        logs = self.root / "tradingd" / "accounts" / KEY / "logs"
        logs.mkdir(parents=True)
        (logs / "algorover-2026-11-14-p9.log").write_text(json.dumps({
            "timestamp": "2026-11-14T08:26:20.775+00:00",
            "level": "ERROR",
            "service": "algorover",
            "event": "trading.instance.prepare_failed",
            "message": ("trading.instance.prepare_failed code=venue_capability_insufficient request_id=r6 "
                        "strategy=netting-grid-test@0.2.1"),
            "params": {"code": "venue_capability_insufficient", "strategy": "netting-grid-test@0.2.1",
                       "venue": "UPBIT", "mode": "live", "capability": "live_instrument_lookup"},
        }) + "\n", encoding="utf-8")

        listed = self.diagnostics(trading=[_engine(state="ready")]).list_failures(since_hours=24 * 365, limit=10)

        row = next(item for item in listed["failures"] if item["code"] == "venue_capability_insufficient")
        self.assertEqual((row["request_id"], row["strategy"]), ("r6", "netting-grid-test"))

    def test_the_accounts_are_read_once_per_report_and_a_silent_one_keeps_the_others(self) -> None:
        """Several trading accounts run at once (ADR 0032): one report asks the trading service once, and an
        account whose engine does not answer (no snapshot) or whose log cannot be read hides nothing else."""
        rounds: list[str | None] = []
        silent = ({"trading_account_key": "ta_silent", "account_ref": ACCOUNT, "venue": "BINANCE", "mode": "live",
                   "process": "running", "engine": None}, None)
        failed = _engine(instances=[_failed_instance("si_abc", "strategy_error")])

        def snapshots(ref):
            rounds.append(ref)
            return [silent, failed]

        def logs(key: str, include_process_output: bool) -> dict:
            if key == "ta_silent":
                raise RuntimeError("engine_unavailable")
            return {"lines": []}

        diagnostics = FailureDiagnostics(self.root, ACCOUNT, now=NOW, trading_snapshots=snapshots, trading_logs=logs)
        listed = diagnostics.list_failures(since_hours=24, limit=10)
        self.assertEqual([(row["source"], row["reference"]) for row in listed["failures"]], [("trading_instance", "si_abc")])
        self.assertEqual(rounds, [ACCOUNT])

    def test_failed_instance_is_a_subject_with_the_strategy_rule(self) -> None:
        trading = [_engine(instances=[_failed_instance("si_abc", "strategy_error")])]
        listed = self.diagnostics(trading=trading).list_failures(since_hours=24, limit=10)
        self.assertEqual([(row["source"], row["reference"], row["code"]) for row in listed["failures"]],
                         [("trading_instance", "si_abc", "strategy_error")])
        explained = self.diagnostics(trading=trading).explain("si_abc")
        self.assertEqual(explained["matches"][0]["rule_id"], "strategy_error")
        # Which account it happened on, for the card's link: not the reason's parameters, which can name another account.
        self.assertEqual((explained["subject"]["venue"], explained["subject"]["mode"]), ("OKX", "demo"))
        self.assertEqual((listed["failures"][0]["venue"], listed["failures"][0]["mode"]), ("OKX", "demo"))

    def test_a_reason_naming_another_account_does_not_change_the_failed_account(self) -> None:
        engine = _engine(instances=[_failed_instance("si_busy", "exposure_owned_by_other")])
        engine[1]["instances"][0]["actual"]["reason"]["parameters"] = {"venue": "BINANCE", "mode": "live"}
        row = self.diagnostics(trading=[engine]).list_failures(since_hours=24, limit=10)["failures"][0]
        self.assertEqual((row["venue"], row["mode"]), ("OKX", "demo"))
        self.assertEqual(row["parameters"], {"venue": "BINANCE", "mode": "live"})

    def test_failure_rows_match_the_host_output_contract(self) -> None:
        try:
            from algorover_runtime_host.contracts.operation import first_operation_registry
            from algorover_core.contracts.schema_validation import validate_instance
        except ImportError:
            self.skipTest("Runtime Host sources are not on PYTHONPATH")
        descriptors = {operation.id: operation for operation in first_operation_registry().payload.operations}
        diagnostics = self.diagnostics(trading=[_engine(instances=[_failed_instance("si_abc", "strategy_error")])])
        validate_instance(diagnostics.list_failures(since_hours=24, limit=10), descriptors["diagnostics.failure.list"].output_schema)
        validate_instance(diagnostics.explain("si_abc"), descriptors["diagnostics.failure.explain"].output_schema)

    def test_list_is_account_scoped(self) -> None:
        _write(self.root / "runtime-jobs" / ("job_" + "p" * 32 + ".json"), {
            "job_ref": "job_" + "p" * 32, "kind": "backtest.start", "owner_scope": ACCOUNT, "state": "failed",
            "request_id": "req_backtest123", "failure": {"code": "backtest_data_preparation_failed", "effect": "known_no_effect"},
            "created_at": "2026-09-24T10:00:00.000Z", "updated_at": "2026-09-24T10:01:00.000Z",
        })
        _log(self.root,
             {"timestamp": "2026-09-24T10:00:30+00:00", "level": "ERROR", "event": "backtest.failed", "message": "linked", "request_id": "req_backtest123"},
             {"timestamp": "2026-09-24T09:00:00+00:00", "level": "ERROR", "event": "dashboard.http.failed", "message": "orphan error"})
        trading = [_engine(instances=[_failed_instance("si_mine", "strategy_error")]),
                   _engine(OTHER_ACCOUNT, instances=[_failed_instance("si_other", "strategy_error")])]

        result = self.diagnostics(trading=trading).list_failures(since_hours=24, limit=10)

        references = [row["reference"] for row in result["failures"]]
        self.assertIn("si_mine", references)
        self.assertIn("job_" + "p" * 32, references)
        self.assertNotIn("si_other", references)
        self.assertEqual([row["headline"] for row in result["failures"] if row["source"] == "log"], ["orphan error"])

    def test_request_id_resolves_through_logs_and_reports_gaps(self) -> None:
        _log(self.root, {"timestamp": "2026-09-24T11:00:00+00:00", "level": "ERROR", "event": "dashboard.http.failed",
                         "message": "request failed", "request_id": "req_onlyinlogs",
                         "error": {"type": "OSError", "message": "[Errno 28] No space left on device"}})

        result = self.diagnostics().explain("req_onlyinlogs")

        self.assertEqual(result["subject"]["source"], "log")
        self.assertEqual(result["matches"][0]["rule_id"], "disk_or_permission")
        self.assertIn("no_owner_failure_code", result["gaps"])

    def test_owner_internal_failure_reports_unlogged_diagnostic_id(self) -> None:
        _write(self.root / "runtime-jobs" / ("job_" + "i" * 32 + ".json"), {
            "job_ref": "job_" + "i" * 32, "kind": "strategy.install", "owner_scope": ACCOUNT, "state": "failed",
            "request_id": "req_install1",
            "failure": {"code": "owner_internal_failure", "effect": "known_no_effect", "diagnostic_id": "diag_" + "0" * 32},
            "created_at": "2026-09-24T11:00:00.000Z", "updated_at": "2026-09-24T11:00:01.000Z",
        })

        result = self.diagnostics().explain("diag_" + "0" * 32)

        self.assertEqual(result["subject"]["job_ref"], "job_" + "i" * 32)
        self.assertEqual(result["matches"][0]["rule_id"], "internal_error")
        self.assertIn("diagnostic_id_not_written_to_log", result["gaps"])

    def test_a_failed_job_is_explained_by_its_own_output_not_by_other_activity(self) -> None:
        # EP-398: an Aster backtest's diagnosis named the Kalshi errors logged in the same minutes and never
        # showed the job's own traceback.
        job = "job_" + "q" * 32
        _write(self.root / "runtime-jobs" / f"{job}.json", {
            "job_ref": job, "kind": "backtest.start", "owner_scope": ACCOUNT, "state": "failed", "request_id": "req_aster0001",
            "failure": {"code": "backtest_data_preparation_failed", "effect": "known_no_effect",
                        "parameters": {"venue": "ASTER", "instrument_id": "ETHUSDT-PERP.ASTER", "error_type": "KeyError"}},
            "created_at": "2026-09-24T11:00:00.000Z", "updated_at": "2026-09-24T11:00:30.000Z",
        })
        output = self.root / "runtime-jobs" / job / "output.log"
        output.parent.mkdir(parents=True)
        output.write_text("\n".join([
            "preparing ETHUSDT-PERP.ASTER",
            "Traceback (most recent call last):",
            f'  File "{Path.home()}/.algorover/runtime/algorover/venues/aster/history.py", line 2846, in _pull_aster_bars',
            "    rows = aster_history.history_candles(",
            "KeyError: 'open'",
            "proxy http://scout:pw-not-real@proxy.example:7890 was used",
        ]), encoding="utf-8")
        _log(self.root, {"timestamp": "2026-09-24T11:00:10+00:00", "level": "ERROR", "event": "credentials.check.failed",
                         "message": "KALSHI rate limit: HTTP 429 too many requests"})

        result = self.diagnostics().explain(job)

        lines = result["evidence"]["job_output"]
        self.assertIn("KeyError: 'open'", lines)
        self.assertTrue(any("~/.algorover/runtime/algorover/venues/aster/history.py" in line for line in lines))
        self.assertIn("proxy http://[REDACTED]@proxy.example:7890 was used", lines)
        self.assertFalse(any("pw-not-real" in line or "scout" in line for line in lines))
        # The other venue's error stays visible as context, but no rule matches it, nor the raw traceback.
        self.assertEqual([event["correlation"] for event in result["evidence"]["log_events"]], ["time_window"])
        self.assertEqual([match["rule_id"] for match in result["matches"]], ["backtest_data"])
        self.assertNotIn("job_output_missing", result["gaps"])

    def test_a_job_without_output_is_a_gap(self) -> None:
        job = "job_" + "r" * 32
        _write(self.root / "runtime-jobs" / f"{job}.json", {
            "job_ref": job, "kind": "backtest.start", "owner_scope": ACCOUNT, "state": "failed", "request_id": "req_aster0002",
            "failure": {"code": "backtest_data_preparation_failed", "effect": "known_no_effect",
                        "parameters": {"venue": "ASTER", "http_status": "403"}},
            "created_at": "2026-09-24T11:00:00.000Z", "updated_at": "2026-09-24T11:00:30.000Z",
        })

        result = self.diagnostics().explain(job)

        self.assertEqual(result["matches"][0]["rule_id"], "backtest_data")
        self.assertEqual(result["evidence"]["job_output"], [])
        self.assertIn("job_output_missing", result["gaps"])

    def test_refused_market_data_credentials_are_not_explained_as_missing_history(self) -> None:
        # QA 2026-11-18: an Alpaca 401 was explained as "shorten the period".
        job = "job_" + "u" * 32
        _write(self.root / "runtime-jobs" / f"{job}.json", {
            "job_ref": job, "kind": "backtest.start", "owner_scope": ACCOUNT, "state": "failed", "request_id": "req_alpaca0401",
            "failure": {"code": "market_data_authentication_failed", "effect": "known_no_effect",
                        "parameters": {"venue": "ALPACA", "mode": "demo", "http_status": "401"}},
            "created_at": "2026-09-24T11:00:00.000Z", "updated_at": "2026-09-24T11:00:30.000Z",
        })

        result = self.diagnostics().explain(job)

        self.assertEqual([match["rule_id"] for match in result["matches"]], ["market_data_credentials_rejected"])
        match = result["matches"][0]
        self.assertEqual((match["category"], match["confidence"]), ("exchange_credentials", "owner_classified"))
        self.assertIn("credentials.test", " ".join(match["actions"]))
        self.assertNotIn("horten the period", " ".join(match["actions"]) + match["cause"])

    def test_a_trading_failure_still_matches_its_time_window(self) -> None:
        # Only product jobs drop time-window lines from matching (EP-398); trading diagnosis is unchanged.
        _log(self.root, {"timestamp": "2026-09-24T11:56:30+00:00", "level": "ERROR", "event": "dashboard.http.failed",
                         "message": "certificate verify failed"})
        trading = [_engine(instances=[_failed_instance("si_tls", "strategy_error")])]

        result = self.diagnostics(trading=trading).explain("si_tls")

        self.assertEqual([event["correlation"] for event in result["evidence"]["log_events"]], ["time_window"])
        self.assertIn(("tls_certificate", "pattern_match"),
                      [(match["rule_id"], match["confidence"]) for match in result["matches"]])
        self.assertEqual(result["evidence"]["job_output"], [])
        self.assertNotIn("job_output_missing", result["gaps"])

    def test_unclassified_gap_for_new_codes(self) -> None:
        trading = [_engine(instances=[_failed_instance("si_new", "something_new")])]
        result = self.diagnostics(trading=trading).explain("si_new")
        self.assertIn("unclassified", result["gaps"])
        self.assertEqual(result["matches"], [])

    def test_unknown_or_foreign_reference_is_rejected(self) -> None:
        trading = [_engine(OTHER_ACCOUNT, instances=[_failed_instance("si_foreign", "strategy_error")])]
        with self.assertRaises(DiagnosticsReferenceError):
            self.diagnostics(trading=trading).explain("si_foreign")
        with self.assertRaises(DiagnosticsReferenceError):
            self.diagnostics().explain("../../etc/passwd")

    def test_scrub_removes_bearer_tokens_and_foreign_home_paths(self) -> None:
        self.assertNotIn("abc.def", _scrub("Authorization: Bearer abc.def"))
        self.assertEqual(_scrub("at /Users/alice/Library and C:\\Users\\Bob\\x"), "at ~/Library and ~\\x")
        self.assertEqual(_scrub("mail a.b@example.com"), "mail [EMAIL]")
        self.assertEqual(_scrub("via http://user:pa55@10.0.0.1:7890 now"), "via http://[REDACTED]@10.0.0.1:7890 now")

    def test_runtime_operations_dispatch_matches_host_output_contract(self) -> None:
        try:
            from algorover_runtime_host.contracts.operation import first_operation_registry
            from algorover_core.contracts.schema_validation import validate_instance
        except ImportError:
            self.skipTest("Runtime Host sources are not on PYTHONPATH")
        # Explain reads the application log with the wall clock and a 30-day window. The other
        # tests freeze time at 2026-09-24; this one must stamp the line inside that window.
        logged_at = datetime.now(timezone.utc).replace(microsecond=0)
        path = self.root / "logs" / f"algorover-{logged_at.date().isoformat()}-p100.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "service": "algorover", "timestamp": logged_at.isoformat(), "level": "ERROR",
            "event": "backtest.failed", "message": "backtest failed", "request_id": "req_dispatchcheck",
        }) + "\n", encoding="utf-8")
        adapter = LiveRuntimeOperations(self.root, runtime_id=f"sha256:{'9' * 64}", account_owner=lambda: ACCOUNT)
        descriptors = {operation.id: operation for operation in first_operation_registry().payload.operations}

        listed = adapter.execute("diagnostics.failure.list", {"since_hours": 720, "limit": 5}).output
        explained = adapter.execute("diagnostics.failure.explain", {"reference": "req_dispatchcheck"}).output

        validate_instance(listed, descriptors["diagnostics.failure.list"].output_schema)
        validate_instance(explained, descriptors["diagnostics.failure.explain"].output_schema)
        self.assertIn("diagnostic_reference_not_found", descriptors["diagnostics.failure.explain"].failure_codes)
        with self.assertRaises(OwnerFailure) as raised:
            adapter.execute("diagnostics.failure.explain", {"reference": "job_" + "n" * 32})
        self.assertEqual(raised.exception.code, "diagnostic_reference_not_found")


if __name__ == "__main__":
    unittest.main()
