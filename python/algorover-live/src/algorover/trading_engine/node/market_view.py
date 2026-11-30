"""Market values the node publishes and checks: bar staleness, the mark quote, equity, and money formatting."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from nautilus_trader.model.data import BarType
from nautilus_trader.model.enums import PriceType
from algorover.trading_engine.rules.reconcile import Snapshot


# A mark or quote older than this is not the current price. The page polls every 3 seconds;
# 15 seconds is several missed pushes, long enough that a quiet tick is not called expired.
MARK_QUOTE_STALE_SECONDS = 15.0


# MarketStatusAction names: these stop trading; these resume it; others leave the state unchanged.
NOT_TRADING_ACTIONS = frozenset({"HALT", "PAUSE", "SUSPEND", "CLOSE", "POST_CLOSE", "NOT_AVAILABLE_FOR_TRADING"})


TRADING_ACTIONS = frozenset({"TRADING", "PRE_CLOSE"})


def bar_event_is_stale(ts_event: int, now_ns: int, interval_seconds: float) -> bool:
    """A bar is stale when its open is more than three intervals behind the clock.

    Three intervals covers the bar that just closed (Alpaca timestamps the
    open) plus delivery lag. A previous-session bar is stale and must not
    reset market-data freshness.
    """
    interval_ns = int(interval_seconds * 1_000_000_000)
    if interval_ns <= 0 or ts_event <= 0 or now_ns <= 0:
        return True
    age = now_ns - ts_event
    return age > interval_ns * 3 or age < -interval_ns


def bar_interval_seconds(bar_type: str) -> float | None:
    """Interval of a time bar as Nautilus parses it (``…-15-MINUTE-…`` → 900, ``…-1-WEEK-…`` →
    604800, ``…-1-MONTH-…`` → 30 days), or None for a bar without a time interval (tick,
    volume) or one Nautilus cannot parse: such a bar is not watched for staleness."""
    try:
        spec = BarType.from_str(str(bar_type)).spec
        if not spec.is_time_aggregated():
            return None
        return spec.timedelta.total_seconds()
    except Exception:  # noqa: BLE001 - staleness monitoring must never stop the node
        return None


def select_mark_quote(mark: Any, quote: Any, trade: Any, now_ns: int) -> tuple[Any, int] | None:
    """The price the trading page marks a position with, and when that price was received.

    The exchange mark wins, then a quote mid, then the last trade, each only while it is
    current. dYdX pushes its mark (the oracle price) only when the oracle moves, often 15 to
    30 seconds apart, while its book keeps quoting (EP-498): an old mark must not hide a
    current quote. When none is current, the latest of them is returned and is stale.
    Bar closes are deliberately not consulted.
    """
    prices = [price for price in (
        _price_at(mark, "value"),
        (quote.extract_price(PriceType.MID), int(quote.ts_event)) if quote is not None else None,
        _price_at(trade, "price"),
    ) if price is not None]
    for price in prices:
        if not mark_quote_is_stale(price[1], now_ns):
            return price
    return max(prices, key=lambda price: price[1], default=None)


def mark_quote_is_stale(ts_event: int, now_ns: int) -> bool:
    return now_ns - ts_event > MARK_QUOTE_STALE_SECONDS * 1_000_000_000


def _price_at(update: Any, field: str) -> tuple[Any, int] | None:
    value = None if update is None else getattr(update, field, None)
    if value is None:
        return None
    return value, int(update.ts_event)


def _money(value: Any) -> str | None:
    return None if value is None else str(value.as_decimal())


def _decimal_text(value: float) -> str:
    return format(Decimal(repr(value)).normalize(), "f")


def _iso_ns(nanoseconds: int) -> str:
    return datetime.fromtimestamp(nanoseconds / 1e9, timezone.utc).isoformat().replace("+00:00", "Z")


def _equity(snapshot: Snapshot, currency: str | None) -> str | None:
    rows = [row for row in snapshot.account if currency is None or row.get("currency") == currency]
    if len(rows) != 1 or rows[0].get("total") is None:
        return None
    return str(rows[0]["total"])
