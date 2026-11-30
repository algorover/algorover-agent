"""Strategy inspection subprocess (docs/architecture/design/02-product-services.md s4).

    python -m algorover.inspect describe-strategy --strategy <name> --package-digest <d> --runtime-id <id> --output <file>
    python -m algorover.inspect describe-adapters --runtime-id <id> --output <file>
    python -m algorover.inspect check-credentials --venue <V> --mode <demo|live> --runtime-id <id> --output <file>
    python -m algorover.inspect venue-listing --venue <V> --mode <demo|live> --runtime-id <id> --output <file>
    python -m algorover.inspect check-package --path <dir> --name <module> --package-digest <d> --runtime-id <id> --output <file>

``check-credentials`` reads ``{"values": {field: value}}`` from standard input: form values
not saved yet replace the saved ones for this check only (they never reach argv or logs).

Everything that must import installed strategy code or NautilusTrader to answer a
product question runs here, never in the Host. The result is written atomically to
``--output`` (the descriptor cache file), so a caller that stopped waiting still finds
it on the next request. The account comes from ``ALGOROVER_ACCOUNT_KEY`` set by the
parent for this child only (decision D17).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import traceback
from typing import Any, get_type_hints
from algorover_core.trading.accounts import MODES

STRATEGY_SCHEMA = "algorover-strategy-descriptor-v1"
ADAPTER_SCHEMA = "algorover-adapter-descriptor-v1"
CREDENTIAL_CHECK_SCHEMA = "algorover-credential-check-v1"
PACKAGE_CHECK_SCHEMA = "algorover-custom-package-check-v1"


def describe_strategy(name: str) -> dict[str, Any]:
    from algorover.strategies.discovery import resolve_strategy

    strategy = resolve_strategy(name)
    return {
        "strategy": strategy.name,
        "strategy_path": strategy.strategy_path,
        "config_path": strategy.config_path,
        "config_schema": strategy.config_cls.json_schema(),
    }


def describe_adapters() -> dict[str, Any]:
    from algorover.venues.adapters import discover_execution_adapters
    from algorover.venues.environment import credential_requirements

    adapters = []
    for adapter in discover_execution_adapters():
        try:
            modes = {mode: credential_requirements(adapter, mode) for mode in MODES}
        except (ImportError, ValueError, TypeError, AttributeError):
            continue
        if not any(modes.values()):
            continue
        adapters.append({
            "venue": adapter.name,
            # "configured" depends on the account, not the runtime: the credentials
            # service answers it from the account's credentials file (decision D18).
            "modes": {mode: [{key: value for key, value in item.items() if key != "configured"} for item in items]
                      for mode, items in modes.items()},
        })
    return {"adapters": sorted(adapters, key=lambda item: item["venue"])}


MAX_PROBLEMS = 50


def check_package(path: Path, name: str, presets: list[str] | None = None) -> dict[str, Any]:
    """Load the package in ``path`` as ``strategies.<name>`` and check it can run.

    Returns ``{"problems": [...], "descriptor": {...} | None}``. Problems say where:
    the file and line of a failed import, the preset and venue of a configuration that
    cannot instantiate. The descriptor is what ``describe-strategy`` would answer for the
    committed revision (its schema check against the presets happens in the caller).
    """
    import importlib.util
    import inspect as python_inspect

    from nautilus_trader.config import StrategyConfig
    from nautilus_trader.trading.strategy import Strategy

    problems: list[dict[str, Any]] = []
    module_key = f"strategies.{name}"
    root = path.resolve()
    # As strategy discovery does: the ``strategies`` package is the directory holding the
    # packages, so imports resolved later (a lazy ``from . import x``) find their parent.
    if "strategies" not in sys.modules:
        import types

        parent = types.ModuleType("strategies")
        parent.__path__ = [str(root.parent)]
        sys.modules["strategies"] = parent
    try:
        spec = importlib.util.spec_from_file_location(module_key, root / "__init__.py",
                                                      submodule_search_locations=[str(root)])
        if spec is None or spec.loader is None:
            raise ImportError("the package cannot be loaded")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_key] = module
        spec.loader.exec_module(module)
    except (Exception, SystemExit) as error:  # the user's code: anything it raises is a finding
        return {"problems": [_load_problem(error, root)], "descriptor": None}

    def defined(base: type) -> list[type]:
        # The rule of strategy discovery: classes the package itself exports.
        return [cls for _, cls in python_inspect.getmembers(module, python_inspect.isclass)
                if issubclass(cls, base) and cls is not base and cls.__module__.startswith(module_key)]

    strategies = defined(Strategy)
    configs = defined(StrategyConfig)
    if len(strategies) != 1:
        problems.append({"kind": "strategy_class", "message":
                         f"the package must export exactly one Strategy subclass; found {sorted(c.__name__ for c in strategies)}"})
    if len(configs) != 1:
        problems.append({"kind": "config_class", "message":
                         f"the package must export exactly one StrategyConfig subclass; found {sorted(c.__name__ for c in configs)}"})
    if problems:
        return {"problems": problems, "descriptor": None}
    strategy_cls, config_cls = strategies[0], configs[0]
    try:
        schema = config_cls.json_schema()
    except Exception as error:
        return {"problems": [{"kind": "schema_error", "exception": type(error).__name__,
                              "message": str(error)[:500]}], "descriptor": None}
    problems.extend(_check_presets(root, strategy_cls, config_cls, presets))
    return {
        "problems": problems[:MAX_PROBLEMS],
        "descriptor": {
            "strategy": name,
            "strategy_path": f"{strategy_cls.__module__}:{strategy_cls.__qualname__}",
            "config_path": f"{config_cls.__module__}:{config_cls.__qualname__}",
            "config_schema": schema,
        },
    }


def _load_problem(error: BaseException, root: Path) -> dict[str, Any]:
    problem: dict[str, Any] = {"kind": "load_error", "exception": type(error).__name__,
                               "message": str(error)[:500], "file": None, "line": None}
    if isinstance(error, SyntaxError) and error.filename:
        location = (error.filename, error.lineno)
    else:
        location = None
        for frame in traceback.extract_tb(error.__traceback__):
            if Path(frame.filename).resolve().is_relative_to(root):
                location = (frame.filename, frame.lineno)
    if location is not None:
        try:
            problem["file"] = Path(location[0]).resolve().relative_to(root).as_posix()
        except ValueError:
            problem["file"] = None
        problem["line"] = location[1]
    return problem


def _check_presets(root: Path, strategy_cls: type, config_cls: type, presets: list[str] | None) -> list[dict[str, Any]]:
    """Every checked preset (all when ``presets`` is None) and each of its venues must
    resolve to one venue whose markets cover the strategy's instruments, and its values
    must instantiate the config class and then the strategy, as backtests and trading
    build it: what only the strategy's own code rejects (one instrument, a timeframe it
    does not trade) fails here instead of when the revision first runs."""
    from algorover_backtest_core.discovery import instantiate_config_class
    from algorover_backtest_core.preset_schema import (
        preset_markets, preset_strategy_values, preset_venue_options, preset_venues, resolve_preset,
        strategy_parameter_values,
    )

    problems: list[dict[str, Any]] = []
    for preset_path in sorted((root / "configs").glob("*.json")):
        preset_name = preset_path.stem
        if presets is not None and preset_name not in presets:
            continue
        try:
            preset = json.loads(preset_path.read_text(encoding="utf-8"))
            if not isinstance(preset, dict):
                raise ValueError("the preset must be a JSON object")
            venues = preset_venue_options(preset) or [None]
        except (OSError, ValueError, TypeError) as error:
            problems.append({"kind": "preset_invalid", "preset": preset_name, "message": str(error)[:300]})
            continue
        for venue in venues:
            where = {"preset": preset_name, "venue": venue}
            try:
                resolved = resolve_preset(preset, venue)
                configured = preset_venues(resolved)
                markets = preset_markets(resolved)
                values = preset_strategy_values(resolved)
            except (ValueError, TypeError) as error:
                problems.append({"kind": "preset_invalid", **where, "message": str(error)[:300]})
                continue
            if len(configured) != 1:
                problems.append({"kind": "venue_count", **where,
                                 "message": f"a preset must configure exactly one venue; found {sorted(configured)}"})
            instruments = {str(market.get("instrument_id", "")).strip() for market in markets}
            for key, value in values.items():
                declared = [value] if key.endswith("instrument_id") and isinstance(value, str) else \
                    value if key.endswith("instrument_ids") and isinstance(value, list) else []
                stray = sorted({str(item).strip() for item in declared if str(item).strip()} - instruments)
                if stray:
                    problems.append({"kind": "market_mismatch", **where, "path": f"strategy.{key}",
                                     "values": stray, "provided": sorted(instruments),
                                     "message": f"instruments {stray} are not in backtest.markets"})
            problems += _listed_market_problems(values, instruments, where)
            unreadable = _bar_type_problems(values, markets, where)
            problems += unreadable
            if any(problem["kind"] == "bar_type_invalid" for problem in unreadable):
                # The config class would only repeat the parse error without saying which part is missing.
                continue
            try:
                config = instantiate_config_class(config_cls, strategy_parameter_values(values, get_type_hints(config_cls)))
                strategy_cls(config=config)
            except Exception as error:
                problems.append({"kind": "parameter_value", **where, "exception": type(error).__name__,
                                 "message": str(error)[:300]})
    return problems


def _listed_market_problems(values: dict[str, Any], instruments: set[str], where: dict[str, Any]) -> list[dict[str, Any]]:
    """A strategy that names its markets in lists (``instrument_ids``) trades what the lists say, while
    the backtest data, the manifest and the deployment legs follow ``backtest.markets``. An instrument
    named twice, or a market left in ``backtest.markets`` after it was taken out of the lists, saves a
    revision whose parts disagree; both are refused. Presets that name one market in single fields may
    load further data markets and are not checked here."""
    lists = {key: [str(item).strip() for item in value] for key, value in values.items()
             if key.endswith("instrument_ids") and isinstance(value, list)}
    if not lists:
        return []
    problems: list[dict[str, Any]] = []
    for key, items in lists.items():
        repeated = sorted({item for item in items if item and items.count(item) > 1})
        if repeated:
            problems.append({"kind": "market_duplicate", **where, "path": f"strategy.{key}", "values": repeated,
                             "message": f"instruments {repeated} are named more than once"})
    named = {item for items in lists.values() for item in items}
    named |= {value.strip() for key, value in values.items() if key.endswith("instrument_id") and isinstance(value, str)}
    unused = sorted(instruments - named - {""})
    if unused:
        problems.append({"kind": "market_unused", **where, "path": "backtest.markets", "values": unused,
                         "provided": sorted(named - {""}),
                         "message": f"backtest.markets loads {unused}, which no instrument parameter of the strategy names"})
    return problems


def _bar_type_problems(values: dict[str, Any], markets: list[dict[str, Any]], where: dict[str, Any]) -> list[dict[str, Any]]:
    """Bar types must be readable and be data the backtest loads: a bar type the markets do not
    provide (another timeframe, another instrument) would run on other data than the strategy asks for."""
    from algorover.custom_strategies.markets import bar_covered, bar_type_problem

    problems: list[dict[str, Any]] = []
    for index, market in enumerate(markets):
        problem = bar_type_problem(market.get("bar_type"))
        if problem is not None:
            problems.append({"kind": "bar_type_invalid", **where, "path": f"backtest.markets[{index}].bar_type", **problem})
    for key, value in values.items():
        declared = [value] if key.endswith("bar_type") and isinstance(value, str) else \
            value if key.endswith("bar_types") and isinstance(value, list) else []
        uncovered = []
        for item in declared:
            problem = bar_type_problem(item)
            if problem is not None:
                problems.append({"kind": "bar_type_invalid", **where, "path": f"strategy.{key}", **problem})
            elif not bar_covered(item, markets):
                uncovered.append(item)
        if uncovered:
            provided = sorted({str(market.get("bar_type", "")) for market in markets})
            problems.append({"kind": "market_mismatch", **where, "path": f"strategy.{key}",
                             "values": uncovered, "provided": provided,
                             "message": f"bar types {uncovered} are not in backtest.markets {provided}"})
    return problems


def write_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Repeating path.name here adds the whole cache filename again and crosses
    # the Win32 limit on the temporary file even when the final path still fits.
    descriptor, temporary = tempfile.mkstemp(prefix=".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, separators=(",", ":"), sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _remove_superseded(path: Path) -> None:
    for sibling in path.parent.glob("*.json"):
        if sibling != path:
            sibling.unlink(missing_ok=True)


def check_credentials(venue: str, mode: str, values: dict[str, str]) -> dict[str, Any]:
    """The credential check with the account's settings, ``values`` overriding saved fields."""
    from algorover.venues.adapters import resolve_adapter
    from algorover.venues.account_environment import load_venue_environment
    from algorover.venues.credential_check import check_credentials as run_check
    from algorover.venues.environment import credential_requirements

    load_venue_environment(venue, mode)
    if values:
        variables = {item["field"]: item["environment_variable"]
                     for item in credential_requirements(resolve_adapter(venue), mode)}
        for field, value in values.items():
            if field in variables and value:
                os.environ[variables[field]] = value
    return run_check(venue, mode)


def venue_listing(venue: str, mode: str, output: Path) -> int:
    """Fetch the instruments ``venue`` lists in ``mode`` into ``output``; a failure goes to the sibling error file.

    The last good listing survives a failed fetch (the Host decides what an old listing is worth), so only
    a success replaces ``output``. Exit status 0 either way: the answer is in the files (PRD 4.7).
    """
    from datetime import datetime, timezone

    from algorover.venues.account_environment import load_venue_environment
    from algorover.venues.credential_check import CheckFailure, classify
    from algorover.venues.listing_fetch import fetch_listing
    from algorover.venues import listing_cache as cache

    now = datetime.now(timezone.utc)
    try:
        load_venue_environment(venue, mode)  # the account proxy only; no credentials are needed
        instrument_ids = fetch_listing(venue, mode)
    except Exception as error:  # noqa: BLE001 - classified below; the child must always leave an answer
        failure = CheckFailure("region_restricted", "HTTP 451", str(error)[:200]) if "HTTP 451" in str(error) \
            else classify(venue, error)
        write_atomic(cache.error_path(output), cache.failure_record(venue, mode, failure.code, failure.detail, now))
        return 0
    write_atomic(output, cache.listing_record(venue, mode, instrument_ids, now))
    cache.error_path(output).unlink(missing_ok=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m algorover.inspect")
    commands = parser.add_subparsers(dest="command", required=True)
    strategy = commands.add_parser("describe-strategy")
    strategy.add_argument("--strategy", required=True)
    strategy.add_argument("--package-digest", required=True)
    adapters = commands.add_parser("describe-adapters")
    credentials = commands.add_parser("check-credentials")
    credentials.add_argument("--venue", required=True)
    credentials.add_argument("--mode", required=True, choices=("demo", "live"))
    listing = commands.add_parser("venue-listing")
    listing.add_argument("--venue", required=True)
    listing.add_argument("--mode", required=True, choices=("demo", "live"))
    package = commands.add_parser("check-package")
    package.add_argument("--path", required=True, type=Path)
    package.add_argument("--name", required=True)
    package.add_argument("--package-digest", required=True)
    package.add_argument("--preset", action="append", dest="presets")
    for command in (strategy, adapters, credentials, listing, package):
        command.add_argument("--runtime-id", required=True)
        command.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.command == "check-package":
        # The result goes to --output; when the package loads, its descriptor is also written
        # into the package's descriptor cache, so the committed revision needs no inspection.
        result = check_package(args.path, args.name, args.presets)
        header = {"schema": PACKAGE_CHECK_SCHEMA, "runtime_id": args.runtime_id, "package_digest": args.package_digest}
        descriptor = result["descriptor"]
        if descriptor is not None and not result["problems"]:
            digest = args.package_digest.removeprefix("sha256:")
            write_atomic(args.path / ".descriptor" / f"{digest[:16]}.json",
                         {"schema": STRATEGY_SCHEMA, "runtime_id": args.runtime_id,
                          "package_digest": args.package_digest, **descriptor})
        write_atomic(args.output, {**header, **result})
        return 0
    if args.command == "venue-listing":
        return venue_listing(args.venue.upper(), args.mode, args.output)
    if args.command == "check-credentials":
        submitted = json.loads(sys.stdin.read() or "{}").get("values") or {}
        header = {"schema": CREDENTIAL_CHECK_SCHEMA, "runtime_id": args.runtime_id}
        write_atomic(args.output, {**header, **check_credentials(args.venue.upper(), args.mode, submitted)})
        return 0
    if args.command == "describe-strategy":
        header = {"schema": STRATEGY_SCHEMA, "runtime_id": args.runtime_id, "package_digest": args.package_digest}
        try:
            body = describe_strategy(args.strategy)
        except Exception as error:  # the strategy's own code failed to load: same package, same result
            traceback.print_exc()
            body = {"error": {"code": "strategy_load_failed", "type": type(error).__name__}}
        write_atomic(args.output, {**header, **body})
        _remove_superseded(args.output)
        return 0
    body = describe_adapters()
    write_atomic(args.output, {"schema": ADAPTER_SCHEMA, "runtime_id": args.runtime_id, **body})
    _remove_superseded(args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
