"""OKX historical bars: the venue's candle requests, paging limits and interval names."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any
from nautilus_trader.model.data import Bar
from nautilus_trader.model.data import BarType
from nautilus_trader.model.instruments import instruments_from_pyo3
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from tqdm import tqdm
from algorover.venues.market_data_availability import InstrumentNotListedError
from algorover.venues.bar_history.bar_store import write_bars
from algorover.venues.adapters import AdapterDescriptor
from algorover.venues.bar_history import bars as history_bars
from algorover.venues.bar_history import clients as history_clients
from algorover.venues.bar_history.request import HistoryPull
import asyncio


async def _pull_okx_bars(
    *,
    catalog_path: Path,
    adapter: AdapterDescriptor,
    instrument_id: str,
    bar_type: str,
    start: datetime,
    end: datetime,
    adapter_options: dict[str, Any],
) -> None:
    """Follow Nautilus's official OKX historical-bars example."""
    from nautilus_trader.adapters.okx.factories import get_cached_okx_http_client
    from nautilus_trader.core import nautilus_pyo3

    config = history_clients._client_config(adapter, adapter_options, instrument_id)
    environment = config.environment or nautilus_pyo3.OKXEnvironment.LIVE
    # Nautilus's OKX client constructor resolves absent credentials from the
    # environment even for public market-data calls. Non-secret placeholders
    # prevent that lookup; these endpoints do not authenticate the request.
    public_only = not (config.api_key or config.api_secret or config.api_passphrase)
    client = get_cached_okx_http_client(
        api_key="PUBLIC_DATA_ONLY" if public_only else config.api_key,
        api_secret="PUBLIC_DATA_ONLY" if public_only else config.api_secret,
        api_passphrase="PUBLIC_DATA_ONLY" if public_only else config.api_passphrase,
        base_url=config.base_url_http,
        timeout_secs=config.http_timeout_secs,
        max_retries=config.max_retries,
        retry_delay_ms=config.retry_delay_initial_ms,
        retry_delay_max_ms=config.retry_delay_max_ms,
        environment=environment,
        proxy_url=config.proxy_url,
    )

    native_instruments = []
    for instrument_type in config.instrument_types:
        families = config.instrument_families or (None,)
        for family in families:
            instruments, _ = await client.request_instruments(instrument_type, family)
            native_instruments.extend(instruments)
            for instrument in instruments:
                client.cache_instrument(instrument)

    target = next(
        (item for item in native_instruments if str(item.id) == instrument_id),
        None,
    )
    if target is None:
        raise InstrumentNotListedError("OKX", instrument_id, f"Native OKX client did not return {instrument_id}")

    catalog = ParquetDataCatalog(str(catalog_path))
    catalog.write_data([instruments_from_pyo3([target])[0]])
    native_bar_type = nautilus_pyo3.BarType.from_str(bar_type)
    interval = BarType.from_str(bar_type).spec.timedelta
    intervals = history_bars.missing_close_intervals(catalog_path, bar_type, start, end)
    existing_events = {
        bar.ts_event for bar in catalog.bars(bar_types=[bar_type])
    }
    expected_total = sum(
        max(0, int((interval_end - interval_start) / interval) + 1)
        for interval_start, interval_end in intervals
    )
    with tqdm(total=expected_total, unit="bar", desc=f"OKX {interval} bars") as progress:
        for interval_start, interval_end in intervals:
            # OKX's historical candles response excludes the exact request
            # endpoints. Pad by one bar, then filter to the catalog interval.
            start_cursor = interval_start - interval
            end_cursor = interval_end + interval
            pages: list[list[Bar]] = []
            while end_cursor > start_cursor:
                native_page = await client.request_bars(
                    bar_type=native_bar_type,
                    start=start_cursor,
                    end=end_cursor,
                    limit=100,
                )
                if not native_page:
                    break
                page = Bar.from_pyo3_list(native_page)
                pages.append(page)
                first_event = datetime.fromtimestamp(page[0].ts_event / 1_000_000_000, history_bars.UTC)
                progress.update(min(len(page), max(0, expected_total - progress.n)))
                progress.set_postfix(from_time=first_event.isoformat())
                next_end = first_event - timedelta(milliseconds=1)
                if next_end >= end_cursor:
                    raise RuntimeError("Native OKX pagination cursor did not advance")
                end_cursor = next_end
                if first_event <= start_cursor:
                    break

            interval_bars = [bar for page in reversed(pages) for bar in page]
            start_ns = int(interval_start.timestamp() * 1_000_000_000)
            end_ns = int(interval_end.timestamp() * 1_000_000_000)
            interval_bars = [
                bar
                for bar in interval_bars
                if start_ns <= bar.ts_event <= end_ns and bar.ts_event not in existing_events
            ]

            normalized_bars = []
            for bar in interval_bars:
                values = Bar.to_dict(bar)
                values["ts_init"] = values["ts_event"]
                normalized_bars.append(Bar.from_dict(values))
            if normalized_bars:
                write_bars(catalog, bar_type, normalized_bars)
                existing_events.update(bar.ts_event for bar in normalized_bars)


def pull_history(pull: HistoryPull) -> None:
    """The venue's downloader for one ``backtesting`` data pull (``pull_data`` finds it by name)."""
    (catalog_path, adapter, instrument_id, bar_type,
     start, end, adapter_options) = (
        pull.catalog_path, pull.adapter, pull.instrument_id, pull.bar_type,
        pull.start, pull.end, pull.adapter_options)
    if not bar_type:
        raise ValueError("--bar-type is required when --data-type=bars")
    asyncio.run(
        _pull_okx_bars(
            catalog_path=catalog_path,
            adapter=adapter,
            instrument_id=instrument_id,
            bar_type=bar_type,
            start=start,
            end=end,
            adapter_options=adapter_options,
        ),
    )
