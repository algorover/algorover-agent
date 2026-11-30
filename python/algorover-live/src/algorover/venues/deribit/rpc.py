"""Deribit JSON-RPC public history: DERIBIT and COINBASE_INTL (whose gateway is the same API)
share requests and paging.

The exchange name, host, instrument construction and bar parsing are supplied by the caller; the
catalog is the sole owner of metadata and cache.
"""
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from nautilus_trader.model.data import BarType
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from algorover.venues.market_data_availability import NoBarsReturnedError

# Rate limited (10028), please retry (10040) and matching queue full (10047) are retryable; every
# other error code fails immediately.
RETRYABLE_CODES = (10028, 10040, 10047)
# At most 1000 open points per page; the API caps one call at 5001 bars and keeps only the latest
# span beyond that.
PAGE_BARS = 1000


class PublicRpcError(RuntimeError):
    """Keeps only the error code of the public method; arbitrary response text is never echoed."""

    def __init__(self, code: Any, label: str = "Deribit"):
        self.code = code
        super().__init__(f"{label} public RPC error {code}")


def public_request(base_url: str, method: str, params: dict[str, Any], *, label: str,
                   proxy_url: str | None = None) -> Any:
    """At most three sequential requests; permission/parameter errors fail immediately, and
    interrupts are not caught."""
    from algorover.venues.bar_history.public_http import _read_public_json

    url = f"{base_url}/public/{method}?{urlencode(params)}"
    for attempt in range(3):
        try:
            # This layer alone controls the limit of three attempts, so it does not multiply with
            # retries in the underlying HTTP layer.
            payload = (_read_public_json(url, proxy_url=proxy_url, attempts=1) if proxy_url
                       else _read_public_json(url, attempts=1))
            if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
                raise ValueError(f"{label} invalid JSON-RPC envelope")
            if payload.get("error") is not None:
                error = payload["error"]
                raise PublicRpcError(error.get("code") if isinstance(error, dict) else "invalid_error", label)
            if "result" not in payload:
                raise ValueError(f"{label} missing JSON-RPC result")
            return payload["result"]
        except HTTPError as error:
            if error.code != 429 and not 500 <= error.code <= 599:
                raise
            if attempt == 2:
                raise
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
        except PublicRpcError as error:
            if error.code not in RETRYABLE_CODES or attempt == 2:
                raise
        time.sleep(0.5 * 2**attempt)
    raise AssertionError("unreachable")


def decimal_value(value: Any, name: str, *, label: str, positive: bool = False) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as error:
        raise ValueError(f"{label} invalid {name}") from error
    if not result.is_finite() or (positive and result <= 0):
        raise ValueError(f"{label} invalid {name}")
    return result


def chart_rows(result: Any, step_ms: int, now_ms: int, *, label: str) -> list[tuple]:
    """Return (open_ms, O, H, L, C, V) sorted and de-duplicated by open milliseconds; an unclosed
    last bar is dropped, and missing market data is never fabricated."""
    if not isinstance(result, dict) or result.get("status") not in {"ok", "no_data"}:
        raise ValueError(f"{label} invalid chart status")
    keys = ("ticks", "open", "high", "low", "close", "volume", "cost")
    arrays = [result.get(key) for key in keys]
    if result["status"] == "no_data" and all(value in (None, []) for value in arrays):
        return []
    if not all(isinstance(value, list) for value in arrays) or len({len(value) for value in arrays}) != 1:
        raise ValueError(f"{label} truncated chart arrays")
    if result["status"] == "no_data":
        raise ValueError(f"{label} no_data contains candles")
    rows = {}
    for values in zip(*arrays):
        timestamp = decimal_value(values[0], "tick", label=label)
        if timestamp < 0 or timestamp != timestamp.to_integral_value() or int(timestamp) % step_ms:
            raise ValueError(f"{label} invalid candle open timestamp")
        tick = int(timestamp)
        o, h, l, c = (decimal_value(value, key, label=label, positive=True) for key, value in zip(keys[1:5], values[1:5]))
        v, cost = (decimal_value(value, key, label=label) for key, value in zip(keys[5:], values[5:]))
        if v < 0 or cost < 0 or not l <= min(o, c) <= max(o, c) <= h:
            raise ValueError(f"{label} invalid OHLCV")
        row = (tick, o, h, l, c, v)
        if tick in rows and rows[tick] != row:
            raise ValueError(f"{label} conflicting duplicate candle")
        if tick + step_ms <= now_ms:
            rows[tick] = row
    return [rows[key] for key in sorted(rows)]


def pull_chart_bars(request: Callable[[str, dict[str, Any]], Any], *, venue: str, name: str,
                    load_instrument: Callable[[], Any], parse_rows: Callable[[Any, int, int], list[tuple]],
                    catalog_path: Path, instrument_id: str, bar_type: str,
                    start: datetime, end: datetime) -> None:
    """Download ``bar_type`` over a closed range of close times; pages already written are reused
    when a failed run is repeated. The caller has checked that the interval is native to the exchange."""
    from algorover.venues.bar_history.bar_store import write_bars
    from algorover.venues.bar_history.bars import _bars_from_ohlcv, missing_close_intervals

    parsed = BarType.from_str(bar_type)
    step_ms = int(parsed.spec.timedelta.total_seconds()) * 1000
    catalog = ParquetDataCatalog(str(catalog_path))
    existing = catalog.instruments(instrument_ids=[instrument_id])
    if existing:
        # The first download freezes the fees and contract specification; refilling a gap must
        # not silently replace existing backtest assumptions.
        instrument = existing[-1]
    else:
        instrument = load_instrument()
        catalog.write_data([instrument])
    # De-duplication reads only this request's range, so a short backtest does not load the whole
    # long-term cache into memory.
    existing_events = {bar.ts_event for bar in catalog.bars(
        bar_types=[bar_type], start=start.isoformat(), end=end.isoformat(),
    )}
    now_ms = time.time_ns() // 1_000_000
    for lower, upper in missing_close_intervals(catalog_path, bar_type, start, end):
        lower = max(lower, start)
        # The API's ticks are open times in milliseconds; backtest events must be shifted later
        # by one full interval.
        lower_ms, upper_ms = int(lower.timestamp() * 1000), int(upper.timestamp() * 1000)
        cursor = ((lower_ms + step_ms - 1) // step_ms - 1) * step_ms
        last = min(upper_ms, now_ms) // step_ms * step_ms - step_ms
        while cursor <= last:
            page_end = min(last, cursor + (PAGE_BARS - 1) * step_ms)
            result = request("get_tradingview_chart_data", {
                "instrument_name": name, "resolution": str(step_ms // 60_000),
                "start_timestamp": cursor, "end_timestamp": page_end,
            })
            rows = parse_rows(result, step_ms, now_ms)
            bars = _bars_from_ohlcv(instrument, parsed, [row for row in rows if cursor <= row[0] <= page_end])
            fresh = [bar for bar in bars if lower_ms * 1_000_000 <= bar.ts_event <= upper_ms * 1_000_000
                     and bar.ts_event not in existing_events]
            if fresh:
                write_bars(catalog, bar_type, fresh)
                existing_events.update(bar.ts_event for bar in fresh)
            cursor = page_end + step_ms
    if not any(int(start.timestamp()*1e9) <= value <= int(end.timestamp()*1e9) for value in existing_events):
        raise NoBarsReturnedError(venue, bar_type)
