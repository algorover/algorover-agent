"""Backtest runs, data preparation and the local data catalog.

Backtests and data pulls are jobs: this service checks the request and describes the
work as a task spec; the job executor runs ``python -m algorover.task`` in its own
process (docs/architecture/design/10 section 6, decision D21).
"""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from algorover_core.venue_catalog import CATALOG

from algorover.venues.market_data_availability import INSTRUMENT_NOT_LISTED
from algorover_core.trading.quantity_units import valid_unit
from algorover_core.runtime_jobs import JobExecutor, TaskSpec
from algorover.services.run_summary import run_list_item
from algorover_core.runtime_operations import OwnerFailure, OwnerResult

from algorover.platform.runs import run_status
from algorover.services._io import read_json, read_small_json
from algorover.services._tasks import task_environment
from algorover.services._validation import safe_config_name, safe_run_id
from algorover.services.install import InstallService
from algorover.services.network_proxy import refresh_if_enabled
from algorover.services.strategy_access import StrategyAccessService
from algorover.services.venue_availability import VenueAvailabilityService
from algorover.services.workspace import WorkspaceService
from algorover.strategies import preset_files


DATA_TYPES = {"bars", "trades", "quotes", "order-book-depth", "order-book-deltas"}
FILL_PAGE_LIMIT = 200
# The positions.csv columns the result page's price chart marks entries and exits with.
CHART_POSITION_FIELDS = ("instrument_id", "entry", "ts_opened", "ts_closed", "avg_px_open", "avg_px_close")
# How much of trade_report.json is read for its statistics; they take a few kilobytes plus one
# buy-and-hold row per instrument, and the trade list after them is never read.
TRADE_REPORT_HEAD_CHARS = 1024 * 1024


class BacktestService:
    def __init__(self, root: Path, install: InstallService, workspace: WorkspaceService, jobs: JobExecutor,
                 access: StrategyAccessService, availability: VenueAvailabilityService) -> None:
        self.root = root
        self.install = install
        self.workspace = workspace
        self.jobs = jobs
        self.access = access
        self.availability = availability

    # -- runs ---------------------------------------------------------------------------

    def run_list(self, arguments: dict[str, Any]) -> dict[str, Any]:
        limit = int(arguments.get("limit", 50))
        return {"runs": [_run_summary(path) for path in self._run_directories()[:limit]]}

    def run_get(self, arguments: dict[str, Any]) -> dict[str, Any]:
        run_ref = str(arguments["run_ref"])
        matches = [path for path in self._run_directories() if path.name == run_ref]
        if len(matches) != 1:
            raise OwnerFailure("run_not_found")
        value = read_small_json(matches[0] / "run.json", maximum=4 * 1024 * 1024)
        if not value:
            raise OwnerFailure("run_invalid")
        run = {key: value.get(key) for key in (
            "run_id", "mode", "strategy", "markets", "venues", "period", "metrics", "provenance", "execution", "instrument_fees", "assumptions", "market_data_evidence")
            if key in value}
        # What the model explains a result from: closed-trade statistics that run.json does not hold.
        # Runs saved before the report existed have none and answer without the key.
        report = trade_report_summary(matches[0] / "trade_report.json")
        if report is not None:
            run["trade_report"] = report
        return {"run": run}

    def _run_directories(self) -> list[Path]:
        strategies = self.install.strategies_root()
        if not strategies.is_dir():
            return []
        return sorted(
            (run for strategy in strategies.iterdir() if strategy.is_dir()
             for runs in (strategy / "runs",) if runs.is_dir()
             for run in runs.iterdir() if run.is_dir()),
            key=lambda path: path.name, reverse=True)

    # -- jobs ---------------------------------------------------------------------------

    def start_backtest(self, arguments: dict[str, Any]) -> OwnerResult:
        resolved = self.workspace.require_execution_identity(arguments)
        account = self.install.identity.require_account()
        # A redeem-code strategy (or a custom copy of one) backtests only while its entitlement is valid.
        self.access.require_runnable(str(arguments["strategy_slug"]))
        configuration = resolved["resolved_configuration"]
        try:
            prepared = prepare_backtest(self.install.strategies_root(), {
                "strategy": str(arguments["strategy_slug"]).replace("-", "_"),
                "preset": configuration["preset"],
                "venue": configuration["venue"],
                "period_days": configuration["period_days"],
            })
        except BacktestConfigurationError as error:
            raise OwnerFailure(error.code, parameters=error.parameters) from error
        self._require_listed(prepared, configuration)
        refresh_if_enabled()  # query the proxy and create the task only after the preflight constraints pass
        spec = TaskSpec(kind="backtest.start", module="algorover.task", task="backtest", arguments={
            **prepared, "workspace_plan": configuration.get("workspace_plan"),
            "resolved_market": configuration.get("resolved_market")},
            environment=task_environment(self.root))
        started = self.jobs.start(spec, str(arguments["idempotency_key"]), owner_scope=account)
        return OwnerResult.accepted(started.job_ref)

    def _require_listed(self, prepared: dict[str, str], configuration: dict[str, Any]) -> None:
        """A derived venue the selector has disabled is also rejected before the task is created
        when started directly through the API/MCP (EP-435)."""
        from algorover.venues.preflight import preset_markets_from_config

        # The instruments the task backtests: the market fixed by the manifest first, otherwise the
        # markets the preset derives for this venue.
        market = configuration.get("resolved_market")
        markets = [market] if isinstance(market, dict) else preset_markets_from_config(configuration["configuration"]) or []
        missing = self.availability.unlisted_for_backtest(
            prepared["strategy"], prepared["preset"], prepared["venue"], [str(item["instrument_id"]) for item in markets])
        if missing:
            # The same code and parameters as a data preparation failure inside the task, so the
            # page copy and diagnosis rules apply unchanged.
            raise OwnerFailure(INSTRUMENT_NOT_LISTED, parameters={
                "venue": prepared["venue"], "instrument_id": ", ".join(missing)})

    def start_data_prepare(self, arguments: dict[str, Any]) -> OwnerResult:
        refresh_if_enabled()
        spec = TaskSpec(kind="data.prepare", module="algorover.task", task="data",
                        arguments=data_request(dict(arguments["request"])), environment=task_environment(self.root))
        started = self.jobs.start(spec, str(arguments["idempotency_key"]),
                                  owner_scope=self.install.identity.current_account())
        return OwnerResult.accepted(started.job_ref)

    def data_catalog_status(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return _data_catalog_status(self.root / "catalog")

    def run_browse(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Saved runs as full records, newest first, for the browser (``backtest.result.browse``)."""
        limit = max(1, min(int(arguments.get("limit", 200)), 500))
        return {"runs": run_records(self._run_directories()[:limit])}

    def run_view(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """One saved run with series and chart positions for the result page (``backtest.result.view``)."""
        from algorover.custom_strategies.display_names import strategy_display_names

        run_ref = safe_run_id(str(arguments["run_ref"]))
        try:
            directory = self._run_directory(run_ref)
            run = run_detail(directory, run_ref)
        except FileNotFoundError as error:
            raise OwnerFailure("run_not_found") from error
        # run.json only knows the package directory (custom_k7m2q9_r3); the name people read is looked
        # up when the run is shown, so the chat card titles it like the Dashboard does.
        run["strategy_display_names"] = strategy_display_names(self.install.strategies_root(), directory.parent.parent.name)
        return {"run": run}

    def run_fills(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """One page of a saved run's filled orders in fill time order (``backtest.result.fills``)."""
        run_ref = safe_run_id(str(arguments["run_ref"]))
        limit = max(1, min(int(arguments.get("limit", 50)), FILL_PAGE_LIMIT))
        offset = max(0, int(arguments.get("offset", 0)))
        instrument = arguments.get("instrument_id")
        try:
            return run_fills(self._run_directory(run_ref), limit=limit, offset=offset,
                             instrument_id=instrument if isinstance(instrument, str) and instrument else None)
        except FileNotFoundError as error:
            raise OwnerFailure("run_not_found") from error

    def _run_directory(self, run_ref: str) -> Path:
        matches = [path for path in self._run_directories() if path.name == run_ref]
        if len(matches) != 1:
            raise OwnerFailure("run_not_found")
        return matches[0]


class BacktestConfigurationError(ValueError):
    """An explicitly classified preparation failure, safe to expose by code."""

    def __init__(self, code: str, message: str, *, parameters: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.parameters = dict(parameters or {})


def prepare_backtest(strategies: Path, payload: dict[str, Any]) -> dict[str, str]:
    """Backtest window and preset for one installed strategy, from its preset files."""
    from algorover_backtest_core.preset_schema import preset_backtest_values
    from algorover.venues.derivation import resolve_preset

    strategy = str(payload.get("strategy", ""))
    if not (strategies / strategy).is_dir():
        raise BacktestConfigurationError("strategy_not_installed", f"unknown strategy: {strategy}")
    requested_preset = safe_config_name(str(payload.get("preset", "")))
    if requested_preset not in preset_files.preset_names(strategies, strategy):
        raise BacktestConfigurationError("backtest_preset_unknown", f"unknown preset: {requested_preset}")
    preset_name, values = preset_files.load_preset(strategies, strategy, requested_preset)
    venue = str(payload.get("venue", "")).strip().upper()
    resolved = resolve_preset(values, venue)  # reject an unsupported venue before starting a job
    from algorover.venues.preflight import (
        RuntimePreflightError, preset_markets_from_config, validate_market_currencies,
    )

    # The direct API/CLI entry points check the manifest as well; they cannot rely on the frontend
    # selector having allowed it.
    manifest = read_small_json(strategies / strategy / "marketplace.json")
    try:
        for market in preset_markets_from_config(resolved) or []:
            validate_market_currencies(manifest, str(market["venue"]), [str(market["instrument_id"])])
    except RuntimePreflightError as error:
        raise BacktestConfigurationError(error.code, str(error), parameters=error.parameters) from error
    backtest = preset_backtest_values(values)
    requested_days = payload.get("period_days")
    if requested_days is None:
        preset_days = int(backtest.get("days", 365))
        if not 1 <= preset_days <= 5000:
            raise BacktestConfigurationError("backtest_period_invalid", "Preset backtest.days must be between 1 and 5000")
        days = min(preset_days, 90)
    else:
        if isinstance(requested_days, bool) or not isinstance(requested_days, int) or requested_days not in {30, 90, 365}:
            raise BacktestConfigurationError("backtest_period_invalid", "period_days must be 30, 90, or 365")
        days = requested_days
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    return {"strategy": strategy, "preset": preset_name, "venue": venue,
            "start": start.isoformat(), "end": end.isoformat()}


def data_request(request: dict[str, Any]) -> dict[str, Any]:
    """A checked ``data.prepare.start`` request; ``data_request_invalid`` before any job starts."""
    venue = str(request.get("venue", "")).strip().upper()
    instrument = str(request.get("instrument", "")).strip()
    data_type = str(request.get("data_type", "bars"))
    if not venue or not instrument or data_type not in DATA_TYPES:
        raise OwnerFailure("data_request_invalid")
    checked: dict[str, Any] = {"venue": venue, "instrument": instrument, "data_type": data_type,
                               "bar_type": str(request.get("bar_type") or "1-HOUR-LAST-EXTERNAL") if data_type == "bars" else None}
    start_text, end_text = str(request.get("start") or "").strip(), str(request.get("end") or "").strip()
    if start_text or end_text:
        try:
            start, end = _parse_time(start_text), _parse_time(end_text)
        except ValueError as error:
            raise OwnerFailure("data_request_invalid") from error
        if start >= end:
            raise OwnerFailure("data_request_invalid")
        checked.update(start=start.isoformat(), end=end.isoformat())
    else:
        days = request.get("days", 365)
        if type(days) is not int or not 1 <= days <= 5000:
            raise OwnerFailure("data_request_invalid")
        checked["days"] = days
    options = [str(value) for value in request.get("adapter_set", [])]
    profile = CATALOG.get(venue)
    if (profile is not None and profile.history_names_account_type and instrument.endswith(profile.perpetual_suffix)
            and not any(value.split("=", 1)[0].strip() == "account_type" for value in options)):
        options.append(f"account_type={profile.account_type}")
    checked["adapter_set"] = options
    return checked
# -- local run pages (backtest.result.browse / .view / .fills) ---------------------------

def run_records(runs: list[Path]) -> list[dict[str, Any]]:
    """Saved runs for display, newest first; ``runs`` are already the current account's
    (run directories live under the account's strategy root)."""
    records = []
    for path in sorted(runs, reverse=True):
        record = read_json(path / "run.json", None)
        if not isinstance(record, dict):
            continue
        record["run_id"] = path.name
        record["status"] = run_status(record)
        records.append(record)
    return records


def run_detail(directory: Path, run_id: str) -> dict[str, Any]:
    """One saved run with its series and the position fields the price chart marks."""
    run_id = safe_run_id(run_id)
    record = read_json(directory / "run.json", None)
    if record is None:
        raise FileNotFoundError(run_id)
    record["run_id"] = run_id
    record["status"] = run_status(record)
    record["timeseries"] = read_json(directory / "timeseries.json", [])
    record["market_timeseries"] = read_json(directory / "market_timeseries.json", {"markets": []})
    record["positions"] = [{key: row.get(key) for key in CHART_POSITION_FIELDS}
                           for row in _csv_rows(directory / "positions.csv")]
    record["artifacts"] = {"png": (directory / "backtest.png").exists(), "directory": str(directory)}
    return record


def trade_report_summary(path: Path) -> dict[str, Any] | None:
    """``trade_report.json`` without its ``trades`` list; ``None`` when the run has no readable report.

    The list has one row per round trip (tens of thousands on a long run) and backtest-core writes it
    last, so only the head of the file is read and decoding stops at that key. A report whose other
    fields do not fit in the head is treated as unreadable rather than returned in part.
    """
    if path.is_symlink() or not path.is_file():
        return None
    decoder = json.JSONDecoder()
    summary: dict[str, Any] = {}
    try:
        with path.open(encoding="utf-8") as handle:
            text = handle.read(TRADE_REPORT_HEAD_CHARS)
        index = _json_token(text, 0)
        if text[index] != "{":
            return None
        index = _json_token(text, index + 1)
        while text[index] != "}":
            key, index = decoder.raw_decode(text, index)
            index = _json_token(text, index)
            if not isinstance(key, str) or text[index] != ":":
                return None
            if key == "trades":
                break
            summary[key], index = decoder.raw_decode(text, _json_token(text, index + 1))
            index = _json_token(text, index)
            if text[index] == ",":
                index = _json_token(text, index + 1)
            elif text[index] != "}":
                return None
    except (OSError, ValueError, IndexError):  # unreadable, not JSON, or cut off by the head limit
        return None
    return summary or None


def _json_token(text: str, index: int) -> int:
    """The position of the next character that is not JSON whitespace."""
    while text[index] in " \t\r\n":
        index += 1
    return index


def run_fills(directory: Path, *, limit: int, offset: int, instrument_id: str | None = None) -> dict[str, Any]:
    """One page of filled orders (``fills.csv`` has one row per order), oldest fill first.

    Long runs hold tens of thousands of orders, so only sort keys stay in memory: the first
    pass orders them, the second reads just the page rows and ``positions.csv`` is scanned
    once for the page's opening and closing orders.
    """
    if not (directory / "run.json").is_file():
        raise FileNotFoundError(directory.name)
    path = directory / "fills.csv"
    keys: list[tuple[str, int, int]] = []
    instruments: set[str] = set()
    for index, row in enumerate(_csv_rows(path)):
        instrument = row.get("instrument_id") or ""
        instruments.add(instrument)
        if instrument_id is None or instrument == instrument_id:
            keys.append((row.get("ts_last") or "", _order_sequence(row.get("client_order_id")), index))
    keys.sort()
    slots = {index: slot for slot, (_, _, index) in enumerate(keys[offset:offset + limit])}
    page: list[dict[str, str]] = [{} for _ in slots]
    if slots:
        for index, row in enumerate(_csv_rows(path)):
            if index in slots:
                page[slots[index]] = row
    roles = _order_roles(directory / "positions.csv", {row.get("client_order_id") or "" for row in page})
    # Runs saved before quantity units were recorded have none: their quantities stay plain numbers.
    recorded = read_small_json(directory / "run.json", maximum=4 * 1024 * 1024).get("quantity_units")
    units = recorded if isinstance(recorded, dict) else {}
    return {
        "items": [{**_fill_item(row, roles.get(row.get("client_order_id") or "")),
                   "quantity_unit": valid_unit(units.get(row.get("instrument_id") or ""))} for row in page],
        "total": len(keys),
        "has_more": offset + limit < len(keys),
        "instruments": sorted(value for value in instruments if value),
    }


def _csv_rows(path: Path) -> Iterator[dict[str, str]]:
    if not path.exists():
        return
    with path.open(newline="", encoding="utf-8") as handle:
        yield from csv.DictReader(handle)


def _order_sequence(client_order_id: str | None) -> int:
    """The counter ending a Nautilus client order id (``O-20260927-000000-001-000-12``)."""
    tail = (client_order_id or "").rsplit("-", 1)[-1]
    return int(tail) if tail.isdigit() else 0


def _order_roles(path: Path, order_ids: set[str]) -> dict[str, dict[str, Any]]:
    """Which of ``order_ids`` opened or closed a position, with the closed position's realized P&L."""
    roles: dict[str, dict[str, Any]] = {}
    order_ids.discard("")
    if not order_ids:
        return roles
    for row in _csv_rows(path):
        opening, closing = row.get("opening_order_id") or "", row.get("closing_order_id") or ""
        if opening in order_ids:
            roles.setdefault(opening, {})["open"] = True
        if closing in order_ids:
            role = roles.setdefault(closing, {})
            role["close"] = True
            role["realized_pnl"] = row.get("realized_pnl") or None
    return roles


def _fill_item(row: dict[str, str], role: dict[str, Any] | None) -> dict[str, Any]:
    role = role or {}
    action = ("reverse" if role.get("open") and role.get("close") else "open" if role.get("open")
              else "close" if role.get("close") else "adjust")
    return {
        "order_id": row.get("client_order_id") or "",
        "ts": (row.get("ts_last") or "").replace(" ", "T", 1) or None,
        "instrument_id": row.get("instrument_id") or "",
        "side": row.get("side") or None,
        "order_type": row.get("type") or None,
        "quantity": row.get("filled_qty") or None,
        "price": row.get("avg_px") or None,
        "liquidity_side": row.get("liquidity_side") or None,
        # Nautilus writes the commissions list as text: "['0.39928522 USDT']".
        "fees": re.findall(r"'([^']+)'", row.get("commissions") or ""),
        "action": action,
        "realized_pnl": role.get("realized_pnl"),
    }


def _run_summary(path: Path) -> dict[str, Any]:
    return run_list_item(path, read_small_json(path / "run.json", maximum=4 * 1024 * 1024))


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _data_catalog_status(root: Path) -> dict[str, int]:
    if root.is_symlink() or not root.is_dir():
        return {"datasets": 0, "files": 0, "bytes": 0}
    files = [path for path in root.rglob("*.parquet") if path.is_file() and not path.is_symlink()]
    return {"datasets": len({path.parent for path in files}), "files": len(files), "bytes": sum(path.stat().st_size for path in files)}
