"""CLI projection over the Runtime Host application peer (``/peer``, D49)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import sys
from typing import Any


def dispatch(args: Any) -> int | None:
    if os.environ.get("ALGOROVER_JOB_ID") or os.environ.get("ALGOROVER_RUNTIME_OWNER_PROCESS") == "1":
        return None
    client = _client()
    if client is None:
        return None
    operation: str | None = None
    arguments: dict[str, Any] = {}
    if args.command == "auth" and args.action == "status":
        operation = "identity.status.get"
    elif args.command == "auth" and args.action == "login":
        raise ValueError("LOGIN_REQUIRES_DASHBOARD: open the Live Dashboard to sign in")
    elif args.command == "ui":
        value = _execute(client, "dashboard.open", {})
        print(f"AlgoRover dashboard: {_with_language(str(value['url']), getattr(args, 'language', None))}")
        return 0
    elif args.command == "strategies" and args.action == "list":
        operation, arguments = "strategy.installed.list", {"limit": 100}
    elif args.command == "runs" and args.action == "list":
        operation, arguments = "backtest.result.list", {"limit": 100}
    elif args.command == "runs" and args.action == "show" and args.run_id:
        operation, arguments = "backtest.result.get", {"run_ref": args.run_id}
    elif args.command == "data" and args.action == "pull":
        request = {
            "venue": args.venue,
            "instrument": args.instrument,
            "data_type": args.data_type,
            "bar_type": args.bar_type,
            "adapter_set": list(args.adapter_set),
        }
        if args.start is not None or args.end is not None:
            request.update(start=args.start, end=args.end)
        else:
            request["days"] = args.days
        operation, arguments = "data.prepare.start", {
            "request": request,
            "idempotency_key": "cli-data-" + secrets.token_urlsafe(18),
        }
    elif args.command == "backtest" and args.set:
        # Installed strategies run as saved; a parameter change is a custom strategy revision.
        raise ValueError("STRATEGY_OVERRIDES_REMOVED: --set only works in a development checkout; "
                         "save the change as a custom strategy (custom_strategy.*) and backtest that revision")
    elif args.command == "backtest" and _simple_backtest(args):
        from algorover.platform.paths import active_account_key, strategies_state_root

        marker = strategies_state_root() / str(args.strategy) / ".marketplace.json"
        if marker.is_symlink() or not marker.is_file():
            return None
        identity = json.loads(marker.read_text(encoding="utf-8"))
        slug, version = identity.get("slug"), identity.get("version")
        if not isinstance(slug, str) or not isinstance(version, str):
            return None
        overrides: dict[str, Any] = {}
        if args.venue:
            overrides["venue"] = args.venue
        if args.days is not None:
            overrides["period_days"] = args.days
        preset = args.preset or "default"
        workspace = _workspace_override(client, args)
        if workspace is not None:
            preset = str(args.workspace_configuration)
            overrides["workspace"] = workspace
        account_ref = active_account_key()
        configuration = _execute(client, "strategy.configuration.resolve", {
            "strategy_slug": slug,
            "strategy_version": version,
            "preset": preset,
            "overrides": overrides,
            "account_ref": account_ref,
        })
        operation = "backtest.run.start"
        arguments = {
            "strategy_slug": slug,
            "strategy_version": version,
            "package_digest": configuration["package_digest"],
            "config_schema_digest": configuration["config_schema_digest"],
            "preset": preset,
            "overrides": overrides,
            "account_ref": account_ref,
            "idempotency_key": "cli-backtest-" + secrets.token_urlsafe(18),
        }
    elif args.command == "marketplace" and args.action == "search":
        operation = "catalog.strategy.search"
        arguments = {
            "recommendable_only": False,
            "locale": args.locale or "en",
            "limit": 25,
        }
        if args.sort is not None:
            arguments["sort"] = args.sort
        if args.query:
            arguments["query"] = args.query
        for key, value in {
            "asset": args.asset,
            "venue": args.venue,
            "category": args.category,
            "data_type": args.data_type,
            "risk_profile": args.risk_profile,
            "min_capacity_usd": args.min_capacity_usd,
        }.items():
            if value not in {None, ""}:
                arguments[key] = value
    elif args.command == "marketplace" and args.action == "inspect" and args.query and args.version:
        # Display text in the chosen language (the MCP inspect contract carries no locale).
        operation, arguments = "catalog.strategy.detail", {"slug": args.query, "version": args.version, "locale": args.locale or "en"}
    elif args.command == "marketplace" and args.action == "install" and args.query and args.version:
        operation, arguments = "strategy.install", {"strategy_slug": args.query, "strategy_version": args.version, "idempotency_key": _install_key()}
    if operation is None:
        return None
    print(json.dumps(_execute(client, operation, arguments), ensure_ascii=False, indent=2))
    return 0


def _client():
    runtime_id = _unified_runtime_id()
    if runtime_id is None:
        return None
    from algorover_core.peer_client import RuntimePeerClient, default_connection_path

    return RuntimePeerClient(default_connection_path("live"), "live", expected_runtime_id=runtime_id)


def _unified_runtime_id() -> str | None:
    """Id of the unified Runtime this process runs from; ``None`` for a development checkout."""
    raw_root = os.environ.get("ALGOROVER_RUNTIME_ROOT")
    profile = os.environ.get("ALGOROVER_RUNTIME_PROFILE")
    if raw_root is None:
        prefix = Path(sys.prefix).resolve()
        candidate = prefix.parent.parent
        if prefix != candidate / "runtime" / "python":
            if profile is None:
                return None
            raise ValueError("RUNTIME_PROCESS_STALE: unified Runtime root is missing")
        if not (candidate / "RUNTIME.json").is_file():
            raise ValueError("RUNTIME_INCOMPLETE: unified Runtime manifest is missing")
        root = candidate
    else:
        root = Path(raw_root)
    if profile not in {None, "live"}:
        raise ValueError("RUNTIME_PROCESS_STALE: unified Runtime profile is invalid")
    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
        raise ValueError("RUNTIME_PROCESS_STALE: unified Runtime root is invalid")
    root = root.resolve(strict=True)
    manifest_path = root / "RUNTIME.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("RUNTIME_INCOMPLETE: unified Runtime manifest is missing")
    try:
        from algorover_core.contracts.runtime_manifest import RuntimeManifestEnvelope

        manifest = RuntimeManifestEnvelope.from_dict(
            json.loads(
                manifest_path.read_text(encoding="utf-8"),
                parse_constant=lambda item: (_ for _ in ()).throw(ValueError(item)),
            )
        )
    except (ImportError, OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as error:
        raise ValueError("RUNTIME_INCOMPLETE: unified Runtime manifest is invalid") from error
    if (
        "live" not in {item.value for item in manifest.payload.profiles}
        or manifest.payload.python.implementation != "cpython"
        or manifest.payload.python.abi != "cp312"
        or not manifest.payload.python.isolated
        or manifest.payload.python.user_site_enabled
    ):
        raise ValueError("RUNTIME_VERSION_MISMATCH: unified Runtime identity is invalid")
    prefix = (root / "runtime" / "python").resolve()
    executable = (root / manifest.payload.python.executable).resolve()
    package = Path(__file__).resolve()
    if (
        Path(sys.prefix).resolve() != prefix
        or Path(sys.executable).resolve() != executable
        or not executable.is_file()
        or prefix not in package.parents
    ):
        raise ValueError("RUNTIME_PROCESS_STALE: process does not use unified Runtime Python")
    return manifest.runtime_id


def _execute(client, operation_id: str, arguments: dict[str, Any]) -> dict[str, Any]:
    descriptor = client.operation(operation_id, include_output_schema=False)
    if operation_id == "catalog.strategy.search":
        from algorover_core.peer_client import CATALOG_SEARCH_TIMEOUT_SECONDS

        previous_timeout = getattr(client, "timeout", None)
        client.timeout = CATALOG_SEARCH_TIMEOUT_SECONDS
        try:
            result = client.execute(operation_id, str(descriptor["schema_revision"]), arguments)
        finally:
            if previous_timeout is None:
                try:
                    del client.timeout
                except AttributeError:
                    pass
            else:
                client.timeout = previous_timeout
    else:
        result = client.execute(operation_id, str(descriptor["schema_revision"]), arguments)
    outcomes = result.get("outcomes")
    if not isinstance(outcomes, list) or len(outcomes) != 1 or not isinstance(outcomes[0], dict):
        raise RuntimeError("Runtime Host returned an invalid CLI outcome")
    outcome = outcomes[0]
    if outcome.get("status") not in {"completed", "accepted"}:
        failure = outcome.get("failure")
        code = failure.get("code") if isinstance(failure, dict) else "runtime_peer_failed"
        raise RuntimeError(str(code))
    return outcome.get("output") if isinstance(outcome.get("output"), dict) else {
        "status": outcome.get("status"),
        "job_ref": outcome.get("job_ref"),
    }


def _install_key() -> str:
    # A new explicit command may target changed content at the same version.
    # Transport retries within this invocation keep this one generated key.
    return "cli-install-" + secrets.token_urlsafe(24)


def _simple_backtest(args: Any) -> bool:
    if args.start or args.end or args.config_path or args.skip_chart:
        return False
    if args.days not in {None, 30, 90, 365}:
        return False
    if args.workspace_configuration is not None:
        return args.workspace_revision is not None and args.workspace_digest is not None
    return not any(
        getattr(args, name, None) is not None
        for name in (
            "workspace_configuration", "workspace_revision", "workspace_digest",
            "starting_balance", "leverage", "order_fraction", "max_total_exposure_fraction",
            "max_equivalent_leverage", "maker_fee_bps", "taker_fee_bps",
        )
    )


def _workspace_override(client, args: Any) -> dict[str, Any] | None:
    name = getattr(args, "workspace_configuration", None)
    if name is None:
        return None
    revision = getattr(args, "workspace_revision", None)
    digest = getattr(args, "workspace_digest", None)
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0 or not isinstance(digest, str):
        raise RuntimeError("workspace identity is invalid")
    projected = _execute(client, "workspace.configuration.get", {
        "strategy": str(args.strategy),
        "configuration": str(name),
        "locale": "en",
        "period_days": getattr(args, "days", None),
    })
    workspace = projected.get("workspace")
    if not isinstance(workspace, dict) or projected.get("workspace_revision") != revision or projected.get("workspace_digest") != digest:
        raise RuntimeError("workspace_identity_changed")
    active = workspace.get("active_configuration")
    if not isinstance(active, dict) or not isinstance(active.get("base_config_sha256"), str):
        raise RuntimeError("workspace identity is invalid")
    return {
        "configuration": str(name),
        "revision": revision,
        "base_config_sha256": active["base_config_sha256"],
        "workspace_digest": digest,
        "period_days": getattr(args, "days", None),
    }


def _with_language(url: str, language: str | None) -> str:
    """The Dashboard URL with ``?lang=`` so the page opens in ``language`` (the fragment stays last)."""
    from urllib.parse import quote

    from algorover.platform.locale import normalize_supported_locale

    locale = normalize_supported_locale(language) if language else None
    if not locale:
        return url
    base, separator, fragment = url.partition("#")
    return f"{base}{'&' if '?' in base else '?'}lang={quote(locale)}{separator}{fragment}"
