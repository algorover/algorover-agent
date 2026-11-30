"""Single-transaction write of an Aster fill and its intent's cumulative quantity; duplicates and recovery use the same real trade identity."""

from datetime import datetime
from decimal import Decimal, InvalidOperation

from algorover.trading_engine.store.journal import JournalUnavailable
from algorover.trading_engine.store import intents as intents_store
from algorover.trading_engine.store import fills as fills_store


def _fee(value):
    try:
        amount, currency = value.rsplit(" ", 1)
        amount = Decimal(amount)
        if not amount.is_finite() or not currency:
            raise ValueError
        return amount, currency
    except (AttributeError, ValueError, InvalidOperation):
        raise JournalUnavailable("Aster commission identity is incomplete") from None


def record_fill(engine, tx, fill: dict, *, external_allowed: bool = False) -> bool:
    """Return whether this call added a fill; the fill and the cumulative quantity commit together, and any identity conflict rolls back."""
    required = ("trade_id", "instrument_id", "side", "quantity", "price", "ts_event")
    if any(not isinstance(fill.get(key), str) or not fill[key].strip() for key in required):
        raise JournalUnavailable("Aster fill identity is incomplete")
    try:
        quantity, price = Decimal(fill["quantity"]), Decimal(fill["price"])
        stamp = datetime.fromisoformat(fill["ts_event"].replace("Z", "+00:00"))
        if (not quantity.is_finite() or quantity <= 0 or not price.is_finite() or price <= 0
                or stamp.tzinfo is None or fill["side"] not in {"BUY", "SELL"}):
            raise ValueError
    except (ValueError, InvalidOperation):
        raise JournalUnavailable("Aster fill values are invalid") from None
    _fee(fill.get("commission"))
    prefix = fill["instrument_id"].removesuffix("-PERP.ASTER") + ":"
    if (not fill["instrument_id"].endswith("-PERP.ASTER") or not fill["trade_id"].startswith(prefix)
            or not fill["trade_id"][len(prefix):].isdigit()):
        raise JournalUnavailable("Aster trade id is not instrument scoped")
    intent = intents_store.by_client_order_id(tx, fill.get("client_order_id"))
    if intent is None and fill.get("venue_order_id"):
        intent = intents_store.by_venue_order_id(tx, fill["venue_order_id"])
    if intent is None:
        if external_allowed:
            return False
        raise JournalUnavailable("Aster fill has no journaled intent")
    venue_order_id = fill.get("venue_order_id") or intent.get("venue_order_id")
    if (intent["instrument_id"] != fill["instrument_id"] or intent["side"] != fill["side"]
            or (fill.get("client_order_id") and fill["client_order_id"] != intent["client_order_id"])
            or (intent.get("venue_order_id") and intent["venue_order_id"] != venue_order_id)
            or not isinstance(venue_order_id, str) or not venue_order_id.startswith(prefix)
            or not venue_order_id[len(prefix):].isdigit()):
        raise JournalUnavailable("Aster fill conflicts with journaled order")
    existing = fills_store.by_trade(tx, "ASTER", fill["trade_id"])
    if existing:
        if (existing["client_order_id"] != intent["client_order_id"]
                or any(existing[key] != fill[key] for key in ("instrument_id", "side"))
                or Decimal(existing["quantity"]) != quantity or Decimal(existing["price"]) != price
                or datetime.fromisoformat(existing["ts_event"].replace("Z", "+00:00")) != stamp
                or _fee(existing["commission"]) != _fee(fill["commission"])):
            raise JournalUnavailable("Aster duplicate trade identity conflicts")
        return False
    payload = {key: fill.get(key) for key in ("trade_id", "venue", "instrument_id", "side", "quantity", "price",
                                            "commission", "order_type", "liquidity_side", "ts_event")}
    payload.update(client_order_id=intent["client_order_id"], instance_id=intent["instance_id"],
                   order_type=fill.get("order_type") or intent.get("order_type"))
    total = quantity + sum((Decimal(row["quantity"]) for row in fills_store.quantities_of_order(
        tx, intent["client_order_id"])), Decimal(0))
    target = Decimal(intent["quantity"])
    if total > target:
        raise JournalUnavailable("Aster fills exceed journaled quantity")
    fills_store.insert(tx, payload)
    tx.emit("fill.recorded", payload["trade_id"], payload)
    # A late partial fill only adds quantity; it does not reopen a cancelled or expired order.
    state = "filled" if total == target else (intent["state"] if intent["state"] in {"cancelled", "expired"} else "partially_filled")
    engine.ledger._apply_intent_state(tx, intent, state, filled=str(total), venue_order_id=venue_order_id)
    current = intents_store.fill_progress(tx, intent["intent_id"])
    if Decimal(current["filled_quantity"]) != total or current["venue_order_id"] != venue_order_id:
        raise JournalUnavailable("Aster cumulative fill could not be committed")
    return True
