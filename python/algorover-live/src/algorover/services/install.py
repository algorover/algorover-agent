"""Installed strategy packages: listing, identity, installation, removal, install history."""

from __future__ import annotations

from datetime import datetime
import json
import logging
import math
from pathlib import Path
import re
import shutil
from typing import Any

from algorover_backtest_core.preset_schema import MarketProjectionError, market_projection
from algorover_core.runtime_jobs import JobExecutor, TaskSpec
from algorover_core.runtime_operations import OwnerFailure, OwnerResult

from algorover.services._io import read_json, read_small_json
from algorover.services._tasks import task_environment
from algorover.services._validation import safe_directory
from algorover.services.identity import IdentityService
from algorover.inspection import Inspection
from algorover.custom_strategies.naming import is_custom_identifier, parse_revision_directory
from algorover.packages import listing
from algorover.packages.installed import (
    PackageError,
    installed_manifest,
    installed_package_digest,
    strategy_directory,
)


LOGGER = logging.getLogger("algorover.services.install")
MARKETPLACE_FAILURES = {
    "INVALID_ARGUMENT": "invalid_argument",
    "INVALID_REQUEST": "invalid_request",
    "AUTH_REQUIRED": "auth_required",
    "INVALID_TOKEN": "invalid_token",
    "INSUFFICIENT_SCOPE": "insufficient_scope",
    "CATALOG_COVERAGE_INSUFFICIENT": "catalog_coverage_insufficient",
    "CURSOR_STALE": "cursor_stale",
    "RATE_LIMITED": "rate_limited",
    "SERVICE_UNAVAILABLE": "service_unavailable",
    "AUTH_SERVICE_UNAVAILABLE": "auth_service_unavailable",
    "DOWNLOAD_QUOTA_EXCEEDED": "download_quota_exceeded",
    "DOWNLOAD_QUOTA_UNAVAILABLE": "download_quota_unavailable",
    "VERSION_UNAVAILABLE": "version_unavailable",
    "ENTITLEMENT_REQUIRED": "entitlement_required",
    "REDEEM_CODE_INVALID": "redeem_code_invalid",
    "REDEEM_CODE_ALREADY_USED": "redeem_code_already_used",
    "REDEEM_CODE_DISABLED": "redeem_code_disabled",
    "REDEEM_STRATEGY_UNAVAILABLE": "redeem_strategy_unavailable",
    "REDEEM_STRATEGY_REQUIRED": "redeem_strategy_required",
    "REDEEM_STRATEGY_NOT_ELIGIBLE": "redeem_strategy_not_eligible",
    "REDEEM_CODE_UPGRADE_REQUIRED": "redeem_code_upgrade_required",
}


_HEX = re.compile(r"[0-9a-f]{64}")

class InstallService:
    def __init__(self, root: Path, runtime_id: str, identity: IdentityService, inspection: Inspection,
                 jobs: JobExecutor) -> None:
        self.root = root
        self.runtime_id = runtime_id
        self.identity = identity
        self.inspection = inspection
        self.jobs = jobs

    # -- identity of installed packages ---------------------------------------------------

    def strategies_root(self) -> Path:
        account = self.identity.current_account()
        return self.root / "accounts" / account / "strategies" if account else self.root / "strategies"

    def package_digest(self, slug: str, version: str) -> str:
        try:
            return installed_package_digest(self.strategies_root(), slug, version)
        except PackageError as error:
            raise OwnerFailure(error.code) from error

    def manifest(self, slug: str) -> dict[str, Any]:
        return installed_manifest(self.strategies_root(), slug)

    def directory(self, slug: str) -> Path:
        return strategy_directory(self.strategies_root(), slug)

    # -- operations -----------------------------------------------------------------------

    def installed(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Installed Marketplace strategies. Custom strategy revisions are listed by
        ``custom_strategy.list`` with their names; here they would only be internal ids."""
        limit = int(arguments.get("limit", 50))
        root = self.strategies_root()
        records = []
        if root.is_dir():
            for directory in sorted((path for path in root.iterdir() if path.is_dir() and not path.name.startswith(".")
                                     and not is_custom_identifier(path.name)),
                                    key=lambda path: path.name):
                marker = read_small_json(directory / ".marketplace.json")
                configs = directory / "configs"
                digest = marker.get("package_sha256")
                records.append({
                    "slug": str(marker.get("slug") or directory.name.replace("_", "-")),
                    "version": marker.get("version") if isinstance(marker.get("version"), str) else None,
                    "presets": sorted(path.stem for path in configs.glob("*.json"))[:128] if configs.is_dir() else [],
                    # The package a run must have executed to count for this version (backtest.result.list).
                    "package_digest": f"sha256:{digest}" if isinstance(digest, str) and _HEX.fullmatch(digest) else None,
                })
                if len(records) >= limit:
                    break
        return {"strategies": records}

    def display_names(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """How each language names the given installed strategies, custom revisions included
        (``strategy.display.names``); a strategy that is not installed is left out."""
        from algorover.custom_strategies.display_names import strategy_display_names

        root = self.strategies_root()
        names = {slug: strategy_display_names(root, slug.replace("-", "_"))
                 for slug in dict.fromkeys(str(item) for item in arguments["slugs"])}
        return {"names": {slug: value for slug, value in names.items() if value}}

    def start_install(self, arguments: dict[str, Any]) -> OwnerResult:
        """Download and install in a task process, which also pre-generates the descriptor (D16)."""
        account = self.identity.require_account()
        spec = TaskSpec(kind="strategy.install", module="algorover.task", task="install", arguments={
            "strategy_slug": str(arguments["strategy_slug"]), "strategy_version": str(arguments["strategy_version"]),
            "runtime_id": self.runtime_id}, environment=task_environment(self.root))
        started = self.jobs.start(spec, str(arguments["idempotency_key"]), owner_scope=account)
        return OwnerResult.accepted(started.job_ref)

    # -- browser pages ----------------------------------------------------------------------

    def installed_view(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Installed strategies with their display fields (``strategy.installed.view``)."""
        self.identity.require_account()
        return {"strategies": strategy_records(self.strategies_root(), str(arguments.get("locale") or "en"))}

    def uninstall(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Delete an installed strategy no trading instance uses (``strategy.uninstall``)."""
        from algorover.trading_usage import StrategyUsageUnknown

        self.identity.require_account()
        name = str(arguments["strategy"])
        if is_custom_identifier(name):
            # A revision belongs to its custom strategy: custom_strategy.delete removes them together.
            raise OwnerFailure("invalid_product_input")
        try:
            remove_strategy(self.strategies_root(), name)
        except StrategyUsageUnknown as error:
            raise OwnerFailure("trading_service_unavailable", retry_safe=True) from error
        except StrategyInUse as error:
            raise OwnerFailure("strategy_in_use") from error
        except StrategyHasExposure as error:
            raise OwnerFailure("strategy_has_exposure") from error
        except FileNotFoundError as error:
            raise OwnerFailure("strategy_not_installed") from error
        return {"strategy": name, "removed": True}

    def history(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from algorover.marketplace_client.account import installation_history

        from algorover.custom_strategies.display_names import strategy_display_names

        self.identity.require_account()
        payload = installation_history()
        # The cloud history only knows slugs. A strategy still installed here is named as the rest of
        # the Dashboard names it; one that was removed keeps its slug.
        root = self.strategies_root()
        rows = payload.get("installations")
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and isinstance(row.get("strategy_slug"), str):
                row["display_names"] = strategy_display_names(root, row["strategy_slug"].replace("-", "_"))
        return payload

    def clear_history(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from algorover.marketplace_client.account import clear_installation_history

        self.identity.require_account()
        return clear_installation_history(str(arguments["strategy_slug"]))


def strategy_records(root: Path, locale: str = "en") -> list[dict[str, Any]]:
    """Installed strategies for display, without implementation paths.

    A custom strategy's current revision carries ``custom: {id, revision, label, current}`` and
    its display name; older revisions are left out (``custom_strategy.get`` lists them), so the
    list stays one entry per strategy. Pages that list Marketplace strategies leave them out."""
    if not root.is_dir():
        return []
    customs = _custom_labels(root.parent, locale)
    records = []
    for package in sorted(root.iterdir()):
        if not package.is_dir() or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,79}", package.name):
            continue
        try:
            marketplace = read_json(package / ".marketplace.json", None)
            configs = package / "configs"
            presets = sorted(path.stem for path in configs.glob("*.json")) if configs.is_dir() else []
            default = read_json(configs / "default.json", {}) if configs.is_dir() else {}
            backtest = default.get("backtest") if isinstance(default, dict) else None
            venues = backtest.get("venues") if isinstance(backtest, dict) else None
            venue_count = len(venues) if isinstance(venues, dict) else 0
            record = {
                "name": package.name,
                "presets": presets,
                "source": "marketplace" if marketplace else "local",
                "marketplace": marketplace,
                "venue_model": "multi_venue" if venue_count > 1 else "single_venue" if venue_count == 1 else None,
                "venue_model_supported": venue_count == 1,
            } | strategy_content(package, package.name, locale)
            parsed = parse_revision_directory(package.name)
            if parsed is not None and isinstance(marketplace, dict) and marketplace.get("source") == "custom":
                custom = customs.get(parsed[0])
                if custom is None or custom["current"] != parsed[1]:
                    continue  # an older revision, or one whose custom strategy is being deleted
                record["source"] = "custom"
                record["custom"] = {"id": parsed[0], "revision": parsed[1], "label": custom["label"],
                                    "current": custom["current"] == parsed[1]}
                record["display_name"] = f"{custom['display_name']} r{parsed[1]}"
                record["publisher_backtest"] = None
            records.append(record)
        except OSError:
            LOGGER.warning("unreadable local strategy skipped", extra={
                "event": "dashboard.strategy.invalid", "result": "skipped", "params": {"strategy": package.name}})
    return records


def _custom_labels(account_root: Path, locale: str) -> dict[str, dict[str, Any]]:
    from algorover.custom_strategies import naming
    from algorover.custom_strategies.store import CustomStrategyStore

    store = CustomStrategyStore(account_root, owner_id="")
    records, _ = store.records()
    return {record["id"]: {"label": naming.label_text(record["label"], locale),
                           "display_name": naming.display_name(record["root"]["names"], record["label"], locale),
                           "current": record["current_revision"]} for record in records}


class StrategyInUse(Exception):
    """Trading instances still use the strategy."""


class StrategyHasExposure(Exception):
    """Stopped trading instances of the strategy still hold positions or orders."""


def remove_strategy(root: Path, name: str) -> None:
    """Delete an installed strategy that no trading instance uses or still holds exposure for."""
    from algorover.packages.lock import strategy_operation_lock
    from algorover.trading_usage import strategy_holdings, strategy_instances

    with strategy_operation_lock(name):
        path = safe_directory(root, name)
        if not path.exists():
            raise FileNotFoundError(name)
        if strategy_instances(name):
            raise StrategyInUse(name)
        if strategy_holdings(name):
            raise StrategyHasExposure(name)
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
        listing.forget(root, name)


def _safe_manifest_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value.encode("utf-8")) > 64 * 1024:
        return None
    if any(ord(char) < 32 and char not in "\t\n\r" for char in value):
        return None
    return value


def _publisher_backtest(manifest: dict[str, Any]) -> dict[str, Any] | None:
    benchmark = manifest.get("benchmark")
    evidence = benchmark.get("evidence") if isinstance(benchmark, dict) else None
    if not isinstance(evidence, dict):
        return None
    start = _safe_manifest_text(evidence.get("benchmark_start"))
    end = _safe_manifest_text(evidence.get("benchmark_end"))
    if start is None or end is None:
        return None
    try:
        if datetime.fromisoformat(end.replace("Z", "+00:00")) <= datetime.fromisoformat(start.replace("Z", "+00:00")):
            return None
    except (TypeError, ValueError):
        return None
    metrics: dict[str, int | float] = {}
    for field in ("annualized_return_pct", "max_drawdown_pct", "sharpe"):
        value = evidence.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        try:
            if not math.isfinite(value):
                return None
        except OverflowError:
            return None
        metrics[field] = value
    return {"period": {"start": start, "end": end}, "metrics": metrics}


def strategy_content(package: Path, internal_name: str, locale: str) -> dict[str, Any]:
    """Display text of one package from its manifest, translated when available, and the
    assets its default preset trades."""
    manifest = read_json(package / "marketplace.json", {})
    # The Marketplace's current text of the installed version replaces the package's own.
    manifest = listing.listed(package, manifest if isinstance(manifest, dict) else {})
    english = {field: _safe_manifest_text(manifest.get(field)) for field in ("name", "summary", "description")}
    translated: dict[str, Any] = {}
    translations = manifest.get("translations")
    if isinstance(translations, dict):
        try:
            if len(json.dumps(translations, ensure_ascii=False).encode("utf-8")) > 64 * 1024:
                translations = None
        except (TypeError, ValueError):
            translations = None
    if locale != "en" and isinstance(translations, dict) and isinstance(translations.get(locale), dict):
        translated = translations[locale]
    fields = {field: _safe_manifest_text(translated.get(field)) or english[field]
              for field in ("name", "summary", "description")}
    translated_used = any(_safe_manifest_text(translated.get(field)) for field in fields)
    capacity = manifest.get("capacity") if isinstance(manifest.get("capacity"), dict) else {}
    # The assets come from what the default preset trades, the rule the publisher writes
    # manifest markets by: a custom revision that trades another market shows that market.
    try:
        assets: list[Any] = market_projection(read_json(package / "configs" / "default.json", None))["assets"]
    except MarketProjectionError:
        assets = []
    risk_profile = manifest.get("risk_profile")
    return {
        "display_name": fields["name"] or internal_name,
        "summary": fields["summary"],
        "description": fields["description"],
        "content_locale": locale if translated_used else "en",
        "risk_profile": risk_profile if risk_profile in {"conservative", "balanced", "aggressive"} else None,
        "capacity_usd": capacity.get("usd") if isinstance(capacity.get("usd"), (int, float)) else None,
        "assets": [value for value in assets if isinstance(value, str) and value][:20],
        "publisher_backtest": _publisher_backtest(manifest),
    }
