"""Bitget historical bars: the venue's candle requests, paging limits and interval names."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any
from nautilus_trader.model.data import Bar
from nautilus_trader.model.data import BarType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from tqdm import tqdm
from algorover.venues.market_data_availability import InstrumentNotListedError
from algorover.venues.market_data_availability import NoBarsReturnedError
from algorover.venues.bar_history.bar_store import write_bars
from algorover.venues.adapters import AdapterDescriptor
from algorover.venues.environment import resolve_proxy_url
from algorover.venues.bar_history import bars as history_bars
from algorover.venues.bar_history import clients as history_clients
from algorover.venues.bar_history import public_http
from algorover.venues.bar_history.request import HistoryPull
import asyncio


async def _pull_bitget_bars(
    *,
    catalog_path: Path,
    adapter: AdapterDescriptor,
    instrument_id: str,
    bar_type: str,
    start: datetime,
    end: datetime,
    adapter_options: dict[str, Any],
) -> None:
    """Download Bitget USDT-futures bars from the v2 history-candles API.

    The adapter's v3 ``market/candles`` request is a single page (999 bars) and only
    reaches recent history. v2 ``history-candles`` reaches about 2000 days, 200 bars
    at a time, and rejects a start/end wider than 90 days. The instrument still comes
    from the adapter's HTTP client.
    """
    from nautilus_trader.adapters.bitget.factories import get_cached_bitget_http_client
    from nautilus_trader.adapters.bitget.symbol import parse_bitget_instrument_id
    from nautilus_trader.model.instruments import instruments_from_pyo3

    parsed_bar_type = BarType.from_str(bar_type)
    granularity = _bitget_granularity(parsed_bar_type)
    config = history_clients._client_config(adapter, adapter_options, instrument_id)
    demo = False
    if hasattr(config, "resolved_environment"):
        demo = bool(config.resolved_environment().is_demo)
    # The installed Bitget HTTP binding does not accept proxy_url yet. Offer it anyway so a
    # wheel that does will use the account proxy, and drop it when this wheel rejects the argument.
    client_kwargs = {
        "api_key": config.api_key,
        "api_secret": config.api_secret,
        "api_passphrase": config.api_passphrase,
        "base_url": config.base_url_http,
        "demo": demo,
        "proxy_url": getattr(config, "proxy_url", None) or resolve_proxy_url(),
    }
    try:
        client = get_cached_bitget_http_client(**client_kwargs)
    except TypeError as error:
        if "proxy_url" not in str(error):
            raise
        client_kwargs.pop("proxy_url", None)
        client = get_cached_bitget_http_client(**client_kwargs)

    raw_symbol, product_type = parse_bitget_instrument_id(InstrumentId.from_str(instrument_id))
    native_instruments = await client.request_instruments(product_type.value)
    target = next(
        (item for item in native_instruments if str(item.id) == instrument_id),
        None,
    )
    if target is None:
        raise InstrumentNotListedError("BITGET", instrument_id, f"Native Bitget client did not return {instrument_id}")

    catalog = ParquetDataCatalog(str(catalog_path))
    instrument = instruments_from_pyo3([target])[0]
    catalog.write_data([instrument])

    bar_delta = parsed_bar_type.spec.timedelta
    product = product_type.ws_inst_type
    intervals = history_bars.missing_close_intervals(catalog_path, bar_type, start, end)
    existing_events = {bar.ts_event for bar in catalog.bars(bar_types=[bar_type])}
    expected_total = sum(
        max(0, int((interval_end - interval_start) / bar_delta) + 1)
        for interval_start, interval_end in intervals
    )
    with tqdm(total=expected_total, unit="bar", desc=f"BITGET {bar_delta} bars") as progress:
        for interval_start, interval_end in intervals:
            rows = history_bars.collect_backward_pages(
                interval_start - bar_delta,
                interval_end,
                page_size=_BITGET_HISTORY_PAGE,
                max_window=_BITGET_HISTORY_WINDOW,
                fetch=lambda window_start, window_end: _bitget_history_rows(
                    raw_symbol, product, granularity, window_start, window_end,
                ),
                stamp=lambda row: datetime.fromtimestamp(int(row[0]) / 1000, history_bars.UTC),
            )
            page = history_bars._bars_from_ohlcv(
                instrument,
                parsed_bar_type,
                [(int(row[0]), row[1], row[2], row[3], row[4], row[5]) for row in rows],
            )
            start_ns = int(interval_start.timestamp() * 1_000_000_000)
            end_ns = int(interval_end.timestamp() * 1_000_000_000)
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

    start_ns = int(start.timestamp() * 1_000_000_000)
    end_ns = int(end.timestamp() * 1_000_000_000)
    downloaded = [
        bar
        for bar in ParquetDataCatalog(str(catalog_path)).bars(bar_types=[bar_type])
        if start_ns <= bar.ts_event <= end_ns
    ]
    if not downloaded:
        raise NoBarsReturnedError(
            "BITGET", bar_type, f"Native Bitget adapter returned no {bar_type} bars for the requested period",
        )


_BITGET_HISTORY_PAGE = 200


# v2 history-candles rejects a start/end wider than 90 days (91 days is HTTP 400).
_BITGET_HISTORY_WINDOW = timedelta(days=89)


def _bitget_granularity(bar_type: BarType) -> str:
    """Bitget v2 granularity. 2h and 1w exist on the raw API but the adapter does not subscribe to them."""
    from nautilus_trader.adapters.bitget.data import bitget_interval_from_bar_type

    history_bars._require_external_last(bar_type, "Bitget")
    return bitget_interval_from_bar_type(bar_type)


def _bitget_history_rows(
    symbol: str,
    product_type: str,
    granularity: str,
    start: datetime,
    end: datetime,
) -> list[list[Any]]:
    import json
    from urllib.parse import urlencode

    query = urlencode({
        "symbol": symbol,
        "productType": product_type,
        "granularity": granularity,
        "startTime": str(int(start.timestamp() * 1000)),
        "endTime": str(int(end.timestamp() * 1000)),
        "limit": str(_BITGET_HISTORY_PAGE),
    })
    payload = public_http._read_public_json(f"https://api.bitget.com/api/v2/mix/market/history-candles?{query}")
    if not isinstance(payload, dict) or str(payload.get("code")) != "00000":
        raise RuntimeError(f"Bitget history candles rejected the request: {json.dumps(payload)[:300]}")
    rows = payload.get("data") or []
    if not isinstance(rows, list):
        raise RuntimeError("Bitget history candles returned no row list")
    return rows


def pull_history(pull: HistoryPull) -> None:
    """The venue's downloader for one ``backtesting`` data pull (``pull_data`` finds it by name)."""
    (catalog_path, adapter, instrument_id, bar_type,
     start, end, adapter_options) = (
        pull.catalog_path, pull.adapter, pull.instrument_id, pull.bar_type,
        pull.start, pull.end, pull.adapter_options)
    if not bar_type:
        raise ValueError("--bar-type is required when --data-type=bars")
    asyncio.run(
        _pull_bitget_bars(
            catalog_path=catalog_path,
            adapter=adapter,
            instrument_id=instrument_id,
            bar_type=bar_type,
            start=start,
            end=end,
            adapter_options=adapter_options,
        ),
    )
