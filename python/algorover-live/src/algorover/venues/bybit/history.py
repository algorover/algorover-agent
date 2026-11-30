"""Bybit historical bars: the venue's candle requests, paging limits and interval names."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from nautilus_trader.model.data import BarType
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from tqdm import tqdm
from algorover.venues.market_data_availability import InstrumentNotListedError
from algorover.venues.market_data_availability import NoBarsReturnedError
from algorover.venues.adapters import AdapterDescriptor
from algorover.venues.bar_history import bars as history_bars
from algorover.venues.bar_history import clients as history_clients
from algorover.venues.bar_history import bar_store as history_store
from algorover.venues.bar_history import public_http
from algorover.venues.bar_history.request import HistoryPull
import asyncio


# Bybit kline `interval` values. The adapter subscribes to this same set.
_BYBIT_INTERVALS: dict[tuple[Any, int], str] = {}


def _bybit_interval_table() -> dict[tuple[Any, int], str]:
    """Fill the interval map once BarAggregation can be imported."""
    if not _BYBIT_INTERVALS:
        from nautilus_trader.model.enums import BarAggregation

        _BYBIT_INTERVALS.update({
            (BarAggregation.MINUTE, 1): "1",
            (BarAggregation.MINUTE, 3): "3",
            (BarAggregation.MINUTE, 5): "5",
            (BarAggregation.MINUTE, 15): "15",
            (BarAggregation.MINUTE, 30): "30",
            (BarAggregation.HOUR, 1): "60",
            (BarAggregation.HOUR, 2): "120",
            (BarAggregation.HOUR, 4): "240",
            (BarAggregation.HOUR, 6): "360",
            (BarAggregation.HOUR, 12): "720",
            (BarAggregation.DAY, 1): "D",
            (BarAggregation.WEEK, 1): "W",
            (BarAggregation.MONTH, 1): "M",
        })
    return _BYBIT_INTERVALS


def bybit_kline_interval(bar_type: BarType) -> str:
    """Bybit v5 `interval` for ``bar_type``, or a clear error when Bybit has no such candle."""
    history_bars._require_external_last(bar_type, "Bybit")
    interval = _bybit_interval_table().get((bar_type.spec.aggregation, bar_type.spec.step))
    if interval is None:
        raise ValueError(
            f"Bybit does not provide {history_bars._interval_code(bar_type)} bars. "
            "Supported intervals: 1m, 3m, 5m, 15m, 30m, 1h, 2h, 4h, 6h, 12h, 1d, 1w, 1M.",
        )
    return interval


async def _pull_bybit_bars(
    *,
    catalog_path: Path,
    adapter: AdapterDescriptor,
    instrument_id: str,
    bar_type: str,
    start: datetime,
    end: datetime,
    adapter_options: dict[str, Any],
) -> None:
    """Download Bybit linear klines from the public v5 API.

    The generic download node calls ``_request_instrument``, which Bybit's data
    client does not implement (``NotImplementedError``). The instrument is loaded
    with the adapter's HTTP client; klines are paged here because one response
    holds at most 1000 bars, newest first.
    """
    import json
    from urllib.parse import urlencode

    from nautilus_trader.adapters.bybit.factories import get_cached_bybit_http_client
    from nautilus_trader.core import nautilus_pyo3
    from nautilus_trader.model.instruments import instruments_from_pyo3

    parsed_bar_type = BarType.from_str(bar_type)
    interval = bybit_kline_interval(parsed_bar_type)
    config = history_clients._client_config(adapter, adapter_options, instrument_id)
    public_only = not (config.api_key or config.api_secret)
    client = get_cached_bybit_http_client(
        environment=config.environment or nautilus_pyo3.BybitEnvironment.MAINNET,
        api_key="PUBLIC_DATA_ONLY" if public_only else config.api_key,
        api_secret="PUBLIC_DATA_ONLY" if public_only else config.api_secret,
        base_url=config.base_url_http,
        proxy_url=getattr(config, "proxy_url", None) or public_http._https_proxy_url(),
    )
    symbol = instrument_id.split(".", 1)[0]
    product_type = nautilus_pyo3.bybit_product_type_from_symbol(symbol)
    raw_symbol = nautilus_pyo3.bybit_extract_raw_symbol(symbol)
    if product_type == nautilus_pyo3.BybitProductType.LINEAR:
        category = "linear"
    elif product_type == nautilus_pyo3.BybitProductType.INVERSE:
        category = "inverse"
    elif product_type == nautilus_pyo3.BybitProductType.SPOT:
        category = "spot"
    else:
        raise ValueError(f"Bybit bar download does not support {instrument_id}")
    native_instruments = await client.request_instruments(product_type, raw_symbol)
    target = next((item for item in native_instruments if str(item.id) == instrument_id), None)
    if target is None:
        raise InstrumentNotListedError("BYBIT", instrument_id, f"Native Bybit client did not return {instrument_id}")

    catalog = ParquetDataCatalog(str(catalog_path))
    instrument = instruments_from_pyo3([target])[0]
    catalog.write_data([instrument])
    bar_delta = parsed_bar_type.spec.timedelta

    def fetch(window_start: datetime, window_end: datetime) -> list[list[Any]]:
        query = urlencode({
            "category": category,
            "symbol": raw_symbol,
            "interval": interval,
            "start": str(int(window_start.timestamp() * 1000)),
            "end": str(int(window_end.timestamp() * 1000)),
            "limit": "1000",
        })
        payload = public_http._read_public_json(f"https://api.bybit.com/v5/market/kline?{query}")
        if not isinstance(payload, dict) or payload.get("retCode") != 0:
            raise RuntimeError(f"Bybit kline rejected the request: {json.dumps(payload)[:300]}")
        rows = (payload.get("result") or {}).get("list") or []
        if not isinstance(rows, list):
            raise RuntimeError("Bybit kline returned no row list")
        return rows

    intervals = history_bars.missing_close_intervals(catalog_path, bar_type, start, end)
    existing_events = {bar.ts_event for bar in catalog.bars(bar_types=[bar_type])}
    expected_total = sum(
        max(0, int((interval_end - interval_start) / bar_delta) + 1)
        for interval_start, interval_end in intervals
    )
    with tqdm(total=expected_total, unit="bar", desc=f"BYBIT {bar_delta} bars") as progress:
        for interval_start, interval_end in intervals:
            rows = history_bars.collect_backward_pages(
                interval_start - bar_delta,
                interval_end,
                page_size=1000,
                max_window=None,
                fetch=fetch,
                stamp=lambda row: datetime.fromtimestamp(int(row[0]) / 1000, history_bars.UTC),
            )
            page = history_bars._bars_from_ohlcv(
                instrument,
                parsed_bar_type,
                [(int(row[0]), row[1], row[2], row[3], row[4], row[5]) for row in rows],
            )
            start_ns = int(interval_start.timestamp() * 1_000_000_000)
            end_ns = int(interval_end.timestamp() * 1_000_000_000)
            written = history_store._store_bars(
                catalog, bar_type, page, start_ns=start_ns, end_ns=end_ns, existing_events=existing_events,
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
            "BYBIT", bar_type, f"Native Bybit adapter returned no {bar_type} bars for the requested period",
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
        _pull_bybit_bars(
            catalog_path=catalog_path,
            adapter=adapter,
            instrument_id=instrument_id,
            bar_type=bar_type,
            start=start,
            end=end,
            adapter_options=adapter_options,
        ),
    )
