"""Gate.io historical bars: the venue's candle requests, paging limits and interval names."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from nautilus_trader.model.data import Bar
from nautilus_trader.model.data import BarType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from tqdm import tqdm
from algorover.venues.market_data_availability import InstrumentNotListedError
from algorover.venues.market_data_availability import NoBarsReturnedError
from algorover.venues.bar_history.bar_store import write_bars
from algorover.venues.adapters import AdapterDescriptor
from algorover.venues.bar_history import bars as history_bars
from algorover.venues.bar_history import clients as history_clients
from algorover.venues.bar_history import bar_store as history_store
from algorover.venues.bar_history import public_http
from algorover.venues.bar_history.request import HistoryPull
import asyncio


_GATEIO_CANDLE_LIMIT = 2000


_GATEIO_RECENT_BARS = 10_000


_GATEIO_ARCHIVE_ROOT = "https://download.gatedata.org/futures_usdt"


def gateio_open_bounds(
    close_start: datetime,
    close_end: datetime,
    step: timedelta,
) -> tuple[datetime, datetime]:
    """Inclusive opening times of the candles whose closes are ``[close_start, close_end]``.

    Gate stamps each candlestick with its opening second. Catalog bars are
    stamped at the close, one ``step`` later, so the exchange query has to ask
    for those opens while the catalog filter keeps the closes.
    """
    if step <= timedelta(0):
        raise ValueError("bar step must be positive")
    return close_start - step, close_end - step


def gateio_candle_windows(
    start: datetime,
    end: datetime,
    step: timedelta,
    *,
    now: datetime | None = None,
) -> list[tuple[datetime, datetime]]:
    """Inclusive ``[from, to]`` windows of at most 2000 bars, oldest first.

    Gate returns at most 2000 candlesticks, and a longer range comes back as the
    newest 2000. With ``now``, windows older than the recent 10000 points are
    left out: that endpoint rejects them.
    """
    if step <= timedelta(0):
        raise ValueError("bar step must be positive")
    if now is not None:
        earliest = now - (_GATEIO_RECENT_BARS - 1) * step
        if end < earliest:
            return []
        start = max(start, earliest)
    if end < start:
        return []
    span = (_GATEIO_CANDLE_LIMIT - 1) * step
    windows: list[tuple[datetime, datetime]] = []
    cursor = start
    while cursor <= end:
        window_end = min(end, cursor + span)
        windows.append((cursor, window_end))
        nxt = window_end + step
        if nxt <= cursor:
            raise RuntimeError("Gate.io candle window did not advance")
        cursor = nxt
    return windows


def gateio_candles_too_old(error: BaseException) -> bool:
    """Whether Gate rejected the query as older than its recent candlestick window."""
    message = str(error).lower()
    return "too long ago" in message or "10000 points" in message


def gateio_archive_months(start: datetime, end: datetime) -> list[str]:
    """``YYYYMM`` of each month touched by ``[start, end]``, oldest first."""
    if end < start:
        return []
    cursor = start.astimezone(history_bars.UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last = end.astimezone(history_bars.UTC)
    months: list[str] = []
    while cursor <= last:
        months.append(f"{cursor.year:04d}{cursor.month:02d}")
        year = cursor.year + (1 if cursor.month == 12 else 0)
        month = 1 if cursor.month == 12 else cursor.month + 1
        cursor = cursor.replace(year=year, month=month)
    return months


def gateio_archive_url(contract: str, interval: str, month: str) -> str:
    """Public monthly candlestick file. The month still in progress is not published."""
    name = contract.upper()
    return f"{_GATEIO_ARCHIVE_ROOT}/candlesticks_{interval}/{month}/{name}-{month}.csv.gz"


def gateio_parse_archive(text: str) -> list[tuple[Any, ...]]:
    """``t,v,c,h,l,o`` lines into ``(open_ms, open, high, low, close, volume)`` rows."""
    rows: list[tuple[Any, ...]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        opened, volume, close, high, low, open_ = line.split(",")
        rows.append((int(opened) * 1000, open_, high, low, close, volume))
    return rows


def _pull_gateio_archive(
    catalog: ParquetDataCatalog,
    instrument: Any,
    parsed_bar_type: BarType,
    bar_type: str,
    contract: str,
    interval: str,
    start: datetime,
    end: datetime,
    *,
    start_ns: int,
    end_ns: int,
    existing_events: set[int],
    progress: Any,
    expected_total: int,
) -> None:
    """Fill ``[start, end]`` from Gate's monthly candlestick files.

    The month still in progress, and intervals Gate does not archive, answer 404
    and are skipped. The recent REST window covers the bars those files do not.
    """
    import gzip

    for month in gateio_archive_months(start, end):
        try:
            payload = public_http._read_public_bytes(gateio_archive_url(contract, interval, month))
        except HTTPError as error:
            if error.code == 404:
                continue
            raise
        rows = gateio_parse_archive(gzip.decompress(payload).decode())
        written = history_store._store_bars(
            catalog,
            bar_type,
            history_bars._bars_from_ohlcv(instrument, parsed_bar_type, rows),
            start_ns=start_ns,
            end_ns=end_ns,
            existing_events=existing_events,
        )
        progress.update(min(len(written), max(0, expected_total - progress.n)))


async def _pull_gateio_bars(
    *,
    catalog_path: Path,
    adapter: AdapterDescriptor,
    instrument_id: str,
    bar_type: str,
    start: datetime,
    end: datetime,
    adapter_options: dict[str, Any],
) -> None:
    """Download Gate.io USDT perpetual bars and write them to the catalog.

    One candlestick response holds at most 2000 bars and refuses anything older
    than the most recent 10000. The recent slice is requested in 2000-bar windows.
    Earlier months come from Gate's public monthly files.
    """
    from nautilus_trader.adapters.gateio.data import gateio_interval_from_bar_type
    from nautilus_trader.adapters.gateio.factories import get_cached_gateio_http_client
    from nautilus_trader.adapters.gateio.symbol import parse_gateio_instrument_id
    from nautilus_trader.model.instruments import instruments_from_pyo3

    config = history_clients._client_config(adapter, adapter_options, instrument_id)
    demo = False
    if hasattr(config, "resolved_environment"):
        demo = bool(config.resolved_environment().is_demo)
    client = get_cached_gateio_http_client(
        api_key=config.api_key,
        api_secret=config.api_secret,
        base_url=config.base_url_http,
        demo=demo,
    )

    raw_symbol, product_type = parse_gateio_instrument_id(InstrumentId.from_str(instrument_id))
    settle = product_type.settle
    if settle is None:
        raise RuntimeError(f"Gate.io product {product_type.value} has no settle currency")

    native_instruments = await client.request_instruments(settle)
    target = next(
        (item for item in native_instruments if str(item.id) == instrument_id),
        None,
    )
    if target is None:
        raise InstrumentNotListedError("GATEIO", instrument_id, f"Native Gate.io client did not return {instrument_id}")

    catalog = ParquetDataCatalog(str(catalog_path))
    instrument = instruments_from_pyo3([target])[0]
    catalog.write_data([instrument])

    parsed_bar_type = BarType.from_str(bar_type)
    interval = gateio_interval_from_bar_type(parsed_bar_type)
    bar_delta = parsed_bar_type.spec.timedelta
    intervals = history_bars.missing_close_intervals(catalog_path, bar_type, start, end)
    existing_events = {bar.ts_event for bar in catalog.bars(bar_types=[bar_type])}
    expected_total = sum(
        max(0, int((interval_end - interval_start) / bar_delta) + 1)
        for interval_start, interval_end in intervals
    )
    now = datetime.now(history_bars.UTC)
    with tqdm(total=expected_total, unit="bar", desc=f"GATEIO {bar_delta} bars") as progress:
        for interval_start, interval_end in intervals:
            # ``intervals`` are missing close timestamps. Gate's ``from``/``to``
            # are opening seconds, one bar earlier; the catalog filter below
            # stays on the closes.
            start_ns = int(interval_start.timestamp() * 1_000_000_000)
            end_ns = int(interval_end.timestamp() * 1_000_000_000)
            open_start, open_end = gateio_open_bounds(interval_start, interval_end, bar_delta)
            windows = gateio_candle_windows(open_start, open_end, bar_delta, now=now)
            for window_start, window_end in reversed(windows):
                try:
                    native_page = await client.request_bars(
                        bar_type=bar_type,
                        settle=settle,
                        contract=raw_symbol,
                        interval=interval,
                        start_ms=int(window_start.timestamp() * 1000),
                        end_ms=int(window_end.timestamp() * 1000),
                    )
                except Exception as error:
                    if gateio_candles_too_old(error):
                        break
                    raise
                if not native_page:
                    continue
                page = Bar.from_pyo3_list(native_page)
                interval_bars = [
                    bar
                    for bar in page
                    if start_ns <= bar.ts_event <= end_ns and bar.ts_event not in existing_events
                ]
                progress.update(min(len(interval_bars), max(0, expected_total - progress.n)))
                normalized_bars = []
                for bar in interval_bars:
                    values = Bar.to_dict(bar)
                    values["ts_init"] = values["ts_event"]
                    normalized_bars.append(Bar.from_dict(values))
                if normalized_bars:
                    write_bars(catalog, bar_type, normalized_bars)
                    existing_events.update(bar.ts_event for bar in normalized_bars)

            recent_floor = now - (_GATEIO_RECENT_BARS - 1) * bar_delta
            if open_start < recent_floor:
                _pull_gateio_archive(
                    catalog,
                    instrument,
                    parsed_bar_type,
                    bar_type,
                    raw_symbol,
                    interval,
                    open_start,
                    min(open_end, recent_floor),
                    start_ns=start_ns,
                    end_ns=end_ns,
                    existing_events=existing_events,
                    progress=progress,
                    expected_total=expected_total,
                )

    start_ns = int(start.timestamp() * 1_000_000_000)
    end_ns = int(end.timestamp() * 1_000_000_000)
    downloaded = [
        bar
        for bar in ParquetDataCatalog(str(catalog_path)).bars(bar_types=[bar_type])
        if start_ns <= bar.ts_event <= end_ns
    ]
    remaining = history_bars.missing_close_intervals(catalog_path, bar_type, start, end)
    if remaining:
        from algorover.venues.market_data_availability import MarketDataInsufficientError

        gap_start, gap_end = remaining[0]
        in_range = [bar.ts_event for bar in downloaded]
        earliest = datetime.fromtimestamp(min(in_range) / 1_000_000_000, history_bars.UTC) if in_range else None
        raise MarketDataInsufficientError(
            "GATEIO",
            instrument_id,
            bar_type,
            start,
            earliest,
            detail=(
                f"GATEIO {bar_type} did not cover {gap_start.isoformat()} through "
                f"{gap_end.isoformat()}; requested {start.isoformat()} to {end.isoformat()}"
            ),
        )
    if not downloaded:
        raise NoBarsReturnedError(
            "GATEIO", bar_type, f"Native Gate.io adapter returned no {bar_type} bars for the requested period",
        )


def pull_history(pull: HistoryPull) -> None:
    """The venue's downloader for one ``backtesting`` data pull (``pull_data`` finds it by name)."""
    (catalog_path, adapter, instrument_id, bar_type,
     start, end, adapter_options) = (
        pull.catalog_path, pull.adapter, pull.instrument_id, pull.bar_type,
        pull.start, pull.end, pull.adapter_options)
    if not bar_type:
        raise ValueError("--bar-type is required when --data-type=bars")
    asyncio.run(
        _pull_gateio_bars(
            catalog_path=catalog_path,
            adapter=adapter,
            instrument_id=instrument_id,
            bar_type=bar_type,
            start=start,
            end=end,
            adapter_options=adapter_options,
        ),
    )
