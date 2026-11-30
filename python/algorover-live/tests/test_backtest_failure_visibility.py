"""Backtest and data failures reach callers as classified codes without private output.

The task process classifies failures by exception type (``algorover.task``); the job
record carries only the code, and the Live Dashboard turns the code into its message.
"""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from algorover.venues.market_data_access import market_data_access_error
from algorover_core.runtime_jobs import TaskContext, TaskFailure

from algorover.application import cli
from algorover.backtesting.backtest import BacktestDataPreparationError, BacktestReportError
from algorover.task import __main__ as task


PREFIX = "Automatic market-data preparation failed for SOLUSDT-PERP.BINANCE on BINANCE: "
TRANSPORT = "error sending request for url (https://fapi.binance.com/fapi/v1/exchangeInfo)"


def _prepared(venue: str, cause: BaseException) -> BacktestDataPreparationError:
    """The error ``execute_backtest`` raises for a failed download (see test_backtest_data_preflight)."""
    return BacktestDataPreparationError(PREFIX + str(cause), access=market_data_access_error(venue, cause))


ARGUMENTS = {"strategy": "sample", "preset": "default", "venue": "BINANCE", "start": "2026-01-01T00:00:00+00:00",
             "end": "2026-02-01T00:00:00+00:00", "workspace_plan": None, "resolved_market": None}


class BacktestFailureVisibilityTests(unittest.TestCase):
    def test_execution_currency_failure_keeps_its_code_and_public_parameters(self) -> None:
        from algorover.venues.preflight import RuntimePreflightError

        parameters = {"reason": "market_currency_mismatch", "venue": "KALSHI",
                      "required_quote": "USDT", "required_settlement": "USDT",
                      "actual_quote": "USD", "actual_settlement": "USD"}
        # The full task classification path mocks only the account/proxy boundary, so the error is not
        # swallowed by the generic ValueError branch.
        with tempfile.TemporaryDirectory() as temporary, patch.object(task, "_authorize"), patch.object(
            task, "_load_account_credentials"
        ), patch.object(task, "_apply_company_proxy"), patch.object(
            cli, "run_backtest", side_effect=RuntimePreflightError("market_resolution", parameters=parameters)
        ), self.assertRaises(TaskFailure) as caught:
            task.backtest(dict(ARGUMENTS), TaskContext(Path(temporary)))
        self.assertEqual(caught.exception.code, "market_resolution")
        self.assertFalse(caught.exception.retry_safe)
        self.assertEqual(caught.exception.parameters, parameters)

    def run_backtest_task(self, failure: BaseException) -> TaskFailure:
        with tempfile.TemporaryDirectory() as temporary, \
                patch("algorover.identity.facade.authorize_backtest"), \
                patch("algorover.application.cli.run_backtest", side_effect=failure), \
                self.assertRaises(TaskFailure) as raised:
            task.backtest(dict(ARGUMENTS), TaskContext(Path(temporary)))
        return raised.exception

    def test_backtest_task_classifies_by_exception_type(self) -> None:
        for failure, code, retry_safe in (
            (RuntimeError("BACKTEST_EXECUTION_FAILED"), "backtest_execution_failed", False),
            (BacktestReportError("BACKTEST_REPORT_FAILED"), "backtest_report_failed", False),
            (_prepared("BINANCE", RuntimeError("Service unavailable from a restricted location")),
             "market_data_access_restricted", False),
            (_prepared("OKX", ValueError("Network error: HTTP request timed out: " + TRANSPORT)),
             "market_data_network_unreachable", True),
            (_prepared("OKX", ValueError("Native OKX client did not return BTC-USDT-SWAP.OKX")),
             "backtest_data_preparation_failed", True),
            # Only the classified exception counts, never the message text.
            (BacktestDataPreparationError(PREFIX + "HTTP 451 restricted location"), "backtest_data_preparation_failed", True),
            (ValueError("pinned instrument does not match"), "backtest_configuration_invalid", False),
        ):
            with self.subTest(code=code, failure=str(failure)[:60]):
                raised = self.run_backtest_task(failure)
                self.assertEqual((raised.code, raised.retry_safe), (code, retry_safe))
                if code.startswith("market_data_"):
                    self.assertEqual(raised.parameters, {"venue": failure.access.venue})

    def test_an_unclassified_preparation_failure_carries_its_market_and_a_classified_one_keeps_its_own(self) -> None:
        # EP-398: the job record says which market failed and how, not only output.log.
        context = {"venue": "ASTER", "instrument_id": "ETHUSDT-PERP.ASTER", "bar_type": "ETHUSDT-PERP.ASTER-1-HOUR-LAST-EXTERNAL",
                   "window_kind": "history", "error_type": "HTTPError", "http_status": "403"}
        raised = self.run_backtest_task(BacktestDataPreparationError(PREFIX + "HTTP Error 403", context=context))
        self.assertEqual((raised.code, raised.retry_safe, raised.parameters), ("backtest_data_preparation_failed", True, context))
        unreachable = _prepared("OKX", ValueError("Network error: HTTP request timed out: " + TRANSPORT))
        unreachable.context = context
        raised = self.run_backtest_task(unreachable)
        self.assertEqual((raised.code, raised.parameters), ("market_data_network_unreachable", {"venue": "OKX"}))

    def test_a_401_answer_is_refused_credentials_not_missing_history(self) -> None:
        # QA 2026-11-18: an Alpaca 401 was reported as the general preparation failure, and the diagnosis
        # told the user to shorten the period.
        context = {"venue": "ALPACA", "instrument_id": "SPY.ALPACA", "bar_type": "SPY.ALPACA-1-MINUTE-LAST-EXTERNAL",
                   "error_type": "AlpacaHttpError", "http_status": "401", "mode": "demo"}
        raised = self.run_backtest_task(BacktestDataPreparationError(PREFIX + "HTTP Error 401", context=context))
        self.assertEqual((raised.code, raised.retry_safe, raised.parameters),
                         ("market_data_authentication_failed", False, context))

    def test_the_failure_context_names_the_credential_environment(self) -> None:
        from types import SimpleNamespace

        from algorover.backtesting.backtest import _credential_mode

        for options, expected in (({"environment": "DEMO"}, {"mode": "demo"}), ({"environment": "live"}, {"mode": "live"}),
                                  ({"environment": "TESTNET"}, {}), ({}, {})):
            with self.subTest(options=options):
                self.assertEqual(_credential_mode(SimpleNamespace(adapter_options=options)), expected)

    def test_market_data_tasks_load_saved_account_credentials(self) -> None:
        """Dashboard backtest and data tasks read the same account file the CLI loads.

        Alpaca historical bars authenticate with ``ALPACA_DEMO_*``. The Host does not
        put those variables in the task environment, so the file has to be loaded here.
        An explicit process value wins. Install never reads the file.
        """
        account = "ab" * 32
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            for name in ("job", "data-job", "install-job"):
                (home / name).mkdir()
            env_path = home / "accounts" / account / ".env"
            env_path.parent.mkdir(parents=True)
            env_path.write_text(
                "ALPACA_DEMO_API_KEY=from-file\n"
                "ALPACA_DEMO_API_SECRET=from-file-secret\n"
                "ALPACA_LIVE_API_KEY=from-file-live\n",
                encoding="utf-8",
            )
            seen: dict[str, str | None] = {}

            def capture_backtest(*_args, **_kwargs):
                seen["backtest_key"] = os.environ.get("ALPACA_DEMO_API_KEY")
                seen["backtest_secret"] = os.environ.get("ALPACA_DEMO_API_SECRET")
                seen["backtest_live"] = os.environ.get("ALPACA_LIVE_API_KEY")
                return {"run_id": "r", "metrics": {}}

            def capture_data(*_args, **_kwargs):
                seen["data_key"] = os.environ.get("ALPACA_DEMO_API_KEY")
                return {}

            def capture_install(*_args, **_kwargs):
                seen["install_key"] = os.environ.get("ALPACA_DEMO_API_KEY")
                return None

            with patch.dict(os.environ, {"ALGOROVER_HOME": str(home), "ALGOROVER_ACCOUNT_KEY": account}, clear=False), \
                    patch("algorover.identity.facade.authorize_backtest"), \
                    patch("algorover.identity.facade.access_token"), \
                    patch("algorover.identity.facade.skip_auth_enabled", return_value=False), \
                    patch("algorover.application.cli.run_backtest", side_effect=capture_backtest), \
                    patch("algorover.application.cli.pull_market_data", side_effect=capture_data), \
                    patch("algorover.marketplace_client.install.download_and_install", side_effect=capture_install), \
                    patch("algorover.inspection.Inspection.strategy", return_value={}):
                os.environ.pop("ALPACA_DEMO_API_KEY", None)
                os.environ.pop("ALPACA_DEMO_API_SECRET", None)
                os.environ["ALPACA_LIVE_API_KEY"] = "already-set"
                task.backtest(dict(ARGUMENTS), TaskContext(home / "job"))
                task.data(
                    {"venue": "ALPACA", "instrument": "SPY:ARCA.ALPACA", "data_type": "bars",
                     "bar_type": "SPY:ARCA.ALPACA-1-DAY-LAST-EXTERNAL", "days": 30, "adapter_set": []},
                    TaskContext(home / "data-job"),
                )
                os.environ.pop("ALPACA_DEMO_API_KEY", None)
                task.install(
                    {"strategy_slug": "alpha", "strategy_version": "1.0.0", "runtime_id": "sha256:" + "1" * 64},
                    TaskContext(home / "install-job"),
                )
        self.assertEqual(seen["backtest_key"], "from-file")
        self.assertEqual(seen["backtest_secret"], "from-file-secret")
        self.assertEqual(seen["backtest_live"], "already-set")
        self.assertEqual(seen["data_key"], "from-file")
        self.assertIsNone(seen["install_key"])

    def test_backtest_task_requires_the_session(self) -> None:
        from algorover.identity.errors import AuthError

        with tempfile.TemporaryDirectory() as temporary, \
                patch("algorover.identity.facade.authorize_backtest", side_effect=AuthError("AUTH_REQUIRED")), \
                self.assertRaises(TaskFailure) as raised:
            task.backtest(dict(ARGUMENTS), TaskContext(Path(temporary)))
        self.assertEqual(raised.exception.code, "auth_required")

    def test_data_task_reports_network_failures_separately(self) -> None:
        for venue, failure, code in (
            ("BINANCE", RuntimeError("Service unavailable from a restricted location"), "market_data_access_restricted"),
            ("BINANCE", ConnectionResetError("connection reset"), "market_data_network_unreachable"),
            # The custom OKX client reports an unreachable venue as a ValueError, not an invalid request.
            ("OKX", ValueError("Network error: HTTP error occurred: " + TRANSPORT), "market_data_network_unreachable"),
            ("OKX", ValueError("unsupported bar type"), "data_request_invalid"),
            ("OKX", RuntimeError("Native OKX client did not return BTC-USDT-SWAP.OKX"), "data_download_failed"),
        ):
            request = {"venue": venue, "instrument": "BTCUSDT-PERP.BINANCE", "data_type": "bars",
                       "bar_type": "1-HOUR-LAST-EXTERNAL", "days": 30, "adapter_set": []}
            with self.subTest(code=code, failure=str(failure)[:40]), tempfile.TemporaryDirectory() as temporary, \
                    patch("algorover.identity.facade.skip_auth_enabled", return_value=True), \
                    patch("algorover.application.cli.pull_market_data", side_effect=failure), \
                    self.assertRaises(TaskFailure) as raised:
                task.data(dict(request), TaskContext(Path(temporary)))
            self.assertEqual(raised.exception.code, code)

    def test_install_task_forwards_download_quota_without_subject_identifiers(self) -> None:
        from algorover.marketplace_client.transport import MarketplaceRequestError

        quota = {"network": {"daily": {"limit": 20, "used": 20, "resets_at": "2026-08-21T00:00:00Z"},
                             "monthly": {"limit": 100, "used": 21, "resets_at": "2026-09-01T00:00:00Z"}}}
        failures = (
            (MarketplaceRequestError("DOWNLOAD_QUOTA_EXCEEDED", 429, True, retry_after=3600, limiting_scopes=["network"],
                                     quotas=quota, request_id="req_private_subject"),
             "download_quota_exceeded", True, {"retry_after": 3600, "limiting_scopes": ["network"], "quotas": quota}),
            (MarketplaceRequestError("VERSION_UNAVAILABLE", 410, False), "version_unavailable", False, {}),
        )
        for failure, code, retry_safe, parameters in failures:
            with self.subTest(code=code), tempfile.TemporaryDirectory() as temporary, \
                    patch("algorover.marketplace_client.install.download_and_install", side_effect=failure), \
                    self.assertRaises(TaskFailure) as raised:
                task.install({"strategy_slug": "alpha", "strategy_version": "1.0.0", "runtime_id": "sha256:" + "1" * 64},
                             TaskContext(Path(temporary)))
            self.assertEqual((raised.exception.code, raised.exception.retry_safe, raised.exception.parameters),
                             (code, retry_safe, parameters))

    def test_cli_classifies_only_its_execution_boundary(self) -> None:
        args = SimpleNamespace(
            strategy="sample", config_path=None, preset="default", venue=None,
            set=[], no_download=False, skip_chart=True,
        )
        execute = Mock()
        with patch.multiple(
            cli,
            resolve_strategy=Mock(return_value=SimpleNamespace(name="sample")),
            load_preset=Mock(return_value=("default", {})),
            resolve_preset=Mock(return_value={}),
            preset_backtest_values=Mock(return_value={"days": 30}),
            _period=Mock(return_value=(None, None)),
            preset_strategy_values=Mock(return_value={}),
            parse_assignments=Mock(return_value={}),
            run_markets=Mock(return_value=[]),
            run_venues=Mock(return_value=[]),
            require_pinned_market_arguments=Mock(),
            strategy_runs_path=Mock(return_value=Path("runs")),
            execute_backtest=execute,
        ):
            for failure, expected in (
                (RuntimeError("private engine detail"), "BACKTEST_EXECUTION_FAILED"),
                (BacktestReportError("BACKTEST_REPORT_FAILED"), "BACKTEST_REPORT_FAILED"),
                (BacktestDataPreparationError("Automatic market-data preparation failed for X on OKX: unavailable"),
                 "Automatic market-data preparation failed for X on OKX: unavailable"),
            ):
                with self.subTest(expected=expected):
                    execute.side_effect = failure
                    with self.assertRaises(RuntimeError) as caught:
                        cli._backtest(args)
                    self.assertEqual(str(caught.exception), expected)


if __name__ == "__main__":
    unittest.main()
