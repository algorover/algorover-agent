"""Longbridge authenticated history candlesticks for Live backtests.

The quote API pages backward from ``end``, at most ``PAGE_LIMIT`` bars per call.
The download caller writes those pages and judges completeness.
"""

from __future__ import annotations

from collections.abc import Awaitable
from collections.abc import Callable
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from nautilus_trader.adapters.longbridge.parsing import datetime_to_ns
from nautilus_trader.adapters.longbridge.symbol import parse_longbridge_instrument_id
from nautilus_trader.model.identifiers import InstrumentId
import asyncio
from pathlib import Path
from nautilus_trader.model.data import BarType
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from tqdm import tqdm
from algorover.venues.market_data_availability import InstrumentNotListedError
from algorover.venues.market_data_availability import NoBarsReturnedError
from algorover.venues.adapters import AdapterDescriptor
from algorover.venues.bar_history import bars as history_bars
from algorover.venues.bar_history import clients as history_clients
from algorover.venues.bar_history import bar_store as history_store
from algorover.venues.bar_history.request import HistoryPull

VENUE = "LONGBRIDGE"
PAGE_LIMIT = 1000
UTC = timezone.utc
Fetch = Callable[..., Awaitable[list[Any]]]


def native_symbol(instrument_id: str) -> str:
    """``SPY.US`` for ``SPY.US.LONGBRIDGE``."""
    code, market = parse_longbridge_instrument_id(InstrumentId.from_str(instrument_id))
    return f"{code}.{market}"


def _timestamp(row: Any) -> Any:
    return row.get("timestamp") if isinstance(row, dict) else getattr(row, "timestamp", None)


def _field(row: Any, name: str, default: str = "0") -> Decimal:
    value = row.get(name, default) if isinstance(row, dict) else getattr(row, name, default)
    return Decimal(str(default if value is None else value))


def normalized_candlestick(row: Any) -> SimpleNamespace:
    """Clamp inverted OHLC so a dirty Longbridge candle can become a Nautilus bar.

    Nautilus refuses ``low > open``. Paper quotes have returned that on IYR.
    """
    open_px = _field(row, "open")
    high_px = _field(row, "high")
    low_px = _field(row, "low")
    close_px = _field(row, "close")
    prices = (open_px, high_px, low_px, close_px)
    return SimpleNamespace(
        timestamp=_timestamp(row),
        open=str(open_px),
        high=str(max(prices)),
        low=str(min(prices)),
        close=str(close_px),
        volume=str(_field(row, "volume")),
    )


async def history_candlesticks(
    *,
    fetch: Fetch,
    symbol: str,
    period: str,
    start: datetime,
    end: datetime,
    page_limit: int = PAGE_LIMIT,
) -> list[Any]:
    """Candlesticks whose event time falls in ``[start, end]``, oldest first.

    Pages walk backward from ``end``. An empty page ends the walk. A page that does
    not move the cursor is an error. Closed candles older than ``start`` stop paging.
    """
    rows: dict[int, Any] = {}
    cursor = end
    start_ns = int(start.timestamp() * 1_000_000_000)
    end_ns = int(end.timestamp() * 1_000_000_000)
    while True:
        page = await fetch(symbol, period, count=page_limit, end=cursor)
        if not page:
            break
        oldest: int | None = None
        added = False
        for row in page:
            ts_event = datetime_to_ns(_timestamp(row), fallback=0)
            if ts_event not in rows:
                rows[ts_event] = row
                added = True
            if oldest is None or ts_event < oldest:
                oldest = ts_event
        if not added or oldest is None:
            raise RuntimeError("Longbridge history pagination cursor did not advance")
        if oldest <= start_ns or len(page) < page_limit:
            break
        next_end = datetime.fromtimestamp(oldest / 1_000_000_000, UTC) - timedelta(milliseconds=1)
        current = cursor if cursor.tzinfo is not None else cursor.replace(tzinfo=UTC)
        if next_end >= current.astimezone(UTC):
            raise RuntimeError("Longbridge history pagination cursor did not advance")
        cursor = next_end
    return [rows[ts_event] for ts_event in sorted(rows) if start_ns <= ts_event <= end_ns]


async def _pull_longbridge_bars(
    *,
    catalog_path: Path,
    adapter: AdapterDescriptor,
    instrument_id: str,
    bar_type: str,
    start: datetime,
    end: datetime,
    adapter_options: dict[str, Any],
) -> None:
    """Download Longbridge bars via the quote client and write them to the catalog."""
    from nautilus_trader.adapters.longbridge.sdk import LongbridgeQuoteClient

    parsed = BarType.from_str(bar_type)
    if str(parsed.instrument_id) != instrument_id:
        raise ValueError("Longbridge bar type instrument does not match requested instrument")
    config = history_clients._client_config(adapter, adapter_options, instrument_id)
    client = LongbridgeQuoteClient.create(config, asyncio.get_running_loop())
    try:
        await _download_longbridge_bars(
            client=client,
            catalog_path=catalog_path,
            instrument_id=instrument_id,
            bar_type=bar_type,
            parsed=parsed,
            start=start,
            end=end,
        )
    finally:
        # AsyncQuoteContext has no close(); dropping it is what releases the quote WS.
        # The paper quote gateway allows 10 connections, and a leaked client blocks the next pull.
        client._context = None


async def _download_longbridge_bars(
    *,
    client: Any,
    catalog_path: Path,
    instrument_id: str,
    bar_type: str,
    parsed: BarType,
    start: datetime,
    end: datetime,
) -> None:
    from nautilus_trader.adapters.longbridge.parsing import bar_from_candlestick
    from nautilus_trader.adapters.longbridge.parsing import instrument_from_static_info
    from nautilus_trader.adapters.longbridge.parsing import longbridge_period_from_bar_type
    from nautilus_trader.adapters.longbridge.symbol import parse_longbridge_instrument_id

    symbol = native_symbol(instrument_id)
    infos = await client.static_info([symbol])
    if not infos:
        raise InstrumentNotListedError("LONGBRIDGE", instrument_id, f"Longbridge lists no symbol {symbol}")
    _code, market = parse_longbridge_instrument_id(parsed.instrument_id)
    grid_info = await client.grid_info(symbol) if market == "HK" else None
    instrument = instrument_from_static_info(infos[0], grid_info=grid_info, ts_init=0)
    if str(instrument.id) != instrument_id:
        raise RuntimeError(f"Longbridge symbol {symbol} resolved to {instrument.id}, not {instrument_id}")

    catalog = ParquetDataCatalog(str(catalog_path))
    catalog.write_data([instrument])
    period = longbridge_period_from_bar_type(parsed)
    bar_delta = parsed.spec.timedelta
    intervals = history_bars.missing_close_intervals(catalog_path, bar_type, start, end)
    existing_events = {bar.ts_event for bar in catalog.bars(bar_types=[bar_type])}
    # Overnight US-equity holes are expected. Fetch the span once; paging already walks
    # backward, and per-gap calls burn the paper quote connection budget.
    fetch_intervals = (
        [(min(gap[0] for gap in intervals), max(gap[1] for gap in intervals))]
        if intervals else []
    )
    expected_total = sum(
        max(0, int((interval_end - interval_start) / bar_delta) + 1)
        for interval_start, interval_end in fetch_intervals
    )
    with tqdm(total=expected_total, unit="bar", desc=f"LONGBRIDGE {bar_delta} bars") as progress:
        for interval_start, interval_end in fetch_intervals:
            rows = await history_candlesticks(
                fetch=client.history_candlesticks,
                symbol=symbol,
                period=period,
                start=interval_start,
                end=interval_end,
            )
            interval_bars = [
                bar_from_candlestick(
                    parsed, normalized_candlestick(row),
                    instrument=instrument, ts_init=0,
                )
                for row in rows
            ]
            start_ns = int(interval_start.timestamp() * 1_000_000_000)
            end_ns = int(interval_end.timestamp() * 1_000_000_000)
            written = history_store._store_bars(
                catalog, bar_type, interval_bars,
                start_ns=start_ns, end_ns=end_ns, existing_events=existing_events,
            )
            progress.update(min(len(written), max(0, expected_total - progress.n)))

    start_ns = int(start.timestamp() * 1_000_000_000)
    end_ns = int(end.timestamp() * 1_000_000_000)
    downloaded = [
        bar
        for bar in ParquetDataCatalog(str(catalog_path)).bars(bar_types=[bar_type])
        if start_ns <= bar.ts_event <= end_ns
    ]
    if not downloaded:
        raise NoBarsReturnedError(
            "LONGBRIDGE", bar_type,
            f"Longbridge quote client returned no {bar_type} bars for the requested period",
        )

# Only bars can be downloaded; ``pull_history`` refuses any other data type itself.
BARS_ONLY = True
# Paper quote WS budget is 10. Overnight US-equity holes would otherwise open one QuoteContext each;
# the missing windows of a market are merged and the span is covered once.
MERGES_GAP_WINDOWS = True


def pull_history(pull: HistoryPull) -> None:
    """The venue's downloader for one ``backtesting`` data pull (``pull_data`` finds it by name)."""
    (catalog_path, adapter, instrument_id, bar_type,
     start, end, adapter_options, normalized) = (
        pull.catalog_path, pull.adapter, pull.instrument_id, pull.bar_type,
        pull.start, pull.end, pull.adapter_options, pull.normalized)
    if normalized != "bars":
        raise ValueError("Longbridge backtest data is bars only")
    if not bar_type:
        raise ValueError("--bar-type is required when --data-type=bars")
    asyncio.run(
        _pull_longbridge_bars(
            catalog_path=catalog_path,
            adapter=adapter,
            instrument_id=instrument_id,
            bar_type=bar_type,
            start=start,
            end=end,
            adapter_options=adapter_options,
        ),
    )
