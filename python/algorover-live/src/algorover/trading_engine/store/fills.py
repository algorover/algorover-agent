"""Fills and closed positions: what was traded and the realized result.

Every function takes ``db`` first: a ``Tx`` inside ``Journal.transaction()``, or the ``Journal`` itself
for a read on the reading connection. SQL for these tables lives only here.
"""

from __future__ import annotations

from typing import Any

from algorover.venues.capabilities import no_liquidity_side_venues
from algorover.trading_engine.store.journal import read_all, read_one
from algorover.trading_engine.store.rows import ClosedPositionRow, FillRow


def record_closed_position(db: Any, position_id: Any, ts_closed: Any, instance_id: Any, instrument_id: Any, realized_pnl: Any, currency: Any, closing_trade_id: Any, multiplier: Any, inverse: Any, precision: Any) -> Any:
    return db.execute(
        'INSERT OR IGNORE INTO closed_positions (position_id, ts_closed, instance_id, '
        'instrument_id, realized_pnl, currency, closing_trade_id, multiplier, inverse, precision) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (position_id, ts_closed, instance_id, instrument_id, realized_pnl, currency, closing_trade_id, multiplier, inverse, precision))


def closed_positions_with_terms(db: Any, instance_id: Any, instrument_id: Any) -> list[ClosedPositionRow]:
    return read_all(
        db,
        'SELECT * FROM closed_positions WHERE instance_id IS ? AND instrument_id = ? AND '
        'multiplier IS NOT NULL',
        (instance_id, instrument_id))


def closed_position_exists(db: Any, closing_trade_id: Any, instrument_id: Any) -> dict[str, Any] | None:
    return read_one(db, 'SELECT 1 FROM closed_positions WHERE closing_trade_id = ? AND instrument_id = ?', (closing_trade_id, instrument_id))


def realized_pnl_rows(db: Any) -> list[dict[str, Any]]:
    return read_all(db, 'SELECT instance_id, instrument_id, currency, realized_pnl FROM closed_positions')


def closed_positions_of_trade(db: Any, closing_trade_id: Any, instrument_id: Any) -> list[dict[str, Any]]:
    return read_all(
        db,
        'SELECT position_id, ts_closed FROM closed_positions WHERE closing_trade_id = ? AND '
        'instrument_id = ?',
        (closing_trade_id, instrument_id))


def rebook_closing_trade(db: Any, new_trade_id: Any, old_trade_id: Any, instrument_id: Any) -> Any:
    return db.execute(
        'UPDATE closed_positions SET closing_trade_id = ? WHERE closing_trade_id = ? AND '
        'instrument_id = ?',
        (new_trade_id, old_trade_id, instrument_id))


def set_realized_pnl(db: Any, realized_pnl: Any, position_id: Any, ts_closed: Any) -> Any:
    return db.execute('UPDATE closed_positions SET realized_pnl = ? WHERE position_id = ? AND ts_closed = ?', (realized_pnl, position_id, ts_closed))


def delete(db: Any, venue: Any, trade_id: Any) -> Any:
    return db.execute('DELETE FROM fills WHERE venue = ? AND trade_id = ?', (venue, trade_id))


def holdings_watermark(db: Any) -> dict[str, Any] | None:
    return read_one(
        db,
        'SELECT (SELECT count(*) FROM fills) AS n, (SELECT max(rowid) FROM fills) AS last, '
        '(SELECT count(*) FROM instances WHERE deleted_at IS NULL) AS live')


def all_rows(db: Any) -> list[FillRow]:
    return read_all(db, 'SELECT * FROM fills')


def of_order(db: Any, client_order_id: Any) -> list[FillRow]:
    return read_all(db, 'SELECT * FROM fills WHERE client_order_id = ?', (client_order_id,))


def of_order_on_instrument(db: Any, client_order_id: Any, instrument_id: Any) -> list[FillRow]:
    return read_all(db, 'SELECT * FROM fills WHERE client_order_id = ? AND instrument_id = ? ORDER BY rowid', (client_order_id, instrument_id))


def of_order_in_order(db: Any, client_order_id: Any) -> list[FillRow]:
    return read_all(db, 'SELECT * FROM fills WHERE client_order_id = ? ORDER BY rowid', (client_order_id,))


def of_instance(db: Any, instance_id: Any) -> list[FillRow]:
    return read_all(db, 'SELECT * FROM fills WHERE instance_id = ? ORDER BY venue, trade_id', (instance_id,))


def by_trade(db: Any, venue: Any, trade_id: Any) -> FillRow | None:
    return read_one(db, 'SELECT * FROM fills WHERE venue = ? AND trade_id = ?', (venue, trade_id))


def orders_with_several_fills(db: Any) -> list[dict[str, Any]]:
    return read_all(
        db,
        'SELECT client_order_id FROM fills WHERE client_order_id IS NOT NULL GROUP BY '
        'client_order_id HAVING COUNT(*) > 1')


def order_of_trade(db: Any, venue: Any, trade_id: Any) -> dict[str, Any] | None:
    return read_one(db, 'SELECT client_order_id FROM fills WHERE venue = ? AND trade_id = ?', (venue, trade_id))


def of_live_instances(db: Any) -> list[dict[str, Any]]:
    return read_all(
        db,
        'SELECT f.instance_id, f.instrument_id, f.side, f.quantity, f.ts_event FROM fills f JOIN '
        'instances i ON i.instance_id = f.instance_id WHERE i.deleted_at IS NULL')


def instance_of_trade(db: Any, trade_id: Any, instrument_id: Any) -> dict[str, Any] | None:
    return read_one(db, 'SELECT instance_id FROM fills WHERE trade_id = ? AND instrument_id = ?', (trade_id, instrument_id))


def quantities_of_order(db: Any, client_order_id: Any) -> list[dict[str, Any]]:
    return read_all(db, 'SELECT quantity FROM fills WHERE client_order_id = ?', (client_order_id,))


def accounting_of_order(db: Any, client_order_id: Any) -> list[dict[str, Any]]:
    return read_all(
        db,
        'SELECT trade_id, venue, quantity, liquidity_side, commission FROM fills WHERE '
        'client_order_id = ?',
        (client_order_id,))


def of_instance_on_instrument(db: Any, instance_id: Any, instrument_id: Any) -> list[dict[str, Any]]:
    return read_all(
        db,
        'SELECT trade_id, venue, side, quantity, price, commission, liquidity_side, ts_event FROM '
        'fills WHERE instance_id IS ? AND instrument_id = ? ORDER BY rowid',
        (instance_id, instrument_id))


def history_of_instrument(db: Any, instrument_id: Any) -> list[dict[str, Any]]:
    return read_all(
        db,
        'SELECT trade_id, venue, side, quantity, ts_event, liquidity_side, commission FROM fills '
        'WHERE instrument_id = ? ORDER BY ts_event',
        (instrument_id,))


def set_commission(db: Any, commission: Any, venue: Any, trade_id: Any) -> Any:
    return db.execute('UPDATE fills SET commission = ? WHERE venue = ? AND trade_id = ?', (commission, venue, trade_id))


def set_quantity(db: Any, quantity: Any, venue: Any, trade_id: Any) -> Any:
    return db.execute('UPDATE fills SET quantity = ? WHERE venue = ? AND trade_id = ?', (quantity, venue, trade_id))


def insert(tx: Any, row: dict[str, Any]) -> None:
    tx.insert("fills", row)


# Literal list of uppercase venue codes from ``no_liquidity_side_venues()`` (declared in code, not user input).
_NO_LIQUIDITY_SIDE_SQL = ", ".join(f"'{venue}'" for venue in sorted(no_liquidity_side_venues()))

# Alignment snapshots (S- trade ids, or zero fee with no liquidity side) are not venue fills. On a venue
# whose fills never carry a liquidity side, a zero fee is a real fill (``inferred_reconciliation_fill``).
_VENUE_FILL_SQL = ("f.trade_id NOT LIKE 'S-%' "
                   f"AND NOT (f.venue NOT IN ({_NO_LIQUIDITY_SIDE_SQL}) "
                   "AND f.liquidity_side = 'NO_LIQUIDITY_SIDE' AND f.commission IS NOT NULL AND ("
                   "f.commission GLOB '0' OR f.commission GLOB '0 [A-Z]*' OR f.commission GLOB '0.[0]* [A-Z]*' "
                   "OR f.commission GLOB '-0 [A-Z]*' OR f.commission GLOB '-0.[0]* [A-Z]*'))")


def page_with_realized_pnl(db: Any, limit: int, offset: int) -> list[dict[str, Any]]:
    """Venue fills, newest first; the fill that closed a position carries that position's realized P&L.

    Fills of one time keep their journal order, so pages neither repeat nor skip one of them."""
    return read_all(
        db,
        "SELECT f.*, c.realized_pnl, c.currency AS realized_currency FROM fills f "
        "LEFT JOIN closed_positions c ON c.closing_trade_id = f.trade_id AND c.instrument_id = f.instrument_id "
        f"WHERE {_VENUE_FILL_SQL} ORDER BY f.ts_event DESC, f.rowid DESC LIMIT ? OFFSET ?", (limit, offset))


def page_by_order(db: Any, limit: int, offset: int) -> list[dict[str, Any]]:
    """The fills of one page of orders: orders are paged by the time of their last fill, then by insertion
    order; a fill with no order id is its own order. Each row carries ``order_key`` and ``row_id``."""
    return read_all(
        db,
        "WITH shown AS (SELECT f.rowid AS row_id, f.*, CASE WHEN f.client_order_id IS NULL OR f.client_order_id IN ('', 'None') "
        f"THEN 'trade:' || f.trade_id ELSE 'order:' || f.client_order_id END AS order_key FROM fills f WHERE {_VENUE_FILL_SQL}), "
        "orders AS (SELECT venue, order_key, MAX(ts_event) AS ts_last, MAX(row_id) AS row_last FROM shown "
        "GROUP BY venue, order_key ORDER BY ts_last DESC, row_last DESC LIMIT ? OFFSET ?) "
        "SELECT s.*, c.realized_pnl, c.currency AS realized_currency FROM orders o "
        "JOIN shown s ON s.venue = o.venue AND s.order_key = o.order_key "
        "LEFT JOIN closed_positions c ON c.closing_trade_id = s.trade_id AND c.instrument_id = s.instrument_id "
        "ORDER BY o.ts_last DESC, o.row_last DESC, s.ts_event DESC, s.row_id DESC", (limit, offset))


def any_of_order(db: Any, client_order_id: Any) -> bool:
    return read_one(db, "SELECT 1 FROM fills WHERE client_order_id = ? LIMIT 1", (client_order_id,)) is not None


def times_on_venue(db: Any, venue: Any) -> list[dict[str, Any]]:
    """Instrument and event time of every fill on ``venue``."""
    return read_all(db, "SELECT instrument_id, ts_event FROM fills WHERE venue = ?", (venue,))


def commissions_by_venue_order(db: Any, venue: Any) -> list[dict[str, Any]]:
    """Each fill's commission with the venue order id of its intent, for fills on ``venue``."""
    return read_all(
        db,
        "SELECT i.venue_order_id, f.instrument_id, f.commission FROM fills f "
        "JOIN intents i ON i.client_order_id = f.client_order_id "
        "WHERE f.venue = ? AND i.venue_order_id IS NOT NULL AND i.venue_order_id != ''", (venue,))
