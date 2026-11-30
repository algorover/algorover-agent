

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from threading import Event
import time
import logging
from typing import Any
from typing import cast
import pandas as pd
from nautilus_trader.backtest.node import BacktestNode
from nautilus_trader.common.config import resolve_path
from nautilus_trader.model.data import Bar
from nautilus_trader.model.data import BarType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.identifiers import ClientId
from nautilus_trader.live.factories import LiveDataClientFactory
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from nautilus_trader.persistence.catalog.parquet import _parse_filename_timestamps
from nautilus_trader.persistence.config import DataCatalogConfig
from algorover.venues.market_data_availability import InstrumentNotListedError
from algorover.venues.market_data_availability import NoBarsReturnedError
from algorover.venues.adapters import AdapterDescriptor
from algorover.venues.bar_history.request import HistoryPull
from algorover.venues.registry import venue_hook
from algorover.venues.bar_history import bars as history_bars
from algorover.venues.bar_history import clients as history_clients
from algorover.venues.bar_history import bar_store as history_store


LOGGER = logging.getLogger("algorover.backtesting.download")


def parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=history_bars.UTC)
    return parsed.astimezone(history_bars.UTC)


def pull_data(
    *,
    catalog_path: Path,
    adapter: AdapterDescriptor,
    instrument_id: str,
    data_type: str,
    start: datetime,
    end: datetime,
    bar_type: str | None,
    adapter_options: dict[str, Any],
    synthesize: bool = True,
) -> None:
    """Request native historical data and persist it through Nautilus's catalog writer.

    A bar the venue does not list is downloaded as the coarsest finer candle that
    divides it, then written back under the requested bar type.
    """
    started = time.monotonic()
    log_params = {"venue": adapter.name, "instrument": instrument_id, "data_type": data_type, "bar_type": bar_type, "start": start.isoformat(), "end": end.isoformat(), "adapter_options": adapter_options}
    LOGGER.info("data pull started", extra={"event": "data.pull.started", "params": log_params})
    catalog_path.mkdir(parents=True, exist_ok=True)
    normalized = data_type.replace("_", "-").lower()
    if synthesize and normalized == "bars" and bar_type:
        from algorover.venues.bar_synthesis import duration_seconds, history_source_bar_type

        source = history_source_bar_type(adapter.name, bar_type)
        span = duration_seconds(bar_type)
        if source is not None and span is not None:
            # A complete target cache is reused as it is; the source cache need not still exist,
            # and the exchange is not requested again.
            if not _synthesized_cache_complete(catalog_path, bar_type, start, end, span):
                pull_data(
                    catalog_path=catalog_path, adapter=adapter, instrument_id=instrument_id, data_type=data_type,
                    start=start - timedelta(seconds=span), end=end, bar_type=source, adapter_options=adapter_options,
                    synthesize=False,
                )
                written = _materialize_synthesized_bars(catalog_path, source, bar_type, start, end)
                # Zero new bars does not mean no data: the target cache may also have been
                # completed during the download.
                if not written and not _synthesized_cache_complete(catalog_path, bar_type, start, end, span):
                    raise NoBarsReturnedError(
                        adapter.name, bar_type,
                        f"Aggregating {source} produced no {bar_type} bars for the requested period",
                    )
            LOGGER.info("data pull completed", extra={"event": "data.pull.completed", "result": "success", "duration_ms": round((time.monotonic() - started) * 1000), "params": log_params})
            return
    # A venue with its own downloader has ``pull_history`` in its ``history`` module (``venues/<venue>/``);
    # one that only downloads bars declares ``BARS_ONLY`` and refuses other data types itself.
    entry = venue_hook(adapter.name, "history", "pull_history")
    if entry is not None and (normalized == "bars" or venue_hook(adapter.name, "history", "BARS_ONLY")):
        entry(HistoryPull(catalog_path=catalog_path, adapter=adapter, instrument_id=instrument_id, data_type=data_type,
                          start=start, end=end, bar_type=bar_type, adapter_options=adapter_options))
        LOGGER.info("data pull completed", extra={"event": "data.pull.completed", "result": "success",
                    "duration_ms": round((time.monotonic() - started) * 1000), "params": log_params})
        return

    client_name = adapter.name.lower()
    node = BacktestNode([])
    factory_cls = cast(type[LiveDataClientFactory], resolve_path(adapter.data_factory_path))
    node.add_data_client_factory(client_name, factory_cls)
    node.setup_download_engine(
        DataCatalogConfig(path=str(catalog_path)),
        {client_name: history_clients._client_config(adapter, adapter_options, instrument_id)},
    )

    instrument = InstrumentId.from_str(instrument_id)
    _download_and_wait(
        node,
        "request_instrument",
        instrument_id=instrument,
        client_id=ClientId(client_name),
    )
    # The download actor callback can precede the adapter's cache update by one
    # event-loop turn. Let the native client finish that update before bars.
    time.sleep(0.25)
    catalog = ParquetDataCatalog(str(catalog_path))
    if not catalog.instruments(instrument_ids=[instrument_id]):
        node.dispose()
        raise InstrumentNotListedError(adapter.name, instrument_id, f"Native {adapter.name} adapter did not return {instrument_id}")

    request_name: str
    request_args: dict[str, Any]
    if normalized == "bars":
        if not bar_type:
            raise ValueError("--bar-type is required when --data-type=bars")
        request_name = "request_bars"
        request_args = {"bar_type": BarType.from_str(bar_type)}
    elif normalized == "trades":
        request_name = "request_trade_ticks"
        request_args = {"instrument_id": instrument}
    elif normalized == "quotes":
        request_name = "request_quote_ticks"
        request_args = {"instrument_id": instrument}
    elif normalized == "order-book-depth":
        request_name = "request_order_book_depth"
        request_args = {"instrument_id": instrument}
    elif normalized == "order-book-deltas":
        request_name = "request_order_book_deltas"
        request_args = {"instrument_id": instrument}
    else:
        raise ValueError(f"Unsupported native data type: {data_type}")

    _download_and_wait(
        node,
        request_name,
        start=pd.Timestamp(start),
        end=pd.Timestamp(end),
        client_id=ClientId(client_name),
        **request_args,
    )
    node.dispose()

    if normalized == "bars":
        assert bar_type is not None
        _normalize_downloaded_bars(catalog_path, bar_type, start, end)
        start_ns = int(start.timestamp() * 1_000_000_000)
        end_ns = int(end.timestamp() * 1_000_000_000)
        downloaded = [
            bar
            for bar in ParquetDataCatalog(str(catalog_path)).bars(bar_types=[bar_type])
            if start_ns <= bar.ts_event <= end_ns
        ]
        if not downloaded:
            raise NoBarsReturnedError(
                adapter.name, bar_type, f"Native {adapter.name} adapter returned no {bar_type} bars for the requested period",
            )
    LOGGER.info("data pull completed", extra={"event": "data.pull.completed", "result": "success", "duration_ms": round((time.monotonic() - started) * 1000), "params": log_params})


def _synthesized_cache_complete(
    catalog_path: Path, bar_type: str, start: datetime, end: datetime, span_seconds: int,
) -> bool:
    """Check the full close-time grid of the synthesized series over the closed range; a range
    with no expected close point cannot count as a cache hit."""
    if span_seconds <= 0 or not (catalog_path / "data").is_dir():
        return False
    step_ns = span_seconds * 1_000_000_000
    start_ns = int(start.timestamp() * 1_000_000_000)
    end_ns = int(end.timestamp() * 1_000_000_000)
    # Consistent with the [start, end] of _store_bars; the synthesizer outputs close times aligned
    # to the Unix epoch.
    first_ns = ((start_ns + step_ns - 1) // step_ns) * step_ns
    last_ns = (end_ns // step_ns) * step_ns
    if first_ns > last_ns:
        return False
    expected = (last_ns - first_ns) // step_ns + 1
    catalog = ParquetDataCatalog(str(catalog_path))
    # In old data ts_init can be later than ts_event, so a query trimmed by ts_init must not be
    # used, or valid cache would be dropped by mistake.
    # Keep only the valid close points in the current window; duplicate timestamps and unaligned
    # data do not add to the coverage count.
    present = {int(bar.ts_event) for bar in catalog.bars(bar_types=[bar_type])
               if first_ns <= bar.ts_event <= last_ns and bar.ts_event % step_ns == 0}
    return len(present) == expected


def _materialize_synthesized_bars(
    catalog_path: Path,
    source_bar_type: str,
    target_bar_type: str,
    start: datetime,
    end: datetime,
) -> list[Bar]:
    """Write ``target_bar_type`` bars built from ``source_bar_type`` bars already in the catalog."""
    from nautilus_trader.model.objects import Price
    from nautilus_trader.model.objects import Quantity

    from algorover.venues.bar_synthesis import aggregate_ohlc, duration_ns, parse_bar

    source = parse_bar(source_bar_type)
    target = parse_bar(target_bar_type)
    if source is None or target is None:
        return []
    source_ns = duration_ns(source.step, source.aggregation)
    target_ns = duration_ns(target.step, target.aggregation)
    if source_ns is None or target_ns is None:
        return []
    catalog = ParquetDataCatalog(str(catalog_path))
    start_ns = int(start.timestamp() * 1_000_000_000)
    end_ns = int(end.timestamp() * 1_000_000_000)
    lower = start_ns - (target_ns or 0)
    upper = end_ns + (source_ns or 0)
    rows = []
    precision = None
    for bar in catalog.bars(bar_types=[source_bar_type]):
        close_ns = int(bar.ts_event)
        if close_ns < lower or close_ns > upper:
            continue
        if precision is None:
            precision = (int(bar.open.precision), int(bar.volume.precision))
        rows.append((
            close_ns, bar.open.as_decimal(), bar.high.as_decimal(), bar.low.as_decimal(),
            bar.close.as_decimal(), bar.volume.as_decimal(),
        ))
    if precision is None:
        return []
    price_precision, size_precision = precision

    def fit(value: Decimal) -> Price:
        return Price(Decimal(f"{value:.{price_precision}f}"), price_precision)

    parsed_target = BarType.from_str(target_bar_type)
    built: list[Bar] = []
    for close_ns, open_, high, low, close, volume in aggregate_ohlc(rows, source_ns, target_ns):
        quantity = Decimal(f"{volume:.{size_precision}f}")
        size = Quantity.zero(size_precision) if quantity == 0 else Quantity(quantity, size_precision)
        built.append(Bar(
            bar_type=parsed_target,
            open=fit(open_), high=fit(high), low=fit(low), close=fit(close),
            volume=size, ts_event=close_ns, ts_init=close_ns,
        ))
    existing = {bar.ts_event for bar in catalog.bars(bar_types=[target_bar_type])}
    return history_store._store_bars(
        catalog, target_bar_type, built, start_ns=start_ns, end_ns=end_ns, existing_events=existing,
    )


def _download_and_wait(node: BacktestNode, request_name: str, **kwargs: Any) -> None:
    completed = Event()

    def on_complete(_: Any) -> None:
        completed.set()

    node.download_data(request_name, callback=on_complete, **kwargs)
    deadline = time.monotonic() + 1_800
    while not completed.wait(0.25):
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for Nautilus {request_name}")


def _normalize_downloaded_bars(
    catalog_path: Path,
    bar_type: str,
    start: datetime,
    end: datetime,
) -> None:
    """Make venue-downloaded close-stamped bars replayable by event time.

    Live adapters initialize historical responses when they are downloaded. A
    backtest must instead replay a completed external bar at its close timestamp.
    Nautilus documents ``ts_init == ts_event`` for close-stamped external bars.
    """
    catalog = ParquetDataCatalog(str(catalog_path))
    files = catalog.filter_files(
        Bar,
        catalog.get_file_list_from_data_cls(Bar),
        identifiers=[bar_type],
        start=int(start.timestamp() * 1_000_000_000),
        end=int(end.timestamp() * 1_000_000_000),
    )
    for file_path in files:
        bars = catalog.query(Bar, files=[file_path])
        if not bars or all(bar.ts_init == bar.ts_event for bar in bars):
            continue
        normalized_bars: list[Bar] = []
        for bar in bars:
            values = Bar.to_dict(bar)
            values["ts_init"] = values["ts_event"]
            normalized_bars.append(Bar.from_dict(values))
        interval = _parse_filename_timestamps(file_path)
        if interval is None:
            raise ValueError(f"Unrecognized Nautilus catalog filename: {file_path}")
        catalog.fs.rm(file_path)
        catalog.write_data(normalized_bars, start=interval[0], end=interval[1])
