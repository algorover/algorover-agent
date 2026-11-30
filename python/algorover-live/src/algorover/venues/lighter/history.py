"""Historical market data for Lighter mainnet perpetuals.

The API returns data keyed by open time in milliseconds; a large window returns only the latest
page, so the cursor moves backwards from the tail.
The download caller works in 500-bar segments to bound memory; unclosed bars are not stored, and
completeness is checked by the caller.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
import time
from typing import Any
from urllib.error import HTTPError
from urllib.error import URLError
from urllib.parse import urlencode

from nautilus_trader.model.currencies import USDC
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.identifiers import Symbol
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import Currency
from nautilus_trader.model.objects import Money
from nautilus_trader.model.objects import Price
from nautilus_trader.model.objects import Quantity
from datetime import datetime
from pathlib import Path
from nautilus_trader.model.data import BarType
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from algorover.venues.market_data_availability import InstrumentNotListedError
from algorover.venues.bar_history import bars as history_bars
from algorover.venues.bar_history import bar_store as history_store
from algorover.venues.bar_history import public_http
from algorover.venues.bar_history.request import HistoryPull
import asyncio

HOSTS = {"TESTNET": "https://testnet.zklighter.elliot.ai", "MAINNET": "https://mainnet.zklighter.elliot.ai"}
# Historical backtests always read mainnet; testnet data depth cannot serve as a backtest source.
API_URL = f"{HOSTS['MAINNET']}/api/v1"
VENUE = "LIGHTER"
PAGE_LIMIT = 500
REQUEST_PAUSE_SECS = 1.2
REQUEST_ATTEMPTS = 3
# Native interval mapping; other intervals are left to the product's existing synthesizer.
RESOLUTIONS = {
    ("MINUTE", 1): "1m",
    ("MINUTE", 5): "5m",
    ("MINUTE", 15): "15m",
    ("MINUTE", 30): "30m",
    ("HOUR", 1): "1h",
    ("HOUR", 4): "4h",
    ("HOUR", 12): "12h",
    ("DAY", 1): "1d",
}
# Margin fractions are in units of one ten-thousandth.
_MARGIN_FRACTION_SCALE = Decimal(10_000)

Read = Callable[[str], Any]
Fetch = Callable[[str], dict[str, Any]]

_last_request = [0.0]


def paced(read: Read, *, pause_secs: float = REQUEST_PAUSE_SECS) -> Fetch:
    """``read`` limited to one request per ``pause_secs`` for the whole process, retrying transient faults.

    Throttling (HTTP 429), server faults and dropped connections are retried; a bad request is not.
    """

    def fetch(url: str) -> dict[str, Any]:
        for attempt in range(REQUEST_ATTEMPTS):
            wait = pause_secs - (time.monotonic() - _last_request[0])
            if wait > 0:
                time.sleep(wait)
            _last_request[0] = time.monotonic()
            try:
                return read(url)
            except HTTPError as error:
                if (error.code != 429 and error.code < 500) or attempt == REQUEST_ATTEMPTS - 1:
                    raise
            except (URLError, TimeoutError, OSError):
                if attempt == REQUEST_ATTEMPTS - 1:
                    raise
            time.sleep(pause_secs * (attempt + 1) * 3)
        raise AssertionError("unreachable")

    return fetch


def symbol_from_instrument_id(instrument_id: str) -> str:
    """``BTC`` for ``BTC-PERP.LIGHTER``; spot (``ETH/USDC-SPOT``) and other venues are refused."""
    parsed = InstrumentId.from_str(instrument_id)
    base = parsed.symbol.value.removesuffix("-PERP")
    if parsed.venue.value != VENUE or base == parsed.symbol.value or not base.isalnum():
        raise ValueError(f"Unsupported Lighter instrument id: {instrument_id}")
    return base


def market_details(symbol: str, fetch: Fetch) -> dict[str, Any] | None:
    """The perpetual market record for ``symbol``, or ``None`` when Lighter lists none (delisted keep theirs)."""
    payload = fetch(f"{API_URL}/orderBookDetails")
    if not isinstance(payload, dict) or payload.get("code") != 200:
        raise RuntimeError(f"Lighter orderBookDetails request failed: {str(payload)[:300]}")
    for market in payload.get("order_book_details") or []:
        if market.get("symbol") == symbol and market.get("market_type") == "perp":
            return market
    return None


def instrument_from_market(market: dict[str, Any], *, ts_ns: int) -> CryptoPerpetual:
    """The linear USDC perpetual the NautilusTrader Lighter adapter builds from the same record.

    Fees stay unset (zero): the record's fee unit is undocumented, so the backtest fee comes from the
    preset's ``maker_fee_bps`` / ``taker_fee_bps``.
    """
    symbol = str(market["symbol"])
    price_precision = int(market["price_decimals"])
    size_precision = int(market["size_decimals"])
    return CryptoPerpetual(
        instrument_id=InstrumentId.from_str(f"{symbol}-PERP.{VENUE}"),
        raw_symbol=Symbol(symbol),
        base_currency=Currency.from_str(symbol),
        quote_currency=USDC,
        settlement_currency=USDC,
        is_inverse=False,
        price_precision=price_precision,
        size_precision=size_precision,
        price_increment=Price(Decimal(1).scaleb(-price_precision), price_precision),
        size_increment=Quantity(Decimal(1).scaleb(-size_precision), size_precision),
        ts_event=ts_ns,
        ts_init=ts_ns,
        min_quantity=Quantity(Decimal(str(market["min_base_amount"])), size_precision),
        min_notional=Money(Decimal(str(market["min_quote_amount"])), USDC),
        max_notional=Money(Decimal(str(market["order_quote_limit"])), USDC),
        margin_init=Decimal(str(market["default_initial_margin_fraction"])) / _MARGIN_FRACTION_SCALE,
        margin_maint=Decimal(str(market["maintenance_margin_fraction"])) / _MARGIN_FRACTION_SCALE,
        info={"market_id": int(market["market_id"])},
    )


def history_candles(
    *,
    market_id: int,
    resolution: str,
    interval_ms: int,
    start_ms: int,
    end_ms: int,
    now_ms: int,
    fetch: Fetch,
) -> list[tuple[int, Any, Any, Any, Any, Any]]:
    """Closed candles opening in ``[start_ms, end_ms]`` as ``(open_ms, o, h, l, c, volume)``, oldest first.

    ``end_timestamp`` excludes the candle opening at it, so the first page asks for ``end_ms + 1000``
    and each later page for the open time of the oldest candle already held. The walk stops at a page
    that reaches ``start_ms`` or at an empty one (the market listed later than ``start_ms``); a short
    page does not stop it, as nothing documents the cap.
    """
    rows: dict[int, tuple[int, Any, Any, Any, Any, Any]] = {}
    cursor = end_ms + 1000
    while cursor > start_ms:
        query = urlencode({
            "market_id": market_id, "resolution": resolution,
            "start_timestamp": start_ms, "end_timestamp": cursor, "count_back": 0,
        })
        payload = fetch(f"{API_URL}/candles?{query}")
        if not isinstance(payload, dict) or payload.get("code") != 200:
            raise RuntimeError(f"Lighter candles request failed: {str(payload)[:300]}")
        page = payload.get("c") or []
        if not page:
            break
        oldest = min(int(candle["t"]) for candle in page)
        for candle in page:
            opened = int(candle["t"])
            # Data that has not closed yet cannot count as a complete bar.
            if start_ms <= opened <= end_ms and opened + interval_ms <= now_ms:
                rows[opened] = (opened, candle["o"], candle["h"], candle["l"], candle["c"], candle.get("v") or "0")
        if oldest >= cursor:  # stop when the cursor no longer advances, so a repeated page cannot loop forever
            break
        cursor = oldest
    return [rows[opened] for opened in sorted(rows)]


def lighter_candle_resolution(bar_type: BarType) -> str:
    """Return the native history interval; intervals that cannot be requested directly are handled
    by the generic synthesis flow in the layer above."""
    from nautilus_trader.model.enums import bar_aggregation_to_str

    history_bars._require_external_last(bar_type, "Lighter")
    resolution = RESOLUTIONS.get((bar_aggregation_to_str(bar_type.spec.aggregation), bar_type.spec.step))
    if resolution is None:
        raise ValueError(
            f"Lighter does not provide {history_bars._interval_code(bar_type)} bars. "
            f"Supported intervals: {', '.join(RESOLUTIONS.values())}.",
        )
    return resolution


async def _pull_lighter_bars(
    *, catalog_path: Path, instrument_id: str, bar_type: str,
    start: datetime, end: datetime,
) -> None:
    """Store incrementally in closed time windows of at most 500 bars; fail explicitly when any
    requested bar is missing."""
    from algorover.venues.market_data_availability import MarketDataInsufficientError

    parsed = BarType.from_str(bar_type)
    resolution = lighter_candle_resolution(parsed)
    symbol = symbol_from_instrument_id(instrument_id)
    fetch = paced(public_http._read_public_json_once)
    market = market_details(symbol, fetch)
    if market is None:
        raise InstrumentNotListedError("LIGHTER", instrument_id)
    instrument = instrument_from_market(market, ts_ns=time.time_ns())
    catalog = ParquetDataCatalog(str(catalog_path))
    catalog.write_data([instrument])
    step_ns = int(parsed.spec.timedelta.total_seconds() * 1_000_000_000)
    # The gap query returns a closed range of missing close times; a single-bar gap with
    # start == end must be pulled too.
    # The first full-range download may cache one extra bar at the start; the backtest window is
    # still trimmed by the replay layer under its own contract.
    start_ns = int(start.timestamp() * 1_000_000_000)
    end_ns = int(end.timestamp() * 1_000_000_000)
    first = ((start_ns + step_ns - 1) // step_ns) * step_ns
    last = (end_ns // step_ns) * step_ns
    now_ms = int(datetime.now(history_bars.UTC).timestamp() * 1000)
    cursor = first
    while cursor <= last:
        stop = min(last, cursor + (PAGE_LIMIT - 1) * step_ns)
        # Both the query range and the write batch are bounded; the whole history catalog is not
        # loaded to fill one span.
        existing = {bar.ts_event for bar in catalog.bars(bar_types=[bar_type], start=cursor, end=stop)}
        missing = [event for event in range(cursor, stop + 1, step_ns) if event not in existing]
        if missing:
            rows = history_candles(
                market_id=int(market["market_id"]), resolution=resolution,
                interval_ms=step_ns // 1_000_000,
                start_ms=(missing[0] - step_ns) // 1_000_000,
                end_ms=(missing[-1] - step_ns) // 1_000_000,
                now_ms=now_ms, fetch=fetch,
            )
            history_store._store_bars(catalog, bar_type, history_bars._bars_from_ohlcv(instrument, parsed, rows),
                        start_ns=cursor, end_ns=stop, existing_events=existing)
            absent = next((event for event in missing if event not in existing), None)
            if absent is not None:
                earliest = min(existing) if existing else None
                raise MarketDataInsufficientError(
                    "LIGHTER", instrument_id, bar_type, start,
                    datetime.fromtimestamp(earliest / 1_000_000_000, history_bars.UTC) if earliest else None,
                    detail=f"Lighter missing closed candle at {datetime.fromtimestamp(absent / 1_000_000_000, history_bars.UTC).isoformat()}",
                )
        cursor = stop + step_ns

# Only bars can be downloaded; ``pull_history`` refuses any other data type itself.
BARS_ONLY = True


def pull_history(pull: HistoryPull) -> None:
    """The venue's downloader for one ``backtesting`` data pull (``pull_data`` finds it by name)."""
    (catalog_path, instrument_id, bar_type,
     start, end, normalized) = (
        pull.catalog_path, pull.instrument_id, pull.bar_type,
        pull.start, pull.end, pull.normalized)
    if normalized != "bars":
        raise ValueError("Lighter backtest data is bars only")
    if not bar_type:
        raise ValueError("--bar-type is required when --data-type=bars")
    asyncio.run(_pull_lighter_bars(catalog_path=catalog_path, instrument_id=instrument_id,
                                 bar_type=bar_type, start=start, end=end))
