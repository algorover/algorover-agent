"""Kalshi historical bars: the venue's candle requests, paging limits and interval names."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from pathlib import Path
import time
from collections.abc import Callable
from typing import Any
from nautilus_trader.model.data import BarType
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from tqdm import tqdm
from algorover.venues.market_data_availability import InstrumentNotListedError
from algorover.venues.market_data_availability import NoBarsReturnedError
from algorover.venues.bar_history import bars as history_bars
from algorover.venues.bar_history import bar_store as history_store
from algorover.venues.bar_history import public_http
from algorover.venues.bar_history.request import HistoryPull


def kalshi_collect_candles(
    fetch: Callable[[int, int, bool], list[dict[str, Any]]],
    first: datetime,
    last: datetime,
    step: timedelta,
    now: datetime,
) -> list[dict[str, Any]]:
    """Candles closing in ``[first, last]``, oldest first, without duplicates.

    ``fetch(start_ts, end_ts, include_latest_before_start)`` returns one response. A response
    holds at most 5000 candles, so the range is walked in windows of 4999 steps. The first window
    also asks for the latest candle before it, whose ``price.previous`` carries the last trade
    into a window that opens without one. A candle closing after ``now`` is still forming.
    """
    step_s = int(step.total_seconds())
    span_s = step_s * 4999
    candles: dict[int, dict[str, Any]] = {}
    cursor = int(first.timestamp())
    end_s = int(last.timestamp())
    now_s = int(now.timestamp())
    while cursor <= end_s:
        window_end = min(cursor + span_s, end_s)
        for candle in fetch(cursor, window_end, cursor == int(first.timestamp())):
            close_s = int(candle["end_period_ts"])
            if close_s <= now_s:
                candles[close_s] = candle
        cursor = window_end + step_s
    return [candles[key] for key in sorted(candles)]


def _pull_kalshi_bars(
    *,
    catalog_path: Path,
    instrument_id: str,
    bar_type: str,
    start: datetime,
    end: datetime,
) -> None:
    """Download Kalshi perpetual candles from the public REST API (no credentials, live host).

    The instrument comes from the live market list. Prices are converted to coin prices by the
    adapter's ``parsing``. Kalshi only has 1-minute, 1-hour and New-York-midnight daily candles;
    other bars, including UTC days, are synthesized from the first two before this is called.
    Minutes without trades and maintenance gaps are written as flat zero-volume bars, so the
    coverage check does not ask for them again and coarser bars over them stay complete.
    """
    import json
    from urllib.parse import quote, urlencode

    from nautilus_trader.adapters.kalshi.constants import KALSHI_LIVE_HTTP_BASE_URL
    from nautilus_trader.adapters.kalshi.parsing import bar_from_kalshi_row
    from nautilus_trader.adapters.kalshi.parsing import contract_size
    from nautilus_trader.adapters.kalshi.parsing import fill_candle_gaps
    from nautilus_trader.adapters.kalshi.parsing import instrument_from_kalshi_market
    from nautilus_trader.adapters.kalshi.parsing import kalshi_candle_rows
    from nautilus_trader.adapters.kalshi.parsing import kalshi_period_minutes
    from nautilus_trader.adapters.kalshi.symbol import kalshi_live_ticker

    parsed_bar_type = BarType.from_str(bar_type)
    bar_delta = parsed_bar_type.spec.timedelta
    period = kalshi_period_minutes(int(bar_delta.total_seconds()))
    if period == 1440:
        raise ValueError("Kalshi daily candles close at New York midnight; build 1-DAY bars from 1-HOUR bars")
    ticker = kalshi_live_ticker(instrument_id)
    payload = public_http._read_public_json(f"{KALSHI_LIVE_HTTP_BASE_URL}/margin/markets?limit=1000")
    market = next((item for item in (payload or {}).get("markets", []) if item.get("ticker") == ticker), None)
    if market is None:
        raise InstrumentNotListedError("KALSHI", instrument_id, f"Kalshi market list has no {ticker}")
    instrument = instrument_from_kalshi_market(market, time.time_ns())
    if str(instrument.id) != instrument_id:
        raise RuntimeError(f"Kalshi market {ticker} resolved to {instrument.id}, not {instrument_id}")
    catalog = ParquetDataCatalog(str(catalog_path))
    catalog.write_data([instrument])
    size = contract_size(market)
    candles_url = f"{KALSHI_LIVE_HTTP_BASE_URL}/margin/markets/{quote(ticker, safe='')}/candlesticks"

    def fetch(start_ts: int, end_ts: int, include_latest: bool) -> list[dict[str, Any]]:
        query = {"start_ts": start_ts, "end_ts": end_ts, "period_interval": period}
        if include_latest:
            query["include_latest_before_start"] = "true"
        response = public_http._read_public_json(f"{candles_url}?{urlencode(query)}")
        if not isinstance(response, dict) or not isinstance(response.get("candlesticks"), list):
            raise RuntimeError(f"Kalshi candlesticks rejected the request: {json.dumps(response)[:300]}")
        return response["candlesticks"]

    step_ns = int(bar_delta.total_seconds() * 1_000_000_000)
    intervals = history_bars.missing_close_intervals(catalog_path, bar_type, start, end)
    existing_events = {bar.ts_event for bar in catalog.bars(bar_types=[bar_type])}
    expected_total = sum(
        max(0, int((interval_end - interval_start) / bar_delta) + 1)
        for interval_start, interval_end in intervals
    )
    now = datetime.now(history_bars.UTC)
    with tqdm(total=expected_total, unit="bar", desc=f"KALSHI {bar_delta} bars") as progress:
        for interval_start, interval_end in intervals:
            candles = kalshi_collect_candles(fetch, interval_start - bar_delta, interval_end, bar_delta, now)
            rows = fill_candle_gaps(kalshi_candle_rows(candles, size), step_ns)
            page = [
                bar_from_kalshi_row(parsed_bar_type, row, instrument.price_precision, instrument.size_precision)
                for row in rows
            ]
            written = history_store._store_bars(
                catalog, bar_type, page,
                start_ns=int(interval_start.timestamp() * 1_000_000_000),
                end_ns=int(interval_end.timestamp() * 1_000_000_000),
                existing_events=existing_events,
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
        raise NoBarsReturnedError("KALSHI", bar_type, f"Kalshi returned no {bar_type} candles for the requested period")


def pull_history(pull: HistoryPull) -> None:
    """The venue's downloader for one ``backtesting`` data pull (``pull_data`` finds it by name)."""
    (catalog_path, instrument_id, bar_type,
     start, end) = (
        pull.catalog_path, pull.instrument_id, pull.bar_type,
        pull.start, pull.end)
    if not bar_type:
        raise ValueError("--bar-type is required when --data-type=bars")
    _pull_kalshi_bars(
        catalog_path=catalog_path,
        instrument_id=instrument_id,
        bar_type=bar_type,
        start=start,
        end=end,
    )
