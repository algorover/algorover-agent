"""dYdX historical bars: the venue's candle requests, paging limits and interval names."""

from __future__ import annotations

import asyncio
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any
from nautilus_trader.model.data import Bar
from nautilus_trader.model.data import BarType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import instruments_from_pyo3
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from tqdm import tqdm
from algorover.venues.market_data_availability import InstrumentNotListedError
from algorover.venues.bar_history.bar_store import write_bars
from algorover.venues.adapters import AdapterDescriptor
from algorover.venues.bar_history import bars as history_bars
from algorover.venues.bar_history import clients as history_clients
import logging
from algorover.venues.bar_history.request import HistoryPull

# One logger for every history download, whichever venue serves it.
LOGGER = logging.getLogger("algorover.backtesting.download")


DYDX_REQUEST_TIMEOUT_SECONDS = 60


DYDX_PAGE_TIMEOUT_SECONDS = 300


DYDX_PAGE_INTERVAL_SECONDS = 1.2


DYDX_RATE_LIMIT_RETRIES = 3


async def _request_dydx_bars(client: Any, **params: Any) -> Any:
    """Retry only 429; the cursor does not move until the same page succeeds, and other exceptions
    are not swallowed."""
    # The total per-page time limit covers the native internal retries, the outer retries and the
    # backoff waits.
    async with asyncio.timeout(DYDX_PAGE_TIMEOUT_SECONDS):
        for attempt in range(DYDX_RATE_LIMIT_RETRIES + 1):
            try:
                return await asyncio.wait_for(client.request_bars(**params), DYDX_REQUEST_TIMEOUT_SECONDS)
            except ValueError as error:
                # The native SDK has already retried and dropped the response headers, so only its
                # fixed-format 429 can be recognized.
                if not str(error).startswith("dYdX API error 429:") or attempt == DYDX_RATE_LIMIT_RETRIES:
                    raise
                delay = 15 * (2 ** attempt)
                LOGGER.warning("dYdX candle request rate limited; retrying in %s seconds", delay)
                # asyncio sleep can be interrupted by task cancellation and does not block the
                # event loop.
                await asyncio.sleep(delay)
    raise AssertionError("unreachable")


async def _pull_dydx_bars(
    *,
    catalog_path: Path,
    adapter: AdapterDescriptor,
    instrument_id: str,
    bar_type: str,
    start: datetime,
    end: datetime,
    adapter_options: dict[str, Any],
) -> None:
    """Initialize the native instrument cache, then download over public HTTP; exceptions go
    straight back to the task layer."""
    from nautilus_trader.adapters.dydx.factories import get_cached_dydx_http_client
    from nautilus_trader.core import nautilus_pyo3
    from nautilus_trader.model.enums import PriceType

    parsed = BarType.from_str(bar_type)
    if (not parsed.spec.is_time_aggregated() or parsed.is_internally_aggregated()
            or parsed.spec.price_type != PriceType.LAST):
        raise RuntimeError(f"dYdX historical bars require external LAST time bars, got {bar_type}")
    config = history_clients._client_config(adapter, adapter_options, instrument_id)
    client = get_cached_dydx_http_client(
        base_url=config.base_url_http,
        network=config.environment or nautilus_pyo3.DydxNetwork.MAINNET,
        proxy_url=config.proxy_url,
    )
    # The download engine does not run a live connect; the native HTTP client's instrument cache
    # must be filled first.
    # Awaiting directly keeps initialization/HTTP errors, instead of the adapter only logging them
    # without firing the completion callback.
    await asyncio.wait_for(client.fetch_and_cache_instruments(), DYDX_REQUEST_TIMEOUT_SECONDS)
    target = client.get_instrument(InstrumentId.from_str(instrument_id).symbol.value)
    if target is None or str(target.id) != instrument_id:
        raise InstrumentNotListedError("DYDX", instrument_id, f"Native dYdX client did not return {instrument_id}")
    catalog = ParquetDataCatalog(str(catalog_path))
    catalog.write_data(instruments_from_pyo3([target]))
    start_ns = int(start.timestamp() * 1_000_000_000)
    end_ns = int(end.timestamp() * 1_000_000_000)
    # The catalog's start/end filter on ts_init; in old data ts_init may be later than the close time.
    # Filter on a closed ts_event range, so a single-bar request does not miss existing data and
    # write it again.
    existing = {
        bar.ts_event for bar in catalog.bars(
            bar_types=[bar_type], where=f"ts_event >= {start_ns} AND ts_event <= {end_ns}",
        )
    }
    delta = parsed.spec.timedelta
    step_ns = int(delta.total_seconds() * 1_000_000_000)
    if start == end:
        intervals = [] if start_ns in existing else [(start, end)]
    else:
        # A gap passed in by the backtest includes both ends, while the end of the generic gap
        # query is exclusive.
        intervals = history_bars.missing_close_intervals(catalog_path, bar_type, start, end + timedelta(microseconds=1))
    native_type = nautilus_pyo3.BarType.from_str(bar_type)
    expected_total = sum(int((last - first) / delta) + 1 for first, last in intervals)
    first_page = True
    with tqdm(total=expected_total, unit="bar", desc=f"DYDX {delta} bars") as progress:
        for first, last in intervals:
            cursor = first
            while cursor <= last:
                # At most 100 bars per page, avoiding the endpoint overlap and silent truncation
                # of the native client's internal paging over large ranges.
                page_end = min(cursor + 99 * delta, last)
                page_count = int((page_end - cursor) / delta) + 1
                if not first_page:
                    # Throttle between pages on purpose, so a long bulk download does not hammer
                    # the public indexer.
                    await asyncio.sleep(DYDX_PAGE_INTERVAL_SECONDS)
                first_page = False
                native_bars = await _request_dydx_bars(
                    client,
                    bar_type=native_type,
                    start=cursor - delta,
                    end=page_end - timedelta(microseconds=1),
                    limit=page_count,
                    timestamp_on_close=True,
                )
                # The API filters by open time; the upper bound excludes the next bar's open and
                # also gives a single-bar gap a non-zero window.
                first_ns = int(cursor.timestamp() * 1_000_000_000)
                last_ns = int(page_end.timestamp() * 1_000_000_000)
                by_event = {
                    bar.ts_event: bar for bar in Bar.from_pyo3_list(native_bars)
                    if first_ns <= bar.ts_event <= last_ns
                }
                missing = set(range(first_ns, last_ns + 1, step_ns)) - existing - by_event.keys()
                if missing:
                    raise RuntimeError(f"Native dYdX client missing {len(missing)} bars for {bar_type} between {cursor} and {page_end}")
                bars = []
                for timestamp, bar in sorted(by_event.items()):
                    if timestamp in existing:
                        continue
                    values = Bar.to_dict(bar)
                    values["ts_init"] = values["ts_event"]
                    bars.append(Bar.from_dict(values))
                if bars:
                    write_bars(catalog, bar_type, bars)
                    existing.update(bar.ts_event for bar in bars)
                progress.update(page_count)
                cursor = page_end + delta


def pull_history(pull: HistoryPull) -> None:
    """The venue's downloader for one ``backtesting`` data pull (``pull_data`` finds it by name)."""
    (catalog_path, adapter, instrument_id, bar_type,
     start, end, adapter_options) = (
        pull.catalog_path, pull.adapter, pull.instrument_id, pull.bar_type,
        pull.start, pull.end, pull.adapter_options)
    if not bar_type:
        raise ValueError("--bar-type is required when --data-type=bars")
    asyncio.run(_pull_dydx_bars(
        catalog_path=catalog_path, adapter=adapter, instrument_id=instrument_id,
        bar_type=bar_type, start=start, end=end, adapter_options=adapter_options,
    ))
