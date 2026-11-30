"""Binance behaviour of the node session: fees of fills that left the two-hour fill reports."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
import time
from typing import Any, Callable

from algorover.trading_engine.venue_specific.base import NodeVenue
from algorover.trading_engine.store import fills as fills_store

LOGGER = logging.getLogger("algorover.trading_engine.node")


@dataclass(frozen=True)
class _TradeCommission:
    trade_id: str
    commission: str


def _futures_accounts(node: Any) -> list[tuple[Any, Any]]:
    engine = getattr(getattr(node, "kernel", None), "exec_engine", None)
    clients = getattr(engine, "_clients", None) or {}
    found = []
    for client in clients.values():
        account = getattr(client, "_futures_http_account", None)
        if account is not None and hasattr(account, "query_user_trades"):
            found.append((getattr(client, "account_type", None), account))
    return found


def _account_for_symbol(accounts: list[tuple[Any, Any]], symbol: str) -> Any | None:
    linear = symbol.endswith(("USDT", "USDC"))
    for account_type, account in accounts:
        name = getattr(account_type, "name", str(account_type))
        if name == "USDT_FUTURES" and linear:
            return account
        if name == "COIN_FUTURES" and not linear:
            return account
    return None


def _binance_futures_symbol(instrument_id: str) -> str | None:
    """``ETHUSDT-PERP.BINANCE`` and dated futures become the REST symbol ``ETHUSDT``."""
    body, separator, venue = instrument_id.partition(".")
    if separator != "." or venue != "BINANCE" or "-" not in body:
        return None
    symbol, _, _rest = body.partition("-")
    return symbol or None


def _event_millis(ts: str) -> int | None:
    text = ts.strip()
    if not text:
        return None
    if text.isdigit():
        value = int(text)
        if value > 10**16:
            return value // 1_000_000
        if value > 10**13:
            return value // 1_000
        return value
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return int(parsed.timestamp() * 1000)


# Futures userTrades rejects a start/end span longer than 7 days.
# One session looks back 180 days; a fill older than that keeps the fee already recorded.
_COMMISSION_LOOKBACK_MS = 180 * 24 * 60 * 60 * 1000
_COMMISSION_WINDOW_MS = 7 * 24 * 60 * 60 * 1000 - 1


async def _user_trades(account: Any, symbol: str, start_ms: int, now_ms: int) -> list[Any]:
    """userTrades from ``start_ms`` through ``now_ms``, in 7-day windows.

    ``fromId`` cannot be combined with ``startTime`` or ``endTime``. A full page
    continues by trade id, and stops at the window's end so the next window does
    not depend on that page running to the present.
    """
    cursor = max(start_ms, now_ms - _COMMISSION_LOOKBACK_MS)
    trades: list[Any] = []
    seen: set[str] = set()
    while cursor <= now_ms:
        end = min(now_ms, cursor + _COMMISSION_WINDOW_MS)
        page = list(await account.query_user_trades(symbol, start_time=cursor, end_time=end, limit=1000))
        _collect_trades(trades, seen, page)
        pages = 1
        while len(page) == 1000 and pages < 20:
            page = list(await account.query_user_trades(symbol, from_id=int(page[-1].id) + 1, limit=1000))
            pages += 1
            kept = [trade for trade in page if _trade_millis(trade) is None or _trade_millis(trade) <= end]
            _collect_trades(trades, seen, kept)
            if len(page) < 1000 or len(kept) < len(page):
                break
        cursor = end + 1
    return trades


def _collect_trades(trades: list[Any], seen: set[str], page: list[Any]) -> None:
    for trade in page:
        trade_id = str(getattr(trade, "id", ""))
        if not trade_id or trade_id in seen:
            continue
        seen.add(trade_id)
        trades.append(trade)


def _trade_millis(trade: Any) -> int | None:
    value = getattr(trade, "time", None)
    return None if value is None else int(value)


async def backfill_commissions(session: Any, correct: Callable[..., None]) -> bool:
    """One pass over userTrades for symbols this journal has fills for.

    Returns True when every query succeeded, so a later snapshot does not repeat it.
    Orders that have left the execution cache are outside the two-hour fill reports.
    Their userTrades commission and asset (USDT, BNB, or a real zero) would otherwise
    stay at whatever the stream wrote first.
    """
    rows = fills_store.times_on_venue(session.engine.journal, session.blueprint.venue)
    earliest: dict[str, int] = {}
    for row in rows:
        symbol = _binance_futures_symbol(str(row.get("instrument_id") or ""))
        start = _event_millis(str(row.get("ts_event") or ""))
        if symbol is None or start is None:
            continue
        earliest[symbol] = min(start, earliest.get(symbol, start))
    accounts = _futures_accounts(session.node)
    if not earliest or not accounts:
        return True
    completed = True
    for symbol, start in earliest.items():
        account = _account_for_symbol(accounts, symbol)
        if account is None:
            continue
        try:
            trades = await _user_trades(account, symbol, max(0, start - 60_000), int(time.time() * 1000))
        except Exception:
            LOGGER.exception("fill commission backfill failed for %s", symbol)
            completed = False
            continue
        correct(session.blueprint.venue, [
            _TradeCommission(str(trade.id), f"{trade.commission} {trade.commissionAsset}")
            for trade in trades
            if getattr(trade, "commissionAsset", None) and getattr(trade, "commission", None) is not None
        ])
    return completed


class BinanceNodeVenue(NodeVenue):
    def commission_backfill(self, session: Any) -> Any:
        return backfill_commissions


VENUE = BinanceNodeVenue
