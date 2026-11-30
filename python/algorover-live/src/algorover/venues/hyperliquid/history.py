"""Hyperliquid historical bars: the venue's candle requests, paging limits and interval names."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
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


_HYPERLIQUID_INTERVALS: dict[tuple[Any, int], str] = {}


# candleSnapshot returns about the latest 5000 bars (a 10-day 1-minute request
# came back with 5074). Treat a response this large whose first bar is still
# after the request as the venue cap, not as a complete history.
_HYPERLIQUID_HISTORY_FLOOR = 4500


_INTERVAL_ZH = {"MINUTE": "分钟", "HOUR": "小时", "DAY": "日", "WEEK": "周", "MONTH": "月"}


def _hyperliquid_interval_table() -> dict[tuple[Any, int], str]:
    """Fill the interval map once BarAggregation can be imported."""
    if not _HYPERLIQUID_INTERVALS:
        from nautilus_trader.model.enums import BarAggregation

        for step in (1, 3, 5, 15, 30):
            _HYPERLIQUID_INTERVALS[(BarAggregation.MINUTE, step)] = f"{step}m"
        for step in (1, 2, 4, 8, 12):
            _HYPERLIQUID_INTERVALS[(BarAggregation.HOUR, step)] = f"{step}h"
        for step in (1, 3):
            _HYPERLIQUID_INTERVALS[(BarAggregation.DAY, step)] = f"{step}d"
        _HYPERLIQUID_INTERVALS[(BarAggregation.WEEK, 1)] = "1w"
        _HYPERLIQUID_INTERVALS[(BarAggregation.MONTH, 1)] = "1M"
    return _HYPERLIQUID_INTERVALS


def hyperliquid_candle_interval(bar_type: BarType) -> str:
    """Hyperliquid candleSnapshot `interval`, or a clear error (there is no 6h candle)."""
    history_bars._require_external_last(bar_type, "Hyperliquid")
    interval = _hyperliquid_interval_table().get((bar_type.spec.aggregation, bar_type.spec.step))
    if interval is None:
        raise ValueError(
            f"Hyperliquid does not provide {history_bars._interval_code(bar_type)} bars. "
            "Supported intervals: 1m, 3m, 5m, 15m, 30m, 1h, 2h, 4h, 8h, 12h, 1d, 3d, 1w, 1M.",
        )
    return interval


def _zh_period(interval_code: str) -> str:
    step, _, aggregation = interval_code.partition("-")
    unit = _INTERVAL_ZH.get(aggregation.upper(), aggregation)
    return f"{step} {unit}" if step else interval_code


def hyperliquid_history_limit(
    *,
    returned: int,
    earliest: datetime,
    start: datetime,
    step: timedelta,
    instrument_id: str,
    bar_type: str,
    interval_code: str,
) -> Any:
    """The insufficient-data error when a candleSnapshot cannot cover ``start``.

    ``None`` when the response is smaller than the venue cap (a newly listed
    market) or when the first bar already covers the request. The caller then
    keeps the ordinary leading-gap check.
    """
    from algorover.venues.market_data_availability import MarketDataInsufficientError

    if returned < _HYPERLIQUID_HISTORY_FLOOR or earliest <= start + step:
        return None
    period = _zh_period(interval_code)
    return MarketDataInsufficientError(
        "HYPERLIQUID",
        instrument_id,
        bar_type,
        start,
        earliest,
        detail=(
            f"Hyperliquid 只提供最近约 {returned} 根 {period} K 线，"
            "请缩短区间或改用其他回测交易所。"
        ),
        history_bars=returned,
        interval=interval_code,
    )


def _hyperliquid_coin(instrument_id: str) -> str:
    symbol, separator, venue = instrument_id.rpartition(".")
    if separator != "." or venue != "HYPERLIQUID" or not symbol.endswith("-USD-PERP"):
        raise ValueError(f"Unsupported Hyperliquid instrument id: {instrument_id}")
    coin = symbol[: -len("-USD-PERP")]
    if not coin:
        raise ValueError(f"Unsupported Hyperliquid instrument id: {instrument_id}")
    return coin


async def _pull_hyperliquid_bars(
    *,
    catalog_path: Path,
    adapter: AdapterDescriptor,
    instrument_id: str,
    bar_type: str,
    start: datetime,
    end: datetime,
    adapter_options: dict[str, Any],
) -> None:
    """Download Hyperliquid candles from the public info endpoint.

    The generic download node logs ``Instrument not found`` and writes nothing.
    ``_request_instrument`` only reads the provider cache, and that cache is
    filled in ``_connect``; the download engine never connects the client, so
    the cache stays empty. The instrument is loaded here through the adapter's
    HTTP client. ``candleSnapshot`` returns only the most recent ~5000 bars, so
    a request that starts before that window fails instead of backtesting the
    truncated series.
    """
    import json

    from nautilus_trader.adapters.hyperliquid.factories import get_cached_hyperliquid_http_client
    from nautilus_trader.core.nautilus_pyo3 import HyperliquidEnvironment
    from nautilus_trader.model.instruments import instruments_from_pyo3

    parsed_bar_type = BarType.from_str(bar_type)
    interval = hyperliquid_candle_interval(parsed_bar_type)
    interval_code = history_bars._interval_code(parsed_bar_type)
    coin = _hyperliquid_coin(instrument_id)
    config = history_clients._client_config(adapter, adapter_options, instrument_id)
    client = get_cached_hyperliquid_http_client(
        environment=config.environment or HyperliquidEnvironment.MAINNET,
        proxy_url=getattr(config, "proxy_url", None) or public_http._https_proxy_url(),
    )
    native_instruments = await client.load_instrument_definitions(
        include_spot=False,
        include_perps=True,
        include_perps_hip3=False,
        include_outcomes=False,
    )
    target = next((item for item in native_instruments if str(item.id) == instrument_id), None)
    if target is None:
        raise InstrumentNotListedError(
            "HYPERLIQUID", instrument_id, f"Native Hyperliquid client did not return {instrument_id}",
        )

    catalog = ParquetDataCatalog(str(catalog_path))
    instrument = instruments_from_pyo3([target])[0]
    catalog.write_data([instrument])
    bar_delta = parsed_bar_type.spec.timedelta
    intervals = history_bars.missing_close_intervals(catalog_path, bar_type, start, end)
    existing_events = {bar.ts_event for bar in catalog.bars(bar_types=[bar_type])}
    expected_total = sum(
        max(0, int((interval_end - interval_start) / bar_delta) + 1)
        for interval_start, interval_end in intervals
    )
    with tqdm(total=expected_total, unit="bar", desc=f"HYPERLIQUID {bar_delta} bars") as progress:
        for interval_start, interval_end in intervals:
            payload = public_http._read_public_json(
                "https://api.hyperliquid.xyz/info",
                body=json.dumps({
                    "type": "candleSnapshot",
                    "req": {
                        "coin": coin,
                        "interval": interval,
                        "startTime": int((interval_start - bar_delta).timestamp() * 1000),
                        "endTime": int(interval_end.timestamp() * 1000),
                    },
                }).encode(),
                headers={"Content-Type": "application/json"},
            )
            if isinstance(payload, dict):
                raise RuntimeError(f"Hyperliquid candles rejected the request: {json.dumps(payload)[:300]}")
            if not isinstance(payload, list):
                raise RuntimeError("Hyperliquid candles returned no row list")
            rows = [
                (int(row["t"]), row["o"], row["h"], row["l"], row["c"], row.get("v") or "0")
                for row in payload
                if isinstance(row, dict) and "t" in row
            ]
            page = history_bars._bars_from_ohlcv(instrument, parsed_bar_type, rows)
            start_ns = int(interval_start.timestamp() * 1_000_000_000)
            end_ns = int(interval_end.timestamp() * 1_000_000_000)
            in_window = [bar for bar in page if start_ns <= bar.ts_event <= end_ns]
            if in_window:
                earliest = datetime.fromtimestamp(min(bar.ts_event for bar in in_window) / 1_000_000_000, history_bars.UTC)
                limited = hyperliquid_history_limit(
                    returned=len(payload),
                    earliest=earliest,
                    start=interval_start,
                    step=bar_delta,
                    instrument_id=instrument_id,
                    bar_type=bar_type,
                    interval_code=interval_code,
                )
                if limited is not None:
                    raise limited
            written = history_store._store_bars(
                catalog, bar_type, in_window, start_ns=start_ns, end_ns=end_ns, existing_events=existing_events,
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
            "HYPERLIQUID",
            bar_type,
            f"Native Hyperliquid adapter returned no {bar_type} bars for the requested period",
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
        _pull_hyperliquid_bars(
            catalog_path=catalog_path,
            adapter=adapter,
            instrument_id=instrument_id,
            bar_type=bar_type,
            start=start,
            end=end,
            adapter_options=adapter_options,
        ),
    )
