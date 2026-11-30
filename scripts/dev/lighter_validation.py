#!/usr/bin/env python3
"""Standalone Lighter validation: reconciliation through the official backtest entry and capped testnet fills.

By default ``demo`` only reads the account baseline; testnet orders are created only with an explicit ``--execute-demo``.
Run outputs stay in a Git-ignored directory; credentials, account identifiers and raw account responses are not written into the evidence.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_UP
import json
import hashlib
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urlencode
from urllib.request import ProxyHandler, build_opener
from algorover.venues.bar_history import public_http as bar_history_public_http

ROOT = Path(__file__).resolve().parents[2]
TESTNET = "https://testnet.zklighter.elliot.ai"
DEMO_FIELDS = ("LIGHTER_DEMO_PRIVATE_KEY", "LIGHTER_DEMO_ACCOUNT_INDEX", "LIGHTER_DEMO_API_KEY_INDEX")


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def read_json(url: str, *, proxy: str | None = None) -> dict[str, Any]:
    """Do not propagate URLs that may carry account parameters, or raw server errors."""
    opener = build_opener(ProxyHandler({"http": proxy, "https": proxy}) if proxy else ProxyHandler())
    try:
        with opener.open(url, timeout=30) as response:
            data = json.load(response)
        if not isinstance(data, dict) or data.get("code") != 200:
            raise ValueError("response rejected")
        return data
    except Exception:
        raise RuntimeError("LIGHTER_READ_FAILED") from None


def account_snapshot(account: dict[str, Any]) -> dict[str, Any]:
    """Keep only the fields used for the baseline check, e.g. positions={market_id: signed_quantity}."""
    positions = {}
    for item in account["positions"]:
        absolute = Decimal(str(item["position"]))
        sign = Decimal(str(item["sign"]))
        if not absolute.is_finite() or absolute < 0 or (absolute and sign not in {Decimal(-1), Decimal(1)}):
            raise RuntimeError("ACCOUNT_POSITION_INVALID")
        quantity = absolute * sign
        if quantity:
            positions[str(item["market_id"])] = str(quantity)
    return {"positions": positions, "orders": int(account["total_order_count"]),
            "pending": int(account["pending_order_count"])}


def assert_clean(snapshot: dict[str, Any]) -> None:
    # Standalone validation does not run alongside existing trading; any existing order or position blocks the start.
    if snapshot["positions"] or snapshot["orders"] or snapshot["pending"]:
        raise RuntimeError("ACCOUNT_NOT_FLAT_OR_HAS_ORDERS")


def safe_failure(error: Exception) -> str:
    """Output only this script's error codes; native error text may contain credentials or account identifiers."""
    message = str(error)
    return message if message.isupper() and message.replace("_", "").isalpha() else type(error).__name__


def cleanup_quantity(first: dict[str, Any], second: dict[str, Any], *, market_id: str,
                     confirmed_remaining: Decimal, cached_remaining: Decimal,
                     all_terminal: bool) -> Decimal:
    """Allow cleaning up this round's positive increment only when two independent REST snapshots agree with the fills/cache."""
    if not all_terminal:
        raise RuntimeError("CLEANUP_ORDER_STATE_UNKNOWN")
    if first != second or second["orders"] or second["pending"]:
        raise RuntimeError("CLEANUP_ACCOUNT_UNSTABLE")
    if not second["positions"]:
        if confirmed_remaining or cached_remaining:
            raise RuntimeError("CLEANUP_POSITION_MISMATCH")
        return Decimal(0)
    if set(second["positions"]) != {market_id}:
        raise RuntimeError("CLEANUP_UNRELATED_POSITION")
    quantity = Decimal(second["positions"][market_id])
    if (not quantity.is_finite() or not confirmed_remaining.is_finite() or not cached_remaining.is_finite()
            or quantity <= 0 or quantity > confirmed_remaining or quantity != cached_remaining):
        raise RuntimeError("CLEANUP_POSITION_MISMATCH")
    return quantity


def recovered_order_matches(expected: dict[str, Any], report: dict[str, Any],
                            fills: list[dict[str, Any]]) -> bool:
    """Recovery validation must match the order side, quantity, terminal state and non-duplicated individual fills all at once."""
    quantity = Decimal(expected["filled_quantity"])
    return (quantity > 0 and report["side"] == expected["side"]
            and report["status"] in {"FILLED", "CANCELED", "EXPIRED"}
            and Decimal(report["filled_quantity"]) == quantity
            and bool(fills) and len({fill["trade_id"] for fill in fills}) == len(fills)
            and all(fill["side"] == expected["side"] for fill in fills)
            and sum((Decimal(fill["quantity"]) for fill in fills), Decimal(0)) == quantity)


def fill_window_evidence(timestamps: list[int], *, start_ns: int, end_ns: int) -> dict[str, Any]:
    """Record the closed-interval check of all returned fills; keep no account, order or fill identifiers."""
    if start_ns > end_ns:
        raise ValueError("INVALID_FILL_WINDOW")
    rows = [{"ts_event_ns": timestamp, "in_window": start_ns <= timestamp <= end_ns}
            for timestamp in timestamps]
    return {"window": {"start_ns": start_ns, "end_ns": end_ns}, "fill_timestamps": rows,
            "out_of_window_count": sum(not row["in_window"] for row in rows)}


async def recovery(args: argparse.Namespace) -> dict[str, Any]:
    """Read-only HTTP recovery in a fresh process; deliberately creates no execution client and loads no old mapping."""
    from algorover.platform.env_file import read_env
    from nautilus_trader.adapters.lighter.ids import derive_client_order_index
    from nautilus_trader.core import nautilus_pyo3 as native

    credentials = read_env(args.credentials_file)
    if not all(credentials.get(name) for name in DEMO_FIELDS):
        raise RuntimeError("DEMO_CREDENTIALS_MISSING")
    receipt = json.loads(args.receipt_file.read_text())
    client = native.LighterHttpClient(environment=native.LighterEnvironment.TESTNET,
                private_key=credentials["LIGHTER_DEMO_PRIVATE_KEY"],
                account_index=int(credentials["LIGHTER_DEMO_ACCOUNT_INDEX"]),
                api_key_index=int(credentials["LIGHTER_DEMO_API_KEY_INDEX"]),
                proxy_url=credentials.get("ALGOROVER_PROXY_URL"), timeout_secs=30,
                integrator_attribution=False, resolve_credentials=True)
    await client.request_instruments()
    account = native.AccountId("LIGHTER-VALIDATION")
    instrument = native.InstrumentId.from_str(receipt["instrument"])

    def name(value: Any) -> str:
        return str(getattr(value, "name", value)).rsplit(".", 1)[-1]

    checks = []
    # Give the exchange's history index at most three rounds of visibility waiting; always read-only, never resubmitting orders.
    for attempt in range(3):
        reports = []
        for expected in receipt["orders"]:
            index = derive_client_order_index(expected["client_order_id"])
            report = await client.request_order_status_report(account, instrument,
                        venue_order_id=None, client_order_index=index, max_inactive_pages=3)
            reports.append((expected, index, report))
            await asyncio.sleep(2)
        end_ns = time.time_ns()
        fills = await client.request_fill_reports(account, instrument, start=receipt["start_ns"],
                                                  end=end_ns, max_pages=20)
        window_evidence = fill_window_evidence([int(fill.ts_event) for fill in fills],
                                               start_ns=receipt["start_ns"], end_ns=end_ns)
        checks = []
        for expected, index, report in reports:
            if report is None:
                checks.append({"side": expected["side"], "passed": False, "reason": "ORDER_NOT_FOUND"})
                continue
            matching = [fill for fill in fills if fill.venue_order_id == report.venue_order_id]
            values = [{"side": name(fill.order_side), "quantity": str(fill.last_qty),
                       "trade_id": str(fill.trade_id)} for fill in matching]
            passed = str(report.client_order_id) == str(index) and recovered_order_matches(expected,
                {"side": name(report.order_side), "filled_quantity": str(report.filled_qty),
                 "status": name(report.order_status)}, values)
            checks.append({"side": expected["side"], "passed": passed, "fill_count": len(matching),
                           "filled_quantity": str(report.filled_qty), "derived_client_index_matched": str(report.client_order_id) == str(index)})
        if checks and all(check["passed"] for check in checks) and window_evidence["out_of_window_count"] == 0:
            break
        if attempt < 2:
            await asyncio.sleep(2)
    passed = len(checks) == 2 and all(check["passed"] for check in checks) and window_evidence["out_of_window_count"] == 0
    return {"status": "PASSED" if passed else "FAILED", "kind": "fresh_process_http_history_recovery",
            "process_id": os.getpid(), "writes": 0, "checks": checks, **window_evidence}


def bounded_quantity(*, price: Decimal, minimum: Decimal, min_notional: Decimal,
                     increment: Decimal, budget: Decimal) -> Decimal:
    """Round up to the minimum quantity while keeping the worst-case notional, including 50bps slippage, within the budget."""
    if not all(value.is_finite() and value > 0 for value in (price, minimum, increment, budget)):
        raise ValueError("INVALID_ORDER_BOUNDS")
    if not min_notional.is_finite() or min_notional < 0:
        raise ValueError("INVALID_ORDER_BOUNDS")
    quantity = max(minimum, min_notional * Decimal("1.05") / price)
    quantity = (quantity / increment).to_integral_value(rounding=ROUND_UP) * increment
    if quantity * price * Decimal("1.005") > budget:
        raise ValueError("MINIMUM_ORDER_EXCEEDS_BUDGET")
    return quantity


def compare_runs(first: Path, second: Path) -> dict[str, bool]:
    """Compare the economic results and the individual fills, ignoring the IDs generated on each run."""
    left = json.loads((first / "run.json").read_text())
    right = json.loads((second / "run.json").read_text())
    checks = {key: key in left and key in right and left[key] == right[key]
              for key in ("metrics", "period", "venues", "markets")}
    for name in ("timeseries.json", "market_timeseries.json"):
        checks[name] = json.loads((first / name).read_text()) == json.loads((second / name).read_text())
    for name in ("fills.csv", "positions.csv"):
        def rows(path: Path) -> list[dict[str, str]]:
            with (path / name).open(newline="") as handle:
                return [{key: value for key, value in row.items()
                         if not key.endswith("_id") or key == "instrument_id"}
                        for row in csv.DictReader(handle)]
        checks[name] = rows(first) == rows(second)
    return checks


def history(args: argparse.Namespace, output: Path) -> dict[str, Any]:
    """Matrix of closed bar counts, gaps and incremental repeatability for pure HTTP history against the real catalog."""
    sys.path[:0] = [str(args.backtest_core_source.resolve()), str(ROOT / "python/algorover-live/src"),
                    str(ROOT / "python/algorover-core/src")]
    from algorover.backtesting import download as product_catalog
    from algorover.venues.lighter import history as lighter_history
    from nautilus_trader.persistence.catalog import ParquetDataCatalog
    import nautilus_trader

    start = datetime.fromisoformat(args.start).replace(tzinfo=timezone.utc)
    end = datetime.fromisoformat(args.end).replace(tzinfo=timezone.utc)
    if start >= end or end > datetime.now(timezone.utc):
        raise ValueError("INVALID_CLOSED_HISTORY_WINDOW")
    results = []
    fetch = lighter_history.paced(bar_history_public_http._read_public_json)
    for symbol in ("BTC", "ETH"):
        market = lighter_history.market_details(symbol, fetch)
        if market is None:
            raise RuntimeError("PUBLIC_MARKET_NOT_FOUND")
        for resolution, bar_spec, seconds in (("1d", "1-DAY", 86400), ("4h", "4-HOUR", 14400)):
            instrument = f"{symbol}-PERP.LIGHTER"
            bar_type = f"{instrument}-{bar_spec}-LAST-EXTERNAL"
            step_ms = seconds * 1000
            start_ms, end_ms = int(start.timestamp() * 1000), int(end.timestamp() * 1000)
            if start_ms % step_ms or end_ms % step_ms:
                raise ValueError("HISTORY_WINDOW_NOT_ALIGNED")
            expected = set(range(start_ms, end_ms, step_ms))
            started = time.monotonic()
            raw = lighter_history.history_candles(market_id=int(market["market_id"]), resolution=resolution,
                                                  interval_ms=step_ms, start_ms=start_ms, end_ms=end_ms - step_ms,
                                                  now_ms=int(time.time() * 1000), fetch=fetch)
            raw_events = {row[0] for row in raw}
            missing = sorted(expected - raw_events)
            record: dict[str, Any] = {"symbol": symbol, "resolution": resolution, "expected": len(expected),
                                      "raw_count": len(raw), "raw_unique": len(raw_events),
                                      "raw_missing": len(missing),
                                      "raw_first": datetime.fromtimestamp(min(raw_events) / 1000, timezone.utc).isoformat() if raw_events else None,
                                      "raw_last": datetime.fromtimestamp(max(raw_events) / 1000, timezone.utc).isoformat() if raw_events else None,
                                      "missing_open_times": [datetime.fromtimestamp(value / 1000, timezone.utc).isoformat() for value in missing]}
            destination = output / "catalog" / symbol / resolution
            destination.mkdir(parents=True)
            catalog = ParquetDataCatalog(str(destination))
            copies = []
            for label in ("cold", "repeat"):
                failure = None
                try:
                    # The product catalog uses a closed interval of close times; here that corresponds to the raw open times [start,end).
                    asyncio.run(lighter_history._pull_lighter_bars(catalog_path=destination,
                                instrument_id=instrument, bar_type=bar_type,
                                start=start + timedelta(seconds=seconds), end=end))
                except Exception as error:
                    failure = type(error).__name__
                bars = catalog.bars(bar_types=[bar_type])
                values = sorted((bar.ts_event, str(bar.open), str(bar.high), str(bar.low), str(bar.close), str(bar.volume))
                                for bar in bars)
                events = {row[0] for row in values}
                wanted = {(event + step_ms) * 1_000_000 for event in expected}
                copies.append(values)
                record[label] = {"failure": failure, "count": len(bars), "unique": len(events),
                                 "missing": len(wanted - events), "unexpected": len(events - wanted),
                                 "sha256": hashlib.sha256(json.dumps(values).encode()).hexdigest()}
            record["incremental_stable"] = copies[0] == copies[1]
            record["seconds"] = round(time.monotonic() - started, 3)
            record["status"] = "PASSED" if (
                len(raw) == len(raw_events) == len(expected) and not missing and record["incremental_stable"]
                and all(not record[label]["failure"] and record[label]["count"] == len(expected)
                        and not record[label]["missing"] and not record[label]["unexpected"] for label in ("cold", "repeat"))
            ) else "FAILED"
            results.append(record)
            write_json(output / "history.json", results)
            print(json.dumps({"symbol": symbol, "resolution": resolution, "status": record["status"],
                              "expected": len(expected), "raw_count": len(raw), "catalog_count": len(copies[0])}), flush=True)
    return {"status": "PASSED" if all(row["status"] == "PASSED" for row in results) else "FAILED",
            "kind": "public_history_and_catalog", "nautilus_version": nautilus_trader.__version__,
            "window": {"start": start.isoformat(), "end_exclusive": end.isoformat()}, "matrix": results}


def prepare_strategy(source: Path, home: Path) -> Path:
    """Copy only the Git strategy source; generate this round's preset without modifying the original strategy or user state."""
    target = home / "strategies" / "laguerre_rsi_trend"
    shutil.copytree(source, target, ignore=shutil.ignore_patterns("runs", ".git", "__pycache__", ".venv"))
    preset = json.loads((target / "configs" / "default.json").read_text())
    instrument = "ETH-PERP.LIGHTER"
    bar_type = f"{instrument}-1-HOUR-LAST-EXTERNAL"
    preset["strategy"].update(instrument_id=instrument, bar_type=bar_type)
    preset["backtest"].pop("venue_variants", None)
    preset["backtest"].update(export_artifacts=True, markets=[{
        "instrument_id": instrument, "bar_type": bar_type, "venue": "LIGHTER", "data_type": "bars",
    }], venues={"LIGHTER": {
        "starting_balance": 10000, "base_currency": "USDC", "account_type": "MARGIN",
        "oms_type": "NETTING", "default_leverage": 1, "maker_fee_bps": 0, "taker_fee_bps": 0,
    }})
    write_json(target / "configs" / "lighter_validation.json", preset)
    return target


def backtest(args: argparse.Namespace, output: Path) -> dict[str, Any]:
    home = output / "home"
    strategy = prepare_strategy(args.strategy_source.resolve(), home)
    runs = strategy / "runs"
    runs.mkdir(exist_ok=True)
    module_roots = [args.backtest_core_source.resolve(), ROOT / "python/algorover-live/src",
                    ROOT / "python/algorover-core/src"]
    environment = dict(os.environ, ALGOROVER_HOME=str(home), ALGOROVER_SKIP_AUTH="1",
                       MPLCONFIGDIR=str(output / "mpl-cache"), PYTHONPATH=os.pathsep.join(map(str, module_roots)))
    environment.pop("ALGOROVER_ACCOUNT_KEY", None)
    identity_code = (
        "import json,sys,nautilus_trader,algorover.application.cli,algorover_core,algorover_backtest_core;"
        "print(json.dumps({'python':sys.executable,'nautilus_version':nautilus_trader.__version__,"
        "'nautilus_file':nautilus_trader.__file__,'cli':algorover.application.cli.__file__,"
        "'core':algorover_core.__file__,'backtest_core':algorover_backtest_core.__file__}))"
    )
    identity = json.loads(subprocess.check_output([str(args.python), "-B", "-c", identity_code],
                                                  env=environment, text=True, timeout=60))
    write_json(output / "runtime-identity.json", identity)
    if identity["nautilus_version"] != (ROOT / "vendor/nautilus_trader/VERSION").read_text().strip():
        raise RuntimeError("NAUTILUS_WHEEL_VERSION_MISMATCH")
    expected = {"cli": module_roots[1] / "algorover/application/cli.py",
                "core": module_roots[2] / "algorover_core/__init__.py",
                "backtest_core": module_roots[0] / "algorover_backtest_core/__init__.py"}
    if any(Path(identity[name]).resolve() != path.resolve() for name, path in expected.items()):
        raise RuntimeError("BACKTEST_MODULE_ORIGIN_MISMATCH")
    base = [str(args.python), "-B", "-m", "algorover.cli", "backtest", "laguerre_rsi_trend",
            "--preset", "lighter_validation", "--venue", "LIGHTER",
            "--start", args.start, "--end", args.end, "--skip-chart"]
    collected = []
    for label, command in (("cold", base), ("cache", base + ["--no-download"]),
                           ("task", [str(args.python), "-B", "-m", "algorover.task", "backtest",
                                     "--job", str(output / "job")])):
        if label == "task":
            job = output / "job"
            job.mkdir()
            write_json(job / "spec.json", {"kind": "backtest.start", "task": "backtest", "arguments": {
                "strategy": "laguerre_rsi_trend", "preset": "lighter_validation", "venue": "LIGHTER",
                "start": args.start, "end": args.end,
            }})
        before = set(runs.iterdir())
        started = time.monotonic()
        with (output / f"{label}.log").open("w") as log:
            result = subprocess.run(command, env=environment, stdout=log, stderr=subprocess.STDOUT,
                                    timeout=args.timeout, check=False)
        if result.returncode:
            raise RuntimeError(f"BACKTEST_{label.upper()}_FAILED")
        if label == "task" and json.loads((output / "job/result.json").read_text())["status"] != "completed":
            raise RuntimeError("BACKTEST_TASK_FAILED")
        created = [path for path in set(runs.iterdir()) - before if (path / "run.json").is_file()]
        if len(created) != 1:
            raise RuntimeError("BACKTEST_RUN_COUNT_INVALID")
        with (created[0] / "fills.csv").open(newline="") as handle:
            fills = sum(1 for _ in csv.DictReader(handle))
        if not fills:
            raise RuntimeError("BACKTEST_NO_FILLS")
        collected.append({"entry": label, "run": created[0].name, "fills": fills,
                          "seconds": round(time.monotonic() - started, 3)})
    comparisons = {label: compare_runs(runs / collected[0]["run"], runs / item["run"])
                   for label, item in zip(("cold_cache", "cli_task"), collected[1:])}
    return {"status": "PASSED" if all(all(row.values()) for row in comparisons.values()) else "FAILED",
            "runs": collected, "comparisons": comparisons, "window": {"start": args.start, "end": args.end}}


async def demo(args: argparse.Namespace, output: Path, disposables: list[Any]) -> dict[str, Any]:
    started_ns = time.time_ns()
    os.environ["ALGOROVER_HOME"] = str(output / "demo-home")
    os.environ.pop("ALGOROVER_ACCOUNT_KEY", None)
    os.environ.pop("ALGOROVER_SKIP_AUTH", None)
    from algorover.platform.env_file import read_env

    credentials = read_env(args.credentials_file)
    complete = {name: bool(credentials.get(name)) for name in DEMO_FIELDS}
    result: dict[str, Any] = {"environment": "TESTNET", "credentials_complete": complete,
                              "execution_requested": args.execute_demo, "process_id": os.getpid(), "status": "NOT_RUN"}
    if not all(complete.values()):
        raise RuntimeError("DEMO_CREDENTIALS_MISSING")
    proxy = credentials.get("ALGOROVER_PROXY_URL")
    last_snapshot = 0.0

    async def snapshot() -> dict[str, Any]:
        nonlocal last_snapshot
        # Account REST calls are at least two seconds apart, so a brief propagation delay does not turn into high-frequency polling.
        await asyncio.sleep(max(0.0, 2.0 - (time.monotonic() - last_snapshot)))
        last_snapshot = time.monotonic()
        query = urlencode({"by": "index", "value": credentials["LIGHTER_DEMO_ACCOUNT_INDEX"]})
        payload = await asyncio.to_thread(read_json, f"{TESTNET}/api/v1/account?{query}", proxy=proxy)
        accounts = payload.get("accounts") or []
        if len(accounts) != 1:
            raise RuntimeError("DEMO_ACCOUNT_NOT_FOUND")
        return account_snapshot(accounts[0])

    baseline = await snapshot()
    result["baseline"] = {"nonzero_positions": len(baseline["positions"]),
                           "orders": baseline["orders"], "pending": baseline["pending"]}
    if not args.execute_demo:
        result["status"] = "READ_ONLY"
        return result
    assert_clean(baseline)
    markets = await asyncio.to_thread(read_json, f"{TESTNET}/api/v1/orderBookDetails", proxy=proxy)
    market = next((item for item in markets.get("order_book_details", [])
                   if item.get("symbol") == "BTC" and item.get("market_type") == "perp"), None)
    if market is None:
        raise RuntimeError("TESTNET_BTC_MARKET_MISSING")
    market_id = str(market["market_id"])
    # Inject only the Demo fields into the standalone process; load no production credentials and set no skip-auth switch.
    os.environ.pop("ALGOROVER_SKIP_AUTH", None)
    for name in DEMO_FIELDS:
        os.environ[name] = credentials[name]
    if proxy:
        os.environ["ALGOROVER_PROXY_URL"] = proxy
    from nautilus_trader.config import LiveExecEngineConfig, LoggingConfig, StrategyConfig, TradingNodeConfig
    from nautilus_trader.core import nautilus_pyo3 as native
    from nautilus_trader.live.node import TradingNode
    from nautilus_trader.model.enums import OrderSide
    from nautilus_trader.model.identifiers import InstrumentId
    from nautilus_trader.trading.strategy import Strategy
    from algorover.venues.node_blueprint import build_blueprint

    instrument_id = InstrumentId.from_str("BTC-PERP.LIGHTER")
    blueprint = build_blueprint(venue="LIGHTER", mode="demo", venue_record={"account_type": "MARGIN"},
                                markets=[{"instrument_id": str(instrument_id)}])
    for config in (*blueprint.data_clients.values(), *blueprint.exec_clients.values()):
        if config.environment != native.LighterEnvironment.TESTNET or config.base_url_http or config.base_url_ws:
            raise RuntimeError("TESTNET_ONLY")
    for config in blueprint.exec_clients.values():
        if config.integrator_attribution or config.submit_integrator_approval:
            raise RuntimeError("ATTRIBUTION_MUST_BE_DISABLED")
    config = TradingNodeConfig(data_clients=blueprint.data_clients, exec_clients=blueprint.exec_clients,
                               exec_engine=LiveExecEngineConfig(reconciliation=False),
                               # The Live kernel forbids bypass_logging; OFF keeps the kernel's logging facility without leaking the account.
                               logging=LoggingConfig(log_level="OFF"), timeout_connection=45,
                               timeout_reconciliation=20, timeout_portfolio=20)
    node = TradingNode(config=config)
    disposables.append(node)
    for name, factory in blueprint.data_factories.items():
        node.add_data_client_factory(name, factory)
    for name, factory in blueprint.exec_factories.items():
        node.add_exec_client_factory(name, factory)
    ready = asyncio.Event()

    class RoundTrip(Strategy):
        """Owns exactly one opening order and one reduce-only closing order; never runs cancel_all/flatten."""

        def __init__(self) -> None:
            super().__init__(StrategyConfig(strategy_id="LighterValidation"))
            self.tick = None
            self.owned = []

        def on_start(self) -> None:
            self.subscribe_quote_ticks(instrument_id)

        def on_quote_tick(self, tick: Any) -> None:
            self.tick = tick
            ready.set()

        def place(self, quantity: Decimal, *, close: bool = False) -> Any:
            instrument = self.cache.instrument(instrument_id)
            order = self.order_factory.market(instrument_id, OrderSide.SELL if close else OrderSide.BUY,
                                               instrument.make_qty(quantity), reduce_only=close)
            self.owned.append(order)
            self.submit_order(order)
            return order

    strategy = RoundTrip()
    node.trader.add_strategy(strategy)
    node.build()
    runner = asyncio.create_task(node.run_async())

    async def terminal(order: Any) -> None:
        deadline = time.monotonic() + args.order_timeout
        while not order.is_closed and time.monotonic() < deadline:
            await asyncio.sleep(0.5)
        if not order.is_closed:
            # Cancel only the orders this script recorded; with an unknown submit state, do not retry the open or guess the position.
            if order.is_open:
                strategy.cancel_order(order)
                for _ in range(20):
                    if order.is_closed:
                        break
                    await asyncio.sleep(0.5)
            if not order.is_closed:
                raise RuntimeError("OWN_ORDER_TERMINAL_STATE_UNKNOWN")

    try:
        await asyncio.wait_for(ready.wait(), 60)
        assert_clean(await snapshot())
        instrument = strategy.cache.instrument(instrument_id)
        if instrument is None:
            raise RuntimeError("INSTRUMENT_NOT_LOADED")
        if time.time_ns() - strategy.tick.ts_event > 10_000_000_000:
            raise RuntimeError("QUOTE_TOO_OLD")
        price = Decimal(str(strategy.tick.ask_price))
        quantity = bounded_quantity(price=price, minimum=Decimal(str(instrument.min_quantity)),
                                    min_notional=Decimal(str(instrument.min_notional.as_decimal())),
                                    increment=Decimal(str(instrument.size_increment)), budget=args.max_notional)
        result["requested_notional_cap"] = str(args.max_notional)
        opened = strategy.place(quantity)
        await terminal(opened)
        filled = Decimal(str(opened.filled_qty))
        result["entry_filled_quantity"] = str(filled)
        if not filled:
            raise RuntimeError("ENTRY_NOT_FILLED")
        # Watch both the exchange's REST position and the adapter's fill events, to confirm that what gets closed is this round's increment.
        for _ in range(10):
            state = await snapshot()
            if state["positions"] == {market_id: str(filled)} or (
                set(state["positions"]) == {market_id} and Decimal(state["positions"][market_id]) == filled
            ):
                break
        else:
            raise RuntimeError("POSITION_INCREMENT_MISMATCH")
        closed = strategy.place(filled, close=True)
        await terminal(closed)
        result["exit_filled_quantity"] = str(closed.filled_qty)
        if Decimal(str(closed.filled_qty)) != filled:
            raise RuntimeError("EXIT_NOT_FULLY_FILLED")
        result["status"] = "PASSED"
    except Exception as error:
        result["status"] = "FAILED"
        # Only this script's own stable error codes may be written to disk; a native exception may carry the account or a signed URL.
        result["failure"] = safe_failure(error)
    finally:
        try:
            # Bounded wait for the terminal state of known orders; an unknown state is not guessed and the submit is not retried.
            for order in strategy.owned:
                if order.is_open:
                    strategy.cancel_order(order)
            deadline = time.monotonic() + 10
            while any(not order.is_closed for order in strategy.owned) and time.monotonic() < deadline:
                await asyncio.sleep(0.5)
            all_terminal = all(order.is_closed for order in strategy.owned)
            if not all_terminal:
                raise RuntimeError("CLEANUP_ORDER_STATE_UNKNOWN")
            first, second = await snapshot(), await snapshot()
            confirmed = sum((Decimal(str(order.filled_qty)) * (1 if order.side == OrderSide.BUY else -1)
                             for order in strategy.owned), Decimal(0))
            cached = sum((position.signed_decimal_qty() for position in strategy.cache.positions_open(
                instrument_id=instrument_id, strategy_id=strategy.id)), Decimal(0))
            remainder = cleanup_quantity(first, second, market_id=market_id, confirmed_remaining=confirmed,
                                         cached_remaining=cached, all_terminal=all_terminal)
            if remainder:
                # At most one extra close; the reduce-only quantity does not exceed this round's confirmed filled increment.
                cleanup = strategy.place(remainder, close=True)
                await terminal(cleanup)
                if Decimal(str(cleanup.filled_qty)) != remainder:
                    raise RuntimeError("CLEANUP_PARTIAL_FILL")
                result["cleanup"] = "CLOSED_REMAINDER"
            else:
                result["cleanup"] = "NOT_NEEDED"
        except Exception as error:
            result["cleanup"] = "UNRESOLVED"
            result["cleanup_failure"] = safe_failure(error)
            result["status"] = "FAILED"
        result["baseline_restored"] = False
        for _ in range(5):
            try:
                final = await snapshot()
                if final == baseline:
                    result["baseline_restored"] = True
                    break
            except Exception:
                pass
        if not result["baseline_restored"]:
            result["status"] = "FAILED"
        if result["status"] == "PASSED":
            # Save only the facts that link this round's orders; the restarted child process does not inherit the original execution client or cloid map.
            write_json(output / "recovery-input.json", {"instrument": str(instrument_id), "start_ns": started_ns,
                "orders": [{"client_order_id": str(order.client_order_id), "side": order.side.name,
                            "filled_quantity": str(order.filled_qty)} for order in strategy.owned]})
        try:
            await asyncio.wait_for(node.stop_async(), 45)
            await asyncio.wait_for(runner, 20)
        except (Exception, asyncio.CancelledError):
            pass
        result["node_stopped"] = not node.kernel.is_running()
        if not result["node_stopped"]:
            result["status"] = "FAILED"
        write_json(output / "demo.json", result)
    return result


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--output", type=Path, default=ROOT / ".local" / "lighter-validation")
    commands = result.add_subparsers(dest="command", required=True)
    hist = commands.add_parser("history")
    hist.add_argument("--backtest-core-source", type=Path, required=True)
    hist.add_argument("--start", required=True)
    hist.add_argument("--end", required=True)
    back = commands.add_parser("backtest")
    back.add_argument("--python", type=Path, default=Path(sys.executable))
    back.add_argument("--strategy-source", type=Path, required=True,
                      help="显式指定 laguerre_rsi_trend 策略源码目录")
    back.add_argument("--backtest-core-source", type=Path, required=True,
                      help="显式指定 external backtest core 的 src 目录")
    back.add_argument("--start", required=True)
    back.add_argument("--end", required=True)
    back.add_argument("--timeout", type=int, default=900)
    test = commands.add_parser("demo")
    test.add_argument("--credentials-file", type=Path, required=True)
    test.add_argument("--execute-demo", action="store_true")
    test.add_argument("--max-notional", type=Decimal, default=Decimal("20"))
    test.add_argument("--order-timeout", type=float, default=60)
    restore = commands.add_parser("recovery", help="独立进程只读核对历史订单和成交")
    restore.add_argument("--credentials-file", type=Path, required=True)
    restore.add_argument("--receipt-file", type=Path, required=True)
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.command == "demo" and (not args.max_notional.is_finite() or not Decimal("0") < args.max_notional <= 100):
        raise SystemExit("max-notional must be positive and at most 100 USDC")
    if args.command == "demo" and (not math.isfinite(args.order_timeout) or not 0 < args.order_timeout <= 120):
        raise SystemExit("order-timeout must be positive and at most 120 seconds")
    output = args.output.resolve() / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    output.mkdir(parents=True, mode=0o700)
    started = time.monotonic()
    disposables: list[Any] = []
    try:
        if args.command == "backtest":
            result = backtest(args, output)
        elif args.command == "history":
            result = history(args, output)
        elif args.command == "recovery":
            result = asyncio.run(recovery(args))
        else:
            result = asyncio.run(demo(args, output, disposables))
    except Exception as error:
        # Write no traceback or command line, so credential paths and third-party errors stay out of the validation report.
        result = {"status": "FAILED", "failure": safe_failure(error)}
    finally:
        # Nautilus dispose closes its event loop, so it must be called after asyncio.run returns.
        for node in disposables:
            node.dispose()
    if args.command == "demo" and args.execute_demo and result["status"] == "PASSED":
        # Start a separate interpreter after the old node's stop/dispose, so same-process caches are not taken as recovery evidence.
        command = [sys.executable, "-B", str(Path(__file__).resolve()), "--output", str(output / "recovery"),
                   "recovery", "--credentials-file", str(args.credentials_file.resolve()),
                   "--receipt-file", str(output / "recovery-input.json")]
        try:
            completed = subprocess.run(command, text=True, capture_output=True, timeout=180, check=False)
            recovered = json.loads(completed.stdout.strip().splitlines()[-1])
            result["recovery"] = recovered
            if completed.returncode or recovered.get("status") != "PASSED" or recovered.get("process_id") == os.getpid():
                result["status"] = "FAILED"
        except Exception as error:
            result["status"] = "FAILED"
            result["recovery"] = {"status": "FAILED", "failure": safe_failure(error)}
    result["seconds"] = round(time.monotonic() - started, 3)
    write_json(output / "summary.json", result)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in {"PASSED", "READ_ONLY"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
