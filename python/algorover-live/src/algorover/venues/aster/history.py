"""Public contract information and historical bars for Aster USDT perpetuals, used by Live backtests.

The API returns data keyed by open time in milliseconds, at most ``PAGE_LIMIT`` bars per page; the
download caller stores them in windows of the same number of bars. Unclosed bars are not stored,
and completeness is checked by the caller.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from decimal import InvalidOperation
from typing import Any
from urllib.parse import urlencode

from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.identifiers import Symbol
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import Currency
from nautilus_trader.model.objects import Money
from nautilus_trader.model.objects import Price
from nautilus_trader.model.objects import Quantity
from datetime import datetime
from pathlib import Path
import time
from nautilus_trader.model.data import BarType
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from algorover.venues.market_data_availability import InstrumentNotListedError
from algorover.venues.lighter import history as lighter_history
from algorover.venues.bar_history import bars as history_bars
from algorover.venues.bar_history import bar_store as history_store
from algorover.venues.bar_history import public_http
from algorover.venues.bar_history.request import HistoryPull
import asyncio

VENUE = "ASTER"
# Historical backtests always read the mainnet public API; testnet data depth cannot serve as a
# backtest source.
API_URL = "https://fapi.asterdex.com/fapi/v3"
PAGE_LIMIT = 1000
# Native interval mapping; open times all align to UTC boundaries (measured 2026-11-05). 3d, 1w
# and 1M do not align with Nautilus's clock and are not registered; the remaining intervals are
# left to the product's existing synthesizer.
RESOLUTIONS = {
    ("MINUTE", 1): "1m", ("MINUTE", 3): "3m", ("MINUTE", 5): "5m",
    ("MINUTE", 15): "15m", ("MINUTE", 30): "30m", ("HOUR", 1): "1h",
    ("HOUR", 2): "2h", ("HOUR", 4): "4h", ("HOUR", 6): "6h",
    ("HOUR", 8): "8h", ("HOUR", 12): "12h", ("DAY", 1): "1d",
}
Fetch = Callable[[str], Any]


def symbol_from_instrument_id(instrument_id: str) -> str:
    """``BTCUSDT`` for ``BTCUSDT-PERP.ASTER``; only USDT linear perpetuals are accepted, other
    settlement assets are not mapped."""
    parsed = InstrumentId.from_str(instrument_id)
    symbol = parsed.symbol.value.removesuffix("-PERP")
    if (parsed.venue.value != VENUE or symbol == parsed.symbol.value
            or not symbol.endswith("USDT") or not symbol[:-4].isalnum()):
        raise ValueError(f"Unsupported Aster instrument id: {instrument_id}")
    return symbol


def is_usdt_perpetual(market: dict[str, Any]) -> bool:
    """The contract boundary shared by the adapter and the listing: perpetuals quoted and margined
    in USDT whose symbol is exactly the base coin plus USDT."""
    return (market.get("contractType") == "PERPETUAL" and market.get("quoteAsset") == "USDT"
            and market.get("marginAsset") == "USDT"
            and str(market.get("symbol")) == str(market.get("baseAsset")) + "USDT")


def market_details(symbol: str, fetch: Fetch) -> dict[str, Any] | None:
    """The USDT perpetual record for ``symbol``, or ``None`` when Aster lists none (settling ones keep theirs)."""
    payload = fetch(f"{API_URL}/exchangeInfo")
    if not isinstance(payload, dict) or not isinstance(payload.get("symbols"), list):
        raise RuntimeError(f"Aster exchangeInfo returned an invalid response: {str(payload)[:300]}")
    return next((item for item in payload["symbols"] if isinstance(item, dict)
                 and item.get("symbol") == symbol and is_usdt_perpetual(item)), None)


def instrument_from_market(market: dict[str, Any], *, ts_ns: int) -> CryptoPerpetual:
    """Build the real price and quantity increments from the exchange filters; fees are controlled
    by the preset's ``maker_fee_bps`` / ``taker_fee_bps``."""
    if not is_usdt_perpetual(market):
        raise ValueError("Unsupported Aster perpetual market")
    symbol = str(market["symbol"])
    try:
        filters = {item["filterType"]: item for item in market["filters"]}
        price_filter, lot, market_lot = (filters[name] for name in ("PRICE_FILTER", "LOT_SIZE", "MARKET_LOT_SIZE"))
        tick = Decimal(str(price_filter["tickSize"]))
        step = Decimal(str(lot["stepSize"]))
        market_step = Decimal(str(market_lot["stepSize"]))
        minima = [Decimal(str(item["minQty"])) for item in (lot, market_lot)]
        maxima = [Decimal(str(item["maxQty"])) for item in (lot, market_lot)]
        notional = filters.get("MIN_NOTIONAL", {}).get("notional")
        margin_init = Decimal(str(market["requiredMarginPercent"])) / 100
        margin_maint = Decimal(str(market["maintMarginPercent"])) / 100
        min_notional = Money(Decimal(str(notional)), USDT) if notional is not None else None
    except (KeyError, TypeError, InvalidOperation, ValueError) as error:
        raise ValueError("Missing or invalid Aster contract filters") from error
    if not tick.is_finite() or not step.is_finite() or tick <= 0 or step <= 0:
        raise ValueError("Invalid Aster tick or step size")
    # A Nautilus instrument has a single set of quantity constraints; use the intersection of the
    # regular-order and market-order filters, and reject the backtest when the steps or offsets
    # are incompatible.
    if (not market_step.is_finite() or market_step != step
            or any(not value.is_finite() or value <= 0 for value in minima + maxima)
            or any(value % step != 0 for value in minima)):
        raise ValueError("Incompatible Aster LOT_SIZE and MARKET_LOT_SIZE")
    minimum = max(minima)
    maximum = (min(maxima) // step) * step
    if maximum < minimum:
        raise ValueError("Empty Aster quantity filter intersection")
    price_precision = max(0, -tick.normalize().as_tuple().exponent)
    size_precision = max(0, -step.normalize().as_tuple().exponent)
    return CryptoPerpetual(
        instrument_id=InstrumentId.from_str(f"{symbol}-PERP.{VENUE}"), raw_symbol=Symbol(symbol),
        base_currency=Currency.from_str(str(market["baseAsset"])), quote_currency=USDT, settlement_currency=USDT,
        is_inverse=False, price_precision=price_precision, size_precision=size_precision,
        price_increment=Price(tick, price_precision), size_increment=Quantity(step, size_precision),
        min_quantity=Quantity(minimum, size_precision), max_quantity=Quantity(maximum, size_precision),
        min_notional=min_notional, margin_init=margin_init, margin_maint=margin_maint,
        ts_event=ts_ns, ts_init=ts_ns,
    )


def history_candles(*, symbol: str, resolution: str, interval_ms: int, start_ms: int,
                    end_ms: int, now_ms: int, fetch: Fetch) -> list[tuple[int, Any, Any, Any, Any, Any]]:
    """Closed candles opening in ``[start_ms, end_ms]`` as ``(open_ms, o, h, l, c, volume)``, oldest first.

    ``startTime`` is inclusive and pages walk forward from the newest open time already held; an empty page
    ends the walk (the market listed later than ``start_ms``). A malformed or non-advancing page is an error.
    """
    rows: dict[int, tuple[int, Any, Any, Any, Any, Any]] = {}
    cursor = start_ms
    while cursor <= end_ms:
        query = urlencode({"symbol": symbol, "interval": resolution, "startTime": cursor,
                           "endTime": end_ms, "limit": PAGE_LIMIT})
        page = fetch(f"{API_URL}/klines?{query}")
        if not isinstance(page, list):
            raise RuntimeError(f"Aster klines request failed: {str(page)[:300]}")
        if not page:
            break
        try:
            opens = [int(row[0]) for row in page]
            for row, opened in zip(page, opens):
                # Data that has not closed yet cannot count as a complete bar.
                if start_ms <= opened <= end_ms and opened + interval_ms <= now_ms:
                    rows[opened] = (opened, row[1], row[2], row[3], row[4], row[5])
        except (IndexError, TypeError, ValueError) as error:
            raise RuntimeError("Aster klines returned malformed data") from error
        latest = max(opens)
        if latest < cursor:
            raise RuntimeError("Aster klines pagination did not advance")
        cursor = latest + 1
    return [rows[opened] for opened in sorted(rows)]


def aster_candle_resolution(bar_type: BarType) -> str:
    """Return the native history interval; intervals that cannot be requested directly are handled
    by the generic synthesis flow in the layer above."""
    from nautilus_trader.model.enums import bar_aggregation_to_str

    history_bars._require_external_last(bar_type, "Aster")
    resolution = RESOLUTIONS.get((bar_aggregation_to_str(bar_type.spec.aggregation), bar_type.spec.step))
    if resolution is None:
        raise ValueError(
            f"Aster does not provide {history_bars._interval_code(bar_type)} bars. "
            f"Supported intervals: {', '.join(RESOLUTIONS.values())}.",
        )
    return resolution


async def _pull_aster_bars(
    *, catalog_path: Path, instrument_id: str, bar_type: str,
    start: datetime, end: datetime,
) -> None:
    """Store incrementally in closed time windows of at most 1000 bars; fail explicitly when any
    requested bar is missing."""
    from algorover.venues.market_data_availability import MarketDataInsufficientError

    parsed = BarType.from_str(bar_type)
    if str(parsed.instrument_id) != instrument_id:
        raise ValueError("Aster bar type instrument does not match requested instrument")
    resolution = aster_candle_resolution(parsed)
    symbol = symbol_from_instrument_id(instrument_id)
    # The public API's weight limit is 2400/minute and one page weighs very little; a 0.25 second
    # interval stays far below the limit.
    fetch = lighter_history.paced(public_http._read_public_json_once, pause_secs=0.25)
    market = market_details(symbol, fetch)
    if market is None:
        raise InstrumentNotListedError("ASTER", instrument_id, f"Aster lists no USDT perpetual market {symbol}")
    instrument = instrument_from_market(market, ts_ns=time.time_ns())
    catalog = ParquetDataCatalog(str(catalog_path))
    catalog.write_data([instrument])
    step_ns = int(parsed.spec.timedelta.total_seconds() * 1_000_000_000)
    # The gap query returns a closed range of missing close times; a single-bar gap with
    # start == end must be pulled too.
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
                symbol=symbol, resolution=resolution, interval_ms=step_ns // 1_000_000,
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
                    "ASTER", instrument_id, bar_type, start,
                    datetime.fromtimestamp(earliest / 1_000_000_000, history_bars.UTC) if earliest else None,
                    detail=f"Aster missing closed candle at {datetime.fromtimestamp(absent / 1_000_000_000, history_bars.UTC).isoformat()}",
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
        raise ValueError("Aster backtest data is bars only")
    if not bar_type:
        raise ValueError("--bar-type is required when --data-type=bars")
    asyncio.run(_pull_aster_bars(catalog_path=catalog_path, instrument_id=instrument_id,
                                 bar_type=bar_type, start=start, end=end))
