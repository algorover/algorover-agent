"""Command-line composition root for AlgoRover Live."""

from __future__ import annotations

import argparse
from datetime import datetime
from datetime import timedelta
from datetime import timezone
import json
import importlib
import os
from pathlib import Path
import shutil
import sys
from time import monotonic
from typing import Any
from typing import Callable

from algorover import __version__
from algorover.platform.env_file import read_env
from algorover.platform.paths import account_credentials_path
from algorover.platform.paths import active_account_key
from algorover.platform.paths import clear_bound_account_key
from algorover.platform.paths import find_run_directory
from algorover.platform.paths import iter_run_directories
from algorover.platform.paths import state_root
from algorover.platform.paths import strategy_runs_path
from algorover.platform.runs import load_run
from algorover.platform.runs import run_status
from algorover.platform.values import parse_assignments
from algorover.platform.logging import configure_logging
from algorover.identity import facade as auth
from algorover.packages import lock as packages_lock
from algorover.packages import repository as packages_repository
from algorover.marketplace_client import account as marketplace_client_account
from algorover.marketplace_client import catalog as marketplace_client_catalog
from algorover.marketplace_client import install as marketplace_client_install
from algorover.marketplace_client import transport as marketplace_client_transport


UTC = timezone.utc
STATE_ROOT = state_root()
# The market data catalog (Nautilus parquet) lives under the product state root and is not split
# by account; every backtest reuses data that was already downloaded.
CATALOG = STATE_ROOT / "catalog"


def _lazy_callable(module_name: str, attribute: str) -> Callable[..., Any]:
    """Delay native imports until a command actually needs them."""
    def invoke(*args: Any, **kwargs: Any) -> Any:
        target = getattr(importlib.import_module(module_name), attribute)
        return target(*args, **kwargs)

    return invoke


execute_backtest = _lazy_callable("algorover.backtesting.backtest", "execute_backtest")
_parse_time = _lazy_callable("algorover.backtesting.download", "parse_time")
pull_data = _lazy_callable("algorover.backtesting.download", "pull_data")
resolve_adapter = _lazy_callable("algorover.strategies.discovery", "resolve_adapter")
resolve_strategy = _lazy_callable("algorover.strategies.discovery", "resolve_strategy")
strategies_root = _lazy_callable("algorover.strategies.discovery", "strategies_root")
strategy_names = _lazy_callable("algorover.strategies.discovery", "strategy_names")
credential_requirements = _lazy_callable("algorover.venues.environment", "credential_requirements")
load_preset = _lazy_callable("algorover.strategies.presets", "load_preset")
preset_backtest_values = _lazy_callable("algorover.strategies.presets", "preset_backtest_values")
preset_names = _lazy_callable("algorover.strategies.presets", "preset_names")
preset_strategy_values = _lazy_callable("algorover.strategies.presets", "preset_strategy_values")
preset_venues = _lazy_callable("algorover.strategies.presets", "preset_venues")
require_pinned_market_arguments = _lazy_callable("algorover.strategies.run_record", "require_pinned_market_arguments")
run_markets = _lazy_callable("algorover.strategies.run_record", "run_markets")
run_venues = _lazy_callable("algorover.strategies.run_record", "run_venues")
workspace_preset = _lazy_callable("algorover.strategies.run_record", "workspace_preset")
workspace_snapshot = _lazy_callable("algorover.strategies.run_record", "workspace_snapshot")
resolve_preset = _lazy_callable("algorover.strategies.presets", "resolve_preset")


def load_env(path: Path) -> None:
    """Load a user-state .env into this CLI process without overwriting explicit values."""
    for key, raw in read_env(path).items():
        os.environ.setdefault(key, raw)


def parse_time(value: str) -> datetime:
    """Parse a timestamp lazily while preserving the typed CLI boundary."""
    parsed = _parse_time(value)
    if not isinstance(parsed, datetime):
        raise TypeError("parse_time must return datetime")
    return parsed


def _add_workspace_execution_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--workspace-configuration", help=argparse.SUPPRESS)
    parser.add_argument("--workspace-revision", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--workspace-digest", help=argparse.SUPPRESS)
    parser.add_argument("--starting-balance", type=float, help=argparse.SUPPRESS)
    parser.add_argument("--leverage", type=float, help=argparse.SUPPRESS)
    parser.add_argument("--order-fraction", type=float, help=argparse.SUPPRESS)
    parser.add_argument("--max-total-exposure-fraction", type=float, help=argparse.SUPPRESS)
    parser.add_argument("--max-equivalent-leverage", type=float, help=argparse.SUPPRESS)
    parser.add_argument("--maker-fee-bps", type=float, help=argparse.SUPPRESS)
    parser.add_argument("--taker-fee-bps", type=float, help=argparse.SUPPRESS)


def _period(args: argparse.Namespace, *, default_days: int = 365) -> tuple[datetime, datetime]:
    end = parse_time(args.end) if args.end else datetime.now(UTC)
    if args.start:
        start = parse_time(args.start)
    else:
        start = end - timedelta(days=args.days if args.days is not None else default_days)
    if start >= end:
        raise ValueError("start must be earlier than end")
    return start, end


def _full_bar_type(instrument: str, value: str) -> str:
    return value if value.startswith(f"{instrument}-") else f"{instrument}-{value}"


def _add_period(parser: argparse.ArgumentParser, *, default_days: int | None = 365) -> None:
    parser.add_argument("--start", help="ISO-8601 UTC start time")
    parser.add_argument("--end", help="ISO-8601 UTC end time")
    parser.add_argument(
        "--days",
        type=int,
        default=default_days,
        help="Rolling period before --end; overridden by --start",
    )


def _add_adapter_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--adapter-set",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Native adapter config value; repeat as needed",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="algorover", description="AlgoRover trading strategy CLI")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    strategies = subparsers.add_parser("strategies", help="List strategies, presets, and settings")
    strategies.add_argument(
        "action",
        choices=["list", "inspect", "presets", "remove"],
        nargs="?",
        default="list",
        help="Operation to perform (default: list)",
    )
    strategies.add_argument("name", nargs="?", help="Local strategy name")
    strategies.add_argument("--confirm", action="store_true", help="Required to remove a local strategy package")

    data = subparsers.add_parser("data", help="Download native historical data into the catalog")
    data.add_argument("action", choices=["pull"], help="Download into the local catalog")
    data.add_argument("--venue", required=True, help="Native adapter name, such as OKX or BINANCE")
    data.add_argument("--instrument", required=True, help="Full Nautilus instrument ID")
    data.add_argument(
        "--data-type",
        choices=["bars", "trades", "quotes", "order-book-depth", "order-book-deltas"],
        default="bars",
        help="Native market data type (default: bars)",
    )
    data.add_argument(
        "--bar-type",
        default="1-HOUR-LAST-EXTERNAL",
        help="Bar specification or full bar type (default: 1-HOUR-LAST-EXTERNAL)",
    )
    _add_period(data)
    _add_adapter_options(data)

    backtest = subparsers.add_parser("backtest", help="Backtest an installed strategy")
    backtest.add_argument("strategy", help="Installed strategy name or import path")
    backtest.add_argument("--config-path", help="Explicit StrategyConfig import path")
    backtest.add_argument("--preset", help="Named strategy configuration; defaults to 'default'")
    backtest.add_argument("--venue", help="Backtest the preset on this venue; defaults to its own")
    backtest.add_argument("--instrument-id", help="Require this computed instrument after venue selection")
    backtest.add_argument("--bar-type", help="Require this computed bar type after venue selection")
    backtest.add_argument(
        "--set",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Override a native strategy setting in a development checkout; repeat as needed "
             "(the Runtime refuses it: save a custom strategy instead)",
    )
    backtest.add_argument(
        "--skip-chart",
        action="store_true",
        help="Skip backtest.png while retaining JSON and CSV artifacts",
    )
    backtest.add_argument(
        "--no-download",
        action="store_true",
        help="Use only the existing catalog and do not download missing market data",
    )
    _add_period(backtest, default_days=None)
    _add_workspace_execution_options(backtest)

    runs = subparsers.add_parser("runs", help="Inspect saved backtest runs")
    runs.add_argument(
        "action",
        choices=["list", "show", "status"],
        nargs="?",
        default="list",
        help="Operation to perform (default: list)",
    )
    runs.add_argument("run_id", nargs="?", help="Saved run ID")

    credentials = subparsers.add_parser(
        "credentials",
        help="Check credentials required by a saved run or native adapter",
    )
    credentials.add_argument("action", choices=["check"], nargs="?", default="check")
    credentials.add_argument(
        "--mode",
        choices=["demo", "live"],
        default="live",
        help="Credential namespace to inspect (default: live)",
    )
    target = credentials.add_mutually_exclusive_group(required=True)
    target.add_argument("--run", dest="run_id", help="Infer the adapter from a saved run")
    target.add_argument("--venue", help="Inspect a native adapter directly")
    target.add_argument("--strategy", help="Infer the adapter from a strategy preset")
    credentials.add_argument("--preset", help="Preset used with --strategy; defaults to 'default'")

    marketplace_parser = subparsers.add_parser("marketplace", help="Search and install public marketplace strategies")
    marketplace_parser.add_argument("action", choices=["search", "inspect", "install", "history", "restore", "clear"])
    marketplace_parser.add_argument("query", nargs="?", default="", help="Full-text search terms for search")
    marketplace_parser.add_argument("--asset", default="", help="Filter by asset or instrument")
    marketplace_parser.add_argument("--venue", default="", help="Filter by venue")
    marketplace_parser.add_argument("--category", default="", help="Filter by category")
    marketplace_parser.add_argument("--data-type", default="", help="Filter by data type")
    marketplace_parser.add_argument("--risk-profile", choices=["conservative", "balanced", "aggressive", "稳健", "平衡", "激进"], help="Risk profile: Conservative/Balanced/Aggressive or 稳健/平衡/激进")
    marketplace_parser.add_argument("--min-capacity-usd", type=float, help="Minimum publisher-declared USD capacity")
    marketplace_parser.add_argument("--sort", choices=["relevance", "published", "return", "drawdown", "sharpe"])
    marketplace_parser.add_argument("--version", help="Exact Marketplace version required for inspect and install")
    marketplace_parser.add_argument("--strategy", help="Strategy slug for restore or cloud-history clear")
    marketplace_parser.add_argument("--locale", default="", help="Marketplace response locale for search and inspect (for example zh-CN)")

    auth_parser = subparsers.add_parser("auth", help="Log in, inspect, or revoke the AlgoRover session")
    auth_parser.add_argument("action", choices=["login", "status", "logout"])
    auth_parser.add_argument("--all", action="store_true", help="Revoke all devices")
    auth_parser.add_argument("--local-only", action="store_true", help="Only remove local credentials")

    ui = subparsers.add_parser("ui", help="Open the local AlgoRover dashboard")
    ui.add_argument("--language", "--lang", help="Dashboard language candidate (for example zh-CN)")
    return parser


def _strategies(args: argparse.Namespace) -> int:
    if args.action == "list":
        for name in strategy_names():
            print(name)
        return 0
    if not args.name:
        raise ValueError(f"strategy name is required for {args.action}")
    if args.action == "remove":
        _preflight_strategy_removal(args.name, args.confirm)
        with packages_lock.strategy_operation_lock(args.name):
            package = strategies_root() / args.name
            _require_unused(args.name, "remove")
            if package.is_dir():
                shutil.rmtree(package)
            else:
                package.unlink()
        print(json.dumps({"removed": args.name}, indent=2))
        return 0
    descriptor = resolve_strategy(args.name)
    available_presets = preset_names(descriptor)
    if args.action == "presets":
        print(json.dumps({"strategy": descriptor.name, "presets": available_presets}, indent=2))
        return 0
    _, default_preset = load_preset(descriptor, None)
    print(
        json.dumps(
            {
                "name": descriptor.name,
                "strategy_path": descriptor.strategy_path,
                "config_path": descriptor.config_path,
                "presets": available_presets,
                "default_preset": default_preset or None,
                "config_schema": descriptor.config_cls.json_schema(),
            },
            indent=2,
            default=str,
        ),
    )
    return 0


def _require_unused(name: str, action: str) -> None:
    """The package repository's in-use check: refuses while trading instances use the strategy."""
    from algorover.trading_usage import require_strategy_unused

    require_strategy_unused(name, action)


def _preflight_strategy_removal(name: str | None, confirmed: bool) -> None:
    if not confirmed:
        raise ValueError("strategy removal requires --confirm")
    if not name or name not in strategy_names():
        raise ValueError(f"unknown local strategy: {name or ''}")
    _require_unused(name, "remove")


def _data(args: argparse.Namespace) -> int:
    pull_market_data(args)
    print(f"Catalog updated: {CATALOG}")
    return 0


def pull_market_data(args: argparse.Namespace) -> dict[str, Any]:
    """Download one instrument's data into the local catalog (CLI ``data pull`` and the data task)."""
    start, end = _period(args)
    bar_type = _full_bar_type(args.instrument, args.bar_type) if args.data_type == "bars" else None
    pull_data(
        catalog_path=CATALOG,
        adapter=resolve_adapter(args.venue),
        instrument_id=args.instrument,
        data_type=args.data_type,
        start=start,
        end=end,
        bar_type=bar_type,
        adapter_options=parse_assignments(args.adapter_set),
    )
    return {"catalog": str(CATALOG), "venue": args.venue.upper(), "instrument": args.instrument,
            "data_type": args.data_type, "start": start.isoformat(), "end": end.isoformat()}


def _attach_run_identity(path: Path, snapshot: dict[str, Any] | None, package_digest: str | None) -> None:
    if snapshot is None and package_digest is None:
        return
    record = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(record, dict):
        raise ValueError("run record is invalid")
    if snapshot is not None:
        record["configuration"] = snapshot
    if package_digest is not None:
        record["package_digest"] = package_digest
    payload = (json.dumps(record, indent=2, default=str) + "\n").encode("utf-8")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _run_package_digest(name: str) -> str | None:
    """The digest of the installed package a run executes; ``None`` for a class path."""
    from algorover.platform.paths import strategies_state_root
    from algorover.packages.installed import PackageError, package_identity

    directory = strategies_state_root() / name
    if not directory.is_dir():
        return None
    try:
        return package_identity(directory)
    except (PackageError, OSError, ValueError):
        return None


def _backtest(args: argparse.Namespace) -> int:
    result = run_backtest(args)
    print(json.dumps({"run_id": result["run_id"], "metrics": result["metrics"]}, indent=2))
    if not args.skip_chart:
        print(f"Chart: {result['directory']}/backtest.png")
    return 0


def run_backtest(args: argparse.Namespace, progress: Any = None) -> dict[str, Any]:
    """Run one backtest (CLI ``backtest`` and the backtest task); returns the saved run.

    ``progress(completed, total, stage, parameters)`` receives the stages of a task run.
    """
    from algorover.backtesting.backtest import (
        BacktestDataPreparationError,
        BacktestReportError,
        BacktestRequest,
    )

    strategy = resolve_strategy(args.strategy, args.config_path)
    package_digest = _run_package_digest(strategy.name)
    preset_name, preset = load_preset(strategy, args.preset)
    preset = resolve_preset(preset, getattr(args, "venue", None))
    preset = workspace_preset(preset, args)
    backtest_values = preset_backtest_values(preset)
    start, end = _period(args, default_days=int(backtest_values.get("days", 365)))
    strategy_values = preset_strategy_values(preset)
    strategy_values.update(parse_assignments(args.set))
    markets = run_markets(preset)
    venues = run_venues(preset)
    require_pinned_market_arguments(markets, args)
    from algorover.platform.paths import strategies_state_root
    from algorover.services._io import read_small_json
    from algorover.venues.preflight import validate_market_currencies

    # The CLI and the task subprocess share this entry point, so the actual preset must be checked
    # again before download/execution; development paths may have no manifest.
    manifest = read_small_json(strategies_state_root() / strategy.name / "marketplace.json")
    for market in markets:
        validate_market_currencies(manifest, market.venue, [market.instrument_id])
    try:
        run_id, metrics = execute_backtest(
            BacktestRequest(
                strategy=strategy,
                markets=markets,
                venues=venues,
                start=start,
                end=end,
                parameters=strategy_values,
                catalog_path=CATALOG,
                runs_path=strategy_runs_path(strategy.name),
                # Preset-level download remains obsolete: ordinary backtests always
                # fill missing data unless the caller explicitly selects an offline run.
                download=not args.no_download,
                export_artifacts=bool(backtest_values.get("export_artifacts", True)),
                export_chart=not args.skip_chart,
                preset_name=preset_name,
                progress=progress,
            ),
        )
    except (BacktestDataPreparationError, BacktestReportError):
        raise
    except Exception as error:
        raise RuntimeError("BACKTEST_EXECUTION_FAILED") from error
    directory = strategy_runs_path(strategy.name) / run_id
    _attach_run_identity(directory / "run.json", workspace_snapshot(args), package_digest)
    # Retention settings (account center): prune only this strategy's old backtests that expired
    # or exceed the count, never the run just written; a failure is only logged.
    from algorover.services.run_retention import after_run

    after_run(strategy.name, run_id)
    return {"run_id": run_id, "metrics": metrics, "strategy": strategy.name, "preset": preset_name,
            "directory": str(directory)}


def _runs(args: argparse.Namespace) -> int:
    """Saved backtest runs. Trading instances are inspected through the trading service."""
    if args.action == "list":
        print(f"{'RUN ID':<28} {'STATUS':<8} {'INSTRUMENT':<28} {'STRATEGY':<24} RETURN")
        for path in sorted(iter_run_directories(), reverse=True):
            record = load_run(path.parent, path.name)
            instruments = ",".join(market["instrument_id"] for market in record.get("markets", []))
            strategy = record["strategy"]["name"]
            result = record.get("metrics", {}).get("return_pct")
            return_text = f"{result:+.2f}%" if result is not None else "-"
            print(f"{path.name:<28} {run_status(record):<8} {instruments:<48} {strategy:<24} {return_text}")
        return 0
    if not args.run_id:
        raise ValueError(f"run ID is required for {args.action}")
    directory = find_run_directory(args.run_id)
    record = load_run(directory.parent, args.run_id)
    if args.action == "status":
        print(run_status(record))
        return 0
    record["status"] = run_status(record)
    print(json.dumps(record, indent=2))
    return 0


def _credentials(args: argparse.Namespace) -> int:
    if args.run_id:
        directory = find_run_directory(args.run_id)
        record = load_run(directory.parent, args.run_id)
        venues = [item["adapter"] for item in record["venues"]]
    else:
        if args.strategy:
            strategy = resolve_strategy(args.strategy)
            _, preset = load_preset(strategy, args.preset)
            venues = list(preset_venues(preset))
        else:
            venues = [args.venue]
    requirements = []
    for venue in venues:
        for item in credential_requirements(resolve_adapter(venue), args.mode):
            item = dict(item)
            item["adapter"] = venue.upper()
            requirements.append(item)
    print(
        json.dumps(
            {
                "adapters": [venue.upper() for venue in venues],
                "mode": args.mode,
                "configured": all(
                    item["configured"] for item in requirements if item["required"]
                ),
                "requirements": requirements,
            },
            indent=2,
        ),
    )
    return 0


def _marketplace(args: argparse.Namespace) -> int:
    if args.action == "history":
        print(json.dumps(marketplace_client_account.installation_history(), indent=2))
        return 0
    if args.action == "restore":
        print(json.dumps(marketplace_client_install.restore(require_unused=_require_unused, strategy_slug=args.strategy or ""), indent=2))
        return 0
    if args.action == "clear":
        if not args.strategy:
            raise ValueError("--strategy is required to clear installation history")
        print(json.dumps(marketplace_client_account.clear_installation_history(args.strategy), indent=2))
        return 0
    if args.action == "search":
        print(json.dumps(marketplace_client_catalog.search(
            query=args.query,
            asset=args.asset,
            venue=args.venue,
            category=args.category,
            data_type=args.data_type,
            risk_profile=args.risk_profile or "",
            min_capacity_usd=args.min_capacity_usd,
            sort=args.sort,
            locale=args.locale,
        ), indent=2))
        return 0
    if not args.query or not args.version:
        raise ValueError("strategy slug and --version are required")
    if args.action == "inspect":
        print(json.dumps(marketplace_client_catalog.inspect(args.query, args.version, locale=args.locale), indent=2))
        return 0
    print(json.dumps(marketplace_client_install.download_and_install(args.query, args.version, require_unused=_require_unused), indent=2))
    return 0


def _auth(args: argparse.Namespace) -> int:
    if args.all and args.local_only:
        raise ValueError("--all and --local-only cannot be combined")
    if args.action == "status":
        print(json.dumps(auth.status(), indent=2))
        return 0
    if args.action == "login":
        print(json.dumps(auth.login(), indent=2))
        return 0
    print(json.dumps(auth.logout(all_devices=bool(args.all), local_only=bool(args.local_only)), indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    clear_bound_account_key()
    logger = configure_logging()
    started = monotonic()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        logger.warning(
            "command rejected by argument parser",
            extra={
                "event": "cli.command.rejected",
                "result": "rejected",
                "duration_ms": round((monotonic() - started) * 1000),
                "params": {"exit_code": exc.code},
            },
        )
        raise
    safe_params = {key: value for key, value in vars(args).items() if key not in {"adapter_set", "set"}}
    logger.info("command started", extra={"event": "cli.command.started", "params": safe_params})
    try:
        from algorover.runtime_peer_cli import dispatch as dispatch_runtime_peer

        peer_result = dispatch_runtime_peer(args)
        if peer_result is not None:
            logger.info("command completed", extra={"event": "cli.command.completed", "result": "success", "duration_ms": round((monotonic() - started) * 1000), "params": safe_params})
            return peer_result
        exempt = args.command in {"auth", "ui"}
        if args.command == "marketplace" and args.action == "install" and args.query and args.version:
            packages_repository.preflight_install(args.query, args.version, require_unused=_require_unused)
        if args.command == "marketplace" and args.action == "clear" and not args.strategy:
            raise ValueError("--strategy is required to clear installation history")
        if args.command == "strategies" and args.action == "remove":
            _preflight_strategy_removal(args.name, args.confirm)
        if args.command == "backtest":
            auth.authorize_backtest()
        elif not exempt and not auth.skip_auth_enabled():
            auth.access_token(interactive=True)
        if auth.skip_auth_enabled():
            load_env(STATE_ROOT / ".env")
        elif active_account_key() is not None:
            load_env(account_credentials_path())
        if args.command == "strategies":
            result = _strategies(args)
        elif args.command == "data":
            result = _data(args)
        elif args.command == "backtest":
            result = _backtest(args)
        elif args.command == "runs":
            result = _runs(args)
        elif args.command == "credentials":
            result = _credentials(args)
        elif args.command == "marketplace":
            result = _marketplace(args)
        elif args.command == "auth":
            result = _auth(args)
        else:
            raise ValueError("RUNTIME_NOT_INSTALLED: the Dashboard is started by the AlgoRover Runtime")
        logger.info("command completed", extra={"event": "cli.command.completed", "result": "success", "duration_ms": round((monotonic() - started) * 1000), "params": safe_params})
        return result
    except marketplace_client_transport.MarketplaceRequestError as exc:
        logger.exception("command failed", extra={"event": "cli.command.failed", "result": "failed", "duration_ms": round((monotonic() - started) * 1000), "params": safe_params})
        print(json.dumps({"error": {"code": exc.code, **exc.public_details()}}, separators=(",", ":")), file=sys.stderr)
        return 1
    except Exception as exc:
        logger.exception("command failed", extra={"event": "cli.command.failed", "result": "failed", "duration_ms": round((monotonic() - started) * 1000), "params": safe_params})
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
