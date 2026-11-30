"""Live product operations: a dispatch table over ``algorover.services``.

Each request runs with its own account binding (decision D17). Trading is not an
operation of this product: ``trading.*`` is bound by the Host to the trading service
(docs/architecture/design/05 section 1.1).
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any, Callable

from algorover_core.runtime_jobs import JobExecutor, RuntimeJobError
from algorover_core.runtime_operations import OwnerFailure, OwnerResult

from algorover.platform.paths import bound_account, state_root
from algorover.services.activities import ActivitiesService
from algorover.services.backtests import BacktestService
from algorover.services.catalog import CatalogService
from algorover.services.credentials import CredentialsService
from algorover.services.custom_strategies import CustomStrategyService
from algorover.services.diagnostics import DiagnosticsService
from algorover.services.funding import FundingService
from algorover.services.identity import IdentityService
from algorover.inspection import Inspection
from algorover.services.install import MARKETPLACE_FAILURES, InstallService
from algorover.services.jobs import JobsService
from algorover.services.network_proxy import NetworkProxyService
from algorover.services.run_retention import RunRetentionService
from algorover.services.runtime_status import app_config, runtime_status
from algorover.services.strategy_access import StrategyAccessService
from algorover.services.telemetry import TelemetryService
from algorover.services.venue_availability import VenueAvailabilityService
from algorover.services.workspace import WorkspaceService


_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_READ, _APPLIED, _RESULT = "read", "applied", "result"
# operation id -> (result kind, service attribute, method). ``_RESULT`` handlers return
# an ``OwnerResult`` themselves (jobs answer ``accepted``).
OPERATIONS: dict[str, tuple[str, str, str]] = {
    "catalog.strategy.discover": (_READ, "catalog", "discover"),
    "catalog.strategy.search": (_READ, "catalog", "search"),
    "catalog.strategy.browse": (_READ, "catalog", "browse"),
    "catalog.strategy.inspect": (_READ, "catalog", "inspect"),
    "catalog.strategy.detail": (_READ, "catalog", "detail"),
    "catalog.strategy.recommend": (_READ, "catalog", "recommend"),
    "catalog.strategy.access": (_READ, "access", "access"),
    "market.volatility.get": (_READ, "catalog", "volatility"),
    "market.funding.opportunities": (_READ, "funding", "opportunities"),
    "redeem.code.resolve": (_READ, "access", "resolve"),
    "redeem.code.claim": (_APPLIED, "access", "claim"),
    "strategy.entitlement.check": (_READ, "access", "entitlements"),
    "connection.list": (_READ, "credentials", "connections"),
    "identity.status.get": (_READ, "identity", "status_operation"),
    "identity.profile.get": (_READ, "identity", "profile"),
    "identity.logout": (_APPLIED, "identity", "logout"),
    "account.referral.get": (_READ, "identity", "referral"),
    "identity.login.start": (_APPLIED, "identity", "login_start"),
    "identity.login.email.request": (_APPLIED, "identity", "login_email_request"),
    "identity.login.referral.set": (_APPLIED, "identity", "login_referral_set"),
    "identity.login.email.confirm": (_APPLIED, "identity", "login_email_confirm"),
    "identity.login.email.resend": (_APPLIED, "identity", "login_email_resend"),
    "identity.login.google.open": (_APPLIED, "identity", "login_google_open"),
    "identity.login.google.status": (_READ, "identity", "login_google_status"),
    "identity.login.cancel": (_APPLIED, "identity", "login_cancel"),
    "runtime.status.get": (_READ, "runtime", "status"),
    "app.config.get": (_READ, "runtime", "config"),
    "app.activities.list": (_READ, "activities", "list"),
    "strategy.installed.view": (_READ, "install", "installed_view"),
    "strategy.uninstall": (_APPLIED, "install", "uninstall"),
    "marketplace.history.list": (_READ, "install", "history"),
    "marketplace.history.delete": (_APPLIED, "install", "clear_history"),
    "credentials.list": (_READ, "credentials", "list"),
    "credentials.save": (_APPLIED, "credentials", "save"),
    "credentials.delete": (_APPLIED, "credentials", "delete"),
    "credentials.test": (_READ, "credentials", "test"),
    "credentials.test.unsaved": (_READ, "credentials", "test_unsaved"),
    "network.proxy.get": (_READ, "network_proxy", "get"),
    "network.proxy.set": (_APPLIED, "network_proxy", "set"),
    "telemetry.behavior.record": (_APPLIED, "telemetry", "record"),
    "data.catalog.status": (_READ, "backtests", "data_catalog_status"),
    "data.prepare.start": (_RESULT, "backtests", "start_data_prepare"),
    "strategy.installed.list": (_READ, "install", "installed"),
    "strategy.display.names": (_READ, "install", "display_names"),
    "strategy.install": (_RESULT, "install", "start_install"),
    "strategy.configuration.resolve": (_READ, "workspace", "resolve_configuration"),
    "strategy.market.discover": (_READ, "workspace", "discover_markets"),
    "strategy.venue.availability": (_READ, "venue_availability", "availability"),
    "workspace.configuration.get": (_READ, "workspace", "workspace_get"),
    "workspace.configuration.open": (_APPLIED, "workspace", "workspace_open"),
    "workspace.configuration.save": (_APPLIED, "workspace", "workspace_save"),
    "workspace.configuration.reset": (_APPLIED, "workspace", "workspace_reset"),
    # Backtest dispatch:
    #   backtest.run.start -> BacktestService.start_backtest, returns OwnerResult.accepted(job_ref);
    #   strategy.configuration.resolve -> WorkspaceService.resolve_configuration;
    #   job.status.get / job.list / job.cancel -> JobsService;
    #   backtest.result.* -> the read methods of BacktestService.
    "backtest.result.list": (_READ, "backtests", "run_list"),
    "backtest.result.get": (_READ, "backtests", "run_get"),
    "backtest.result.view": (_READ, "backtests", "run_view"),
    "backtest.result.fills": (_READ, "backtests", "run_fills"),
    "backtest.result.browse": (_READ, "backtests", "run_browse"),
    "backtest.run.start": (_RESULT, "backtests", "start_backtest"),
    # Backtest result retention settings from the account center (days, runs kept per strategy);
    # the pruning itself runs after a backtest completes and at startup.
    "backtest.retention.get": (_READ, "retention", "get"),
    "backtest.retention.set": (_APPLIED, "retention", "set"),
    "diagnostics.failure.list": (_READ, "diagnostics", "list"),
    "diagnostics.failure.explain": (_READ, "diagnostics", "explain"),
    "job.list": (_READ, "job_operations", "list"),
    "job.status.get": (_READ, "job_operations", "status"),
    "job.cancel": (_APPLIED, "job_operations", "cancel"),
    # Custom strategies (ADR 0016): local copies whose revisions are ordinary installed packages.
    "custom_strategy.list": (_READ, "custom", "list"),
    "custom_strategy.get": (_READ, "custom", "get"),
    "custom_strategy.create": (_APPLIED, "custom", "create"),
    "custom_strategy.draft.read": (_READ, "custom", "draft_read"),
    "custom_strategy.draft.write": (_APPLIED, "custom", "draft_write"),
    "custom_strategy.draft.reset": (_APPLIED, "custom", "draft_reset"),
    "custom_strategy.draft.market": (_RESULT, "custom", "draft_market"),
    "custom_strategy.revision.commit": (_RESULT, "custom", "commit"),
    "custom_strategy.update": (_APPLIED, "custom", "update"),
    "custom_strategy.delete": (_APPLIED, "custom", "delete"),
    "custom_strategy.submit": (_RESULT, "custom", "submit"),
}


class LiveRuntimeOperations:
    def __init__(
        self,
        root: Path | None = None,
        *,
        runtime_id: str,
        capabilities: dict[str, bool] | None = None,
        inspection: Inspection | None = None,
        jobs: JobExecutor | None = None,
        account_owner: Callable[[], str | None] | None = None,
        search_owner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        discover_owner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        inspect_owner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        recommend_owner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        detail_owner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        config_owner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        identity_status_owner: Callable[[], dict[str, Any]] | None = None,
        logout_owner: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        if not _DIGEST.fullmatch(runtime_id):
            raise ValueError("Runtime ID is invalid")
        self.root = (root or state_root()).resolve()
        self.runtime_id = runtime_id
        self.capabilities = dict(capabilities or {"nautilus": True, "longbridge": True})
        self.jobs = jobs or JobExecutor(self.root / "runtime-jobs")
        self.inspection = inspection or Inspection(self.root, runtime_id)
        self.identity = IdentityService(account_owner=account_owner, status_owner=identity_status_owner,
                                        logout_owner=logout_owner)
        self.catalog = CatalogService(self.identity, search_owner=search_owner, discover_owner=discover_owner,
                                      inspect_owner=inspect_owner, recommend_owner=recommend_owner,
                                      strategies_root=lambda: self.install.strategies_root())
        self.credentials = CredentialsService(self.identity, self.inspection)
        self.funding = FundingService()
        self.activities = ActivitiesService()
        self.network_proxy = NetworkProxyService(self.identity)
        self.install = InstallService(self.root, runtime_id, self.identity, self.inspection, self.jobs)
        self.access = StrategyAccessService(self.identity, self.install.strategies_root)
        self.workspace = WorkspaceService(self.install, self.inspection, self.capabilities,
                                          detail_owner=detail_owner, config_owner=config_owner)
        self.venue_availability = VenueAvailabilityService(self.install, self.inspection)
        self.backtests = BacktestService(self.root, self.install, self.workspace, self.jobs, self.access,
                                         self.venue_availability)
        self.retention = RunRetentionService(self.identity, self.root)
        self.custom = CustomStrategyService(self.install, self.inspection)
        self.diagnostics = DiagnosticsService(self.root, self.identity.current_account)
        self.runtime = SimpleNamespace(status=lambda arguments: runtime_status(self.runtime_id, self.capabilities),
                                       config=lambda arguments: app_config(self.runtime_id))
        self.telemetry = TelemetryService()
        self.job_operations = JobsService(self.jobs, self.identity)

    def execute(self, operation_id: str, arguments: dict[str, Any]) -> OwnerResult:
        entry = OPERATIONS.get(operation_id)
        if entry is None:
            raise OwnerFailure("operation_unavailable")
        kind, service, method = entry
        handler = getattr(getattr(self, service), method)
        # A fresh account binding per request: the account is resolved from the session
        # inside the request and released afterwards (decision D17).
        with bound_account(None):
            try:
                value = handler(arguments)
            except RuntimeJobError as error:
                raise OwnerFailure(error.code, retry_safe=error.retry_safe) from error
            except OwnerFailure:
                raise
            except (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError) as error:
                raise OwnerFailure("invalid_product_input") from error
            except Exception as error:
                from algorover.marketplace_client.transport import MarketplaceRequestError

                if isinstance(error, MarketplaceRequestError):
                    # The wait the Marketplace asked for (Retry-After) reaches the page, which names it.
                    wait = None if error.retry_after is None else {"retry_after": error.retry_after}
                    raise OwnerFailure(MARKETPLACE_FAILURES.get(error.code, "service_unavailable"),
                                       retry_safe=error.retryable, parameters=wait) from error
                raise
        if kind == _RESULT:
            return value
        return OwnerResult.read(value) if kind == _READ else OwnerResult.applied(value)


def create_runtime_operations(
    root: Path | None = None,
    *,
    runtime_id: str,
    capabilities: dict[str, bool] | None = None,
    jobs: JobExecutor | None = None,
    prewarm: bool = True,
) -> LiveRuntimeOperations:
    operations = LiveRuntimeOperations(root, runtime_id=runtime_id, capabilities=capabilities, jobs=jobs)
    if prewarm:
        operations.inspection.prewarm_adapters()
        # Saved backtests of every account are pruned once in the background (services/run_retention.py).
        operations.retention.start_startup_sweep()
    return operations
