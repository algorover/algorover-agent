from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
import json
import logging
from pathlib import Path
from time import monotonic
from typing import Any
from typing import get_type_hints
from urllib.error import HTTPError

from nautilus_trader.common.config import resolve_path

from algorover.venues.bar_history.bars import bar_step
from algorover.venues.bar_history.bars import missing_bar_intervals
from algorover.backtesting.download import pull_data
from algorover.venues.run_requests import MarketRequest
from algorover.venues.run_requests import VenueRequest
from algorover_backtest_core.reporting import export_reports
from algorover.strategies.discovery import StrategyDescriptor
from algorover_backtest_core.models import BacktestRequest as CoreBacktestRequest
from algorover_backtest_core.models import MarketRequest as CoreMarketRequest
from algorover_backtest_core.models import VenueRequest as CoreVenueRequest
from algorover_backtest_core.runner import execute_local_backtest
from algorover.backtesting.strategy_warmup import warmup_start
from algorover.venues.registry import venue_hook
from algorover.venues.quantity_units import quantity_unit
from algorover.venues.market_data_access import MarketDataAccessError, market_data_access_error
from algorover.venues.market_data_availability import MarketDataInsufficientError, MarketDataUnavailableError
from algorover.venues.market_data_availability import LeadingShortfall, NoBarsReturnedError, leading_shortfall


LOGGER = logging.getLogger("algorover.backtesting.backtest")


class BacktestDataPreparationError(RuntimeError):
    """Automatic market-data preparation failed before local execution.

    ``access`` is set when the venue was unreachable from this machine or refused its
    location, which the user fixes on their network rather than in the backtest.
    ``availability`` is set when the venue does not have the data (instrument not listed,
    history starting too late), which the user fixes by choosing another backtest venue.
    ``context`` names the venue, market and window that failed, the error type and the
    HTTP status the venue answered, for a failure that is neither (EP-398); it carries no
    exception message or venue response text. A 401 status means the venue refused the saved
    API credentials, which the user fixes on the credentials page.
    """

    def __init__(
        self,
        message: str,
        access: MarketDataAccessError | None = None,
        availability: MarketDataUnavailableError | None = None,
        context: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.access = access
        self.availability = availability
        self.context = dict(context or {})


# A broker's cash session is closed over weekends and holidays. Five days covers a long
# weekend plus one holiday, so that opening hole is not reported as a late listing.
_BROKER_LEADING_FLOOR = timedelta(days=5)


def _spot_cash(venue: str) -> bool:
    """A crypto cash venue holds the base and the quote, so the engine account is multi-currency."""
    from algorover_core.venue_catalog import CATALOG

    profile = CATALOG.get(venue.upper())
    return profile is not None and profile.asset_class == "crypto" and profile.account_type == "CASH"


def _leading_floor(venue: str) -> timedelta | None:
    """Extra opening tolerance for a broker; other venues keep the one-day floor."""
    from algorover_core.venue_catalog import CATALOG

    profile = CATALOG.get(venue.upper())
    if profile is not None and profile.asset_class == "broker":
        return _BROKER_LEADING_FLOOR
    return None


def _leading_shortfall(
    request: "BacktestRequest", market: Any, gaps: list[tuple[datetime, datetime]] | None = None,
) -> LeadingShortfall | None:
    """Whether the catalog still lacks the first requested bars once the download has run."""
    if gaps is None:
        gaps = list(missing_bar_intervals(request.catalog_path, market.bar_type, request.start, request.end))
    if not gaps:
        return None
    step = bar_step(market.bar_type)
    if step is None:
        return None
    return leading_shortfall(
        gaps, start=request.start, end=request.end, step=step, floor=_leading_floor(market.venue),
    )


_RESIDUAL_GAP_SAMPLES = 3


def _log_residual_gaps(market: Any, gaps: list[tuple[datetime, datetime]]) -> None:
    """Bars still missing after the download are only logged as a warning; they do not fail the backtest.

    The exchange itself may not have these bars (minutes without trades, market closures,
    maintenance; some exchanges never backfill bars missed during an outage), so pulling again
    cannot get them, and failing the backtest would only block strategies that do not care about
    those few bars. A strategy that requires a continuous series raises its own error during
    replay; the close times of the gaps are left here so nobody has to guess which bar it was.
    """
    step = bar_step(market.bar_type)
    if not gaps or step is None:
        return
    missing = sum(int((last - first) / step) + 1 for first, last in gaps)
    samples = [f"{first.isoformat()}..{last.isoformat()}" for first, last in gaps[:_RESIDUAL_GAP_SAMPLES]]
    LOGGER.warning(
        "%s bars of %s are still missing after download, first gaps: %s",
        missing, market.bar_type, ", ".join(samples),
        extra={"event": "backtest.data.residual_gaps", "params": {
            "venue": market.venue, "bar_type": market.bar_type, "missing_bars": missing,
            "gap_count": len(gaps), "first_gaps": samples,
        }},
    )


def _coverage_details(error: MarketDataInsufficientError, market: Any, request: "BacktestRequest") -> MarketDataInsufficientError:
    """Add the actual coverage of this request; when reading the evidence fails, keep the original
    error and do not hide the reason the download failed."""
    from algorover.backtesting.coverage import observed_coverage
    # The SDK may already have given the earliest history date while nothing is stored locally
    # yet; an unknown cache is not treated as proven absence of data.
    if not (request.catalog_path / "data").is_dir() and error.earliest_bar is not None:
        return error
    try:
        error.coverage = observed_coverage(request.catalog_path, market.bar_type, request.start, request.end)
    except Exception as detail_error:  # noqa: BLE001 - a failure to add diagnostics must not replace the main error
        LOGGER.warning("market coverage evidence unavailable: %s", type(detail_error).__name__)
    return error


def _download_context(
    market: Any, window: tuple[datetime, datetime, str] | None, cause: BaseException | None,
) -> dict[str, str]:
    """What a failed download was fetching (EP-432, EP-398): the market, the window (history or warmup) it was
    on, the type of error that failed it and, when the downloader recorded one, the venue endpoint."""
    context = {"instrument_id": market.instrument_id, "bar_type": market.bar_type}
    if window is not None:
        start, end, kind = window
        context.update(window_start=start.isoformat(), window_end=end.isoformat(), window_kind=kind)
    if cause is not None:
        context["error_type"] = type(cause).__name__
        endpoint = getattr(cause, "market_data_endpoint", None)
        if isinstance(endpoint, str) and endpoint:
            context["endpoint"] = endpoint[:200]
    return context


def _preparation_context(
    market: Any, window: tuple[datetime, datetime, str] | None, error: BaseException,
) -> dict[str, str]:
    """``_download_context`` of an unclassified preparation failure, plus the HTTP status when the venue's
    answer is the failure itself or its explicit cause (EP-398). The task turns a 401 into
    ``market_data_authentication_failed``; every other status is information only and the code stays generic.
    An implicit ``__context__`` is not followed: an error raised while a downloader handled an earlier
    answer (Alpaca retries a refused SIP request inside its handler) is not that answer."""
    context = {"venue": market.venue.upper(), **_download_context(market, window, error)}
    current: BaseException | None = error
    for _ in range(8):
        if current is None:
            break
        if isinstance(current, HTTPError):
            context["http_status"] = str(current.code)
            break
        current = current.__cause__
    return context


def _credential_mode(venue: VenueRequest) -> dict[str, str]:
    """Which saved credentials the download used (``demo`` or ``live``), when the backtest venue names one;
    a refused key is then reported with the environment to check."""
    environment = str(venue.adapter_options.get("environment") or "").upper()
    return {"mode": environment.lower()} if environment in {"DEMO", "LIVE"} else {}


def _unavailable_data(
    error: BaseException, market: Any, request: "BacktestRequest",
) -> MarketDataUnavailableError | None:
    """The venue-side data problem behind a download failure, if it is one."""
    if isinstance(error, MarketDataUnavailableError):
        return error
    if isinstance(error, NoBarsReturnedError):
        # The first window came back empty: the history starts later, or does not exist.
        shortfall = _leading_shortfall(request, market)
        if shortfall is not None:
            return MarketDataInsufficientError(
                market.venue, market.instrument_id, market.bar_type, request.start, shortfall.earliest_bar,
            )
    return None


class BacktestReportError(RuntimeError):
    """Report export failed after the backtest engine ran."""


def _export_backtest_reports(*args: Any, **kwargs: Any) -> dict[str, Any] | None:
    try:
        return export_reports(*args, **kwargs)
    except Exception as error:
        raise BacktestReportError("BACKTEST_REPORT_FAILED") from error


@dataclass(frozen=True)
class BacktestRequest:
    strategy: StrategyDescriptor
    markets: tuple[MarketRequest, ...]
    venues: tuple[VenueRequest, ...]
    start: datetime
    end: datetime
    parameters: dict[str, Any]
    catalog_path: Path
    runs_path: Path
    download: bool = True
    export_artifacts: bool = True
    export_chart: bool = True
    preset_name: str | None = None
    # ``progress(completed, total, stage, parameters)`` of the backtest task (stable stage codes).
    progress: Callable[[int, int, str, dict[str, Any]], None] | None = None


def _download_adapter_options(venue: VenueRequest) -> dict[str, Any]:
    """Build automatic download options with only natively supported account types."""
    options = dict(venue.adapter_options)
    config_cls = resolve_path(venue.adapter.data_config_path)
    supported_fields = get_type_hints(config_cls)
    if (
        "account_type" in supported_fields
        and str(venue.account_type).upper() != "MARGIN"
    ):
        options["account_type"] = venue.account_type
    return options


def _prepare_market_data(request: BacktestRequest, market: MarketRequest, venue: VenueRequest, index: int,
                         total_units: int, report: Any, history_start: datetime) -> None:
    """Download what the catalog lacks for one market, then refuse a history that starts too late."""
    # The window being downloaded; when the exchange is unreachable it is returned with the
    # failure, to show which span of data it was (EP-432).
    downloading: tuple[datetime, datetime, str] | None = None
    try:
        # Download only the time ranges missing from the catalog (missing_bar_intervals); each
        # range calls pull_data to write into the catalog.
        # Any failure -> BacktestDataPreparationError -> task error code
        # backtest_data_preparation_failed; an unreachable exchange / region restriction also
        # carries access -> market_data_network_unreachable / market_data_access_restricted.
        windows = list(missing_bar_intervals(request.catalog_path, market.bar_type, request.start, request.end))
        # The warmup bars the strategy's on_start requests by warmup_days (EP-386); they are
        # filled in separately, after the evaluation range, for the span before the first bar.
        warmup = list(missing_bar_intervals(
            # The left bound of the gap query is open; stepping back 1 microsecond is needed to
            # cover the first warmup bar that request_bars includes.
            request.catalog_path, market.bar_type, history_start - timedelta(microseconds=1),
            request.start - timedelta(microseconds=1),
        )) if history_start < request.start else []
        if venue_hook(market.venue.upper(), "history", "MERGES_GAP_WINDOWS"):
            # The venue's downloader covers the span once per market instead of once per gap.
            if windows:
                windows = [(min(start for start, _end in windows), max(end for _start, end in windows))]
            if warmup:
                warmup = [(min(start for start, _end in warmup), max(end for _start, end in warmup))]
        for window, (start, end) in enumerate(windows + warmup):
            report(index, total_units, "downloading_data",
                   {"done": window, "total": len(windows) + len(warmup), "instrument": market.instrument_id[:64]})
            downloading = (start, end, "warmup" if window >= len(windows) else "history")
            try:
                pull_data(
                    catalog_path=request.catalog_path,
                    adapter=venue.adapter,
                    instrument_id=market.instrument_id,
                    data_type=market.data_type,
                    start=start,
                    end=end,
                    bar_type=market.bar_type,
                    adapter_options=_download_adapter_options(venue),
                )
            except (NoBarsReturnedError, MarketDataInsufficientError) as error:
                if window >= len(windows):
                    # A late listing or short history retention is allowed less warmup;
                    # configuration, network and other errors still fail.
                    LOGGER.warning("warmup bars unavailable for %s: %s", market.instrument_id, error)
                    continue
                # A trailing or middle window can be empty after the venue's own
                # day boundary (the latest daily bar is not closed yet). That is
                # not "no history"; only a leading gap still fails the backtest.
                if isinstance(error, NoBarsReturnedError) and _leading_shortfall(request, market) is None:
                    LOGGER.warning(
                        "empty bar window is not a leading gap for %s",
                        market.instrument_id,
                    )
                    continue
                raise
    except Exception as exc:
        access = market_data_access_error(market.venue, exc)
        if access is not None:
            access.context.update(_download_context(market, downloading, access.cause))
        availability = _unavailable_data(exc, market, request)
        if isinstance(availability, MarketDataInsufficientError):
            availability = _coverage_details(availability, market, request)
        raise BacktestDataPreparationError(
            "Automatic market-data preparation failed for "
            f"{market.instrument_id} on {market.venue}: {availability or access or exc}",
            access=access,
            availability=availability,
            context={**_preparation_context(market, downloading, exc), **_credential_mode(venue)},
        ) from exc
    # Judged from what the download returned, never from a probing request (PRD 4.5).
    # Brokers use a wider opening floor (weekends and holidays); a history that still
    # starts after that floor is a late listing on every venue, including Alpaca.
    gaps = list(missing_bar_intervals(request.catalog_path, market.bar_type, request.start, request.end))
    shortfall = _leading_shortfall(request, market, gaps)
    if shortfall is not None:
        missing = MarketDataInsufficientError(
            market.venue, market.instrument_id, market.bar_type, request.start, shortfall.earliest_bar,
        )
        raise BacktestDataPreparationError(
            f"Automatic market-data preparation failed for {market.instrument_id} on {market.venue}: {missing}",
            availability=_coverage_details(missing, market, request),
        ) from missing
    _log_residual_gaps(market, gaps)


def _quantity_units(request: BacktestRequest) -> dict[str, dict[str, str]]:
    """The quantity unit of each market, from the instruments the run used. A market whose instrument
    cannot be read is left out, and its quantities stay plain numbers."""
    from nautilus_trader.persistence.catalog import ParquetDataCatalog

    units: dict[str, dict[str, str]] = {}
    try:
        catalog = ParquetDataCatalog(str(request.catalog_path))
        for market in request.markets:
            instruments = catalog.instruments(instrument_ids=[market.instrument_id])
            unit = quantity_unit(instruments[-1]) if instruments else None
            if unit is not None:
                units[market.instrument_id] = unit
    except Exception:  # noqa: BLE001 - a label must not fail a finished backtest
        LOGGER.exception("quantity units unavailable")
    return units


def execute_backtest(request: BacktestRequest) -> tuple[str, dict[str, Any]]:
    started = monotonic()
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    LOGGER.info("backtest started", extra={"event": "backtest.started", "run_id": run_id, "params": {"strategy": request.strategy.name, "preset": request.preset_name, "start": request.start.isoformat(), "end": request.end.isoformat(), "markets": [market.__dict__ for market in request.markets], "export_artifacts": request.export_artifacts, "export_chart": request.export_chart}})
    if not request.markets:
        raise ValueError("A backtest requires at least one market")
    venue_by_name = {venue.adapter.name: venue for venue in request.venues}
    if set(venue_by_name) != {market.venue.upper() for market in request.markets}:
        raise ValueError("Backtest venues must exactly cover the configured market venues")
    for market in request.markets:
        instrument_venue = market.instrument_id.rsplit(".", 1)[-1].upper()
        if instrument_venue != market.venue.upper():
            raise ValueError(
                f"Market venue mismatch: {market.instrument_id} belongs to {instrument_venue}, "
                f"but is configured under {market.venue.upper()}"
            )
    if any(market.data_type != "bars" for market in request.markets):
        raise ValueError("The backtest engine currently requires bar markets")

    # One unit per market's data, one for the run and one for the report.
    total_units = len(request.markets) + 2
    report = request.progress or (lambda *_: None)
    # Resolved outside the download try: wrong strategy parameters are still reported as a
    # configuration error, not as a data preparation failure.
    history_start = warmup_start(request.strategy, request.parameters, request.start) if request.download else request.start
    for index, market in enumerate(request.markets):
        report(index, total_units, "preparing_data",
               {"done": index, "total": len(request.markets), "instrument": market.instrument_id[:64]})
        if not request.download:
            continue
        _prepare_market_data(request, market, venue_by_name[market.venue.upper()], index, total_units, report,
                             history_start)

    # Once the data is ready, convert to the algorover-backtest-core request object; the backtest
    # itself is fully offline and only reads the catalog.
    core_request = CoreBacktestRequest(
        strategy=request.strategy,
        markets=tuple(
            CoreMarketRequest(
                instrument_id=market.instrument_id,
                bar_type=market.bar_type,
                venue=market.venue,
                data_type=market.data_type,
            )
            for market in request.markets
        ),
        venues=tuple(
            CoreVenueRequest(
                name=venue.adapter.name,
                adapter_options=venue.adapter_options,
                starting_balance=venue.starting_balance,
                base_currency=venue.base_currency,
                account_type=venue.account_type,
                oms_type=venue.oms_type,
                maker_fee_bps=venue.maker_fee_bps,
                taker_fee_bps=venue.taker_fee_bps,
                default_leverage=venue.default_leverage,
                leverages=venue.leverages,
                allow_cash_borrowing=venue.allow_cash_borrowing,
                multi_currency=_spot_cash(venue.adapter.name),
                liquidation_enabled=venue.liquidation_enabled,
                liquidation_trigger_ratio=venue.liquidation_trigger_ratio,
                liquidation_cancel_open_orders=venue.liquidation_cancel_open_orders,
            )
            for venue in request.venues
        ),
        start=request.start,
        end=request.end,
        parameters=request.parameters,
        catalog_path=request.catalog_path,
        runs_path=request.runs_path,
        preset_name=request.preset_name,
    )
    report(len(request.markets), total_units, "running_backtest", {})
    exporter = partial(
        _export_backtest_reports,
        export_chart=request.export_chart and request.export_artifacts,
        write_artifacts=request.export_artifacts,
    )

    def export_reports(*args: Any, **kwargs: Any) -> Any:
        report(len(request.markets) + 1, total_units, "writing_report", {})
        return exporter(*args, **kwargs)

    # Enter backtest-core to run Nautilus; the report export is injected as a callback, and the
    # writing_report stage is reported when the export starts.
    run_id, metrics = execute_local_backtest(core_request, run_id=run_id, report_exporter=export_reports)
    # A venue whose history comes with stated assumptions records them with the run (``history_evidence``).
    history_evidence = next((hook for hook in (venue_hook(market.venue.upper(), "history", "history_evidence")
                                               for market in request.markets) if hook is not None), None)
    units = _quantity_units(request)
    path = request.runs_path / run_id / "run.json"
    if (history_evidence is not None or units) and path.is_file():
        record = json.loads(path.read_text(encoding="utf-8"))
        if history_evidence is not None:
            record["market_data_evidence"] = history_evidence(request.catalog_path, request.markets, request.start, request.end)
            record["assumptions"] = record["market_data_evidence"]["assumptions"]
        if units:
            # What a quantity in fills.csv counts (coins, contracts of so many coins, shares); the fills
            # page labels and converts with it.
            record["quantity_units"] = units
        path.write_text(json.dumps(record, indent=2, default=str), encoding="utf-8")
    LOGGER.info("backtest completed", extra={"event": "backtest.completed", "run_id": run_id, "result": "success", "duration_ms": round((monotonic() - started) * 1000), "params": {"strategy": request.strategy.name, "metrics": metrics, "run_directory": str(request.runs_path / run_id)}})
    return run_id, metrics
