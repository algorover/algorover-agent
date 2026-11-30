"""Kraken historical bars: the venue's candle requests, paging limits and interval names."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from pathlib import Path
from collections.abc import Callable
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


# Kraken Futures charts `resolution` values: there is no 2h, 3m or 6h candle.
_KRAKEN_INTERVALS: dict[tuple[Any, int], str] = {}


# One charts response holds at most 2000 candles, oldest first, with `more_candles` set when there are more.
_KRAKEN_PAGE = 2000


def _kraken_interval_table() -> dict[tuple[Any, int], str]:
    """Fill the interval map once BarAggregation can be imported."""
    if not _KRAKEN_INTERVALS:
        from nautilus_trader.model.enums import BarAggregation

        _KRAKEN_INTERVALS.update({
            (BarAggregation.MINUTE, 1): "1m",
            (BarAggregation.MINUTE, 5): "5m",
            (BarAggregation.MINUTE, 15): "15m",
            (BarAggregation.MINUTE, 30): "30m",
            (BarAggregation.HOUR, 1): "1h",
            (BarAggregation.HOUR, 4): "4h",
            (BarAggregation.HOUR, 12): "12h",
            (BarAggregation.DAY, 1): "1d",
            (BarAggregation.WEEK, 1): "1w",
        })
    return _KRAKEN_INTERVALS


def kraken_chart_interval(bar_type: BarType) -> str:
    """Kraken Futures charts `resolution` for ``bar_type``, or a clear error when Kraken has no such candle."""
    history_bars._require_external_last(bar_type, "Kraken")
    interval = _kraken_interval_table().get((bar_type.spec.aggregation, bar_type.spec.step))
    if interval is None:
        raise ValueError(
            f"Kraken does not provide {history_bars._interval_code(bar_type)} bars. "
            "Supported intervals: 1m, 5m, 15m, 30m, 1h, 4h, 12h, 1d, 1w.",
        )
    return interval


def _kraken_symbol(instrument_id: str) -> str:
    """``PF_XBTUSD`` of ``PF_XBTUSD.KRAKEN``; only USD-margined perpetuals are downloaded."""
    symbol, separator, venue = instrument_id.rpartition(".")
    if separator != "." or venue != "KRAKEN" or not symbol.startswith("PF_"):
        raise ValueError(f"Unsupported Kraken instrument id: {instrument_id}")
    return symbol


def kraken_collect_candles(
    fetch: Callable[[datetime, datetime], tuple[list[dict[str, Any]], bool]],
    first: datetime,
    last: datetime,
    step: timedelta,
    now: datetime,
) -> list[tuple[Any, ...]]:
    """Candles of ``[first, last]`` as ``(open_ms, o, h, l, c, v)`` rows, oldest first, without duplicates.

    ``fetch(from, to)`` returns one response, oldest candle first, and whether more follow it. The
    next request starts after the last candle received; a response that does not advance ends the loop.
    The candle still forming (its close is after ``now``) is not a bar yet and is dropped.
    """
    rows: dict[int, tuple[Any, ...]] = {}
    cursor = first
    while True:
        candles, more = fetch(cursor, last)
        for candle in candles:
            open_ms = int(candle["time"])
            if datetime.fromtimestamp(open_ms / 1000, history_bars.UTC) + step > now:
                continue
            rows[open_ms] = (open_ms, candle["open"], candle["high"], candle["low"], candle["close"],
                             candle.get("volume") or "0")
        if not more or not candles:
            break
        following = datetime.fromtimestamp(int(candles[-1]["time"]) / 1000, history_bars.UTC) + step
        if following <= cursor:
            break
        cursor = following
    return [rows[key] for key in sorted(rows)]


async def _pull_kraken_bars(
    *,
    catalog_path: Path,
    adapter: AdapterDescriptor,
    instrument_id: str,
    bar_type: str,
    start: datetime,
    end: datetime,
    adapter_options: dict[str, Any],
) -> None:
    """Download Kraken Futures trade candles from the public charts API.

    The instrument comes from the adapter's futures HTTP client. A charts response holds at most
    2000 candles, oldest first, so each missing interval is paged forward until ``more_candles`` ends.
    """
    import json
    from urllib.parse import quote, urlencode

    from nautilus_trader.adapters.kraken.factories import get_cached_kraken_futures_http_client
    from nautilus_trader.core import nautilus_pyo3
    from nautilus_trader.model.instruments import instruments_from_pyo3

    parsed_bar_type = BarType.from_str(bar_type)
    resolution = kraken_chart_interval(parsed_bar_type)
    symbol = _kraken_symbol(instrument_id)
    config = history_clients._client_config(adapter, adapter_options, instrument_id)
    demo = config.environment == nautilus_pyo3.KrakenEnvironment.DEMO
    public_only = not (config.api_key or config.api_secret)
    client = get_cached_kraken_futures_http_client(
        api_key="PUBLIC_DATA_ONLY" if public_only else config.api_key,
        api_secret="PUBLIC_DATA_ONLY" if public_only else config.api_secret,
        base_url=config.base_url_http_futures,
        demo=demo,
        proxy_url=getattr(config, "proxy_url", None) or public_http._https_proxy_url(),
    )
    native_instruments = await client.request_instruments()
    target = next((item for item in native_instruments if str(item.id) == instrument_id), None)
    if target is None:
        raise InstrumentNotListedError("KRAKEN", instrument_id, f"Native Kraken client did not return {instrument_id}")

    catalog = ParquetDataCatalog(str(catalog_path))
    instrument = instruments_from_pyo3([target])[0]
    catalog.write_data([instrument])
    bar_delta = parsed_bar_type.spec.timedelta
    # Candles are public market data on the live host even when the account runs on the demo one.
    charts_url = f"https://futures.kraken.com/api/charts/v1/trade/{quote(symbol, safe='')}/{resolution}"

    def fetch(window_start: datetime, window_end: datetime) -> tuple[list[dict[str, Any]], bool]:
        query = urlencode({"from": int(window_start.timestamp()), "to": int(window_end.timestamp())})
        payload = public_http._read_public_json(f"{charts_url}?{query}")
        if not isinstance(payload, dict) or not isinstance(payload.get("candles"), list):
            raise RuntimeError(f"Kraken charts rejected the request: {json.dumps(payload)[:300]}")
        return payload["candles"], bool(payload.get("more_candles"))

    intervals = history_bars.missing_close_intervals(catalog_path, bar_type, start, end)
    existing_events = {bar.ts_event for bar in catalog.bars(bar_types=[bar_type])}
    expected_total = sum(
        max(0, int((interval_end - interval_start) / bar_delta) + 1)
        for interval_start, interval_end in intervals
    )
    now = datetime.now(history_bars.UTC)
    with tqdm(total=expected_total, unit="bar", desc=f"KRAKEN {bar_delta} bars") as progress:
        for interval_start, interval_end in intervals:
            rows = kraken_collect_candles(fetch, interval_start - bar_delta, interval_end, bar_delta, now)
            page = history_bars._bars_from_ohlcv(instrument, parsed_bar_type, rows)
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
            "KRAKEN", bar_type, f"Native Kraken adapter returned no {bar_type} bars for the requested period",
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
        _pull_kraken_bars(
            catalog_path=catalog_path,
            adapter=adapter,
            instrument_id=instrument_id,
            bar_type=bar_type,
            start=start,
            end=end,
            adapter_options=adapter_options,
        ),
    )
