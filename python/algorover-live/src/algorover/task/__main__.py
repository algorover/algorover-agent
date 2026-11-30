"""Live task subprocess (docs/architecture/design/10-host-gateway.md section 6).

    python -m algorover.task backtest|data|install --job <job directory>

Started by the job executor (``algorover_core.runtime_jobs``) with the requesting
account in ``ALGOROVER_ACCOUNT_KEY`` (decision D17). Runs the same code as the CLI
commands in-process and reports a structured result; failures are classified by
exception type, never by parsing output.
"""

from __future__ import annotations

import re
import sys
from typing import Any

from algorover_core.runtime_jobs import TaskContext, TaskFailure, run_task

# The venue answered 401 to a market-data download: the saved API credentials were refused.
MARKET_DATA_AUTHENTICATION_FAILED = "market_data_authentication_failed"


def backtest(arguments: dict[str, Any], context: TaskContext) -> dict[str, Any]:
    from algorover.application.cli import build_parser, run_backtest
    from algorover.backtesting.backtest import BacktestDataPreparationError, BacktestReportError
    from algorover.identity import facade
    from algorover.task.arguments import backtest_argv
    from algorover.venues.preflight import RuntimePreflightError

    _authorize(facade.authorize_backtest)
    _load_account_credentials()
    _apply_company_proxy()
    context.progress(0, 1, stage="resolving")
    args = build_parser().parse_args(backtest_argv(arguments))

    def progress(completed: int, total: int, stage: str, parameters: dict[str, Any]) -> None:
        context.progress(completed, total, stage=stage, message_parameters=parameters)

    try:
        result = run_backtest(args, progress)
    except RuntimePreflightError as error:
        # An explicit pre-execution currency conflict is not downgraded to a generic
        # configuration error, and no repeated download retry is suggested.
        raise TaskFailure(error.code, parameters=error.parameters) from error
    except BacktestDataPreparationError as error:
        if error.access is not None:
            raise _access_failure(error.access) from error
        if error.availability is not None:
            raise error.availability.task_failure() from error
        if error.context.get("http_status") == "401":
            # The venue refused the API credentials the download signed with (Alpaca history needs a key).
            # Retrying or changing the period cannot help; the user fixes the saved credentials. A 403 stays
            # generic: venues also answer it for a region, an IP or a data entitlement.
            raise TaskFailure(MARKET_DATA_AUTHENTICATION_FAILED, parameters=error.context) from error
        # Which venue, market and window failed and the error type (EP-398); the traceback stays in output.log.
        raise TaskFailure("backtest_data_preparation_failed", retry_safe=True, parameters=error.context) from error
    except BacktestReportError as error:
        raise TaskFailure("backtest_report_failed") from error
    except RuntimeError as error:
        if str(error) == "BACKTEST_EXECUTION_FAILED":
            raise TaskFailure("backtest_execution_failed") from error
        raise
    except (ValueError, TypeError, FileNotFoundError) as error:
        raise TaskFailure("backtest_configuration_invalid") from error
    # The executor records a completed job as 100%, keeping the last stage reported.
    return {"run_id": result["run_id"], "metrics": result["metrics"]}


def data(arguments: dict[str, Any], context: TaskContext) -> dict[str, Any]:
    from algorover.venues.market_data_access import market_data_access_error

    from algorover.application.cli import build_parser, pull_market_data
    from algorover.identity import facade
    from algorover.task.arguments import data_argv

    if not facade.skip_auth_enabled():
        _authorize(facade.access_token)
    _load_account_credentials()
    _apply_company_proxy()
    args = build_parser().parse_args(data_argv(arguments))
    context.progress(0, 1, stage="downloading_data", message_parameters={"instrument": str(args.instrument)[:64]})
    try:
        result = pull_market_data(args)
    except Exception as error:
        # Checked first: the custom OKX, Bitget and Gate.io clients report an unreachable
        # venue as a ValueError, which is not an invalid request.
        access = market_data_access_error(str(arguments["venue"]), error)
        if access is not None:
            raise _access_failure(access) from error
        if isinstance(error, (ValueError, TypeError)):
            raise TaskFailure("data_request_invalid") from error
        raise TaskFailure("data_download_failed", retry_safe=True) from error
    context.progress(1, 1)
    return result


def install(arguments: dict[str, Any], context: TaskContext) -> dict[str, Any]:
    from algorover.identity.errors import AuthError
    from algorover.marketplace_client.transport import MarketplaceRequestError
    from algorover.marketplace_client.install import download_and_install
    from algorover.packages.repository import PackageRejected
    from algorover.services.install import MARKETPLACE_FAILURES
    from algorover.trading_usage import StrategyUsageRefusal, require_strategy_unused

    slug, version = str(arguments["strategy_slug"]), str(arguments["strategy_version"])

    def downloaded(received: int, total: int) -> None:
        context.progress(0, 2, stage="downloading_package", downloaded_bytes=received, total_bytes=total)

    context.progress(0, 2, stage="downloading_package")
    try:
        download_and_install(slug, version, require_unused=require_strategy_unused, on_bytes=downloaded)
    except MarketplaceRequestError as error:
        quota = {"retry_after": error.retry_after, "limiting_scopes": error.limiting_scopes, "quotas": error.quotas}
        raise TaskFailure(MARKETPLACE_FAILURES.get(error.code, "service_unavailable"), retry_safe=error.retryable,
                          parameters=quota if error.quotas else None) from error
    except AuthError as error:  # signed out, or the session could not be refreshed
        raise _auth_failure(error) from error
    except StrategyUsageRefusal as error:
        # Trading instances still use the installed package, or the trading service could not say:
        # the page names the instances or the trading account instead of a general refusal.
        raise TaskFailure(error.code, retry_safe=error.code == "trading_service_unavailable",
                          parameters=error.parameters) from error
    except PackageRejected as error:  # the downloaded archive is not an installable package
        raise TaskFailure("strategy_install_unsafe") from error
    except ValueError as error:  # another local strategy already uses the name (the installer's preflight)
        raise TaskFailure("strategy_install_rejected") from error
    context.progress(1, 2, stage="describing")
    _describe(slug, str(arguments["runtime_id"]))
    context.progress(2, 2)
    return {"strategy_slug": slug, "strategy_version": version, "installed": True}


def _describe(slug: str, runtime_id: str) -> None:
    """Pre-generate the strategy descriptor so product reads hit the cache (decision D16)."""
    from algorover_core.runtime_operations import OwnerFailure

    from algorover.platform.paths import state_root, strategies_state_root
    from algorover.inspection import Inspection

    inspection = Inspection(state_root(), runtime_id)
    try:
        inspection.strategy(strategies_state_root(), slug.replace("-", "_"), wait=inspection.timeout_seconds)
    except OwnerFailure as error:
        print(f"strategy descriptor not generated: {error.code}", file=sys.stderr)


def _auth_failure(error) -> TaskFailure:
    return TaskFailure("auth_required" if error.code in {"AUTH_REQUIRED", "LOGIN_REQUIRES_DASHBOARD"}
                       else error.code.lower() if re.fullmatch(r"[A-Z0-9_]{1,64}", error.code)
                       else "auth_service_unavailable")


# Standard proxy variables of a backtest or data task (both spellings: urllib lets the lower-case
# one win). They reach the clients that take no proxy option (Bitget and Gate.io, Alpaca
# HTTP); the task also signs in to the Server, which ``NO_PROXY`` keeps direct.
_TASK_PROXY_VARIABLES = ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")


def _access_failure(access: Any) -> TaskFailure:
    """The venue-unreachable failure as the job records it, saying when the download went through the
    company proxy (``via_company_proxy``): the page then names the proxy instead of the user's VPN."""
    from algorover.platform.network_proxy import company_proxy_url

    failure = access.task_failure()
    if company_proxy_url():
        failure.parameters["via_company_proxy"] = True
    return failure


def _load_account_credentials() -> None:
    """Load the account credential file the CLI loads before backtest and data.

    The Host starts this process with the account key and no exchange secrets.
    ``load_env`` fills only the variables this process does not already have.
    Install does not call this: it only talks to the Server.
    """
    from algorover.application.cli import load_env
    from algorover.identity import facade
    from algorover.platform.paths import account_credentials_path, active_account_key, state_root

    if facade.skip_auth_enabled():
        load_env(state_root() / ".env")
    elif active_account_key() is not None:
        load_env(account_credentials_path())


def _apply_company_proxy() -> None:
    """Backtest and data tasks reach the exchanges through the company proxy when the account
    turned it on (the install task does not: it only talks to the Server)."""
    from algorover.platform.config import marketplace_origin

    apply_task_proxy_environment(marketplace_origin())


def apply_task_proxy_environment(server_origin: str) -> None:
    """Export the company proxy to this task process when it applies; otherwise leave it alone."""
    import os
    from urllib.parse import urlsplit

    from algorover.platform.network_proxy import company_proxy_url

    proxy = company_proxy_url()
    if not proxy:
        return
    for name in _TASK_PROXY_VARIABLES:
        os.environ[name] = proxy
    bypass = [item.strip() for item in os.environ.get("NO_PROXY", os.environ.get("no_proxy", "")).split(",")]
    for host in (urlsplit(server_origin).hostname, "localhost", "127.0.0.1"):
        if host and host not in bypass:
            bypass.append(host)
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = ",".join(item for item in bypass if item)


def _authorize(check) -> None:
    from algorover.identity.errors import AuthError

    try:
        check()
    except AuthError as error:
        raise _auth_failure(error) from error


def main(argv: list[str] | None = None) -> int:
    from algorover.platform.logging import configure_logging

    configure_logging()
    # Subprocess entry point: python -m algorover.task backtest --job <dir> -> run_task picks the
    # handler by task name.
    return run_task(sys.argv[1:] if argv is None else argv, {"backtest": backtest, "data": data, "install": install})


if __name__ == "__main__":
    sys.exit(main())
